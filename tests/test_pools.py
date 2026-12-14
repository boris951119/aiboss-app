"""判据 53｜池子台账：给「城市 × 关键词」打时间标签，干过的歇一天（SPEC 42）。

为什么要有这一组测试：用户 12-08 的原话是「岗位是不断会刷新的，所以不能用之前的
数据判定未来的事情。如果一个池子干了，那未来三天以内我们就不要再捞了」。
（2026-12-09 13:12 用户改口径：「3 天有点长，可以改成 24 小时缓冲」→ 72 改 24，
  判据 65。）
这条规则的每一条分支都在防一个具体的错——

  一轮没捞到就判死   → 会把「今天没刷新」当成「这个池子空了」
  捞到新的还在冷却   → 会把「已经回血」的池子继续关着
  没翻到卡也算干     → 会把「搜索失败/风控」算成池子空了
  一个城市干了全停   → 城市1干了不代表城市2干了
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import pools  # noqa: E402

FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAIL
    if cond:
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def fresh_db() -> None:
    pools.POOLS_FILE = Path(tempfile.mkdtemp()) / "pools.json"


def main() -> int:
    T0 = datetime(2026, 12, 8, 10, 0, 0)

    print("== 键与空台账 ==")
    fresh_db()
    check("键是 城市|关键词", pools.key("城市1", "AI产品总监") == "城市1|AI产品总监")
    check("空城市用占位，不拼出裸竖线", pools.key("", "FDE") == "全部|FDE")
    check("空台账读得出来", pools.load()["pools"] == {})
    check("没记录的池子不冷却", pools.is_cooling("城市1", "没跑过", T0)[0] is False)

    print("\n== 第一轮没捞到：不判死 ==")
    e = pools.record("城市1", "AI产品总监", exposed=60, new=0, at=T0)
    check("runs 记成 1", e["runs"] == 1, str(e["runs"]))
    check("dry_streak 记成 1", e["dry_streak"] == 1, str(e["dry_streak"]))
    check("只跑过一轮不冷却", e["cooled"] is False and not e["cooldown_until"],
          str(e.get("cooldown_until")))
    check("台账里查得到，且不冷却", pools.is_cooling("城市1", "AI产品总监", T0)[0] is False)

    print("\n== 第二轮还是干：进冷却，24 小时 ==")
    T1 = T0 + timedelta(hours=2)
    e = pools.record("城市1", "AI产品总监", exposed=60, new=1, at=T1)
    check("新增率 1/60 记下来了", e["last_new_ratio"] == round(1 / 60, 4),
          str(e.get("last_new_ratio")))
    check("连续两轮 → 冷却", e["cooled"] is True)
    cool, why = pools.is_cooling("城市1", "AI产品总监", T1 + timedelta(hours=1))
    check("冷却期内拦住", cool is True, why)
    cool, _ = pools.is_cooling("城市1", "AI产品总监", T1 + timedelta(hours=23))
    check("23 小时还在冷却", cool is True)
    cool, _ = pools.is_cooling("城市1", "AI产品总监", T1 + timedelta(hours=25))
    check("25 小时解冻", cool is False)

    print("\n== 冷却中捞到新的：立刻解冻 ==")
    fresh_db()
    pools.record("城市1", "FDE", exposed=60, new=0, at=T0)
    pools.record("城市1", "FDE", exposed=60, new=0, at=T0 + timedelta(hours=1))
    check("先冷却", pools.is_cooling("城市1", "FDE", T0 + timedelta(hours=2))[0] is True)
    T2 = T0 + timedelta(hours=80)          # 到期后重跑，捞到 20 张新的
    e = pools.record("城市1", "FDE", exposed=60, new=20, at=T2)
    check("dry_streak 清零", e["dry_streak"] == 0, str(e["dry_streak"]))
    check("冷却作废", not e["cooldown_until"], str(e.get("cooldown_until")))
    check("新增率 33% 有记账", e["last_new_ratio"] == round(20 / 60, 4))

    print("\n== 没翻到卡不算干（搜索失败/风控不是池子空）==")
    fresh_db()
    pools.record("城市2", "FDE", exposed=60, new=0, at=T0)
    e = pools.record("城市2", "FDE", exposed=0, new=0, at=T0 + timedelta(hours=1))
    check("exposed=0 不涨 dry_streak", e["dry_streak"] == 1, str(e["dry_streak"]))
    check("exposed=0 没让它进冷却", e["cooled"] is False)

    print("\n== 城市之间互不牵连 ==")
    fresh_db()
    for i in range(2):
        pools.record("城市1", "AI产品总监", exposed=60, new=0,
                     at=T0 + timedelta(hours=i))
    check("城市1干了", pools.is_cooling("城市1", "AI产品总监", T0 + timedelta(hours=1))[0])
    check("城市2同词不受影响",
          pools.is_cooling("城市2", "AI产品总监", T0 + timedelta(hours=1))[0] is False)
    check("同城别的词不受影响",
          pools.is_cooling("城市1", "FDE", T0 + timedelta(hours=1))[0] is False)

    print("\n== remaining_cities：只跳冷却中的那个城市 ==")
    ok, skipped = pools.remaining_cities(["城市1", "城市2"], "AI产品总监",
                                        T0 + timedelta(hours=1))
    check("只剩城市2可搜", ok == ["城市2"], str(ok))
    check("城市1被跳过并带原因", len(skipped) == 1 and "冷却" in skipped[0][1],
          str(skipped))

    print("\n== 台账字段与逐轮历史 ==")
    fresh_db()
    for i in range(25):                     # 超过保留上限，验证只留最近 20 条
        pools.record("城市1", "长跑", exposed=10, new=0, at=T0 + timedelta(minutes=i))
    e = pools.load()["pools"]["城市1|长跑"]
    check("逐轮历史最多留 20 条", len(e["history"]) == 20, str(len(e["history"])))
    check("累计曝光按轮累加", e["exposed"] == 250, str(e["exposed"]))
    check("runs 数对了", e["runs"] == 25, str(e["runs"]))
    rows = pools.report(T0 + timedelta(minutes=30))
    check("report 带池子名与冷却状态",
          rows and rows[0]["pool"] == "城市1|长跑" and rows[0]["cooling"] is True,
          json.dumps(rows[0], ensure_ascii=False)[:120] if rows else "空")

    print("\n== 最新岗位：按 jobid 首见时间，不去重到第二次 ==")
    tmp = Path(tempfile.mkdtemp())
    pools.REPORT_DIR = tmp
    now = datetime.now()
    rows = [
        {"jobid": "a", "time": (now - timedelta(hours=1)).isoformat(), "title": "旧标题",
         "company": "甲公司", "city": "城市1", "decision": "skip", "keyword": "AI产品总监"},
        {"jobid": "a", "time": (now - timedelta(hours=30)).isoformat(), "title": "更早的表",
         "company": "甲公司", "city": "城市1", "decision": "skip", "keyword": "AI产品总监"},
        {"jobid": "b", "time": (now - timedelta(hours=5)).isoformat(), "title": "新岗位",
         "company": "乙公司", "city": "城市1", "decision": "apply", "keyword": "FDE"},
        {"jobid": "c", "time": (now - timedelta(days=9)).isoformat(), "title": "很旧的",
         "company": "丙公司", "city": "城市1", "decision": "skip", "keyword": "FDE"},
    ]
    (tmp / "visual_20261208.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    got = pools.fresh_jobs(days=3, limit=10)
    ids = [r["jobid"] for r in got]
    check("同一 jobid 只出一条", ids.count("a") == 1, str(ids))
    check("首见时间取最早的", got[ids.index("a")]["first_seen"].startswith(
        (now - timedelta(hours=30)).isoformat()[:13]), got[ids.index("a")]["first_seen"])
    check("超出窗口的旧岗位不出现", "c" not in ids, str(ids))
    check("新的排前面", ids and ids[0] == "b", str(ids))
    check("带出判定与词", got[0].get("decision") == "apply"
          and got[0].get("keyword") == "FDE")

    print("\n== 配置可改：地板与冷却时长不写死 ==")
    fresh_db()
    cfg = {"new_ratio_floor": 0.5, "dry_streak_to_cool": 1, "cooldown_hours": 1}
    e = pools.record("城市1", "高地板", exposed=10, new=4, at=T0, cfg=cfg)
    check("新增率 40% < 50% 也算干", e["dry_streak"] == 1, str(e["dry_streak"]))
    check("阈值 1 轮就冷却", e["cooled"] is True)
    cool, _ = pools.is_cooling("城市1", "高地板", T0 + timedelta(minutes=30))
    check("冷却 1 小时：30 分钟内拦住", cool is True)
    cool, _ = pools.is_cooling("城市1", "高地板", T0 + timedelta(minutes=70))
    check("冷却 1 小时：70 分钟后放行", cool is False)

    print("\n== all_cooling：全冷却才停，有一个能捞就不停 ==")
    fresh_db()
    for i in range(2):
        pools.record("城市1", "A", exposed=60, new=0, at=T0 + timedelta(hours=i))
    later = T0 + timedelta(hours=2)
    check("单个池子全冷却 → 停", pools.all_cooling([("城市1", "A")], later)[0] is True)
    check("带上一个能捞的池子 → 不停",
          pools.all_cooling([("城市1", "A"), ("城市2", "A")], later)[0] is False)
    check("空清单不算全冷却", pools.all_cooling([], later)[0] is False)
    ok2, until2 = pools.all_cooling([("城市1", "A")], later)
    check("停的时候给出解冻时间", ok2 and "12-09" in until2, until2)

    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
