"""判据 43：薪资上限要按「天花板」判，不能只看下限。

问题（2026-12-08 用户提出）：原来上限只判「岗位薪资下限 > 45K」，
于是 45-75K 和 50-70K 只差 5K 却一个投一个跳——决定性的差别只是下限
有没有压在那条线上，测的是边界噪音，不是判断力。
当日 37 条实测：天花板 ≥60K 的 6 条里 4 条被放行，其中
「45-75K 创业项目产品负责人」真投出去了。

现在的口径（三条判据，两端都用）：
  城市底线   看天花板：够不到城市水位 → 跳
  定位上限   看天花板：> max × cap_ratio（默认 1.5）→ 跳
  定位上限   看下限  ：起步就超过 max → 跳

    python tests/test_salary_cap.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config_loader, goal, tagmatch  # noqa: E402

OK = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


BAND = {"enabled": True, "min": 15.0, "max": 45.0, "cap_ratio": 1.5,
        "by_city": {"城市2": 15.0, "城市1": 20.0}}


def skip(salary: str, city: str = "城市1", band: dict | None = None) -> dict | None:
    return tagmatch.salary_skip({"salary": salary, "city": city},
                                BAND if band is None else band)


def main() -> int:
    print("== 新口径：天花板不再整条跳，只看下限（SPEC §62.0，2026-12-10）==")
    # 这批正是 14:38 那轮被天花板砍掉、下限却在 45K 范围内的岗位。
    for salary in ("40-70K", "45-75K·15薪", "40-70K·14薪", "45-70K·15薪"):
        r = skip(salary)
        check(f"{salary} 放行（下限 ≤45）", r is None, str(r))
        if salary == "45-75K·15薪":
            check("  └ 旧契约里这条是被砍的（75 > 67.5），现在放行",
                  r is None, str(r))

    print("== 下限越过上限的仍然跳 ==")
    for salary in ("50-70K·13薪", "65-95K·17薪", "70-90K"):
        r = skip(salary)
        check(f"{salary} 跳过（下限 >45）", r is not None, str(r))
        if r:
            check("  └ 理由说的是下限，不再提天花板",
                  "下限" in r["reason"] and "天花板" not in r["reason"], r["reason"])

    print("== 中段保留（天花板没超）==")
    for salary in ("30-60K·15薪", "30-60K", "40-60K", "30-55K", "30-50K",
                   "25-45K·13薪", "20-40K·14薪", "40-50K·14薪"):
        r = skip(salary)
        check(f"{salary} 放行", r is None, str(r))

    print("== 下限已超上限：不用等天花板 ==")
    r = skip("50-60K")
    check("50-60K 跳过（下限 50 > 45）", r is not None, str(r))
    check("  └ 理由写下限", r and "下限" in r["reason"], r and r["reason"])

    print("== 城市底线没被改动 ==")
    check("9-14K 城市1 跳（天花板 14 < 20）", skip("9-14K") is not None)
    check("15-20K 城市1 放（天花板 20 = 20）", skip("15-20K") is None)
    check("7-12K 城市2 跳（天花板 12 < 15）", skip("7-12K", "城市2") is not None)
    check("12-24K 城市2 放", skip("12-24K", "城市2") is None)

    print("== cap_ratio 不再参与判定（字段保留，改它不影响结果）==")
    for ratio in (2.0, 1.5, 1.2):
        b = {**BAND, "cap_ratio": ratio}
        check(f"ratio={ratio} 时 40-70K 都放行", skip("40-70K", band=b) is None)
        check(f"ratio={ratio} 时 50-70K 都跳", skip("50-70K", band=b) is not None)
    no_ratio = {k: v for k, v in BAND.items() if k != "cap_ratio"}
    check("没有 cap_ratio 也放 45-75K（旧契约是拦）",
          skip("45-75K", band=no_ratio) is None)
    check("没有 cap_ratio 也放 30-60K", skip("30-60K", band=no_ratio) is None)

    print("== 关掉开关、解析不出薪资 ==")
    check("enabled=false 全放", skip("65-95K", band={**BAND, "enabled": False}) is None)
    check("「面议」放行", skip("面议") is None)
    check("「20-30万/年」不参与", skip("20-30万/年") is None)

    print("== 上限只有一个来源：岗位卡的 city_bands（SPEC §75） ==")
    b = goal.bands_of({"city_bands": {"城市1": {"min": 18, "max": 45},
                                      "城市2": {"min": 13, "max": 25}}})
    check("cap_by_city 逐城给", b["cap_by_city"],
          {"城市1": 45.0, "城市2": 25.0})
    check("空范围的城不设上限（enabled=False）",
          goal.bands_of({"city_bands": {"城市1": {}}})["enabled"] is False)
    check("目标卡不再有 salary_override（四层口径已退休）",
          not hasattr(goal, "salary_override"))

    print(f"\n判据 43：{OK}/{OK + FAIL} 通过")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
