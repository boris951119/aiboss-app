"""待沟通放行的收紧：具体工具/技术缺失不许记一笔就投（判据 36）。

背景：线上 109 个判投里 67 个（61%）是「缺 1–4 项、记待沟通、照样投」。
「待沟通」本来是给「企业写得模糊」留的余地，实际变成了主通道。
这一批只做一件事：**缺的是具体工具/技术时，不看缺几项，直接判不符**。

用 `python3 tests/test_strict_pass.py` 跑，全部断言为真时退出码 0。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 公开 clone 没有 config/profile.yaml 与 knowledge/（SPEC 76.2 黑名单），
# 明确跳过而不是崩（SPEC 80.1）。
_missing = [p for p in ("config/profile.yaml", "knowledge")
            if not (ROOT / p).exists()]
if _missing:
    print(f"SKIP: 缺 {'、'.join(_missing)} —— 公开 clone 的正常状态；"
          "要在本机真跑，先 cp config/profile.example.yaml config/profile.yaml")
    raise SystemExit(0)

from src.tagmatch import _is_core_miss  # noqa: E402


FAILED = []


def check(name: str, got, want=True) -> None:
    ok = got == want
    if not ok:
        FAILED.append(name)
    print(f"{'PASS' if ok else 'FAIL'}  {name}"
          + ("" if ok else f"   got={got!r} want={want!r}"))


def miss(tag: str, quote: str, score: float = 0.6) -> dict:
    return {"tag": tag, "quote": quote, "score": score, "kind": "must",
            "gate": False, "hit": False, "ownership": ""}


print("--- 具体工具：写不写「熟练」都得会 ---")
check("Cursor / Claude Code / Codex",
      _is_core_miss(miss("AI编程工具使用",
                         "AI 编程是你的日常工作方式：熟练使用 Cursor、Claude Code、Codex 等工具")))
check("只写「需要用过 Cursor」，没有程度词也算",
      _is_core_miss(miss("AI编程工具", "日常需要用 Cursor 写代码，接受从零学")))
check("Figma / Axure / Sketch",
      _is_core_miss(miss("产品设计工具", "熟悉主流产品设计工具，如 Axure、Sketch、Figma 等")))
check("Figma 单独出现",
      _is_core_miss(miss("原型工具", "用 Figma 出高保真原型")))
check("Codex 大小写混写",
      _is_core_miss(miss("编程助手", "codex / CODEX 均可")))
check("数据工具 Tableau / Power BI",
      _is_core_miss(miss("数据看板", "熟悉 Tableau、Power BI 等可视化工具")))

print("\n--- 点名技术 + 强程度词：沿用原规则 ---")
check("熟练运用 Python",
      _is_core_miss(miss("开发语言", "熟练运用 Python 进行服务端开发")))
check("掌握 LangGraph",
      _is_core_miss(miss("Agent框架", "掌握 LangGraph、LangChain 等框架")))
check("只是提及 Python，没有程度词，不硬闸",
      _is_core_miss(miss("技术理解", "能使用 Python 写脚本加分")), False)

print("\n--- 反例：抽象要求不许硬闸 ---")
check("乐于面对不确定性",
      _is_core_miss(miss("面对不确定性", "乐于面对不确定性")), False)
check("To B 产品经验不是工具",
      _is_core_miss(miss("To B产品经验", "有完整的To B产品经验")), False)
check("生成式AI原理是概念，判不了",
      _is_core_miss(miss("生成式AI原理", "对生成式AI原理有较深的了解和应用")), False)
check("产品设计主张",
      _is_core_miss(miss("产品设计主张", "能有自己的产品设计主张")), False)
check("软素质不进硬闸",
      _is_core_miss(miss("沟通能力", "有良好的沟通能力")), False)

print("\n--- 决策层：缺 1 项具体工具就判不符 ---")
from src.tagmatch import match  # noqa: E402
from src import llm_client  # noqa: E402

RESUME = {"degree": "本科", "years": 8, "major": "物流工程",
          "tags": [{"name": "产品规划", "kind": "have", "ownership": "led",
                    "evidence": "负责产品方案规划与落地"}]}


# 要让它判缺的文本标记；其它一律给同一个向量（必然命中「产品规划」标签）。
MISS_MARKS: list[str] = []


def _stub_embed(texts):
    out = []
    for t in texts:
        if any(k in t for k in MISS_MARKS):
            out.append([0.0, 1.0])
        else:
            out.append([1.0, 0.0])
    return out


llm_client.embed = _stub_embed  # type: ignore[assignment]

BASE = [
    {"tag": "degree", "kind": "fact", "quote": "本科及以上学历"},
    {"tag": "产品规划", "kind": "must", "quote": "负责产品规划与落地"},
]
INDEX = {"names": ["产品规划"], "vecs": [[1.0, 0.0]]}

JD_TOOL_MISS = {"title": "AI产品经理", "salary": "25-40K", "outsourcing": False,
                "body": "", "reqs": BASE + [
                    {"tag": "AI编程工具使用", "kind": "must",
                     "quote": "熟练使用 Cursor、Claude Code、Codex 等工具"}]}
JD_VAGUE_MISS = {"title": "AI产品经理", "salary": "25-40K", "outsourcing": False,
                 "body": "", "reqs": BASE + [
                     {"tag": "生成式AI原理", "kind": "must",
                      "quote": "对生成式AI原理有较深的了解"}]}


def _run(jd):
    return match(RESUME, jd, INDEX, use_bridge=False, band={"enabled": False},
                 threshold=0.68)


MISS_MARKS[:] = ["AI编程工具", "Cursor"]
m = _run(JD_TOOL_MISS)
check("缺 1 项具体工具 → 判跳", m["decision"], "skip")
check("理由说明是核心技能缺失", "核心技能缺失" in m["reason"] or "核心条件" in m["reason"])

MISS_MARKS[:] = ["生成式AI原理"]
m = _run(JD_VAGUE_MISS)
check("缺 1 项模糊要求 → 仍可投（记待沟通）", m["decision"], "apply")
check("理由里写明待沟通项", "待沟通" in m["reason"], True)

print()
if FAILED:
    print(f"{len(FAILED)} 条未通过：" + "、".join(FAILED))
    sys.exit(1)
print("全部通过")
