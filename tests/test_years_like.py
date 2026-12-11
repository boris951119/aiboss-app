"""判据 87/88：纯元信息标签必须认出来，领域标签一条都不许放宽（SPEC §36.3.1）。

2026-12-10 全量实测（1273 行投递记录 / 1108 唯一岗位）：`_YEARS_TAG_RX` 用的是
`{0,2}` 盲枚举，词表里没有「经理」也没有「N年」前缀，于是

    产品经理经验 / 产品经理工作经验 / 5年产品经验 / 解决方案经验

四条纯元信息标签全判 `False`——同句 fact 已经满足（「3年+ 产品经理…经验」配上
「年限 8 年」），却因为认不出标签，这条 must 照样计入缺失。13 条卡因此挂着假缺失，
其中 9 条本该记「必备条件全部具备」被写成「1 项待沟通」。

**但不能反过来放宽成「任意 XX 经验」**：同一批数据里有 39 条 `XX经验` 是含领域词的
真门槛（化工贸易、油气上游、x86 开发、智慧交管…）。放宽了就是 §36.3 那个错误的
翻版：年限够 ≠ 做过这个行业。

    python tests/test_years_like.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.tagmatch import _years_like  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


# 13 条假缺失的真实标签（产品经理经验 7 / 产品经理工作经验 4 / 5年产品经验 / 解决方案经验）
POSITIVE = [
    "产品经理经验",
    "产品经理工作经验",
    "5年产品经验",
    "解决方案经验",
    # 基线：改动前就必须是 True，不许回退
    "产品经验",
    "AI产品经验",
    "相关经验",
    "年限",
    "years",
    # 组合形态（判据 87 要求 3 段也能认）
    "AI产品经理经验",
    "3年以上产品经理经验",
    "项目管理经验",
]

# 同批数据里的领域标签，一条都不许变 True
NEGATIVE = [
    "化工贸易业务经验",
    "油气上游行业经验",
    "x86服务器开发经验",
    "智慧交管、安防视频监控或AI视觉类产品从0到1的落地经验",
    "旅游行业经验",
    "招聘经验",
    "电气产品经验",
    "公检法经验",
    "数字人/AIGC/内容类产品ToB经验",
    "互联网产品商业化经验",
    "企业级知识库建设经验",
    "移动端产品经验",
    "营销项目经验",
    "BI系统经验",
    "WorkBuddy使用经验",
]

# 刻意不收的词：加了就让豁免越界（SPEC 36.3.1「刻意不收」）
OUT_OF_SCOPE = ["运营经验", "设计经验", "数据经验", "平台经验", "大模型经验", "智能体经验"]


def main() -> int:
    print("— 判据 87 ①：13 条纯元信息标签必须全部认出")
    for t in POSITIVE:
        chk(f"认出 {t}", _years_like(t), f"期望 True，实际 False（长度 {len(t)}）")

    print("— 判据 87 ②：领域标签一条都不许放宽")
    for t in NEGATIVE:
        chk(f"守住 {t[:18]}", not _years_like(t), "期望 False，实际 True——豁免范围超出判据 87")

    print("— 判据 87 ③：刻意不收的词保持 False")
    for t in OUT_OF_SCOPE:
        chk(f"仍不收 {t}", not _years_like(t), "期望 False，实际 True——SPEC 36.3.1 写死不收")

    print("— 长度闸：超过 10 字符的标签不参与豁免")
    chk("11 字符的元信息标签仍 False", not _years_like("产品经理工作经验啊"),
        "长度限制被绕过")

    print("— 非经验类标签不误判")
    for t in ["产品经理", "经理", "工作", "任职要求", ""]:
        chk(f"不认 {t or '（空）'}", not _years_like(t), "非「经验/年限」标签不该 True")

    print(f"\n{OK} ok / {FAIL} FAIL")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
