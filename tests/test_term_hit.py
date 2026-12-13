"""判据 33：术语级原文核对（治「命名漂移」的根）。

背景：tag 通道比的是两边各自起的 2-8 字短名。JD 侧叫 `ChatGPT产品`，简历侧叫
`多模型调度`，讲的是同一件事，向量只有 0.60——命名一漂移，命中就掉到阈值以下。
quote 通道也不是银弹：句对句的向量分布实测完全重叠（人=该投中位 0.585，
人=该跳中位 0.592），没有可用的阈值。

真正能用的是**原文里有没有这个词**：JD 原文写「ChatGPT、Claude、Gemini、DeepSeek」，
简历原文写「OpenAI / Anthropic / DeepSeek / Gemini」，DeepSeek 和 Gemini 字面就在，
ChatGPT/Claude 只是换了厂商名。所以这一层要做两件事：厂商名归一 + 在原文里核对。

纯函数 + 桩向量，不调模型。

    python tests/test_term_hit.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 公开 clone 没有 config/profile.yaml 与 knowledge/（SPEC 76.2 黑名单），
# 明确跳过而不是崩（SPEC 80.1）。
_missing = [p for p in ("config/profile.yaml", "knowledge")
            if not (ROOT / p).exists()]
if _missing:
    print(f"SKIP: 缺 {'、'.join(_missing)} —— 公开 clone 的正常状态；"
          "要在本机真跑，先 cp config/profile.example.yaml config/profile.yaml")
    raise SystemExit(0)

from src import llm_client, tagmatch  # noqa: E402
from src.tags import hit_ok, norm_terms, stack_tokens, term_hit  # noqa: E402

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


# 真实原文，不改写——测试要钉的是这两句话能不能对上
JD_QUOTE = "熟悉ChatGPT、Claude、Gemini、DeepSeek等主流模型产品"
RESUME_EV = "一次接入多家模型并可切换（OpenAI / Anthropic / DeepSeek / Gemini / 智谱）"

RESUME = {
    "degree": "本科", "years": 8, "headline": "AI 产品经理",
    "tags": [
        {"name": "多模型调度", "kind": "tech", "ownership": "led",
         "evidence": RESUME_EV},
        {"name": "Python", "kind": "tool", "ownership": "listed",
         "evidence": "了解 Python / FastAPI、Docker 沙箱、AST 静态分析"},
    ],
}

# 桩向量：JD 短标签名只值 0.60（就是实测那个数），阈值 0.68 —— tag 通道必然不命中
VEC = {
    "ChatGPT产品": [1.0, 0.0],
    "多模型调度": [0.6, 0.8],
    "Python": [0.0, 1.0],
    "Python开发": [1.0, 0.0],
}


def _embed(texts: list[str]) -> list[list[float]]:
    return [VEC.get(t, [0.5, 0.5]) for t in texts]


def main() -> int:
    print("== 厂商名归一：叫法不同不等于能力不同 ==")
    n = norm_terms("熟悉ChatGPT、Claude、Gemini、DeepSeek")
    check("ChatGPT 归一成 openai", "openai" in n, str(n))
    check("Claude 归一成 anthropic", "anthropic" in n, str(n))
    check("Gemini 不做厂商归一（Google 全家桶不等于用过 Gemini）",
          "gemini" in n and "google" not in n, str(n))
    check("中文产品名也认（文心）", "baidu" in norm_terms("熟悉文心一言"), str(norm_terms("熟悉文心一言")))
    check("泛词 AI 不进术语表", "ai" not in norm_terms("熟悉 AI 产品"), str(norm_terms("熟悉 AI 产品")))

    print("== 原文核对：要求点名的词，简历原文里有没有 ==")
    check("ChatGPT 要求 vs 接了 OpenAI 的简历 → 命中", term_hit(JD_QUOTE, RESUME_EV))
    check("两边都没交集就不许命中",
          not term_hit("熟练使用 Cursor、Claude Code、Codex 等 AI 编程工具",
                       "了解 Python / FastAPI、Docker 沙箱"))

    print("== 技术栈白名单：不许拿英文单词当技术门槛 ==")
    check("coding 不是技术栈词", "coding" not in stack_tokens("AI Coding 项目的实际经验"))
    check("PyTorch 是技术栈词", "pytorch" in stack_tokens("熟练运用 PyTorch"))
    check("AI Coding 不再把 0.813 的命中判死",
          hit_ok("AI应用经验", "有 AI 应用、Agent 或 AI Coding 项目的实际经验，"
                              "具备良好的工程和架构能力",
                 "Agent 架构", "能基于场景判断该用 Prompt、RAG、微调还是 Agent"))
    check("点名 PyTorch 而证据没有 → 仍然拦",
          not hit_ok("大模型调优", "熟练运用 PyTorch 进行模型训练",
                     "模型微调", "了解 Python / FastAPI"))
    check("证据里出现 PyTorch 就放行",
          hit_ok("大模型调优", "熟练运用 PyTorch 进行模型训练",
                 "模型微调", "用 PyTorch 训练过小模型"))
    check("产品名不因别名而互相放行（Cursor 无对应证据）",
          not hit_ok("AI编程工具", "熟练使用 Cursor、Claude Code、Codex",
                     "Python", "了解 Python / FastAPI"))

    print("== 判定层：术语通道只救该救的 ==")
    old = llm_client.embed
    llm_client.embed = _embed
    try:
        idx = tagmatch.build_index(RESUME)
        base = {"title": "AI产品经理", "salary": "", "body": "",
                "outsourcing": False, "reqs": []}
        jd = dict(base, reqs=[{"tag": "ChatGPT产品", "kind": "must",
                               "quote": JD_QUOTE, "gate": False}])
        m = tagmatch.match(RESUME, jd, idx, use_bridge=False, band={"enabled": False})
        got = [x for x in m["matched"] if x["tag"] == "ChatGPT产品"]
        check("0.60 的短名分靠术语通道救回", bool(got), str(m["reason"]))
        check("救回时标明通道与落脚点",
              bool(got) and got[0].get("via") == "term"
              and got[0].get("closest") == "多模型调度", str(got[:1]))

        # 门禁的 quote 是标题，查术语等于瞎查，不许走这条通道
        jd_gate = dict(base, reqs=[{"tag": "ChatGPT产品", "kind": "must",
                                    "quote": JD_QUOTE, "gate": True}])
        m2 = tagmatch.match(RESUME, jd_gate, idx, use_bridge=False, band={"enabled": False})
        check("门禁项不走术语通道",
              not [x for x in m2["matched"] if x["tag"] == "ChatGPT产品"])

        # 没有程度词的句子多是举例，按举例放行等于放水
        jd_weak = dict(base, reqs=[{"tag": "ChatGPT产品", "kind": "must",
                                    "quote": JD_QUOTE.replace("熟悉", "了解"),
                                    "gate": False}])
        m3 = tagmatch.match(RESUME, jd_weak, idx, use_bridge=False, band={"enabled": False})
        check("无强程度词不放行",
              not [x for x in m3["matched"] if x["tag"] == "ChatGPT产品"])

        # listed 证据（只在技能表里写过）不能被术语通道救回来
        jd_listed = dict(base, reqs=[{"tag": "Python开发", "kind": "must",
                                      "quote": "熟悉 Python 编程", "gate": False}])
        m4 = tagmatch.match(RESUME, jd_listed, idx, use_bridge=False,
                            band={"enabled": False})
        miss = [x for x in m4["missing"] if x["tag"] == "Python开发"]
        check("listed 证据仍被证据强度挡住", bool(miss), str(m4["matched"]))
        check("挡住的理由写在 ownership_note 上",
              bool(miss) and "技能表" in (miss[0].get("ownership_note") or ""),
              str(miss[:1]))
        check("策略版本已升级", m["policy_version"] == "term-v1")
    finally:
        llm_client.embed = old

    print(f"\n判据 33：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
