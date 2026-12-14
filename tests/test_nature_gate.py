#!/usr/bin/env python3
"""判据 103 + 106：`nature_gate` 的 6 词与否定优先（SPEC §69.2 / §70.1）。

为什么单独立一个测试文件：这个词表是**硬规则**（用户 2026-12-11 明确要拦
兼职/实习/讲师，同日扩到应届/校招/校园招聘），错了只有两种后果——要么漏拦让
这类岗投出去，要么误伤把正经岗挡掉。两个都不能靠「跑一轮看看」发现。

    ./.venv/bin/python tests/test_nature_gate.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tagmatch import NATURE_BLOCK_WORDS, NATURE_NEGATIONS, nature_gate  # noqa: E402

fails: list[str] = []


def check(name: str, got, want) -> None:
    ok = got == want
    print(("  PASS  " if ok else "  FAIL  ") + f"{name} = {got!r}")
    if not ok:
        fails.append(f"{name}: got {got!r}, want {want!r}")


# ① 拦样本：每条都返回非 None，且 reason 里必须含命中的那个词。
BLOCK = [
    ("兼职 FDE实战讲师", "兼职"),                       # 判据 103 存量
    ("FDE 直播营销讲师（兼职合作）", "兼职"),
    ("AI实习生（可转正）", "实习"),
    ("AI 讲师（面向企业客户）", "讲师"),
    ("【招聘】前端实习生", "实习"),
    ("应届生-售前解决方案工程师-城市1", "应届"),          # 判据 106 新增（亚信，实投过）
    ("AI产品经理【2027届校招】【47903】", "校招"),       # 判据 106 新增（公司16，实投过）
    ("27校招-产品经理", "校招"),                        # 判据 106 新增
    ("AI产品经理-2027届校园招聘", "校园招聘"),           # 判据 106 新增（公司23）
]
for title, word in BLOCK:
    r = nature_gate(title)
    ok = r is not None and word in (r.get("reason") or "")
    print(f"  {'PASS' if ok else 'FAIL'}  拦「{title[:26]}」→ {r.get('reason') if r else 'None'}")
    if not ok:
        fails.append(f"漏拦：{title}")

# ② 放行样本：FDE / 交付方向的真岗（取自 12-11 城市1 195 张全量）+ 否定写法。
PASS = [
    "FDE工程师",
    "AI 前沿部署顾问（FDE）",
    "智能体应用交付工程师（智能体 / FDE）",
    "FDE实施顾问",
    "FDE负责人(飞书/豆包)",
    "",
    # 否定写法（SPEC §70.1 的核心反例）：语义是「社招」，必须放行
    "B端AI产品经理（社招岗位，不是校招！）",   # 360 集团，20-40K，实样本
    "AI产品经理（非校招）",
    "售前工程师-社招",
]
for title in PASS:
    r = nature_gate(title)
    check(f"放行「{title[:26]}」", r, None)

# ③ 空 / None 不崩
check("None 输入", nature_gate(None), None)          # type: ignore[arg-type]
check("全空白输入", nature_gate("   "), None)

# ④ 词表锁死：有人往表里加词必须先在 SPEC 里写理由。
#    「届」「毕业生」「管培生」按 SPEC §70.3 不加（「届」会误伤「首届/第X届」，
#    「毕业生」1272 条全量 0 命中）。
check("NATURE_BLOCK_WORDS", NATURE_BLOCK_WORDS,
      ("兼职", "实习", "讲师", "应届", "校招", "校园招聘"))
check("NATURE_NEGATIONS", NATURE_NEGATIONS, ("不是校招", "非校招", "社招"))

# ⑤ 否定优先：同时含否定词与拦截词时必须放行（顺序错了这条会挂）
r_mix = nature_gate("27校招/社招均可")
print(f"  {'PASS' if r_mix is None else 'FAIL'}  否定优先「27校招/社招均可」→ "
      f"{r_mix.get('reason') if r_mix else 'None'}")
if r_mix is not None:
    fails.append("否定判断没有优先于拦截词：SPEC §70.1 要求先判 NATURE_NEGATIONS")

# ⑥ 已知边界（不是 bug，是记录在案的口径）：NFKC 只做全角/兼容归一，
#    **不做繁简转换**，所以繁体「講師」不会命中简体「讲师」。
r_tw = nature_gate("ＦＤＥ 講師（兼職）")
print(f"  {'PASS' if r_tw is None else 'FAIL'}  繁体「講師（兼職）」不命中（已知边界）→ "
      f"{r_tw.get('reason') if r_tw else 'None'}")
if r_tw is not None:
    fails.append("繁体不该命中：与 SPEC §69 的简体口径不一致")

# ⑦ 归一必须生效：全角字母不影响判断
check("全角字母与半角一致", nature_gate("ＦＤＥ工程师"), nature_gate("FDE工程师"))

print()
if fails:
    print(f"判据 103/106 未通过：{len(fails)} 条失败")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("判据 103/106 通过")
