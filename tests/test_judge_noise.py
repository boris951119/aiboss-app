"""判据 45：缺失计数被两类噪音虚高——标题自抽、同句重复。

2026-12-08 复盘 55 条判定时发现：`AI产品线-C端用户产品负责人`（40-50K·14薪）
被判「缺 3 项待沟通」，其中
  1. tag=`AI线-C端用户` —— 这条"要求"的原文就是岗位标题本身；
  2. tag=`产品经验`    —— 与同句的 `years`（满足：8 年 ≥ 3 年）抽自同一句话。
两笔都是假的，缺 3 项刚好卡在 MISS_LIMIT 上，一条好岗差点被拦。

同时 `AI资产设计负责人`（15-25K）缺的是美术专业 + 游戏影视美术经验 +
Midjourney/SD/ComfyUI —— 真门槛，`_CONCRETE_TOOL_RX` 里却没有 AI 绘图工具，
于是"深度使用 Midjourney"被当成"聊一下就行"，投出去了。

纯函数测试，不调模型（embed 打桩成固定向量）。

    python tests/test_judge_noise.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import llm_client, tagmatch  # noqa: E402

OK = 0
FAIL = 0

BAND = {"by_city": {}, "min": 0}

# 简历：8 年 AI 产品，两条可命中的经验标签。index 里的向量与 embed 打桩一致。
RESUME = {"degree": "本科", "years": 8, "headline": "AI 产品经理",
          "tags": [{"name": "多智能体产品", "kind": "experience",
                    "evidence": "主导智能体产品设计与落地"},
                   {"name": "产品规划", "kind": "experience",
                    "evidence": "负责产品规划、需求分析"}]}

# 打桩：按文本内容决定向量，命中的标签落 [1.0, 0.0]，其余落 [0.0, 1.0]。
# 不能用"全都返回同一个向量"——那样 cos 恒为 1，每条要求都算命中，
# 测试就分不出"能拦住"和"拦不住"（第一版就是这么写错的）。
_NAMES = ["多智能体产品", "产品规划"]
_VECS = [[1.0, 0.0], [1.0, 0.0]]
_HIT_WORDS = ("需求分析", "产品规划", "产品策略", "数据分析")


def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [[1.0, 0.0] if any(w in t for w in _HIT_WORDS) else [0.0, 1.0]
            for t in texts]


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def _judge(reqs: list[dict], title: str = "AI产品经理", body: str = "") -> dict:
    return tagmatch.match(
        RESUME,
        {"title": title, "salary": "", "body": body, "reqs": reqs},
        index={"names": _NAMES, "vecs": _VECS},
        use_bridge=False, band=BAND)


def _tags(verdict: dict) -> str:
    """真正计入缺失的 tag（不含标题自抽 / 同句重复这两类豁免项）。"""
    return "、".join(str(t) for t in (verdict.get("counted") or []))


def _missed(verdict: dict) -> str:
    """所有未命中项，含被豁免的——用来看豁免有没有真生效。"""
    return "、".join(str(m.get("tag")) for m in (verdict.get("missing") or []))


def main() -> int:
    old_embed = llm_client.embed
    llm_client.embed = _fake_embed
    try:
        _run()
    finally:
        llm_client.embed = old_embed

    print(f"\n通过 {OK} / 失败 {FAIL}")
    return 1 if FAIL else 0


def _run() -> None:
    # ---------------------------------------------------------------- ① 标题自抽
    print("== 标题自抽：core 门禁缺失不占「待沟通」名额 ==")
    title = "AI产品线-C端用户产品负责人"
    v = _judge([
        # 代码自己插的 core 门禁：quote 就是标题，简历不可能写出一模一样的措辞
        {"tag": "AI线-C端用户", "kind": "must", "quote": title, "gate": True},
        {"tag": "需求分析", "kind": "must", "quote": "具备优秀的需求分析、产品设计能力"},
        {"tag": "产品规划", "kind": "must", "quote": "能独立完成产品规划与落地"},
    ], title=title)
    check("标题自抽那条不进缺失计数", "AI线-C端用户" not in _tags(v), _tags(v))
    check("它仍在 missing 里（只是不计入），复盘能对得上",
          "AI线-C端用户" in _missed(v), _missed(v))
    check("豁免项单独列出，便于追溯",
          "AI线-C端用户" in (v.get("exempted") or []), str(v.get("exempted")))
    check("两条真要求都命中 → 判投", v["decision"] == "apply", v["reason"])
    check("理由里没有「待沟通」", "待沟通" not in v["reason"], v["reason"])
    check("标题词被标记，便于复盘追溯",
          any(m.get("title_word") for m in v["missing"] + v["matched"]))

    # 反证：同样是"标题不认识"，但赛道是跨行业的（电子元器件），照旧当硬闸拦。
    v2 = _judge([
        {"tag": "功率件", "kind": "must", "quote": "功率件产品经理", "gate": True},
        {"tag": "需求分析", "kind": "must", "quote": "具备优秀的需求分析能力"},
    ], title="功率件产品经理")
    check("跨行业标题词仍然硬拦（不能借这条放水）",
          v2["decision"] == "skip", v2["reason"])

    # ---------------------------------------------------------------- ② 同句重复
    print("== 同句重复：事实已满足就别再记一条 must 缺失 ==")
    q = "3年及以上的产品经验，统招本科及以上学历:"
    v3 = _judge([
        {"tag": "产品经验", "kind": "must", "quote": q},
        {"tag": "years", "kind": "fact", "quote": q},
        {"tag": "学历", "kind": "fact", "quote": q},
        {"tag": "需求分析", "kind": "must", "quote": "具备优秀的需求分析能力"},
    ])
    check("同句 years 已满足 → 产品经验不计缺", "产品经验" not in _tags(v3), _tags(v3))
    check("整条判投", v3["decision"] == "apply", v3["reason"])

    # 边界：同句事实满足，但 must 点名了具体技术 → 不许免
    q2 = "5年以上 Python 开发经验"
    v4 = _judge([
        {"tag": "Python编程", "kind": "must", "quote": q2},
        {"tag": "years", "kind": "fact", "quote": q2},
    ])
    check("点名技术不得靠同句年限免掉", "Python编程" in _tags(v4), _tags(v4))
    q3 = "熟练掌握 Python，5年以上开发经验"
    v4b = _judge([
        {"tag": "Python编程", "kind": "must", "quote": q3},
        {"tag": "years", "kind": "fact", "quote": q3},
    ])
    check("带强程度词的点名技术 → 直接跳", v4b["decision"] == "skip", v4b["reason"])

    # 边界：同句事实不满足时，must 照旧算缺
    v5 = _judge([
        {"tag": "产品经验", "kind": "must", "quote": "20年以上产品经验，本科以上学历"},
        {"tag": "years", "kind": "fact", "quote": "20年以上产品经验，本科以上学历"},
    ])
    check("年限不够时 must 缺失照旧计入", "产品经验" in _tags(v5), _tags(v5))

    # 边界：同句事实满足，但 must 是「领域+经验」的复合标签 → 不免
    q5 = "3年以上经验，有智慧交管、安防视频监控类产品从0到1的落地经验优先"
    v5b = _judge([
        {"tag": "智慧交管、安防视频监控或AI视觉类产品从0到1的落地经验",
         "kind": "must", "quote": q5},
        {"tag": "years", "kind": "fact", "quote": q5},
    ])
    check("复合「领域+经验」标签不被同句年限免掉",
          "智慧交管" in _tags(v5b), _tags(v5b))
    check("_years_like 只认纯年限标签",
          tagmatch._years_like("产品经验")
          and tagmatch._years_like("AI产品经验")
          and tagmatch._years_like("years")
          and not tagmatch._years_like("智慧交管、安防视频监控或AI视觉类产品从0到1的落地经验")
          and not tagmatch._years_like("多智能体架构经验"))

    # ---------------------------------------------------------- ③ AI 工具进点名表
    print("== AI 工具进点名表：Midjourney 类缺失直接跳 ==")
    for tool in ("Midjourney", "Stable Diffusion", "ComfyUI", "ControlNet", "LoRA",
                 "可灵", "即梦"):
        hit = bool(tagmatch._CONCRETE_TOOL_RX.search(tool))
        check(f"工具表认出 {tool}", hit)
    check("SD XL 这种带空格的写法也认",
          bool(tagmatch._CONCRETE_TOOL_RX.search("SD XL")))
    check("泛词 AIGC 不算点名工具（否则产品岗全被误杀）",
          not tagmatch._CONCRETE_TOOL_RX.search("了解 AIGC 在内容生产中的应用"))

    v6 = _judge([
        {"tag": "Midjourney使用", "kind": "must",
         "quote": "深度使用 Midjourney/Stable Diffusion/ComfyUI 等工具，"
                  "熟悉 ControlNet、LoRA 等 AI 绘画控制手段"},
        {"tag": "需求分析", "kind": "must", "quote": "具备优秀的需求分析能力"},
    ])
    check("AI 绘图工具缺失 → 跳过", v6["decision"] == "skip", v6["reason"])
    check("理由落到核心技能", "核心技能缺失" in v6["reason"], v6["reason"])

    # ---------------------------------------------------- ④ 复现真实那条记录
    print("== 真实记录复现：C端产品负责人从「缺 3 项」回到「可投」 ==")
    v7 = _judge([
        {"tag": "AI线-C端用户", "kind": "must",
         "quote": "AI产品线-C端用户产品负责人", "gate": True},
        {"tag": "产品经验", "kind": "must",
         "quote": "3年及以上的产品经验，统招本科及以上学历:"},
        {"tag": "years", "kind": "fact",
         "quote": "3年及以上的产品经验，统招本科及以上学历:"},
        {"tag": "移动互联网产品实现过程", "kind": "must",
         "quote": "熟悉移动互联⽹产品的整体实现过程，从需求分析到产品发布"},
        {"tag": "需求分析", "kind": "must",
         "quote": "具备优秀的需求分析、产品设计、数据分析能力"},
        {"tag": "数据分析", "kind": "must", "quote": "熟悉数据分析，有数据驱动改进的习惯"},
    ], title="AI产品线-C端用户产品负责人")
    check("修前缺 3 项 → 修后判投", v7["decision"] == "apply", v7["reason"])
    check("计入的缺失 ≤ 1", len(v7.get("counted") or []) <= 1, _tags(v7))
    check("两项噪音都被识别成豁免", len(v7.get("exempted") or []) >= 2,
          str(v7.get("exempted")))

    # ---------------------------------------------------- ⑤ 不能变成放水阀
    print("== 反证：真缺得多还是得跳 ==")
    v8 = _judge([
        {"tag": "多智能体架构", "kind": "must", "quote": "熟悉多智能体架构设计"},
        {"tag": "RAG 检索", "kind": "must", "quote": "有 RAG 检索增强实践经验"},
        {"tag": "模型评测", "kind": "must", "quote": "能设计模型评测体系"},
        {"tag": "行业资源", "kind": "must", "quote": "自带医疗行业客户资源"},
    ])
    check("缺 4 项普通必备 → 跳过", v8["decision"] == "skip", v8["reason"])
    check("理由写明缺几条", "必备项缺失" in v8["reason"], v8["reason"])

    v9 = _judge([
        {"tag": "产品策略", "kind": "must", "quote": "能制定产品策略"},
    ])
    check("只缺 1 项仍可投（口径没被改严）", v9["decision"] == "apply", v9["reason"])

    # ---------------------------------------------------- ⑥ 回归旧行为
    print("== 回归：原有闸门一个都不能松 ==")
    v10 = _judge([
        {"tag": "Python编程", "kind": "must", "quote": "熟练运用 Python 等编程语言"},
    ])
    check("点名技能缺失仍 skip", v10["decision"] == "skip", v10["reason"])
    v11 = _judge([], title="产品经理")
    check("抽不出要求仍保守跳过", v11["decision"] == "skip", v11["reason"])
    check("策略版本未因这次改动跳号", v10["policy_version"] == "term-v1")


if __name__ == "__main__":
    sys.exit(main())
