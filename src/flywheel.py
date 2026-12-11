"""数据飞轮：从**已经真投出去**的 JD 标题反推搜索词。

为什么需要这一层（2026-12-08 用户提出）
----------------------------------------
用户原话：「我们的数据飞轮没有按照我预想的结果做，我理想的状态就是通过我们
已经投出去简历的 jd 名称，然后判断应该用什么样的关键词搜索。」

那天晚上的实测把问题摆出来了：4 个方向跑 5 轮，「AI产品总监」这一组
**41 条判定里 36 条是「标题没有总监」被职能闸拦下**，5 轮里 4 轮 0 投成；
而同一个人换成「AI产品负责人」方向是 17 判 14 投。词不对，后面所有环节
都在做无用功——判定层判 14 条 skip 13 条，不是判定太严，是搜来的本来就不该投。

`keywords.candidates()` 原来只有两个来源：方向名本身（对照组）+ 模型凭简历
标签拍的词。**投成记录一条都没读**。所以飞轮是断的：投出去的 JD 标题里
明明写着「智能体产品经理」「AI产品负责人」这些真实叫法，选词时却看不见。

这一层补的就是那个闭环：投成 → 标题 → 候选词 → 真搜验证 → 选词。

三条硬规矩
----------
1. **词只能来自真实投成的标题**，不许模型编。模型那一路仍然保留（它能给
   方向名之外的新叫法），但标成 `from: "model"`，和飞轮的 `from: "greeted"`
   分开，页面上能看出这个词是哪来的。
2. **投成过 ≠ 现在该投**。历史里有 7 条是旧口径投出去的不对口岗位
   （人事/猎头、大区经理、资产评估、技术负责人）。这些词会被职能闸
   `role_gate` 剔掉——飞轮只提「按当前口径仍然放行」的词。
3. **飞轮只出候选，不选词**。选哪个词由真搜结果的过门率说了算（过门率 → 薪资中位
   → 词长）。飞轮给的是「有哪些真实叫法」，不是「用哪个」。
   2026-12-09 起 `src/autotune.py` 会在自动闭环里调 `keywords.pick()` 把候选
   选成词并写回目标卡（SPEC §50）——`mine()` 本身仍然只出候选，变的只是
   「谁来调它」。

为什么不直接用标题原样当词
--------------------------
标题里混着大量非岗位名信息：括号备注（业务侧·内部AI化落地）、招聘编号
（MJ002261）、职级（高级/资深）、城市与福利（西安包吃住、双休五险一金）、
斜杠并列（大区经理/大区总监/省区经理）。原样搜「AI应用技术负责人 AI技术总监
西安包吃住」搜不出任何东西。`clean_title` 负责把这些剥掉，`_shape_ok` 负责
只留「看起来是岗位名」的片段（必须含职能后缀词）。

`min_hits` 为什么默认 2
-----------------------
只投成 1 次的词可能是偶然（那天搜「AI产品经理」碰巧翻到一张「园区经理」）。
要求 ≥2 次是把「偶然」挡在外面。样本少的方向（FDE 只投成 3 条）会因此
一个词都提不出来——手动路径下这是对的，宁可让那个方向退回方向名，也不要凭
一条记录就换搜索词。`min_hits=1` 可以手动放宽，但那是用户的选择，不是默认。

自动闭环（`autotune`）走 `adaptive=True`：样本 < `SMALL_SAMPLE`(10) 的方向
降到 1 并标 `low_confidence`，因为这些小方向恰恰是最该修的（AI产品总监 99 张
曝光只换回 1 个招呼）。大方向仍卡 2，不因 adaptive 全局放松。见 SPEC §50.3。
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "data" / "visual" / "report"
STATE_FILE = ROOT / "data" / "ui" / "flywheel.json"

# 每真投成多少条触发一次修正。2026-12-09 用户定：50 太多，改 20。
# 「混合」口径：全局计数到 20 就跑，跑的时候把所有攒够 min_hits 的方向一起修
# ——大方向频繁修，小方向慢但至少会动，不会因为"这个方向才 3 条"永远轮不到。
TRIGGER_EVERY = 20

# 方向样本低于这个数时，min_hits 降到 1 并标「低置信」。
# 依据（实测 146 条真投）：FDE 只投成 3 条、AI产品总监 只投成 1 条，
# min_hits=2 让这两个方向一个候选词都提不出来——而它们恰恰是最该修的
# （AI产品总监 99 张曝光只换回 1 个招呼）。样本少时宁可放宽并明说不可靠，
# 也不要让小方向永远停在错的词上。
SMALL_SAMPLE = 10

# 职级词：剥掉。「高级AI产品经理」和「AI产品经理」是同一个搜索词，
# 带上职级只会让召回变窄，而且 BOSS 上搜「高级AI产品经理」搜到的是
# 同一批岗位里要求更资深的那部分——那是判定层该管的事，不是搜索词该管的。
LEVEL_WORDS = ("高级", "资深", "初级", "中级", "Senior", "Junior", "Sr", "Jr")

# 城市、福利、招聘话术：都不是岗位名的一部分。
# 「西安包吃住」「双休五险一金」原样搜等于零召回。
NOISE_WORDS = (
    "包吃住", "双休", "五险一金", "六险一金", "央企", "国企", "正式岗", "可远程",
    "急聘", "自研", "内推", "免笔试", "上市公司", "融资", "B轮", "C轮", "D轮",
    "早9晚6", "北上深", "全国", "海外",
    "北京", "天津", "上海", "深圳", "杭州", "广州", "成都", "西安",
    "南京", "武汉", "苏州", "重庆", "长沙", "郑州", "青岛", "合肥",
)

# 职能后缀：只含其中一个才像岗位名。
# 「店效提升」不含，「FDE落地工程师」含——前者是业务描述，搜不出岗位。
HEAD_WORDS = (
    "经理", "负责人", "专家", "总监", "工程师", "架构师", "顾问", "合伙人",
    "创始人", "总裁", "VP", "CTO", "COO", "CPO", "主管", "总工",
    "副总裁", "总经理", "策划", "运营", "分析",
)

MIN_LEN, MAX_LEN = 2, 20


def _norm_key(word: str) -> str:
    """归一化做计数键：NFKC + 小写 + 去空白。

    「AI产品经理」「ai产品经理」「AI 产品经理」是同一个词，不归一化会被
    当成三个候选各占一票，频次门槛就形同虚设。
    """
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", word or "").lower())


def clean_title(title: str) -> str:
    """剥掉标题里不是岗位名的部分。纯规则，不调模型。"""
    t = unicodedata.normalize("NFKC", title or "")
    # 括号备注整体去掉：里面是方向说明、福利、编号，搜不出来
    t = re.sub(r"[\(（][^)）]*[\)）]", " ", t)
    # 招聘编号（J14462 / MJ002261 / (J12067) 已被上面吃掉一部分）
    t = re.sub(r"\b[A-Za-z]{1,3}\d{3,}\b", " ", t)
    for w in LEVEL_WORDS:
        t = t.replace(w, " ")
    for w in NOISE_WORDS:
        t = t.replace(w, " ")
    # 分隔符统一成空格：斜杠并列的标题会在这里被切成多个片段
    t = re.sub(r"[\-—·/、,，|｜]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _segments(title: str) -> list[str]:
    """按**硬分隔符**切段：斜杠、破折号、间隔号、顿号、逗号、竖线。

    这些符号在标题里几乎只表示「并列的几个岗位名」（大区经理/大区总监/省区经理）
    或「岗位名 + 补充说明」（AI解决方案架构师 - 创造力服务平台），切开是对的。
    """
    return [s.strip() for s in re.split(r"[\-—·/、,，|｜]+", clean_title(title))
            if s.strip()]


def pieces(title: str) -> list[str]:
    """一个标题能出哪些候选词。

    空格是**弱分隔符**，两种情况都要覆盖：
      - 「AI 产品经理」是一个岗位名，中间那个空格是排版习惯。直接按空格切会
        得到 `AI` 和 `产品经理` 两段，把同一个词拆散——实测「AI 产品经理」
        和「AI产品经理」在 146 条投成记录里各占一票，频次门槛就形同虚设。
        所以整段去空格后也要算一个候选。
      - 「AI应用技术负责人 AI技术总监」是两个并列岗位名，按空格切开才对。

    两种都出，交给 `min_hits` 频次门槛去筛：拆出来的 `AI` 不含职能后缀词，
    会被 `_shape_ok` 丢掉；拼起来的「AI应用技术负责人AI技术总监」只出现 1 次，
    过不了 `min_hits=2`。真正高频的叫法自然浮上来。
    """
    out: list[str] = []
    for seg in _segments(title):
        if not seg:
            continue
        # 整段去空格：覆盖「AI 产品经理」这种排版习惯
        joined = re.sub(r"\s+", "", seg)
        if joined:
            out.append(joined)
        # 段内按空格切开：覆盖并列岗位名
        parts = [p.strip() for p in seg.split(" ") if p.strip()]
        if len(parts) > 1:
            out.extend(parts)
    return out


def _shape_ok(word: str) -> bool:
    """像不像岗位名：长度够、不是纯数字符号、含职能后缀词。"""
    w = (word or "").strip()
    if not (MIN_LEN <= len(w) <= MAX_LEN):
        return False
    if re.fullmatch(r"[\d\W]+", w):
        return False
    return any(h in w for h in HEAD_WORDS)


def greeted_records(report_dir: Path | None = None) -> list[dict]:
    """读全部真投记录。

    只认 `set == "live"` 且 `greeted` 为真且不是空跑（`dry`）。
    空跑的「判 apply」是模型说能投，不是真投出去了——拿它当飞轮输入，
    等于让模型的判断自己喂自己，转一圈就自我印证了。
    """
    d = Path(report_dir) if report_dir else REPORT_DIR
    out: list[dict] = []
    if not d.exists():
        return out
    for f in sorted(d.glob("visual_*.jsonl")):
        try:
            lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for ln in lines:
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if r.get("set") != "live" or r.get("dry") or not r.get("greeted"):
                continue
            out.append(r)
    return out


def mine(report_dir: Path | None = None,
         min_hits: int = 2,
         per_position: int = 4,
         role_filter: dict | None = None,
         adaptive: bool = False) -> dict:
    """从投成标题里挖候选词。

    返回 `{方向名: [{"word", "why", "from": "greeted", "hits", "examples"}]}`。

    `role_filter` 给了就按当前职能闸校验每个词：投成过但现在会被拦的词
    （人事/猎头、大区经理、资产评估、技术负责人那 7 条）不进候选。
    不给就不校验——用于纯统计场景。

    `adaptive=True` 时启用小方向降级：该方向真投成数 < `SMALL_SAMPLE` 时
    `min_hits` 降到 1，并在候选上标 `low_confidence=True`。**只在自动闭环里开**
    （`autotune`），手动跑 `keyword_probe` 时默认关，保留"宁可一个词都不提"
    的严格口径。
    """
    rows = greeted_records(report_dir)
    if not rows:
        return {}

    if role_filter is None:
        try:
            from . import config_loader
            role_filter = config_loader.profile().get("role_filter") or {}
        except Exception:  # noqa: BLE001
            role_filter = {}

    from . import tagmatch

    hits: dict[str, Counter] = defaultdict(Counter)
    forms: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    examples: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    seen_in_row: dict[str, set] = defaultdict(set)
    totals: Counter = Counter()

    for r in rows:
        pos = str(r.get("position") or "").strip()
        if not pos:
            # 没记方向的记录（12-08 之前的老数据）不能归到任何方向：
            # 猜一个方向等于凭空造一条因果。
            continue
        totals[pos] += 1
        title = str(r.get("title") or "")
        seen_in_row[pos] = set()
        for piece in pieces(title):
            piece = piece.strip()
            if not _shape_ok(piece):
                continue
            key = _norm_key(piece)
            if not key or key in seen_in_row[pos]:
                # 同一行里同一个词只算一票：「AI 产品经理」既出整段又出
                # `产品经理`，不记重会让一条记录投两票。
                continue
            seen_in_row[pos].add(key)
            hits[pos][key] += 1
            forms[pos][key][piece] += 1
            if len(examples[pos][key]) < 3 and title not in examples[pos][key]:
                examples[pos][key].append(title[:40])

    out: dict[str, list[dict]] = {}
    for pos, counter in hits.items():
        # 小方向降级：样本不够时把门槛降到 1，并标出「这个方向的样本很少」。
        # `low` 只影响这一个方向，不改全局 min_hits——大方向的严格口径不能松。
        low = bool(adaptive) and totals[pos] < SMALL_SAMPLE
        need = 1 if low else max(1, int(min_hits))
        cands: list[dict] = []
        for key, n in counter.most_common():
            if n < need:
                continue
            # 同一个词有多种写法（「AI产品经理」/「ai产品经理」/「AI 产品经理」）
            # 时，展示**出现最多**的那一种，而不是第一次撞见的——
            # 否则候选词表里会出现小写的「ai产品经理」，看着像脏数据。
            word = forms[pos][key].most_common(1)[0][0]
            if role_filter:
                gate = tagmatch.role_gate(word, role_filter, pos)
                if gate:
                    # 投成过但按当前口径会被拦：这是历史噪音，不是候选词。
                    continue
            cands.append({
                "word": word,
                "why": f"已投成 {n} 次（该方向共投成 {totals[pos]} 次）",
                "from": "greeted",
                "hits": n,
                "examples": examples[pos][key],
                "low_confidence": low,
            })
            if len(cands) >= max(1, int(per_position)):
                break
        if cands:
            out[pos] = cands
    return out


def brief(mined: dict) -> str:
    """一行摘要，写进日志和页面。"""
    if not mined:
        return "飞轮还没有候选词（投成记录不够，或都被职能闸拦掉了）"
    parts = [f"{pos}→" + "、".join(f"{c['word']}({c['hits']})" for c in cs)
             for pos, cs in mined.items()]
    return "；".join(parts)


# ------------------------------------------------------------------ 触发
def _read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def total_greeted(report_dir: Path | None = None) -> int:
    """真投成总数（只数 greeted 的 live 记录）。触发的分母就是它。"""
    return len(greeted_records(report_dir))


def status(report_dir: Path | None = None,
           every: int = TRIGGER_EVERY) -> dict:
    """飞轮现在处在哪一步。给页面、日志、手动触发共用。

    `since` 是「上次跑完之后又新投成了几条」——触发条件只看这个增量，
    不看总数：总数只会越来越大，拿总数比阈值的话第二十一次永远不会再触发。
    """
    st = _read_state()
    total = total_greeted(report_dir)
    last = int(st.get("last_total") or 0)
    # 记录被删/重写导致总数变小（换口径、清数据）时把基准拉回当前值，
    # 否则 since 变成负数，永远等不到触发。
    if last > total:
        last = total
    since = total - last
    every = max(1, int(every))
    return {
        "total": total,
        "last_total": last,
        "since": since,
        "every": every,
        "remaining": max(0, every - since),
        "due": since >= every,
        "last_run_at": st.get("last_run_at") or "",
        "last_result": st.get("last_result") or {},
        "history": (st.get("history") or [])[-10:],
    }


def mark_run(total: int, result: dict,
             report_dir: Path | None = None) -> dict:
    """记一次「跑过了」。`total` 是跑那一刻的真投总数。

    **跑失败也要记**（`result.ok=False`）：不记的话 `since` 一直是 20+，
    下一轮收工又触发一次，等于每次收工都白搜 7 分钟。
    """
    st = _read_state()
    hist = list(st.get("history") or [])
    hist.append({"at": result.get("at") or "", "total": int(total),
                 "ok": bool(result.get("ok")), "brief": result.get("brief") or "",
                 "error": result.get("error") or ""})
    st["last_total"] = int(total)
    st["last_run_at"] = result.get("at") or ""
    st["last_result"] = result
    st["history"] = hist[-20:]
    _write_state(st)
    return status(report_dir)


def merge(cand: dict, mined: dict, per_position: int = 4) -> dict:
    """把飞轮候选并进 `keywords.candidates()` 的结果。

    顺序：方向名（对照组，永远第一）→ 飞轮候选 → 模型候选。
    飞轮排在模型前面，是因为飞轮的词有真实投成记录背书；模型的是凭感觉。
    但**顺序不决定选哪个**——选词由真搜结果的过门率说了算（`pick`）。
    """
    out: dict[str, list[dict]] = {}
    for pos, items in (cand or {}).items():
        rows = list(items)
        have = {_norm_key(x.get("word") or "") for x in rows}
        fly = [c for c in (mined.get(pos) or [])
               if _norm_key(c.get("word") or "") not in have]
        for c in fly:
            have.add(_norm_key(c.get("word") or ""))
        # 方向名留在最前，其余按「飞轮 → 模型」重排
        names = [x for x in rows if x.get("from") == "name"]
        rest = [x for x in rows if x.get("from") != "name"]
        merged = names + fly + rest
        out[pos] = merged[:max(1, int(per_position)) + len(names)]
    # 飞轮里有、但 candidates 里没有的方向（candidates 只覆盖当前卡上的方向）
    for pos, cs in (mined or {}).items():
        if pos not in out:
            out[pos] = list(cs)[:max(1, int(per_position))]
    return out
