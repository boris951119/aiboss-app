"""智能选词：搜索词由智能体拿真实搜索结果算出来，不再是岗位名直接搜。

为什么需要这一层
----------------
现在一张卡的 `keywords` 可以有多个词（最多 3 个），每个词各成一组真搜一遍
（SPEC 40.5，2026-12-08 之前只跑 `keywords[0]`）。下面这段说的是"用岗位名直搜"
的问题，词由这一层算出来之后才有改善。
这不是智能体给的结果，是用户/预设随手写下的。实测（2026-12-06）这个词的
首页 15 张里混着「AI产品销售」「AI搜索获客专员」，城市2中位 13K、过门率 47%；
而同一个人换「智能体系统产品经理」搜，中位 40K、过门率 93%。

**词不对，后面所有环节都在做无用功**：判定层判 14 条 skip 13 条，
不是判定太严，是搜来的本来就不该投。

流程
----
1. 模型给每个方向的候选词（3-4 个，含方向名本身）——只出词，不下结论；
2. 每个候选词 × 每个城市**真搜一遍**，取首页卡片；
3. 复用 `market.stats_for` 按用户已定的地板/上限算过门率与薪资高位；
4. 按「过门率 → 薪资中位 → 词本身的方向名」排序，选第一个；
5. 落 `data/keywords.json`，页面上给用户看依据，用户可否决。

**词不许模型自己拍板**：模型没看过真实搜索结果，凭感觉给的词和岗位名直搜
没有区别。必须有第 2 步的真搜索验证，这一层才成立。
"""
from __future__ import annotations

import json
from pathlib import Path
from statistics import median

from . import llm_client, market, tagmatch

OUT = Path(__file__).resolve().parent.parent / "data" / "keywords.json"

MAX_RESUME_CHARS = 1200

SYSTEM = """你在帮一个求职者挑 BOSS 直聘的**搜索词**。

给定岗位方向和简历标签，为每个方向给 3-4 个候选搜索词。规则：
1. 第一个候选必须是方向名本身（对照组，不许省略）；
2. 其余候选要更具体或更贴近他实际做过的角色，例如「AI产品经理」可给
   「智能体产品经理」「AI Agent 产品经理」「AI 产品负责人」；
3. 只用 BOSS 直聘上真实存在的岗位叫法，不要自造词、不要写公司内部职级；
4. 不要给能力词（「多智能体协作」「Prompt 工程」）——那种词搜不出岗位；
5. 每个词附一句 why（≤30 字），说明它为什么可能比方向名更准。
   别写「前景好」这类空话，要指向他的具体经历或岗位叫法本身。

**你只出候选，不选。** 谁最好由真实搜索结果说了算——你看不到 BOSS 上
这个词实际搜出什么，凭感觉选等于没选。

输出严格 JSON：{"words": [{"position": "方向名", "candidates":
[{"word": "词", "why": "理由"}]}]}"""


def candidates(groups: list[dict], resume: dict | None = None) -> dict:
    """模型给候选词。失败就只留方向名——不许编。

    返回 `{方向名: [{"word": ..., "why": ..., "from": "model|name"}]}`。
    """
    base: dict[str, list[dict]] = {}
    for g in groups or []:
        name = str(g.get("position") or g.get("keyword") or "").strip()
        if name:
            base[name] = [{"word": name, "why": "当前方向名（对照组）",
                           "from": "name"}]
    if not base:
        return {}

    lines = [f"方向：{'、'.join(base)}"]
    if resume:
        tags = [str(t.get("name") or "") for t in (resume.get("tags") or [])
                if t.get("kind") != "not_have" and t.get("name")][:20]
        if tags:
            lines.append("简历标签：" + "、".join(tags))
        head = str(resume.get("headline") or "")
        if head:
            lines.append("一句话定位：" + head[:MAX_RESUME_CHARS])

    try:
        data = llm_client.chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": "\n".join(lines)}],
            response_format="json", temperature=0.2)
    except Exception:  # noqa: BLE001
        return base

    for item in (data or {}).get("words") or []:
        name = str(item.get("position") or "").strip()
        if name not in base:
            continue
        for c in (item.get("candidates") or [])[:4]:
            w = str(c.get("word") or "").strip()[:30]
            if not w or w == name:
                continue
            if any(x["word"] == w for x in base[name]):
                continue
            base[name].append({"word": w,
                               "why": str(c.get("why") or "")[:60],
                               "from": "model"})
    return base


def _card_key(c: dict) -> str:
    """去重键，与 `market.stats_for` 完全一致（同 jobid 才是重复）。"""
    return c.get("jobid") or f"{c.get('title','')}|{c.get('company','')}"


def real_counts(cards: list[dict] | None, stats: dict,
                role_filter: dict, position: str) -> dict | None:
    """「真能投」= 薪资过门 **且** 职能过闸，按卡片逐张算。

    2026-12-08 实测踩到的坑：`market.stats_for` 的「过门」只比薪资地板/上限，
    不看 `role_gate`。于是选词层按它排序，选出了三个方向的词里两个比方向名
    还差（FDE：AI产品负责人 真能投 3/30，而方向名 FDE 是 11/30），
    「AI产品总监」更是四个候选词真能投全是 0–1/30——薪资都过门，标题里
    没有「总监」，投递时会被职能闸全部拦掉。

    薪资判据**复用** `market.salary_verdict`，不另写一份；职能判据复用
    `tagmatch.role_gate`，与投递时用的是同一个函数。分母仍是「薪资可解析的
    卡片数」（unknown 不参与），与旧口径对齐。

    `cards` 为 None（老数据没存卡片）时返回 None，调用方退回薪资口径。
    """
    if cards is None:
        return None
    floor = stats.get("floor")
    cap = stats.get("cap")
    seen: set[str] = set()
    parsed = 0
    real = 0
    gate_blocked = 0
    highs: list[float] = []
    for c in cards:
        key = _card_key(c)
        if key in seen:
            continue
        seen.add(key)
        verdict = market.salary_verdict(c, floor, cap)
        if verdict == "unknown":
            continue
        parsed += 1
        if verdict != "ok":
            continue
        if tagmatch.role_gate(str(c.get("title") or ""), role_filter, position) is not None:
            gate_blocked += 1
            continue
        real += 1
        highs.append(tagmatch.salary_high(str(c.get("salary") or "")))
    return {"parsed": parsed, "real_ok": real, "gate_blocked": gate_blocked,
            "p50_high": median(highs) if highs else None}


