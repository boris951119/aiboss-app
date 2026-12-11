"""判据 69：`##` 和 `【】` 写的「加分项」必须认出来（SPEC §56）。

现场（2026-12-09 21:38:47）：中数睿智「Ai售前解决方案专家（石油）」被判
「核心技能缺失：TensorFlow」。而原文是：

    任职要求
    1、学历专业：本科及以上…
    5、掌握 AI 技术在石油石化场景的应用…
    ## 加分项
    1、熟悉 TensorFlow/PyTorch 等 AI 框架，了解行业大模型微调、RAG、智能体等技术优先；

TensorFlow 明明白白写在 `## 加分项` 下面、还带「优先」二字，却进了必备项。

根因：`BONUS_HEADER_RX` 行首只允许 `[ \\t]*`，认不出 Markdown 的 `## `。
同日第二种漏法：上海思芮那条写的是 `【加分项】`（全角方括号），同样认不出。

**只放宽行首装饰，不放宽词表** ——「我们希望」「以下条件必须满足」
「优先考虑长期稳定」这些都不许被当成加分标题，否则真门槛会被放成加分项。

运行：`.venv/bin/python tests/test_bonus_header.py`
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.tags import (  # noqa: E402
    BONUS_HEADER_RX, BONUS_INLINE_RX, MUST_HEADER_RX, _split_req_blocks,
)

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


# 中数睿智那条的真实原文（节选，保留 `## 加分项` 这个关键写法）
BODY_SHUJU = (
    "任职要求\n"
    "1、学历专业：本科及以上，电气工程 / 电力系统 / 计算机 / AI 等相关专业；\n"
    "2、5 年以上油气行业工作经验，熟悉油气上游勘探开发生产；\n"
    "5、掌握 AI 技术在石油石化场景的应用（时序预测、智能解释、故障诊断等）。\n"
    "## 加分项\n"
    "1、熟悉 TensorFlow/PyTorch 等 AI 框架，了解行业大模型微调、RAG、智能体等技术优先；\n"
    "2、能深度解读客户需求并向非技术决策者清晰传递 AI 方案价值；\n"
    "3、有三桶油相关工作经验者优先。\n"
)

# 上海思芮那条的写法：全角方括号
BODY_SIRUI = (
    "职位要求\n"
    "- 学历经验：本科及以上学历，计算机、软件工程等相关专业；\n"
    "- 3 年以上交付或实施经验，能独立完成部署。\n"
    "【加分项】\n"
    "- 熟悉 Kubernetes，有容器化交付经验优先；\n"
    "- 有金融行业项目经验优先。\n"
)

# 对照组：裸文本「加分项」，改动前就该认（月之暗面那条的写法）
BODY_MOON = (
    "我们希望你不仅是一名写 PRD 的产品经理，更是一位 AI 产品思考者。\n"
    "加分项\n"
    "有 AI 产品经验（ChatGPT、Claude、Cursor 等）；\n"
    "有大模型应用落地经验优先。\n"
)

# 反例：普通 JD，一个加分标题都没有
BODY_PLAIN = (
    "1、本科及以上学历，计算机相关专业；\n"
    "2、五年以上产品经验；\n"
    "3、熟悉 Python。\n"
)


def kinds(text: str) -> list[tuple[str, str]]:
    return _split_req_blocks(text)


def main() -> int:
    logging.disable(logging.CRITICAL)

    print("== 加分标题：三种写法都要认 ==")
    for s in ("加分项", "## 加分项", "### 加分条件：", "#### 优先条件",
              "【加分项】", "【加分项】：以下优先", "[加分项]",
              "1、加分项", "## 1、加分项", "加分条件：", "以下条件优先",
              "bonus points", "**加分项**"):
        chk(f"认：{s!r}", bool(BONUS_HEADER_RX.match(s)))

    print("\n== 反例：这些不许被当成加分标题 ==")
    for s in ("## 任职要求", "我们希望", "以下条件必须满足", "优先考虑长期稳定",
              "加分", "任职要求", "## 岗位职责", "必须熟悉 Python"):
        chk(f"不认：{s!r}", not BONUS_HEADER_RX.match(s))

    print("\n== 必备段小标题也要认 `##` / `【】` ==")
    for s, want in (("## 任职要求", True), ("【任职要求】", True),
                    ("任职要求", True), ("### 任职资格：", True),
                    ("## 加分项", False), ("我们希望", False)):
        chk(f"MUST_HEADER {s!r} -> {want}", bool(MUST_HEADER_RX.match(s)) is want)

    print("\n== 中数睿智：TensorFlow 必须落在 nice 块 ==")
    blocks = kinds(BODY_SHUJU)
    chk("切出 2 块", len(blocks) == 2, str([(k, t[:12]) for k, t in blocks]))
    if len(blocks) == 2:
        chk("第 1 块是 must", blocks[0][0] == "must", blocks[0][0])
        chk("第 2 块是 nice", blocks[1][0] == "nice", blocks[1][0])
        chk("TensorFlow 只在 nice 块",
            "TensorFlow" in blocks[1][1] and "TensorFlow" not in blocks[0][1])
        chk("must 块里没有加分项的内容",
            "三桶油" not in blocks[0][1] and "RAG" not in blocks[0][1])

    print("\n== 上海思芮：`【加分项】` 同样要切出来 ==")
    b2 = kinds(BODY_SIRUI)
    chk("切出 2 块", len(b2) == 2, str([(k, t[:12]) for k, t in b2]))
    if len(b2) == 2:
        chk("第 2 块是 nice", b2[1][0] == "nice", b2[1][0])
        chk("Kubernetes 只在 nice 块",
            "Kubernetes" in b2[1][1] and "Kubernetes" not in b2[0][1])

    print("\n== 对照组：裸文本「加分项」改动前后行为一致 ==")
    b3 = kinds(BODY_MOON)
    chk("切出 2 块", len(b3) == 2, str([(k, t[:10]) for k, t in b3]))
    if len(b3) == 2:
        chk("第 1 块 must 含『不只一名写 PRD』", "PRD" in b3[0][1])
        chk("第 2 块 nice 含『AI 产品经验』", "AI 产品经验" in b3[1][1])

    print("\n== 反例：没有加分标题的 JD 必须仍是单块 must ==")
    b4 = kinds(BODY_PLAIN)
    chk("只有 1 块", len(b4) == 1, str([(k, t[:12]) for k, t in b4]))
    chk("且是 must", b4 and b4[0][0] == "must", b4[0][0] if b4 else "")

    print("\n== 加分项之后又出现必备标题：要切回 must ==")
    body = ("任职要求\n1、本科及以上；\n## 加分项\n1、会 Go 优先；\n"
            "## 任职要求\n2、必须五年经验；\n")
    b5 = kinds(body)
    chk("切出 3 块（must/nice/must）",
        [k for k, _ in b5] == ["must", "nice", "must"], str([k for k, _ in b5]))

    print("\n== 压成一行的 JD：行内切分不许被改坏 ==")
    one = "岗位职责：写方案。任职要求：1、本科；2、五年经验。加分项：熟悉 RAG 优先。"
    chk("BONUS_INLINE_RX 仍能认「加分项：」", bool(BONUS_INLINE_RX.search(one)))
    b6 = kinds(one)
    chk("压成一行也能切出 nice", any(k == "nice" for k, _ in b6),
        str([(k, t[:12]) for k, t in b6]))

    logging.disable(logging.NOTSET)
    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
