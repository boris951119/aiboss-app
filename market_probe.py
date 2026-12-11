#!/usr/bin/env python3
"""市场折算的取数脚本：把「每个方向 × 每个城市」的搜索结果原样存下来。

只搜、不点卡、不判定、不投递。跑一遍 10 次搜索（5 方向 × 2 城），约 2-3 分钟。

    ./.venv/bin/python market_probe.py                 # 搜一遍，存 data/market/raw/
    ./.venv/bin/python market_probe.py --report        # 用最新一份原始数据出表
    ./.venv/bin/python market_probe.py --report --raw data/market/raw/xxx.json

为什么要单开一个脚本、而不是复用投递链路的记录：投递链路只记「判过的」，
判过的那批已经是筛过的样本（全 skip 的方向一条记录都没有）。
市场折算要的是**原始 15 张卡**，包含被拦掉的——那些恰恰是「这个方向在
这个城市给多少钱」的证据。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
from datetime import datetime
from pathlib import Path

import cdp_run
from src import goal, logger, market, searchplan

ROOT = Path(__file__).resolve().parent
RAW_DIR = ROOT / "data" / "market" / "raw"
OUT = ROOT / "data" / "market.json"


def _merge(base: list[dict], more: list[dict]) -> list[dict]:
    """滚动加载后的合并：按 jobid 去重，保序。"""
    seen = {c.get("jobid") or c.get("title") for c in base}
    for c in more:
        k = c.get("jobid") or c.get("title")
        if k not in seen:
            seen.add(k)
            base.append(c)
    return base


def groups_for(draft: bool) -> list[dict]:
    """取数用哪几组。

    `--draft`（默认）用**草稿**里的卡：只搜不投，草稿够用，而且正好帮用户
    看清「这几张卡要是确认了，市场是什么样」。投递链路仍然只认 confirmed
    （SPEC 15.5），两件事不能混。
    """
    if draft:
        g = (goal.load() or {}).get("draft") or {}
        if g.get("positions"):
            return searchplan.plan_all(g)
    return searchplan.plan_all()


async def collect(scroll: int = 0, draft: bool = True) -> dict:
    r = cdp_run.CdpRunner(dataset="market")
    rows: list[dict] = []
    try:
        await r.start()
        groups = groups_for(draft)
        logger.info("取数（%s）：%d 组，共 %d 次搜索",
                    "草稿口径" if draft else "生效口径", len(groups),
                    sum(len(g.get("cities") or []) for g in groups))
        for g in groups:
            for city in g.get("cities") or []:
                row = {"position": g.get("position") or "", "keyword": g.get("keyword") or "",
                       "city": city, "ok": False, "cards": []}
                if not await r.goto_search(city, g.get("keyword") or ""):
                    logger.warning("「%s」×「%s」没搜成", g.get("keyword"), city)
                    rows.append(row)
                    continue
                await r.apply_filters(g.get("filters") or [])
                await r.dismiss_greet_dialog(wait=0)
                cards = await r.list_cards()
                for _ in range(max(0, scroll)):
                    await r.cdp.wheel(random.randint(600, 900), 340, 430)
                    await asyncio.sleep(random.uniform(1.5, 2.5))
                    cards = _merge(cards, await r.list_cards())
                row.update({"ok": True, "cards": cards})
                logger.info("%s × %s：%d 张", g.get("position"), city, len(cards))
                rows.append(row)
    finally:
        if r.cdp:
            await r.cdp.close()
    return {"ts": datetime.now().isoformat(timespec="seconds"), "rows": rows}


def _floors_and_cap(draft: bool = True) -> tuple[dict, float | None]:
    """每张卡在每个城市的地板（按 SPEC 17.4：卡只能抬高不能压低的规则）+ 定位上限。"""
    groups = groups_for(draft)
    floors: dict[str, dict] = {}
    cap: float | None = None
    ratio = 1.5
    for g in groups:
        band = cdp_run._judge_band(g)
        floors[g.get("position") or ""] = dict(band.get("by_city") or {})
        if cap is None and band.get("max") is not None:
            cap = float(band["max"])
            ratio = float(band.get("cap_ratio") or 1.5)
    return floors, cap, ratio


def report(raw_path: Path, draft: bool = True) -> dict:
    dump = json.loads(raw_path.read_text(encoding="utf-8"))
    floors, cap, ratio = _floors_and_cap(draft)
    m = market.build(dump, floors, cap, ratio)
    m["source"] = str(raw_path)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n数据源 {raw_path.name}（{m['ts']}），定位上限 "
          f"{'不设' if cap is None else f'{cap:g}K（下限超 {cap:g}K 算超上限；旧口径是天花板超 {cap * ratio:g}K）'}")
    hdr = (f"{'方向':22s}{'城市':6s}{'首页张':>5s}{'可解析':>6s}{'过门':>5s}"
           f"{'过门率':>7s}{'高位中位':>9s}{'低于地板':>9s}{'超上限':>7s}")
    print("\n" + hdr)
    print("-" * len(hdr.encode("gbk", "ignore")))
    for r in m["rows"]:
        med = f"{r['p50_high']:g}K" if r["p50_high"] is not None else "—"
        print(f"{r['position'][:20]:22s}{r['city']:6s}{r['n']:>4d}{r['parsed']:>6d}"
              f"{r['ok']:>5d}{r['ok_ratio'] * 100:>6.0f}%"
              f"{med:>9s}{r['under_floor']:>9d}{r['over_cap']:>7d}")

    rank = market.ranking(m)
    print("\n达标密度最高（按首页样本的过门率）：")
    for x in rank["employable"]:
        print(f"  {x['position'][:20]:22s} {x['ok']:>3d}/{x['n']:<3d} {x['ok_ratio'] * 100:>3.0f}%")
    print("\n收入最高（按薪资高位中位）：")
    for x in rank["income"]:
        print(f"  {x['position'][:20]:22s} {x['p50_high']:>6.1f}K  （{x['n']} 张）")
    print("\n两者兼顾（先卡达标密度 ≥ "
          f"{rank['min_ok'] * 100:.0f}%，再按收入排）：")
    for x in rank["recommended"]:
        print(f"  {x['position'][:20]:22s} {x['p50_high']:>6.1f}K  "
              f"最佳城市 {x['best_city']}（{x['ok_ratio'] * 100:.0f}%）")
    if not rank["recommended"]:
        print("  （没有方向过达标密度门槛——说明地板定高了，或这批搜索词太窄）")

    print(f"\n→ {OUT}")
    print("  " + market.brief(m))
    return m


def main() -> int:
    ap = argparse.ArgumentParser(description="市场折算：搜一遍，算方向×城市的岗位数与薪资")
    ap.add_argument("--scroll", type=int, default=0, help="每城额外滚动几次（多抓一些卡）")
    ap.add_argument("--report", action="store_true", help="不搜索，用已有的原始数据出表")
    ap.add_argument("--raw", default="", help="指定原始数据文件")
    ap.add_argument("--confirmed", action="store_true",
                    help="用已确认的卡取数（默认用草稿，只搜不投草稿够用）")
    args = ap.parse_args()

    if args.report or args.raw:
        p = Path(args.raw) if args.raw else (sorted(RAW_DIR.glob("*.json"))[-1]
                                             if RAW_DIR.exists() else None)
        if not p or not p.exists():
            print("没有原始数据，先跑一次（不带 --report）")
            return 1
        report(p, draft=not args.confirmed)
        return 0

    dump = asyncio.run(collect(args.scroll, draft=not args.confirmed))
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    p = RAW_DIR / f"{datetime.now():%Y%m%d_%H%M}.json"
    p.write_text(json.dumps(dump, ensure_ascii=False), encoding="utf-8")
    logger.info("原始卡片已存 %s（%d 行）", p, len(dump["rows"]))
    report(p, draft=not args.confirmed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
