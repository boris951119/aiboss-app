#!/usr/bin/env python3
"""判据 117 + 118：`city_bands` 的解析与逐城天花板（SPEC §75.1）。

为什么单独立一个文件：这一刀把「三个地方都能设薪资、高的那个赢」改成
「岗位 × 城市一层」，最怕的不是报错，而是**静默算错**——
  * 空 band 被当成「0K 地板」→ 整座城市被砍光；
  * 上限还取全局一个数 → 同一条岗在城市1跳、在城市2不跳，没人看得出来。
两个都只有断言能抓住，跑一轮看不出来。

    ./.venv/bin/python tests/test_city_bands.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import goal  # noqa: E402
from src.tagmatch import salary_skip  # noqa: E402

fails: list[str] = []


def check(name: str, got, want) -> None:
    ok = got == want
    print(("  PASS  " if ok else "  FAIL  ") + f"{name} = {got!r}")
    if not ok:
        fails.append(f"{name}: got {got!r}, want {want!r}")


print("判据 117｜bands_of 的解析")

# ① 正常两城
b = goal.bands_of({"city_bands": {"城市2": {"min": 13, "max": 45},
                                  "城市1": {"min": 18, "max": 45}}})
check("① enabled", b["enabled"], True)
check("① by_city", b["by_city"], {"城市2": 13.0, "城市1": 18.0})
check("① cap_by_city", b["cap_by_city"], {"城市2": 45.0, "城市1": 45.0})
check("① min", b["min"], 13.0)
check("① max", b["max"], 45.0)

# ② 只给上限
b = goal.bands_of({"city_bands": {"城市1": {"max": 50}}})
check("② enabled", b["enabled"], True)
check("② by_city 空", b["by_city"], {})
check("② cap_by_city", b["cap_by_city"], {"城市1": 50.0})

# ③ 一座城空 band —— 用户留空的状态
b = goal.bands_of({"city_bands": {"城市2": {}}})
check("③ enabled=False（不筛薪资）", b["enabled"], False)
check("③ by_city", b["by_city"], {})

# ④ 完全没有 city_bands
b = goal.bands_of({"city_bands": {}})
check("④ enabled", b["enabled"], False)
check("④ cities_of", goal.cities_of({"city_bands": {}}), [])

# ⑤ 老数据（只有 salary_min/cities）不许抛异常、不许自己有值
old = {"name": "AI产品经理", "cities": ["城市1", "城市2"], "salary_min": 20,
       "city_salary_min": {}, "source": "user"}
b = goal.bands_of(old)
check("⑤ 老数据 enabled=False", b["enabled"], False)
check("⑤ 老数据 cities_of", goal.cities_of(old), [])

# ⑥ 清洗：单值 / 列表 / 反序 / 越界
check("⑥ 单值 → min", goal._clean_band(13), {"min": 13})
check("⑥ 列表 → min/max", goal._clean_band([13, 45]), {"min": 13, "max": 45})
check("⑥ 反序自动换", goal._clean_band({"min": 45, "max": 13}),
      {"min": 13, "max": 45})
check("⑥ 钳位到 1..500（_clean_int 的既有口径）",
      goal._clean_band({"min": 0, "max": 999}), {"min": 1, "max": 500})
check("⑥ 垃圾 → 空", goal._clean_band("面议"), {})

# ⑦ 卡清洗（_clean_position）：老字段转城市、不补薪资
c = goal._clean_position(old, {"cities": ["城市1", "城市2"]})
check("⑦ 老 cities → bands 键", list(c["city_bands"].keys()), ["城市1", "城市2"])
check("⑦ 范围留空（不猜）", c["city_bands"], {"城市1": {}, "城市2": {}})
check("⑦ 不带旧键", sorted(k for k in c if k in
                            ("cities", "salary_min", "city_salary_min")), [])

print("\n判据 118｜判定层按城市取天花板")

band = {"enabled": True,
        "by_city": {"城市2": 13.0, "城市1": 18.0},
        "cap_by_city": {"城市2": 25.0, "城市1": 45.0},
        "min": 13.0, "max": 45.0}


def sk(title: str, salary: str, city: str) -> dict | None:
    return salary_skip({"title": title, "salary": salary, "loc": city}, band)


r = sk("产品经理", "8-12K", "城市2")
check("① 城市2 8-12K 跳（上限 12 < 13）", bool(r), True)
check("① 原因含城市2底线 13", "城市2底线 13K" in (r or {}).get("reason", ""), True)

check("② 城市2 16-25K 放", sk("产品经理", "16-25K", "城市2"), None)
check("③ 城市2 30-50K 跳（下限 30 > 城市2上限 25）", bool(sk("产品经理", "30-50K", "城市2")), True)
check("④ 城市1 15-17K 跳（上限 17 < 18）", bool(sk("产品经理", "15-17K", "城市1")), True)
check("⑤ 城市1 19-30K 放（19 ≤ 城市1上限 45）", sk("产品经理", "19-30K", "城市1"), None)

# ⑥ 本判据核心：同一条岗（30-50K）在城市2跳、在城市1放 → 上限是逐城的，不是全局一个数
r_tj = sk("产品经理", "30-50K", "城市2")
r_bj = sk("产品经理", "30-50K", "城市1")
check("⑥ 城市2 30-50K 被跳（30 > 25）", bool(r_tj), True)
check("⑥ 城市1 30-50K 放行（30 < 45）", r_bj, None)
if r_tj:
    print("      城市2的那条理由:", r_tj["reason"])

# ⑦ 回归路径：band 只有全局 max，没有 cap_by_city
legacy = {"enabled": True, "by_city": {"城市1": 20.0}, "max": 45.0}
check("⑦ 只有全局 max 时仍按它判", bool(salary_skip(
    {"title": "x", "salary": "50-70K", "loc": "城市1"}, legacy)), True)

# ⑧ 空 band 不筛：8-9K 的岗也放
empty = goal.bands_of({"city_bands": {"城市2": {}}})
check("⑧ 空 band 全放行", salary_skip(
    {"title": "x", "salary": "8-9K", "loc": "城市2"}, empty), None)

print()
if fails:
    print(f"失败 {len(fails)} 项：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("全部通过")
