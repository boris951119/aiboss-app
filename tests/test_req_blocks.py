"""判据 32：抽取层段落上下文——加分段不误杀、必分段不放行。

不依赖模型的纯函数测试用真函数；涉及模型的两条把 llm_client.chat 打桩，
钉住"kind 以段落归属为准"这条边界，防止以后顺手改回去。

    python tests/test_req_blocks.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import tags  # noqa: E402

OK = 0
FAIL = 0


def check(name: str, cond: bool, note: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {note}")


print("== 加分段识别 ==")
body = """任职要求：
1. 本科及以上学历，5年以上AI产品经验
2. 熟悉大模型应用开发
加分项：
1. 有 LangGraph 使用经验者优先
2. 有开源项目贡献者优先"""
blocks = tags._split_req_blocks(body)
check("必备+加分切成两块", len(blocks) == 2, str(blocks))
check("第一块是必备", blocks and blocks[0][0] == "must")
check("第二块是加分", len(blocks) > 1 and blocks[1][0] == "nice")
check("加分块含 LangGraph", len(blocks) > 1 and "LangGraph" in blocks[1][1])

print("== 无加分标题时行为不变 ==")
blocks = tags._split_req_blocks("岗位要求：\n1. 计算机本科\n2. 熟悉 Python")
check("只有一块", len(blocks) == 1, str(blocks))
check("按必备处理", blocks and blocks[0][0] == "must")

print("== 压成一行的 JD ==")
blocks = tags._split_req_blocks("任职要求：熟悉Agent编排。加分项：熟悉LangGraph、Dify")
check("行内切出两块", len(blocks) == 2, str(blocks))
check("行内加分归 nice", len(blocks) > 1 and blocks[1][0] == "nice"
      and "LangGraph" in blocks[1][1])

print("== 加分后回到必备 ==")
blocks = tags._split_req_blocks("""任职要求：
1. 熟悉 Python
加分项：
1. 有开源经验优先
任职要求：
2. 本科以上学历""")
kinds = [k for k, _ in blocks]
check("切回必备", kinds == ["must", "nice", "must"], str(kinds))

print("== 送模型的上下文 ==")
ctx = tags._jd_ctx("AI 产品经理", "nice", "有 LangGraph 经验者优先")
check("带岗位", "岗位：AI 产品经理" in ctx, ctx)
check("带段落归属", "加分项" in ctx and "不构成硬门槛" in ctx, ctx)
check("带要求原文", "LangGraph" in ctx, ctx)
ctx2 = tags._jd_ctx("", "must", "本科以上")
check("无标题不塞空行", ctx2.startswith("段落："), ctx2)
check("必分段说明是硬门槛", "硬门槛" in ctx2, ctx2)

print("== kind 以段落归属为准（打桩模型）==")


class _StubChat:
    """按输入里的关键词路由返回，模拟"这一条要求抽成这些标签"。

    不能对所有输入回同一组标签：那样必备段也会长出不存在的技能，
    测出来的失败是打桩造成的，不是规则的问题。
    """

    def __init__(self, routes):
        self.routes = routes          # [(关键词, [{"name":..,"kind":..}])]
        self.calls = []

    def __call__(self, messages, **kwargs):
        content = messages[-1]["content"]
        self.calls.append(content)
        for kw, items in self.routes:
            if kw in content:
                return {"tags": items}
        return {"tags": []}


_orig_chat = tags.llm_client.chat
try:
    stub = _StubChat([("LangGraph", [{"name": "LangGraph", "kind": "must"}])])
    tags.llm_client.chat = stub
    jd = {"jobid": "t-nice", "title": "AI 产品经理", "company": "x",
          "body": "任职要求：\n1. 熟悉 Python\n加分项：\n1. 有 LangGraph 经验者优先"}
    out = tags.extract_jd(jd, use_cache=False, save_cache=False)
    nice = [r for r in out["reqs"] if r["tag"] == "LangGraph"]
    check("加分段条目强制 nice", nice and nice[0]["kind"] == "nice", str(out["reqs"]))
    check("送模型时带了段落说明",
          any("段落：" in c and "加分项" in c for c in stub.calls), str(stub.calls[:2]))

    stub2 = _StubChat([("Agent 编排", [{"name": "Agent编排", "kind": "nice"}])])
    tags.llm_client.chat = stub2
    jd2 = {"jobid": "t-must", "title": "AI 产品经理", "company": "x",
           "body": "任职要求：\n1. 熟悉 Agent 编排"}
    out2 = tags.extract_jd(jd2, use_cache=False, save_cache=False)
    got = [r for r in out2["reqs"] if r["tag"] == "Agent编排"]
    check("必分段无优先字样时 nice 被纠正为 must",
          got and got[0]["kind"] == "must", str(out2["reqs"]))

    stub3 = _StubChat([("硕士", [{"name": "degree", "kind": "fact"}])])
    tags.llm_client.chat = stub3
    jd3 = {"jobid": "t-fact", "title": "AI 产品经理", "company": "x",
           "body": "任职要求：\n1. 熟悉 Python\n加分项：\n1. 硕士学历优先"}
    out3 = tags.extract_jd(jd3, use_cache=False, save_cache=False)
    deg = [r for r in out3["reqs"] if r["tag"] == "degree"]
    check("加分段里的学历不走硬闸", deg and all(r["kind"] == "nice" for r in deg),
          str(out3["reqs"]))
finally:
    tags.llm_client.chat = _orig_chat

print(f"\n判据 32：{OK}/{OK + FAIL} 通过")
raise SystemExit(0 if FAIL == 0 else 1)