def pick(rows: list[dict], role_filter: dict | None = None) -> dict:
    """从真搜结果里选词。

    `rows` 每项：`{position, word, why, cities: [{city, stats, cards}]}`。
    排序口径（与 SPEC 18 一致，不另发明）：
      1. 过门率 —— 能投的比例，这是「这个词值不值得搜」的第一判据；
      2. 高位中位 —— 同分时才比收入；
      3. 词短者优先 —— 都同分时，少一个字的词更可能是常见叫法。

    `role_filter` 给了就走「真能投」口径（薪资过门 + 职能过闸），不给就是
    原来的薪资口径。**同一方向内口径必须统一**：只要有一条候选没存卡片，
    这个方向整体退回薪资口径并在结果里标 `criterion="salary"`，
    免得拿两种口径的数字互相比。

    `no_viable_word`：真能投口径下最好的词也是 0——说明换词救不了，
    该动的是方向的白名单，不是搜索词。
    """
    staged: list[dict] = []
    for r in rows or []:
        name = str(r.get("position") or "")
        cs = [c for c in (r.get("cities") or []) if c.get("stats")]
        if not cs:
            continue
        n = sum(int(c["stats"].get("n") or 0) for c in cs)
        ok = sum(int(c["stats"].get("ok") or 0) for c in cs)
        parsed = sum(int(c["stats"].get("parsed") or 0) for c in cs)
        ratio = round(ok / parsed, 3) if parsed else 0.0
        highs = [float(c["stats"]["p50_high"]) for c in cs
                 if c["stats"].get("p50_high") is not None]
        med = round(sum(highs) / len(highs), 1) if highs else 0.0

        real = None
        if role_filter is not None:
            parts: list[dict] = []
            for c in cs:
                rc = real_counts(c.get("cards"), c["stats"], role_filter, name)
                if rc is None:
                    parts = []
                    break
                parts.append(rc)
            if parts:
                rp = sum(p["parsed"] for p in parts)
                rr = sum(p["real_ok"] for p in parts)
                rh = [p["p50_high"] for p in parts if p["p50_high"] is not None]
                real = {"real_ok": rr, "real_parsed": rp,
                        "real_ratio": round(rr / rp, 3) if rp else 0.0,
                        "real_p50_high": round(median(rh), 1) if rh else 0.0,
                        "gate_blocked": sum(p["gate_blocked"] for p in parts)}

        staged.append({"position": name, "word": r.get("word") or "",
                       "why": r.get("why") or "", "ok_ratio": ratio,
                       "p50_high": med, "n": n, "_real": real})

    out: dict[str, dict] = {}
    by_pos: dict[str, list[dict]] = {}
    for s in staged:
        by_pos.setdefault(s["position"], []).append(s)

    for name, group in by_pos.items():
        use_real = (role_filter is not None
                    and all(s["_real"] is not None for s in group))
        best = None
        for s in group:
            real = s["_real"]
            if use_real:
                score = (real["real_ratio"], real["real_p50_high"],
                         -len(str(s["word"])))
            else:
                score = (s["ok_ratio"], s["p50_high"], -len(str(s["word"])))
            cand = {k: v for k, v in s.items() if k != "_real"}
            cand["criterion"] = "real" if use_real else "salary"
            # 退回薪资口径时**不挂** real_*：同一方向里有的候选有卡片、有的没有，
            # 挂上去会让人拿两种口径的数字互相比，而排序其实只用了薪资。
            if use_real:
                cand.update(real)
            if best is None or score > best[0]:
                best = (score, cand)
        if best is None:
            continue
        cand = best[1]
        if use_real:
            cand["no_viable_word"] = cand.get("real_ok", 0) == 0
        out[name] = cand

    return out


def brief(picked: dict) -> str:
    if not picked:
        return "还没有选词结果"
    parts = []
    for p in picked.values():
        if p.get("criterion") == "real":
            extra = "（换词也投不出去，该动白名单）" if p.get("no_viable_word") else ""
            parts.append(f"{p['position']}→「{p['word']}」"
                         f"（真能投 {p.get('real_ok', 0)}/{p.get('real_parsed', 0)}"
                         f" · 中位 {p.get('real_p50_high', 0):g}K）{extra}")
        else:
            parts.append(f"{p['position']}→「{p['word']}」"
                         f"（过门 {p['ok_ratio']*100:.0f}% · 中位 {p['p50_high']:g}K）")
    return "；".join(parts)


def save(picked: dict, rows: list[dict], criterion: str = "salary") -> dict:
    """落盘。保留全部候选的真搜数据，方便事后对账「为什么选这个词」。"""
    out = {"at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
           "criterion": criterion, "picked": picked, "rows": rows,
           "brief": brief(picked)}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def load() -> dict:
    try:
        return json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
