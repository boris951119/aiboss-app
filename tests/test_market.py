"""判据 25：市场折算（SPEC 18）。

纯函数测试：不连浏览器、不调模型。真实数字在 PLAN 12.16。

必须成立的契约：
1. 就业面按「能过薪资门的比例」算，不是岗位总数；
2. 收入看**区间高位**的中位数，元/天与年薪不进月薪统计，记 `unknown`；
3. 解析不出来的**不准当达标**（既不当 0 也不当 1）；
4. 同一个 jobid 只算一次；
5. 排序不做加权求和：就业面、收入、两者兼顾分三个视图。

    python tests/test_market.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import market  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def card(title: str, salary: str, jobid: str = "") -> dict:
    return {"title": title, "salary": salary, "company": "某公司",
            "jobid": jobid or f"J-{title}", "loc": "城市1·朝阳"}


def main() -> int:
    print("判据 25-1｜元/天、年薪不进月薪统计")
    cards = [card("A", "30-60K"), card("B", "150-300元/天"),
             card("C", "20-30万/年"), card("D", "面议")]
    st = market.stats_for(cards, floor=15, cap=45)
    chk("4 张都算岗位数", st["n"] == 4, str(st))
    chk("只有 1 张能解析成月薪", st["parsed"] == 1, str(st))
    chk("3 张记 unknown", st["unknown"] == 3, str(st))
    chk("unknown 不进达标", st["ok"] == 1, str(st))
    chk("过门率分母是可解析的", st["ok_ratio"] == 1.0, str(st))
    chk("高位中位只由可解析的算", st["p50_high"] == 60, str(st))

    print("\n判据 25-2｜三条门：低于地板 / 超上限 / 达标")
    cards = [card("低", "8-11K"), card("中", "20-30K"), card("高", "50-80K")]
    st = market.stats_for(cards, floor=15, cap=45)
    chk("8-11K 判低于地板（看上限 11 < 15）", st["under_floor"] == 1, str(st))
    chk("50-80K 判超上限（看下限 50 > 45）", st["over_cap"] == 1, str(st))
    chk("只有 20-30K 达标", st["ok"] == 1, str(st))
    chk("过门率 1/3", st["ok_ratio"] == 0.333 or st["ok_ratio"] == 0.334, str(st))
    chk("中位仍按全部可解析的算（不被门过滤掉）", st["p50_high"] == 30, str(st))

    print("\n判据 25-3｜同一 jobid 只算一次")
    dup = [card("A", "20-30K", "J1"), card("A 重复", "20-30K", "J1"),
           card("B", "25-35K", "J2")]
    st = market.stats_for(dup, floor=15, cap=45)
    chk("n=2", st["n"] == 2, str(st))
    chk("ok=2", st["ok"] == 2, str(st))

    print("\n判据 25-4｜没有地板就不拦（只看收入）")
    st = market.stats_for([card("低", "8-11K")], floor=None, cap=None)
    chk("floor=None 时 8-11K 也算达标", st["ok"] == 1, str(st))
    chk("没有地板时 under_floor=0", st["under_floor"] == 0, str(st))

    print("\n判据 25-5｜按方向汇总 + 三个排序视图")
    dump = {"ts": "t", "rows": [
        {"position": "甲", "keyword": "甲", "city": "城市1",
         "cards": [card(f"甲{i}", "30-40K", f"J-A{i}") for i in range(4)]},
        {"position": "甲", "keyword": "甲", "city": "城市2",
         "cards": [card(f"甲T{i}", "8-11K", f"J-AT{i}") for i in range(2)]},
        {"position": "乙", "keyword": "乙", "city": "城市1",
         "cards": [card(f"乙{i}", "55-75K", f"J-B{i}") for i in range(4)]},
    ]}
    m = market.build(dump, {"甲": {"城市1": 20, "城市2": 15}, "乙": {"城市1": 20}}, cap=45)
    jia = m["positions"]["甲"]
    chk("甲的岗位数是两城之和", jia["n"] == 6, str(jia))
    chk("甲只有城市1那 4 个达标（城市2 8-11K 全低）", jia["ok"] == 4, str(jia))
    chk("甲最佳城市是城市1", jia["best_city"] == "城市1", str(jia))
    yi = m["positions"]["乙"]
    chk("乙全部超上限（55 起 > 45）", yi["ok"] == 0, str(yi))

    r = market.ranking(m, min_ok=0.5)
    chk("最好就业是甲", r["employable"][0]["position"] == "甲", str(r["employable"]))
    chk("收入最高是乙", r["income"][0]["position"] == "乙", str(r["income"]))
    chk("两者兼顾只剩甲（乙过门率 0）",
        [x["position"] for x in r["recommended"]] == ["甲"], str(r["recommended"]))
    chk("一句话能说清", market.brief(m).startswith("甲"), market.brief(m))

    print(f"\n{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
