"""市场折算：把「搜到的岗位」变成「哪个方向好就业、收入相对高」。

这一层回答的是用户最初那个问题——不是「这条岗配不配我」，而是
**「这几个方向里，哪个方向的机会多、钱多」**。判定层一次只看一条 JD，
永远回答不了这个问题；要回答它必须先把同方向的岗位摆成一排。

口径（三条，缺一条就会得出骗人的结论）：

1. **就业面 = 能过薪资门的比例，不是岗位总数。**
   一个方向搜出 15 个岗位但 12 个是 8-10K，对「城市2 15K 起」的人来说
   等于 3 个机会。报 15 会把「岗位多」和「机会多」混成一件事。

2. **收入看区间高位的中位数，不是平均值。**
   平均会被一个 150-300 元/天的实习岗拉垮，也会被一个 80K 的总监岗拉高；
   中位数才代表「这个方向多数岗位给到哪」。高位用的是 tagmatch 的老口径
   （城市底线看上限），跟判定层一致。

3. **解析不出来的不准当成达标。**
   「150-300元/天」「20-30万/年」这类不是千元月薪口径，单独计 `unknown`。
   当成 0 会低估，当成达标会高估，两种都是在编数。

排序也不做加权求和。加权要人为定「就业占几成、收入占几成」，
而那正是用户没说、也不该由我替他决定的事。所以只给三个视图：

- `employable`：按能过薪资门的比例排 —— 「哪个方向最好就业」
- `income`：按高位中位排 —— 「哪个方向收入高」
- `recommended`：先卡就业面（比例 ≥ 门槛），再按收入排 ——
  「好就业的方向里，钱最多的那个」。这一条最接近用户原话
  「适合他、最好就业、收入相对较高」。
"""
from __future__ import annotations

from statistics import median

from . import tagmatch


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def salary_verdict(card: dict, floor: float | None, cap: float | None,
                   cap_ratio: float = 1.5) -> str:
    """一张卡的薪资判定：`ok` / `under` / `over` / `unknown`。

    抽出来是为了让别的层（选词层的「真能投」口径）复用**同一套**薪资判据。
    2026-12-08 之前只有 `stats_for` 内部有这段逻辑，选词层想算「薪资过门 +
    职能过闸」就得再抄一遍——抄一遍就会和判定层慢慢分叉。

    顺序与 `stats_for` 完全一致（先解析、再地板、再上限），所以
    `stats_for` 改成调它之后，统计结果一个数都不会变。

    `cap_ratio` 参数保留只为兼容调用方，**不再参与判定**（2026-12-10，SPEC §62.3）。
    """
    low = tagmatch.salary_low(str(card.get("salary") or ""))
    high = tagmatch.salary_high(str(card.get("salary") or ""))
    if low is None or high is None:
        # 元/天、年薪、面议：参与不了「月薪 K」的比较。宁可标 unknown。
        return "unknown"
    if floor and high < float(floor):
        return "under"
    if cap is not None:
        # 2026-12-10 起与判定层同尺：只看下限（SPEC §62.3）。
        # 天花板那条（high > cap*ratio）已随 tagmatch.salary_skip 一起作废。
        if low > float(cap):
            return "over"
    return "ok"


def stats_for(cards: list[dict], floor: float | None, cap: float | None,
              cap_ratio: float = 1.5) -> dict:
    """一个「方向 × 城市」的统计。

    `floor` 是这个方向在这个城市的地板（卡上的、且不低于城市地板，见
    `schedule.resolve_floors`）；`cap` 是定位上限（45K 那种），None = 不设。

    「超上限」与判定层同口径（2026-12-10 起只有一条）：下限已超 `cap`。
    2026-12-08 到 12-10 之间还有一条「天花板超过 cap × cap_ratio（默认 1.5）」，
    12-10 实测它砍掉了 8 个下限在范围内的岗位，已随 SPEC §62.0 作废。
    """
    seen: set[str] = set()
    n = 0
    ok = 0
    cap_hit = 0
    under = 0
    unknown = 0
    lows: list[float] = []
    highs: list[float] = []
    ceiling = None  # 2026-12-10：天花板判据作废（SPEC §62.3），键保留给前端不崩

    for c in cards or []:
        key = c.get("jobid") or f"{c.get('title','')}|{c.get('company','')}"
        if key in seen:
            continue
        seen.add(key)
        n += 1
        verdict = salary_verdict(c, floor, cap, cap_ratio)
        if verdict == "unknown":
            unknown += 1
            continue
        lows.append(tagmatch.salary_low(str(c.get("salary") or "")))
        highs.append(tagmatch.salary_high(str(c.get("salary") or "")))
        if verdict == "under":
            under += 1
        elif verdict == "over":
            cap_hit += 1
        else:
            ok += 1

    parsed = n - unknown
    return {
        "n": n,
        "parsed": parsed,
        "unknown": unknown,
        "ok": ok,
        "under_floor": under,
        "over_cap": cap_hit,
        "ok_ratio": round(ok / parsed, 3) if parsed else 0.0,
        "p50_low": median(lows) if lows else None,
        "p50_high": median(highs) if highs else None,
        "max_high": max(highs) if highs else None,
        "min_low": min(lows) if lows else None,
        "floor": float(floor) if floor else None,
        "cap": float(cap) if cap is not None else None,
        "cap_ceiling": ceiling,
    }


