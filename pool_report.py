#!/usr/bin/env python
"""看池子台账 + 市场上最近的岗位。

两个问题，一张表回答：

  「这个池子还能不能捞？」→ 城市 × 关键词 的台账（上次什么时候跑、翻了几张、
   几张是新的、连续几轮没出新的、冷却到什么时候）；
  「市场上现在有什么新的？」→ 近 N 天**首次出现在我们记录里**的岗位。

口径必须说清（SPEC 38 可支撑性纪律）：`首次见到` 是**我们第一次看到这条岗位**
的时间，不是 BOSS 的发布时间。实测（2026-12-08）搜索页筛选栏只有 9 项——
城市/区域、职位类型、求职类型、薪资待遇、工作经验、学历要求、公司行业、
公司规模、融资阶段，**没有「发布时间」这一项**，卡片上也没有时间戳。
所以「最新岗位」只能用这个代理，别把它当成平台发布时间说出去。

用法：
  ./.venv/bin/python pool_report.py                       # 台账 + 近 3 天新岗位
  ./.venv/bin/python pool_report.py --days 1              # 只看近 1 天
  ./.venv/bin/python pool_report.py --pool "城市1|AI产品总监"  # 单池子的逐轮记录
"""

from __future__ import annotations

import argparse
import sys

from src import pools


def _pct(v) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def _fmt_h(h) -> str:
    if h is None:
        return "从未"
    if h < 1:
        return f"{h * 60:.0f} 分钟前"
    if h < 48:
        return f"{h:.1f} 小时前"
    return f"{h / 24:.1f} 天前"


def show_ledger() -> None:
    rows = pools.report()
    if not rows:
        print("台账是空的：还没跑过带搜索的投递，或 data/ui/pools.json 被删了。")
        return
    print(f"\n池子台账（共 {len(rows)} 个；新增率 = 新岗位 / 翻到的卡）")
    print(f"{'池子':24}{'跑':>3}{'翻卡':>6}{'新':>4}{'新增率':>7}"
          f"{'连空':>5}{'上次跑':>11}{'上次出新':>11}  状态")
    for r in rows:
        state = "冷却中" if r.get("cooling") else "可捞"
        print(f"{r['pool'][:22]:24}{r.get('runs', 0):>3}{r.get('exposed', 0):>6}"
              f"{r.get('new', 0):>4}{_pct(r.get('last_new_ratio')):>7}"
              f"{r.get('dry_streak', 0):>5}"
              f"{_fmt_h(r.get('last_run_ago_h')):>11}"
              f"{_fmt_h(r.get('last_new_ago_h')):>11}  {state}")
        if r.get("cooling") and r.get("cooling_note"):
            reason = f"；原因：{r['cooldown_reason']}" if r.get("cooldown_reason") else ""
            print(f"  └ {r['cooling_note']}{reason}")


def show_fresh(days: float, limit: int) -> None:
    rows = pools.fresh_jobs(days=days, limit=limit)
    print(f"\n近 {days:g} 天首次见到的岗位（{len(rows)} 条，新的在前）")
    print("  口径：我们第一次看到它，不是 BOSS 发布时间（平台没有这个字段）")
    if not rows:
        print("  没有。要么这几天没跑，要么全是重复的旧卡。")
        return
    print(f"\n{'首见':<17}{'城市':<5}{'词':<13}{'判':<4}{'标题':<28}{'薪资':<13}公司")
    for r in rows:
        t = str(r.get("first_seen") or "")[5:16].replace("T", " ")
        print(f"{t:<17}{str(r.get('city') or '')[:4]:<5}"
              f"{str(r.get('keyword') or r.get('position') or '')[:11]:<13}"
              f"{('投' if r.get('decision') == 'apply' else '跳'):<4}"
              f"{str(r.get('title') or '')[:26]:<28}"
              f"{str(r.get('salary') or '')[:11]:<13}"
              f"{str(r.get('company') or '')[:16]}")


def show_pool(name: str) -> int:
    e = pools.load()["pools"].get(name)
    if not e:
        print(f"没有这个池子：{name}")
        print("现有的：", "、".join(pools.load()["pools"]) or "（空）")
        return 1
    cool, why = pools.is_cooling(e.get("city"), e.get("keyword"))
    print(f"\n{name}")
    print(f"  跑过 {e.get('runs')} 次，累计翻 {e.get('exposed')} 张、新 {e.get('new')} 张")
    print(f"  上次跑 {e.get('last_run')}；上次出新的岗位 {e.get('last_new_at') or '从未'}")
    print(f"  连续 {e.get('dry_streak') or 0} 轮没出新的；"
          f"{'冷却中：' + why if cool else '可捞'}")
    print("  逐轮记录：")
    for h in e.get("history") or []:
        at = str(h.get("at") or "")[5:16].replace("T", " ")
        print(f"    {at}  翻 {h.get('exposed', 0):>3}  新 {h.get('new', 0):>3}  "
              f"新增率 {_pct(h.get('ratio')):>5}  连空 {h.get('dry_streak', 0)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="池子台账 + 最近岗位")
    ap.add_argument("--days", type=float, default=3, help="看近几天首见的岗位（默认 3）")
    ap.add_argument("--limit", type=int, default=40, help="最多列多少条岗位")
    ap.add_argument("--pool", default="", help="只看某个池子，格式 城市|关键词")
    args = ap.parse_args()

    if args.pool:
        return show_pool(args.pool)

    show_ledger()
    show_fresh(args.days, args.limit)
    print("\n提示：冷却中的池子会被跳过。要立刻重搜某个池子，删掉 "
          "data/ui/pools.json 里对应条目（或把 cooldown_until 置空）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
