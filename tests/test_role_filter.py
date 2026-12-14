"""判据 40：职能闸——标题写明是架构师/销售/运营/综合管理的岗位不进投递。

纯函数测试，不调模型。钉住三件事：
  1. 12-07 真投里那 17 个非产品岗必须被拦（其中 10 个是架构师）；
  2. 真正的 AI 产品岗一个都不能被误拦；
  3. 只看标题，不看正文（JD 里写「与架构师协作」不算职能）。

    python tests/test_role_filter.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config_loader, tagmatch  # noqa: E402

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


def main() -> int:
    cfg = config_loader.profile().get("role_filter") or {}
    check("配置里有 role_filter.block_any", bool(cfg.get("block_any")), str(cfg))
    check("配置里有 role_filter.block_unless_product",
          bool(cfg.get("block_unless_product")), str(cfg))

    print("\n== 必须被拦（12-07 真投实际投出去的非产品岗）==")
    bad = [
        ("资深架构师", "架构师"),
        ("高级java架构师", "架构师"),
        ("技术经理（架构师）", "架构师"),
        ("方案架构师（base城市1）", "架构师"),
        ("资产架构师", "架构师"),
        ("AI技术架构师-杭州/城市1", "架构师"),
        ("AI解决方案架构师（大模型/MaaS方向）", "架构师"),
        ("机器人系统架构师（ROS2 专家/全栈）", "架构师"),
        ("综合管理部经理", "综合管理"),
        ("AI 行业销售负责人（半导体 / 生命科学）", "销售"),
        ("行业解决方案销售经理-AI4Science", "销售"),
        ("AI运营负责人", "运营"),
        ("市场渠道总负责人（AI硬件方向）", "渠道"),
        # 23:50 这一轮从「智能体平台产品经理」搜出来的两个，都不含职能词：
        ("副总裁/副总经理/VP", "副总裁"),
        ("研发经理", "研发经理"),
        ("咨询负责人（AI大数据方向）", "咨询"),
    ]
    for title, want in bad:
        got = tagmatch.role_hit(title, cfg)
        check(f"{title[:24]} → {want}", got == want, f"实际 {got or '（放行）'}")

    print("\n== 必须放行（简历对口的产品岗）==")
    good = [
        "智能体产品经理", "AI Agent 产品经理", "AI Agent产品经理 - 智能体交互与体验方向",
        "大模型应用产品经理（企业智能体）", "资深AI产品经理（企业智能体/本体建模）",
        "智能体AI产品经理（To B）", "信息化产品经理（AI产品应用方向）",
        "产品经理（Physical Agent 具身智能体）", "AI产品线负责人",
        "产品经理（工业智能体）", "AI产品经理-智能体平台(自研，急聘)",
        "智能体高级产品经理", "AI 智能体平台产品经理", "产品经理",
        # 标题里有职能词但确实是产品岗：职能词说的是业务域，不是岗位本身
        "运营平台产品经理", "运营中台产品经理", "销售中台产品经理",
        "AI负责人", "Agent开发工程师", "多模态大模型-项目经理",
    ]
    for title in good:
        got = tagmatch.role_hit(title, cfg)
        check(f"{title[:26]} 放行", got == "", f"被拦成 {got}")

    print("\n== 「运营」只在标题没写「产品」时才拦 ==")
    check("运营平台产品经理 放行", tagmatch.role_hit("运营平台产品经理", cfg) == "",
          tagmatch.role_hit("运营平台产品经理", cfg))
    check("AI运营负责人 拦", tagmatch.role_hit("AI运营负责人", cfg) == "运营",
          tagmatch.role_hit("AI运营负责人", cfg))
    check("架构师即使带「产品」也拦（用户口径）",
          tagmatch.role_hit("产品架构师", cfg) == "架构师",
          tagmatch.role_hit("产品架构师", cfg))

    print("\n== 只看标题，不看正文 ==")
    fake = {"title": "智能体产品经理",
            "body": "与架构师协作定义技术方案；配合销售团队完成客户交付；支持运营团队做增长。",
            "reqs": []}
    check("正文提到架构师/销售/运营不影响", tagmatch.role_hit(fake["title"], cfg) == "", fake["title"])

    print("\n== 空标题不炸 ==")
    check("空标题返回空串", tagmatch.role_hit("", cfg) == "")
    check("None 标题返回空串", tagmatch.role_hit(None, cfg) == "")

    print(f"\n判据 40：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
