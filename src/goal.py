"""投递目标卡：对话和投递之间唯一的接口。

为什么要有这一层
----------------
用户的原话是「对话确定的岗位即为投递岗位」。但对话是流式的、会来回改口，
而投递动作是不可撤销的（点一次就发一次招呼）。如果把两者直接连起来，
聊到第 20 轮时目标可能已经悄悄漂了，用户点「开始投递」时并不知道投的是
什么——这是最容易出事的地方。

所以中间加一张卡：**对话只能改 draft，投递只读 confirmed**。draft 与
confirmed 不一致时 dirty=true，界面高亮要求确认。这样"确定"有了一个
明确的时刻，而不是一个模糊的感觉。

长记忆为什么也放这里
--------------------
用户选了「结构化槽位，可看可删」。目标卡本身就是最重要的那几个槽位
（投什么、哪座城、多少钱、不投什么），所以它和 memory 存在同一份文件里，
不另起一套向量库——两套存储会立刻产生"哪个才是真的"的问题。

存储：data/ui/goal.json
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "data" / "ui"
GOAL_FILE = UI_DIR / "goal.json"

# 列表字段都有上限：14B 模型偶尔会把同义词铺成十几条，界面上就成了一堵墙
MAX_LIST = 12

# 能被"用户亲口说过"的字段。存在 goal.json 的 said 里，不放进 draft。
#
# 为什么要记：draft 里的薪资/城市初始值来自 profile.yaml，是**出厂默认**，
# 不是用户的意思。两者在界面上长得一模一样，用户看到「薪资 20-45K」会以为
# 自己说过这句话，然后疑惑"我没说过 45K 啊"。（这是真实发生过的困惑。）
# 记下说过的字段，界面才能把默认值标成「配置默认」。
SAID_FIELDS = ("roles", "cities", "exclude_directions", "exclude_companies",
               "search_keywords", "notes")


def _defaults() -> dict:
    """默认目标从 profile.yaml 读，不在这里写死。

    2026-12-11（SPEC §75）起，薪资范围只存在于「岗位 × 城市」（`city_bands`）。
    这里不再有 salary_min / salary_max / city_floors——同一件事能改两个地方，
    高的那个赢了还不说，就是 22:57 用户问「我这些设置没起作用吗」的根因。
    `cities` 只剩两个用途：AI 配满时给可投城市、空白卡时给兜底城市；
    有岗位卡时由 `normalize` 从卡的 city_bands 派生回来。
    """
    cities = ["城市1", "城市2"]
    try:
        from . import config_loader
        prof = config_loader.profile() or {}
        cities = (prof.get("locations") or {}).get("cities") or cities
    except Exception:  # noqa: BLE001
        pass                 # 配置坏了也要能开页面，用兜底值
    return {
        "roles": [],
        # 岗位卡（SPEC 15）：每张带自己的城市与薪资范围（SPEC 75）。
        "positions": [],
        "dismissed": [],          # 用户删掉的岗位名，assist 不再补回来
        "cities": list(cities),
        "exclude_directions": [],
        "exclude_companies": [],
        "search_keywords": [],
        "notes": "",
    }


DEFAULT = _defaults()

# 长记忆里除目标卡之外的部分：偏好与关键决定，都能在页面上删
DEFAULT_MEMORY = {
    "preferences": [],   # 不投外包 / 不接受驻场 / 只考虑有真实 AI 落地的团队
    "decisions": [],     # [{ts, title, text}] 对话里达成的关键结论
}

# 一条决策在页面上显示的那句话有多长（SPEC §74）。
#
# 为什么是 20：左栏 296px、`.pad` 左右各 16px，内容宽 264px；12.5px 中文每字
# 约 12.5px → 一行 21 个字。超 20 就折行，一条记忆变成两行，扫读就断了。
DEC_TITLE_MAX = 20


def _dec_title(d: dict, limit: int = DEC_TITLE_MAX) -> str:
    """一条决策的「人话标题」。有 title 用它；老条目现算，不改存档。

    老条目（只有 `text`）是施工期写进去的，正文里全是「§62.1」「dirty 永真」
    这种。现算只能尽量救：取到第一个句号为止，再截到 20 字。救不回来的
    那些靠判据 116 的一次性重写收拾，代码不替用户改原文。
    """
    t = str((d or {}).get("title") or "").strip()
    if t:
        return t[:limit]
    text = str((d or {}).get("text") or "").strip()
    if not text:
        return ""
    head = re.split(r"[。！？]", text, maxsplit=1)[0].strip() or text
    return head[:limit]


def _atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) or default
    except (OSError, json.JSONDecodeError):
        return default


# ---------------------------------------------------------------- 清洗
def _clean_list(v, limit: int = MAX_LIST) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out: list[str] = []
    for x in v:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out[:limit]


def _clean_int(v, lo: int, hi: int):
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, n))


# ---------------------------------------------------------------- 岗位卡（SPEC 15）
MAX_POSITIONS = 5          # 一次最多配 5 个方向
PRESET_N = 2               # 其中 2 个来自 profile 的预设
_SRC_ORDER = {"user": 0, "profile": 1, "ai": 2}

# AI 精配的「why」不能是这种话。模型很容易写「发展前景好」「非常适合你」，
# 那不是理由，是推销——用户点开一张卡看到这种话，等于没告诉他为什么推这个。
_BLANK_WHY = ("前景好", "有前景", "发展空间", "适合你", "很适合", "值得一试",
              "不错的选择", "可以考虑", "不错")


def _profile_roles() -> list[dict]:
    """profile.yaml 的 target_roles，按 weight 降序。取不到就返回空。"""
    try:
        from . import config_loader
        prof = config_loader.profile() or {}
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for r in prof.get("target_roles") or []:
        if isinstance(r, dict) and str(r.get("name") or "").strip():
            out.append({"name": str(r["name"]).strip(),
                        "keywords": [str(x).strip() for x in (r.get("keywords") or [])
                                     if str(x).strip()],
                        "weight": float(r.get("weight") or 0)})
        elif isinstance(r, str) and r.strip():
            out.append({"name": r.strip(), "keywords": [], "weight": 0.0})
    out.sort(key=lambda x: -x["weight"])
    return out


def _clean_band(v) -> dict:
    """一座城市的薪资范围 → {"min": 13, "max": 45}，缺哪个就不写哪个。

    收三种写法：{"min":13,"max":45}（正式）、[13,45]（紧凑）、13（只给地板，
    向下兼容"我只接受 13 以上"这种单值表达）。解析不出来的丢——少一个数
    最多是少拦几条，写错一个数会把整座城市砍光。
    """
    lo = hi = None
    if isinstance(v, dict):
        lo = _clean_int(v.get("min"), 1, 500)
        hi = _clean_int(v.get("max"), 1, 500)
    elif isinstance(v, (list, tuple)) and len(v) >= 2:
        lo = _clean_int(v[0], 1, 500)
        hi = _clean_int(v[1], 1, 500)
    elif isinstance(v, (int, float, str)):
        lo = _clean_int(v, 1, 500)
    out: dict = {}
    if lo is not None:
        out["min"] = lo
    if hi is not None:
        out["max"] = hi
    if lo is not None and hi is not None and lo > hi:
        out["min"], out["max"] = hi, lo
    return out


def bands_of(p: dict) -> dict:
    """一张卡的薪资范围 → 判定层直接能用的形状（SPEC §75.1）。

    `enabled=False` 表示这张卡一座城市都没设范围 → 不筛薪资、全部放行。
    这是用户选定的状态（他把范围留空自己填），不是坏数据；调用方必须把它
    说出来，不能静默放行。
    """
    bands = p.get("city_bands") or {}
    by_city: dict[str, float] = {}
    cap_by_city: dict[str, float] = {}
    for city, b in (bands.items() if isinstance(bands, dict) else []):
        if not isinstance(b, dict):
            continue
        c = str(city).strip()
        if not c:
            continue
        if b.get("min") is not None:
            by_city[c] = float(b["min"])
        if b.get("max") is not None:
            cap_by_city[c] = float(b["max"])
    out: dict = {"enabled": bool(by_city or cap_by_city),
                 "by_city": by_city, "cap_by_city": cap_by_city}
    if by_city:
        out["min"] = min(by_city.values())
    if cap_by_city:
        out["max"] = max(cap_by_city.values())
    return out


def cities_of(p: dict) -> list[str]:
    """这张卡要投的城市 = city_bands 的键。"""
    bands = p.get("city_bands") or {}
    return [str(c).strip() for c in bands if str(c).strip()]


def _clean_position(p, g: dict) -> dict | None:
    """一张岗位卡。`name` 必须有；城市与薪资范围见 SPEC §75。"""
    if not isinstance(p, dict):
        return None
    name = str(p.get("name") or "").strip()[:20]
    if not name:
        return None

    raw = p.get("city_bands")
    bands: dict = {}
    if isinstance(raw, dict):
        for city, v in list(raw.items())[:6]:
            c = str(city).strip()[:8]
            if c:
                bands[c] = _clean_band(v)
    if not bands:
        # 没给 city_bands 的来路（AI 精配、老前端、老文件）：用城市生成空范围。
        # 只补城市、**不补薪资**——2026-12-11 用户明确选「全部留空，我自己填」，
        # 替他填一个数就等于把「没设」伪装成「设了」。
        legacy = [str(c).strip()[:8] for c in (p.get("cities") or []) if str(c).strip()]
        for c in (legacy or list(g.get("cities") or []))[:6]:
            if c:
                bands[c] = {}

    src = str(p.get("source") or "").strip()
    if src not in _SRC_ORDER:
        src = "user"
    kws = [str(x).strip()[:30] for x in (p.get("keywords") or []) if str(x).strip()]
    return {
        "name": name,
        "keywords": kws[:3] or [name],
        # 城市与薪资范围（SPEC §75.1）：键就是要投的城市，值是 {min, max}。
        "city_bands": bands,
        "source": src,
        # 被当成「用户说的」就锁住：之后 AI 补齐不许改它，也不许删它。
        "locked": bool(p.get("locked")) or src == "user",
        "why": str(p.get("why") or "").strip()[:160],
        # 智能选词的依据（SPEC 21.4）。改了词就能说清是谁、按什么数据选的；
        # 没有就空 dict，不假装选过。
        "ai_word": {k: v for k, v in (p.get("ai_word") or {}).items()
                    if k in ("word", "ok_ratio", "p50_high", "why", "at")},
    }


def check_ai_position(p: dict, others: list[dict], g: dict) -> tuple[bool, str]:
    """AI 精配的一张卡能不能进。五条，任一不过整张丢（SPEC 15.3）。"""
    name = str(p.get("name") or "").strip()
    if not name:
        return False, "没有岗位名"
    if len(name) > 20:
        return False, "岗位名太长"

    why = str(p.get("why") or "").strip()
    if len(why) < 8:
        return False, "没说清凭什么推这个（why 太短）"
    if any(b in why for b in _BLANK_WHY) and len(why) <= 16:
        return False, f"理由是空话：{why}"

    for o in others:
        on = str(o.get("name") or "")
        if not on:
            continue
        if name == on or name in on or on in name:
            return False, f"和已有的「{on}」重复"

    for ex in (g.get("exclude_directions") or []):
        ex = str(ex).strip()
        if ex and (ex in name or name in ex):
            return False, f"命中了排除方向「{ex}」"

    # 用户删掉过的方向不许再推回来（2026-12-08）。
    # `autofill_positions` 一直尊重 dismissed，AI 精配这条路径却没有——
    # 于是「AI解决方案架构师」12-08 被停投、写进了 confirmed 的 dismissed，
    # 用户一打开页面又在草稿卡里看到它，还以为是自己的设置丢了。
    # 这类"删了又回来"比一次性误推更伤信任：用户会以为自己的操作没生效。
    for dis in (g.get("dismissed") or []):
        dis = str(dis).strip()
        if dis and (dis == name or (len(dis) >= 4 and (dis in name or name in dis))):
            return False, f"这个方向你已经删过（{dis}）"

    # AI 给的是 `cities`（它的输出 schema 还是这个），清洗后才变 city_bands。
    # 这里两种都得认，否则「加了目标以外的城市」这条拦截对 AI 静默失效。
    cities = cities_of(p) or [str(c).strip() for c in (p.get("cities") or [])
                              if str(c).strip()]
    allowed = set(g.get("cities") or [])
    if cities and allowed and any(c not in allowed for c in cities):
        bad = [c for c in cities if c not in allowed]
        return False, f"加了目标以外的城市：{'、'.join(bad)}"
    return True, ""


def _clean_positions(v, g: dict) -> list[dict]:
    """整块清洗。超过 5 个时按 user > profile > ai 决定留谁，但保持原顺序。"""
    if not isinstance(v, list):
        return []
    cands: list[dict] = []
    for p in v:
        c = _clean_position(p, g)
        if c and not any(c["name"] == x["name"] for x in cands):
            cands.append(c)
    if len(cands) <= MAX_POSITIONS:
        return cands
    keep = {x["name"] for x in
            sorted(cands, key=lambda x: _SRC_ORDER[x["source"]])[:MAX_POSITIONS]}
    return [c for c in cands if c["name"] in keep]


def autofill_positions(g: dict) -> list[dict]:
    """把 profile 的前 2 个预设补进卡里。**幂等**：已有的、用户删过的不动。

    空白卡不补：用户还没谈过目标就先给两张卡，`load()` 的 dirty 会判成
    「已经谈出内容」，页面一打开就是「待确认」，等于替他做了决定。
    """
    pos = list(g.get("positions") or [])
    if not pos and not g.get("roles"):
        return []
    dismissed = {str(x).strip() for x in (g.get("dismissed") or []) if str(x).strip()}
    names = {p["name"] for p in pos}
    have = sum(1 for p in pos if p.get("source") == "profile")
    for r in _profile_roles():
        if have >= PRESET_N:
            break
        if r["name"] in names or r["name"] in dismissed:
            continue
        # 第一条关键词必须是岗位名。profile 里的 keywords 是**能力词**
        # （多智能体协作、知识图谱检索…），拿去 BOSS 搜出来的是杂物：
        # 实测「多智能体协作」城市2 0 张、城市1 9 张，而「智能体系统产品经理」两城都有。
        kws = [r["name"]] + [k for k in (r["keywords"] or []) if k != r["name"]][:2]
        c = _clean_position({"name": r["name"], "keywords": kws,
                             "source": "profile"}, g)
        if c:
            pos.append(c)
            names.add(c["name"])
            have += 1
    # 走一遍优先级再截断：预设要能挤掉 AI 建议。直接 `pos[:5]` 是"先到先得"，
    # AI 先占了位，预设就进不来——那 2+3 的比例就守不住了。
    return _clean_positions(pos, g)


def normalize(patch: dict, base: dict | None = None) -> dict:
    """把模型或前端送来的半成品补成全量目标卡。

    只接受已知字段：模型偶尔会自己发明 "job_type"、"platform" 这类键，
    放进去就会一直躺在文件里没人认领，之后排查时还要猜它是干什么的。
    """
    # 用 DEFAULT 打底再覆盖：`base` 可能是老文件、也可能是人手写的一份残缺卡。
    # 只 `dict(base)` 的话，缺字段就会在下面某个下标上崩掉——一个字段缺失不该
    # 让整张卡读不出来。
    out = {**DEFAULT, **(base or {})}
    if "cities" in patch:
        out["cities"] = _clean_list(patch["cities"], 6)
    if "exclude_directions" in patch:
        out["exclude_directions"] = _clean_list(patch["exclude_directions"])
    if "exclude_companies" in patch:
        out["exclude_companies"] = _clean_list(patch["exclude_companies"])
    if "search_keywords" in patch:
        out["search_keywords"] = _clean_list(patch["search_keywords"], 10)
    if "notes" in patch:
        out["notes"] = str(patch.get("notes") or "").strip()[:300]
    # 2026-12-11（SPEC §75）：salary_min / salary_max / city_floors 三键退休。
    # 模型或旧前端还在送它们时**直接丢弃**，不静默转换成 city_bands——
    # 猜错了就是替用户改薪资，比丢一个字段坏得多。
    # ---- 岗位卡是真源，roles 只是派生（SPEC 15.2）。
    # 只给 roles 的老写法（模型、旧前端、老文件）在这里转成卡，不让两边各自能改。
    gave_positions = isinstance(patch.get("positions"), list)
    if gave_positions:
        out["positions"] = _clean_positions(patch["positions"], out)
    elif "roles" in patch:
        out["positions"] = _clean_positions(
            [{"name": r, "source": "user"} for r in _clean_list(patch["roles"])], out)
    else:
        # 盘上带来的卡也要过一遍清洗。老文件里的卡是 `cities` + `salary_min`，
        # 新契约要 `city_bands`；不在这里转，读出来的卡就没有城市可用。
        # 幂等：清过一次的卡再清一次结果一样。
        out["positions"] = _clean_positions(out.get("positions") or [], out)

    if "dismissed" in patch:
        # 用户删掉的卡记在这里，否则每次前端回传 positions 时，"这张是删了"
        # 和"这张还没生成"在服务端看起来一模一样，预设会被一次次补回来。
        out["dismissed"] = _clean_list(patch["dismissed"], 12)

    # 老卡迁移：确认过 roles 但还没有 positions 的那些。
    # 只在**这次没显式给 positions** 时才迁——否则用户把卡删光（positions: []）
    # 会被旧的 roles 原地复活，"删不掉"就是这么来的。
    if not gave_positions and not out.get("positions") and out.get("roles"):
        out["positions"] = _clean_positions(
            [{"name": r, "source": "user"} for r in out["roles"]], out)
    out["positions"] = out.get("positions") or []
    out["roles"] = [p["name"] for p in out["positions"]]

    # 老文件里可能还躺着退休字段。`load()` 每次都会拿盘上的卡走一遍 normalize，
    # 不清掉的话它们会被 `{**DEFAULT, **base}` 带回来、下次保存又原样写回去。
    for _legacy in ("salary_min", "salary_max", "city_floors"):
        out.pop(_legacy, None)

    # 顶层 cities 降级为派生只读（SPEC §75.1）：有岗位卡就用各卡城市的并集，
    # 空白卡才保留 patch/base 里的可投城市（AI 配满要用它）。
    union: list[str] = []
    for _p in out["positions"]:
        for _c in cities_of(_p):
            if _c not in union:
                union.append(_c)
    if union:
        out["cities"] = union

    # 没给搜索词就由岗位方向派生——这是"推荐搜索条件"的落点
    if not out["search_keywords"] and out["roles"]:
        out["search_keywords"] = _clean_list(out["roles"], 10)
    return out


# ---------------------------------------------------------------- 读写
def load() -> dict:
    """返回 {draft, confirmed, confirmed_at, dirty, memory}。

    confirmed 还没产生过时视为空卡——不能拿默认值冒充"用户已确认"，
    否则页面一打开就显示"目标已确定"，而其实一个字都没谈过。
    """
    data = _read(GOAL_FILE, {})
    # 带 base 走一遍 normalize：老卡（只有 roles、没有 positions）在这里迁移成
    # 岗位卡，不用等用户下一次操作。迁移是幂等的，读一百次结果一样。
    raw = data.get("draft")
    draft = normalize({}, raw) if isinstance(raw, dict) else normalize({})
    confirmed = data.get("confirmed")
    if isinstance(confirmed, dict):
        # 已确认的老卡（只有 roles）同样迁移成岗位卡。不迁的话 searchplan 拿
        # confirmed 去读 positions 会是空的，5 个方向一个都搜不出来。
        confirmed = normalize({}, confirmed)
    memory = data.get("memory") or dict(DEFAULT_MEMORY)
    memory.setdefault("preferences", [])
    memory.setdefault("decisions", [])
    said = data.get("said")
    if said is None:
        # 老文件没有这个字段。不猜：draft 里有值的都当作"说过"，界面维持原样，
        # 免得把用户真说过的话标成"配置默认"。新说的话从这里往后才记。
        # 但全新文件（连 draft 都还没有）必须从空开始——否则出厂默认一开局
        # 就被记成"用户说过"，这个标记就永远不会出现了。
        said = [k for k in SAID_FIELDS if draft.get(k)] if data.get("draft") else []
    return {
        "draft": draft,
        "confirmed": confirmed,
        "confirmed_at": data.get("confirmed_at") or "",
        "said": list(said),
        # 没确认过、但已经谈出内容，也算 dirty——否则页面上不出现「确认」按钮，
        # 目标永远停在「未确认」，开始投递永远是灰的（这是真实踩过的坑：
        # 用户谈完一轮，发现除了「编辑」没有任何按钮能让他把目标定下来）。
        "dirty": bool(draft.get("roles")) and draft != (confirmed or {}),
        "memory": memory,
    }


def save(**kw) -> dict:
    cur = _read(GOAL_FILE, {})
    cur.update(kw)
    _atomic(GOAL_FILE, cur)
    return load()


def save_draft(patch: dict) -> dict:
    """对话或前端改目标。改完不自动生效，只标记 dirty。"""
    st = load()
    draft = normalize(patch, st["draft"])
    # 补满 2 个预设。放在写盘前、只在真谈过目标时才补（空白卡不动）。
    draft["positions"] = autofill_positions(draft)
    draft["roles"] = [p["name"] for p in draft["positions"]]
    cur = _read(GOAL_FILE, {})
    cur["draft"] = draft
    # 只按"patch 里出现了哪些键"记，不按"值有没有变"记——用户把当前值原话
    # 再说一遍（"城市2 15、城市1 20"，和默认一样）也算说过，这也是踩过的坑：
    # 用户说了、界面没反应，以为话没听进去。
    said = set(st["said"])
    said |= {k for k in SAID_FIELDS if k in (patch or {})}
    cur["said"] = [k for k in SAID_FIELDS if k in said]
    _atomic(GOAL_FILE, cur)
    return load()


def restore_dismissed(name: str) -> dict:
    """把一个方向从「已删」里放出来。**草稿和生效两份都要清**。

    为什么必须两份：`positions.suggest` 把 draft 与 confirmed 的 dismissed
    合并成黑名单再喂给 `check_ai_position`（一份删过就算删过）。只清草稿的话，
    confirmed 里那条还在，用户点了「恢复」，下一次「AI 配满」照样被挡——
    表现就是「点了没反应」，而且比第一次更难查：他明明看到按钮回话了。

    精确匹配，不做包含/前缀：删的时候记的是岗位名，恢复也按岗位名，
    否则「AI产品经理」会把「AI产品经理（增长）」一起放出来。
    """
    name = str(name or "").strip()
    if not name:
        raise ValueError("没给方向名")
    cur = _read(GOAL_FILE, {})
    touched = False
    for key in ("draft", "confirmed"):
        card = cur.get(key)
        if not isinstance(card, dict):
            continue
        old = [str(x).strip() for x in (card.get("dismissed") or [])]
        new = [x for x in old if x != name]
        if new != old:
            card["dismissed"] = new
            touched = True
    if touched:
        _atomic(GOAL_FILE, cur)
    return load()


def confirm() -> dict:
    """用户点「确认」。这是目标真正生效的唯一入口。"""
    st = load()
    if not (st["draft"].get("positions") or []):
        # 0 张卡确认下去，搜索层没有关键词可用，跑起来只会搜"空词"。
        # 这里必须拦住并说清楚，而不是让他点完发现按钮没反应。
        raise ValueError("先留一个方向再确认")
    cur = _read(GOAL_FILE, {})
    cur["confirmed"] = st["draft"]
    cur["confirmed_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic(GOAL_FILE, cur)
    return load()


def save_memory(memory: dict) -> dict:
    st = load()
    cur = _read(GOAL_FILE, {})
    merged = dict(st["memory"])
    if "preferences" in (memory or {}):
        merged["preferences"] = _clean_list(memory["preferences"])
    if "decisions" in (memory or {}):
        raw = memory["decisions"] or []
        out = []
        for d in raw[:40]:
            if isinstance(d, dict) and d.get("text"):
                # title 必须一起存：页面删一条走的是「整份 decisions 重存」
                # （web/server.py:510-514 → 这里），只认 ts/text 的写法会把
                # 其它字段顺手抹掉，用户只是删了一条，别的条目全变成裸 text。
                out.append({"ts": d.get("ts") or "",
                            "title": str(d.get("title") or "")[:40],
                            "text": str(d["text"])[:200]})
            elif isinstance(d, str) and d.strip():
                out.append({"ts": "", "title": "", "text": d.strip()[:200]})
        merged["decisions"] = out
    cur["memory"] = merged
    _atomic(GOAL_FILE, cur)
    return load()


def add_decision(text: str, title: str = "") -> None:
    """对话里出现稳定结论时记一条。重复的不记，否则 20 轮后全是同义句。

    `title` 是给人看的那一句（SPEC §74）：页面上只显示它，`text` 折叠在后面。
    调用方不给 title 时从 text 首句现算——比让界面拿 200 字硬截强，但只对
    「一句话讲完」的条目有效。施工类结论（带 §、字段名、数字推导的）必须给 title，
    否则用户打开页面看到的还是看不懂的东西。
    """
    text = (text or "").strip()[:200]
    if not text:
        return
    title = (title or "").strip()[:40] or _dec_title({"text": text})
    st = load()
    dec = st["memory"].get("decisions") or []
    if any(text == (d.get("text") or "") for d in dec):
        return
    dec.append({"ts": datetime.now().isoformat(timespec="seconds"),
                "title": title, "text": text})
    save_memory({"decisions": dec[-40:]})


# ---------------------------------------------------------------- 给 prompt / 引擎用
def band_text(p: dict) -> str:
    """一张卡的薪资范围写成一句人话：「城市2 13-45K、城市1 未设」。"""
    bands = p.get("city_bands") or {}
    if not bands:
        return "城市未定"
    bits = []
    for c, b in bands.items():
        lo, hi = b.get("min"), b.get("max")
        if lo and hi:
            bits.append(f"{c} {int(lo)}-{int(hi)}K")
        elif lo:
            bits.append(f"{c} {int(lo)}K 起")
        elif hi:
            bits.append(f"{c} 上限 {int(hi)}K")
        else:
            bits.append(f"{c} 未设")
    return "、".join(bits)


def brief(goal: dict | None = None) -> str:
    """一行文字摘要，注入对话 prompt 与投递日志。

    逐张写「方向（城市 范围）」：只写一个区间的话，模型下一轮就会把各卡的差异
    揉平（"城市2 13-45、城市1 18-45" 被揉成 "13-45K"），用户再确认就改不回来了。
    """
    g = goal or (load()["confirmed"] or load()["draft"])
    parts = []
    pos = g.get("positions") or []
    if pos:
        bits = [f"{p.get('name', '')}（{band_text(p)}）" for p in pos[:MAX_POSITIONS]]
        parts.append(f"目标 {len(pos)} 个方向：" + "、".join(bits))
    elif g.get("roles"):
        parts.append("目标：" + "、".join(g["roles"]))
    if g.get("cities"):
        parts.append("城市：" + "、".join(g["cities"]))
    if g.get("exclude_directions"):
        parts.append("排除方向：" + "、".join(g["exclude_directions"]))
    if g.get("exclude_companies"):
        parts.append("拉黑：" + "、".join(g["exclude_companies"]))
    return "；".join(parts) or "（目标尚未确定）"


def memory_brief() -> str:
    m = load()["memory"]
    parts = []
    if m.get("preferences"):
        parts.append("偏好：" + "、".join(m["preferences"]))
    # 注入用 title 不用 text（SPEC §74.1）：一来省 token（6×200 字 → 6×20 字），
    # 二来施工语（§62.1、dirty、by_city）不该进对话模型的上下文，否则它会
    # 顺着这些词跟用户聊技术细节，而用户要的是「投什么岗位」。
    dec = [_dec_title(d) for d in (m.get("decisions") or [])][-6:]
    dec = [x for x in dec if x]
    if dec:
        parts.append("已定的事：" + "；".join(dec))
    return "\n".join(parts)
