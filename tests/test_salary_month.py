"""判据 64：日薪/年薪折月再判，不许「解析不出就放行」（SPEC 53）。

现场（2026-12-09 11:24）：真投出去一条「FDE（前线部署工程师）实习生 ·
180-220元/天 · 公司17」，证据里 `salary_floor: 20`（城市1 20K）、
`reason: 必备条件全部具备`——薪资闸一步都没走。

根因：`_SALARY_RX` 只认 `K/千`，「元/天」「万/年」解析成 None；而
`salary_skip` 三道判断全带 `is not None` 守卫 → 解析不出 = 直接放行。
197 条真投成记录里这种日薪岗有 8 条（4%），折月只值 3.3-6.6K。

现在的口径（SPEC 53）：
  · 判定层用 `salary_month()`，把日薪 ×21.75、年薪 ×10/12 折成 K/月；
  · 统计层仍用 `salary_low/high`（日薪/年薪保持 unknown，别拉垮中位数）；
  · 面议仍放行（信息不足，不猜）。

    python tests/test_salary_month.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import tagmatch  # noqa: E402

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


def month(salary: str) -> tuple:
    return tagmatch.salary_month(salary)


def main() -> int:
    print("== 折算：日薪 ==")
    low, high, basis = month("180-220元/天")
    check("180-220元/天 下限折 3.92K", abs(low - 3.92) < 0.01, str(low))
    check("180-220元/天 上限折 4.79K", abs(high - 4.79) < 0.01, str(high))
    check("basis 标「日薪折月」", basis == "日薪折月", basis)

    low, high, basis = month("200元/天")
    check("单值 200元/天 也能解析", low == 4.35 and high == 4.35, f"{low},{high}")
    check("单值也标「日薪折月」", basis == "日薪折月", basis)

    low, high, _ = month("150-300元/天")
    # 300 × 21.75 / 1000 = 6.525，二进制表示下 round 到 6.52 或 6.53 都可
    check("150-300元/天 → 3.26 / 6.53", abs(low - 3.26) < 0.01
          and abs(high - 6.525) < 0.01, f"{low},{high}")

    print("\n== 折算：年薪 ==")
    low, high, basis = month("20-30万/年")
    check("20-30万/年 → 16.67 / 25.0", abs(low - 16.67) < 0.01
          and abs(high - 25.0) < 0.01, f"{low},{high}")
    check("basis 标「年薪折月」", basis == "年薪折月", basis)

    print("\n== K 口径不许被污染 ==")
    for s, want in [("20-35K", (20.0, 35.0)),
                    ("30-60K·14薪", (30.0, 60.0)),   # 不乘 14 薪
                    ("25-45K·13薪", (25.0, 45.0))]:
        low, high, basis = month(s)
        check(f"{s} → {want[0]:g}/{want[1]:g}", (low, high) == want, f"{low},{high}")
        check(f"{s} 不标折算口径", basis == "", basis)

    low, high, basis = month("面议")
    check("面议 → (None, None, '')", (low, high, basis) == (None, None, ""),
          f"{low},{high},{basis}")

    print("\n== 判定层：日薪岗必须拦 ==")
    for s, city in [("180-220元/天", "城市1"), ("150-200元/天", "城市1"),
                    ("200-250元/天", "城市1"), ("200-250元/天", "城市2")]:
        r = skip(s, city)
        check(f"{s} @{city} 跳过", r is not None, str(r))
        if r:
            check(f"{s} 理由带原文", s in r["reason"], r["reason"])
            check(f"{s} 理由写明折算", "日薪折月" in r["reason"], r["reason"])

    r = skip("180-220元/天", "城市1")
    check("理由含「够不到城市1底线」", r and "够不到城市1底线" in r["reason"],
          str(r))

    print("\n== 不误杀 ==")
    check("800-1200元/天 城市1放行（折 17.4-26.1K）", skip("800-1200元/天") is None,
          str(skip("800-1200元/天")))
    check("20-30万/年 城市1放行（折 16.7-25K）", skip("20-30万/年") is None,
          str(skip("20-30万/年")))
    check("面议 放行（信息不足不猜）", skip("面议") is None, str(skip("面议")))
    check("30-60K·14薪 仍放行（中段不误杀）", skip("30-60K·14薪") is None,
          str(skip("30-60K·14薪")))

    print("\n== 历史 8 条日薪真投记录重判 ==")
    import re
    day_rx = re.compile(r"元\s*/?\s*[天日]")
    n = skipped = 0
    for f in sorted((ROOT / "data" / "visual" / "report").glob("visual_*.jsonl")):
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("set") != "live" or d.get("dry"):
                continue
            if not (d.get("decision") == "apply" and d.get("greeted")):
                continue
            s = str(d.get("salary") or "")
            if not day_rx.search(s):
                continue
            n += 1
            if skip(s, str(d.get("city") or "城市1")) is not None:
                skipped += 1
    check(f"历史日薪记录 {n} 条全部拦下", n > 0 and skipped == n,
          f"{skipped}/{n}")

    print("\n== 统计层口径不变 ==")
    check("salary_low 仍不认日薪（统计层标 unknown）",
          tagmatch.salary_low("180-220元/天") is None,
          str(tagmatch.salary_low("180-220元/天")))
    check("salary_high 仍不认年薪", tagmatch.salary_high("20-30万/年") is None,
          str(tagmatch.salary_high("20-30万/年")))
    check("salary_low 对 K 口径照旧", tagmatch.salary_low("20-35K") == 20.0,
          str(tagmatch.salary_low("20-35K")))

    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