def build(dump: dict, floors: dict[str, dict] | None = None,
          cap: float | None = None, cap_ratio: float = 1.5) -> dict:
    """把一次搜索的原始卡片折成「方向 × 城市」表。

    `dump` 是 `market_probe.py` 落的那种结构：
        {"ts": "...", "rows": [{"position":..., "keyword":..., "city":..., "cards":[...]}]}
    `floors` 是 `{方向名: {城市: 地板}}`，不给就按 0（只看收入不看门槛）。
    """
    rows = (dump or {}).get("rows") or []
    out_rows: list[dict] = []
    for r in rows:
        pos = r.get("position") or r.get("keyword") or ""
        city = r.get("city") or ""
        floor = ((floors or {}).get(pos) or {}).get(city)
        st = stats_for(r.get("cards") or [], floor, cap, cap_ratio)
        out_rows.append({"position": pos, "keyword": r.get("keyword") or pos,
                         "city": city, **st})

    by_pos: dict[str, dict] = {}
    for r in out_rows:
        p = by_pos.setdefault(r["position"], {"cities": [], "n": 0, "ok": 0,
                                              "parsed": 0, "unknown": 0})
        p["cities"].append(r)
        for k in ("n", "ok", "parsed", "unknown"):
            p[k] += r[k]
    for name, p in by_pos.items():
        p["ok_ratio"] = round(p["ok"] / p["parsed"], 3) if p["parsed"] else 0.0
        highs = [c["p50_high"] for c in p["cities"] if c["p50_high"] is not None]
        p["p50_high"] = round(median(highs), 1) if highs else None
        best = max(p["cities"], key=lambda c: (c["ok_ratio"], c["ok"]), default=None)
        p["best_city"] = (best or {}).get("city") or ""
        p["best_ok_ratio"] = (best or {}).get("ok_ratio") or 0.0

    return {"ts": (dump or {}).get("ts", ""), "rows": out_rows,
            "positions": by_pos, "cap": cap,
            # 2026-12-10：天花板判据作废（SPEC §62.3）。键保留，值固定 None。
            "cap_ceiling": None}


def ranking(market: dict, min_ok: float = 0.4) -> dict:
    """三个视图。不做加权求和，理由见模块头。"""
    items = [{"position": k, **v} for k, v in (market.get("positions") or {}).items()]

    employable = sorted(items, key=lambda x: (x["ok_ratio"], x["n"]), reverse=True)
    income = sorted([x for x in items if x["p50_high"] is not None],
                    key=lambda x: x["p50_high"], reverse=True)
    rec = [x for x in income if x["ok_ratio"] >= min_ok]
    return {
        "employable": [{"position": x["position"], "ok_ratio": x["ok_ratio"],
                        "ok": x["ok"], "n": x["n"]} for x in employable],
        "income": [{"position": x["position"], "p50_high": x["p50_high"],
                    "n": x["n"]} for x in income],
        "recommended": [{"position": x["position"], "p50_high": x["p50_high"],
                         "ok_ratio": x["ok_ratio"], "n": x["n"],
                         "best_city": x["best_city"]} for x in rec],
        "min_ok": min_ok,
    }


def brief(market: dict, top: int = 3) -> str:
    """一行话，给日志和对话用。说清「谁机会最多、谁钱最多」。"""
    r = ranking(market)
    if not r["employable"]:
        return "还没有搜索结果，算不了"
    a = r["employable"][0]
    b = r["income"][0] if r["income"] else None
    parts = [f"{a['position']} 机会最多（{a['ok']}/{a['n']} 过薪资门）"]
    if b:
        parts.append(f"{b['position']} 收入最高（高位中位 {b['p50_high']:g}K）")
    if r["recommended"]:
        c = r["recommended"][0]
        parts.append(f"两者兼顾：{c['position']}（{c['p50_high']:g}K，{c['best_city']}）")
    return "；".join(parts)
