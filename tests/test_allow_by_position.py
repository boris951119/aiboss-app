"""判据 113：按方向豁免——FDE 的 5 个误拦标题放行，产品方向 3 条仍拦。

背景（SPEC §73，2026-12-11）：`block_any` 里的 `全栈/应用工程师/技术负责人`
是 12-08 为**产品方向**补的（当时投了 AI 应用工程师 / AI 技术负责人 /
AI全栈工程师），但这一档全局生效，FDE 卡 12-10 才建。

12-11 13:40 那轮真机：职能闸拦 455 条，其中 27 次落在 4 个 FDE 标题上，
且这 5 条都过了 20K 薪资预筛（薪资预筛在职能预筛之前，cdp_run.py:2265-2290）。

钉住四件事：
  1. position="FDE" 时，5 条 FDE 误拦样本全部放行；
  2. position="AI产品经理" 时，12-08 那三条**仍然拦**（不能修一个洞挖一个洞）；
  3. position="" 时仍按旧两档拦（回归/单条复评口径不变）；
  4. 只跳过命中的那一个词——「FDE 人事专员」仍被「人事」拦。

    python tests/test_allow_by_position.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config_loader, tagmatch  # noqa: E402

OK = 0
FAIL = 0

RF = config_loader.profile().get("role_filter") or {}

# 12-11 13:40 那轮日志里被职能闸拦掉的原文标题（4 条「应用工程师」+1 条「全栈」）
FDE_MISKILLED = [
    "AI应用工程师 FDE 前沿部署工程师",
    "FDE / AI应用工程师",
    "AI 应用工程师（FDE 前线部署方向）",
    "（J73188）AI应用工程师（FDE 方向）",
    "AI全栈交付工程师（FDE）",
]

# 12-08 09:23-09:27 误投的三条，产品方向必须继续拦
PROD_MUST_BLOCK = ["AI 应用工程师", "AI 技术负责人", "AI全栈工程师"]


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def gate(title: str, pos: str = "") -> dict | None:
    return tagmatch.role_gate(title, RF, pos)


def main() -> int:
    print("== 0. 配置就位 ==")
    allow = RF.get("allow_by_position") or {}
    check("role_filter 有 allow_by_position", isinstance(allow, dict) and bool(allow), allow)
    check("FDE 在豁免表里", "FDE" in allow, list(allow))
    check("豁免词 = 应用工程师 + 全栈",
          [str(x) for x in (allow.get("FDE") or [])] == ["应用工程师", "全栈"],
          allow.get("FDE"))

    # block_any 三词一个都不能少（本刀只加豁免，不删词）
    ba = [str(x) for x in (RF.get("block_any") or [])]
    for w in ("全栈", "应用工程师", "技术负责人"):
        check(f"block_any 仍含「{w}」", w in ba, ba)

    print("\n== 1. position=FDE：5 条误拦样本必须全放 ==")
    for t in FDE_MISKILLED:
        g = gate(t, "FDE")
        check(f"放行：{t[:26]}", g is None, g and g["reason"])

    print("\n== 2. position=AI产品经理：12-08 那三条必须仍拦 ==")
    for t in PROD_MUST_BLOCK:
        g = gate(t, "AI产品经理")
        check(f"仍拦：{t}", g is not None, "被放行了")

    print("\n== 3. position 为空：旧两档口径不变 ==")
    for t in PROD_MUST_BLOCK[:2]:
        g = gate(t, "")
        check(f"仍拦（无 position）：{t}", g is not None, "被放行了")

    print("\n== 4. 只跳过一个词，不整条放行 ==")
    g = gate("FDE 人事专员", "FDE")
    check("「FDE 人事专员」仍被「人事」拦", g is not None and g["blocked"] == "人事",
          g)
    g = gate("FDE 财务分析师", "FDE")
    check("「FDE 财务分析师」仍被「财务」拦", g is not None, g)
    g = gate("AI应用工程师（FDE）销售", "FDE")
    check("「AI应用工程师（FDE）销售」仍被 domain_words 拦", g is not None, g)

    print("\n== 5. 豁免不外溢到别的方向 ==")
    for pos in ("AI产品经理", "AI解决方案专家", "AI产品总监", ""):
        g = gate("AI全栈交付工程师（FDE）", pos)
        check(f"position={pos or '(空)'} 时「AI全栈交付工程师（FDE）」仍拦", g is not None, "放行了")

    print("\n== 6. 放行后仍要过白名单（不是无条件放行） ==")
    g = gate("综合管理专员", "FDE")
    check("「综合管理专员」仍被 FDE 白名单拦", g is not None, g)
    check("「FDE工程师」仍放行", gate("FDE工程师", "FDE") is None, "被拦了")

    print(f"\n判据 113：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
