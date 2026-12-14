"""判断适配层：把"标签抽取 + 集合匹配 + 能力等效"打包成一个调用。

cdp_run 只需要 judge(jd) → {decision, reason, evidence, score, flags}，
不用关心底层分了几步。

为什么不再把整篇简历丢给模型：
  整篇简历 + 整段 JD 一起丢进去，等于让 14B 一次做完抽取、推理、决策三件事，
  只能模糊匹配，于是出现"理由说经验不足却判要投"。拆开之后每步都可核对。
"""

from __future__ import annotations

from src import tagmatch
from src.tags import extract_jd, extract_resume

_INDEX: dict = {"key": None, "value": None}


def _index_of(resume: dict) -> dict:
    """简历标签不会一条一变，缓存向量索引，省掉每次重算。"""
    key = hash(tuple(t.get("name", "") for t in (resume.get("tags") or [])))
    if _INDEX["key"] != key:
        _INDEX["key"] = key
        _INDEX["value"] = tagmatch.build_index(resume)
    return _INDEX["value"]


def _evidence(m: dict) -> list[dict]:
    """转成复盘台能直接渲染的逐条对照。字段名沿用 requirement/resume_fact/met。"""
    out: list[dict] = []
    for e in m.get("missing") or []:
        note = e.get("ownership_note") or e.get("bridge_note")
        out.append({
            "requirement": (e.get("quote") or e.get("tag") or "")[:120],
            "tag": e.get("tag", ""),
            "resume_fact": (note or e.get("closest") or "简历中未见")[:120],
            "met": False,
            "kind": e.get("kind", "must"),
            "ownership": e.get("ownership", ""),
        })
    for e in m.get("soft") or []:
        out.append({
            "requirement": (e.get("quote") or e.get("tag") or "")[:120],
            "tag": e.get("tag", ""), "resume_fact": "软信号，不参与门槛判定",
            "met": True, "kind": "soft",
        })
    for e in m.get("matched") or []:
        fact = e.get("closest") or ""
        if e.get("via") == "bridge":
            fact = f"（能力等效）{e.get('basis', '')}"
        out.append({
            "requirement": (e.get("quote") or e.get("tag") or "")[:120],
            "tag": e.get("tag", ""),
            "resume_fact": fact[:120],
            "met": True,
            "kind": e.get("kind", "must"),
            "via": e.get("via", ""),
            "ownership": e.get("ownership", ""),
        })
    return out


def judge(jd: dict, resume: dict | None = None,
          use_cache: bool = True, save_cache: bool = True,
          band: dict | None = None, position: str = "") -> dict:
    """判断单个 JD 是否值得投。use_cache=False 可强制重抽（一致性检查用）。

    band 透传给 tagmatch：投递进程传目标卡换算的薪资约束，回归不传（读配置）。
    position 是这张卡所属的方向（目标卡上的岗位名）。职能闸按它选白名单——
    「AI产品经理」这组要求标题带「产品」，「FDE」这组要求「交付/实施」。
    不传就不启用白名单（回归、单条复评走旧两档规则）。
    """
    resume = resume or extract_resume()

    # 职能前置闸：纯词频看标题，不调模型，所以放在抽取之前。
    # 12-07 真投 57 个岗位里有 17 个（30%）根本不是产品岗（10 个架构师、
    # 2 个销售、运营/渠道/综合管理各 1 个），它们每条都要先花 30–60 秒抽取
    # 才被逐条判定放过去——闸放在 match() 里等于先付费再退票。
    gate = tagmatch.role_gate(
        jd.get("title") or "",
        tagmatch.config_loader.profile().get("role_filter") or {}, position)
    # 外包岗先让给外包开关判：理由该写「外包/驻场不投」，不是「职能不对」。
    if gate and not jd.get("outsourcing"):
        return {"decision": "skip", "reason": gate["reason"],
                "evidence": [], "score": {"total": None}, "flags": [],
                "policy_version": tagmatch.POLICY_VERSION}

    # AI 相关性闸（SPEC §58 / 判据 72）：这个岗位到底是不是 AI 岗。
    # 放在 extract_jd **之前**是刻意的 —— 正文在抓卡片时就拿到了，这道闸只是词频，
    # 不需要模型；放在抽取之后就能省掉一次 30–60 秒的调用（与上面 role_gate 同理）。
    # 2026-12-09 23:46 公司6物产「产品经理（疆内/疆外）」、23:49 公司7「产品企划（用户体验）」
    # 都是全文没提 AI 却投出去了 —— 职能白名单里的「产品」放行、行业黑名单里没有
    # 农业和两轮车，整条链没有一道闸问过这件事。
    ai_gate = tagmatch.ai_relevance_gate(
        jd.get("title") or "", jd.get("body") or "",
        tagmatch.config_loader.profile().get("ai_relevance") or {}, position)
    if ai_gate:
        return {"decision": "skip", "reason": ai_gate["reason"],
                "evidence": [], "score": {"total": None}, "flags": [],
                "policy_version": tagmatch.POLICY_VERSION}

    try:
        jt = extract_jd(jd, use_cache=use_cache, save_cache=save_cache)
    except Exception as e:  # noqa: BLE001
        return {"decision": "skip", "reason": f"JD 解析失败，保守跳过（{type(e).__name__}）",
                "evidence": [], "score": {"total": None}, "flags": ["解析失败"],
                "policy_version": tagmatch.POLICY_VERSION}

    # extract_jd 的返回只有"抽出来的要求"，title/salary/body 是 JD 自带字段，不在里面。
    # 薪资带、负责人判断、方向过滤都要用它们，必须从原始 jd 补回来——否则读了缓存
    # 的那次会静默拿不到，规则看着生效、实际一次都没触发（方向过滤就因此只看标题，
    # 漏掉了正文里"营销"出现 12 次的岗位）。
    jt = dict(jt)
    jt["title"] = jd.get("title", "") or jt.get("title", "")
    jt["salary"] = jd.get("salary", "")
    jt["body"] = jd.get("body", "")
    # 分城市薪资底线要用城市。这里同时收 city 和 loc：引擎传的是详情页城市，
    # 回归/复盘传的是卡片上的「城市·区」。缺了这个字段，底线就退化成 band.min，
    # 城市2 15K 的口径会静默失效。
    jt["city"] = jd.get("city") or jd.get("loc", "")

    m = tagmatch.match(resume, jt, _index_of(resume), band=band, position=position)

    bridged = [x.get("tag") for x in (m.get("matched") or []) if x.get("via") == "bridge"]
    flags = [f"能力等效：{t}" for t in bridged if t]

    musts = [x for x in (m.get("matched") or []) + (m.get("missing") or [])
             if x.get("kind") == "must"]
    scores = [x.get("score") or 0.0 for x in musts]
    total = round(sum(scores) / len(scores), 3) if scores else None

    return {
        "decision": m["decision"],
        "reason": m["reason"],
        "evidence": _evidence(m),
        "score": {"total": total},
        "flags": flags,
        "policy_version": m.get("policy_version") or tagmatch.POLICY_VERSION,
        "detail": {"missing": m.get("missing"), "matched": m.get("matched"),
                   "soft_ignored": m.get("soft_ignored")},
    }
