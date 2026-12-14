"""判据 65：冷却 72h → 24h，且对已落盘的冷却立即生效（SPEC 42.3）。

用户 2026-12-09 13:12 原话：「AI产品经理又有了城市1的新岗位，我觉得 3 天有点长，
可以改成 24 小时缓冲」。

这组测试守四件事，每件都在防一个具体的错：

  只改新产生的冷却   → 用户今天改配置，要等到 12-12 才看到效果，等于没改
  每次读都往前挪     → 连读三次台账，池子被推到下周
  load() 里做迁移    → is_cooling(now=历史时间) 被 wall clock 污染，判断全错
  迁完不记账         → 下次还得重新按 72 猜一遍

运行：`.venv/bin/python tests/test_pool_migrate.py`
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import pools  # noqa: E402

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


NOW = datetime(2026, 12, 9, 13, 30, 0)

# 13:12 实测的真实台账（只留要验的三条，其余省略）
LEGACY = {
    "version": 1,
    "pools": {
        "城市1|AI产品经理": {
            "city": "城市1", "keyword": "AI产品经理", "runs": 2,
            "exposed": 120, "new": 0, "dry_streak": 2,
            "cooldown_until": "2026-12-12T11:44:53",   # 按 72h 写的
            "history": [],
        },
        "城市2|FDE": {
            "city": "城市2", "keyword": "FDE", "runs": 2,
            "exposed": 120, "new": 0, "dry_streak": 2,
            "cooldown_until": "2026-12-12T01:24:26",
            "history": [],
        },
        # 按 72h 写、但现在按 24h 算已经过期（起点 12-08 09:00 + 24h < 现在）
        "城市2|智能体产品经理": {
            "city": "城市2", "keyword": "智能体产品经理", "runs": 2,
            "exposed": 60, "new": 0, "dry_streak": 2,
            "cooldown_until": "2026-12-11T14:31:00",
            "history": [],
        },
        "城市2|AI产品总监": {
            "city": "城市2", "keyword": "AI产品总监", "runs": 1,
            "exposed": 60, "new": 5, "dry_streak": 0,
            "cooldown_until": None,
            "history": [],
        },
    },
}

CFG24 = {"new_ratio_floor": 0.05, "dry_streak_to_cool": 2, "cooldown_hours": 24}


def fresh(data: dict | None = None) -> Path:
    p = Path(tempfile.mkdtemp()) / "pools.json"
    if data is not None:
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    pools.POOLS_FILE = p
    return p


def main() -> int:
    print("== 配置与默认值都是 24 ==")
    chk("pools.DEFAULTS 是 24", pools.DEFAULTS["cooldown_hours"] == 24,
        str(pools.DEFAULTS["cooldown_hours"]))
    chk("LEGACY_HOURS 仍是 72（老条目的推定基准）", pools.LEGACY_HOURS == 72,
        str(pools.LEGACY_HOURS))
    prof = (ROOT / "config" / "profile.yaml").read_text(encoding="utf-8")
    chk("profile.yaml 写的是 24", "cooldown_hours: 24" in prof,
        "profile.yaml 里没找到 cooldown_hours: 24")
    chk("profile.yaml 不再写 72", "cooldown_hours: 72" not in prof)

    print("\n== load() 是纯读：不迁移、不看真实时钟 ==")
    p = fresh(LEGACY)
    before = json.loads(p.read_text(encoding="utf-8"))
    pools.load()
    pools.load()
    after = json.loads(p.read_text(encoding="utf-8"))
    chk("读两次磁盘没被改", before == after,
        "load() 写盘了——迁移必须在写路径，不许在读路径")
    chk("load() 返回的到期时间仍是旧值",
        pools.load()["pools"]["城市1|AI产品经理"]["cooldown_until"]
        == "2026-12-12T11:44:53")

    print("\n== migrate()：按差值回挪，不是按现值重算 ==")
    fresh(LEGACY)
    n = pools.migrate(CFG24, NOW)
    db = pools.load()
    chk("迁了 3 条（第 4 条本来没冷却）", n == 3, str(n))
    chk("城市1AI产品经理 12-12T11:44 → 12-10T11:44（减 48h）",
        db["pools"]["城市1|AI产品经理"]["cooldown_until"] == "2026-12-10T11:44:53",
        db["pools"]["城市1|AI产品经理"]["cooldown_until"])
    chk("城市2FDE 12-12T01:24 → 12-10T01:24",
        db["pools"]["城市2|FDE"]["cooldown_until"] == "2026-12-10T01:24:26",
        db["pools"]["城市2|FDE"]["cooldown_until"])
    chk("迁完记下 cooled_hours=24",
        db["pools"]["城市1|AI产品经理"]["cooled_hours"] == 24,
        str(db["pools"]["城市1|AI产品经理"].get("cooled_hours")))
    chk("没冷却的那条没被写上到期时间",
        db["pools"]["城市2|AI产品总监"]["cooldown_until"] is None)

    print("\n== 幂等：连迁三次不会再挪 ==")
    fresh(LEGACY)
    pools.migrate(CFG24, NOW)
    u1 = pools.load()["pools"]["城市1|AI产品经理"]["cooldown_until"]
    pools.migrate(CFG24, NOW)
    u2 = pools.load()["pools"]["城市1|AI产品经理"]["cooldown_until"]
    pools.migrate(CFG24, NOW)
    u3 = pools.load()["pools"]["城市1|AI产品经理"]["cooldown_until"]
    chk("三次结果一致", u1 == u2 == u3 == "2026-12-10T11:44:53",
        f"{u1} / {u2} / {u3}")
    chk("第二次起返回 0（没有要迁的）", pools.migrate(CFG24, NOW) == 0)

    print("\n== 迁完按 24 小时判：23 小时拦住，25 小时放行 ==")
    fresh(LEGACY)
    pools.migrate(CFG24, NOW)
    # 条目原本按 72h 写到 12-12 11:44，起点即 12-09 11:44 + 24h = 12-10 11:44 到期
    t0 = datetime(2026, 12, 10, 11, 44, 53)
    chk("到期前一小时仍冷却",
        pools.is_cooling("城市1", "AI产品经理", t0 - timedelta(hours=1))[0] is True)
    chk("到期后一小时放行",
        pools.is_cooling("城市1", "AI产品经理", t0 + timedelta(hours=1))[0] is False)
    chk("城市2智能体产品经理仍在冷却（12-11T14:31 减 48h = 12-09T14:31 才解冻）",
        pools.is_cooling("城市2", "智能体产品经理", NOW)[0] is True,
        str(pools.load()["pools"]["城市2|智能体产品经理"]["cooldown_until"]))
    chk("过 14:31 才解冻",
        pools.is_cooling("城市2", "智能体产品经理",
                         datetime(2026, 12, 9, 15, 0, 0))[0] is False)

    print("\n== record() 写冷却时留痕 cooled_hours ==")
    fresh()
    T = datetime(2026, 12, 9, 10, 0, 0)
    pools.record("城市1", "A", exposed=60, new=0, at=T)
    e = pools.record("城市1", "A", exposed=60, new=0, at=T + timedelta(hours=1))
    chk("刚冷却", e["cooled"] is True)
    chk("到期 = 写入时刻 + 24h", e["cooldown_until"] == "2026-12-10T11:00:00",
        str(e["cooldown_until"]))
    chk("cooled_hours = 24", e.get("cooled_hours") == 24, str(e.get("cooled_hours")))
    e2 = pools.record("城市1", "B", exposed=60, new=0, at=T,
                      cfg={**CFG24, "cooldown_hours": 6})
    e2 = pools.record("城市1", "B", exposed=60, new=0, at=T + timedelta(hours=1),
                      cfg={**CFG24, "cooldown_hours": 6})
    chk("配成 6 小时就写 6 小时", e2["cooldown_until"] == "2026-12-09T17:00:00",
        str(e2["cooldown_until"]))
    chk("cooled_hours 记的是 6 不是 24", e2.get("cooled_hours") == 6,
        str(e2.get("cooled_hours")))

    print("\n== record() 顺手迁移：改成 24 后写盘前先把旧的挪对 ==")
    fresh(LEGACY)
    pools.migrate(CFG24, NOW)          # 先把 72 的挪成 24
    fresh(LEGACY)                      # 再放回未迁移状态
    pools.record("城市2", "AI产品总监", exposed=60, new=0,
                 at=datetime(2026, 12, 9, 13, 40, 0), cfg=CFG24)
    d2 = pools.load()["pools"]["城市1|AI产品经理"]["cooldown_until"]
    chk("record 写盘时已把旧条目迁到 12-10", d2 == "2026-12-10T11:44:53", str(d2))

    print("\n== 历史记录不被迁移动一个字节 ==")
    fresh({**LEGACY,
           "pools": {"城市1|历史": {"city": "城市1", "keyword": "历史", "runs": 3,
                                   "cooldown_until": "2026-12-12T00:00:00",
                                   "history": [{"at": "2026-12-08T13:00:00",
                                                "exposed": 60, "new": 0,
                                                "ratio": 0.0, "dry_streak": 1}]}}})
    pools.migrate(CFG24, NOW)
    h = pools.load()["pools"]["城市1|历史"]["history"]
    chk("history 原样保留", h == [{"at": "2026-12-08T13:00:00", "exposed": 60,
                                  "new": 0, "ratio": 0.0, "dry_streak": 1}], str(h))

    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
