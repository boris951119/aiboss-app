"""判据 31：三单误投收紧——方向词表、硬事实闸、核心必备项、bridge 边界。

纯函数测试，不调模型：钉住四条修法的边界，防止以后"顺手改回去"。

    python tests/test_judge_strict.py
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

from src import bridge, llm_client, tagmatch, tags  # noqa: E402
from src.tags import named_tokens  # noqa: E402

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
    print("== 方向词表：销售中介岗不再漏网 ==")
    cfg = tagmatch.config_loader.profile()["domain_filter"]
    sales_jd = {"title": "金融产品经理",
                "body": "邀约客户，通过专业的销售话术确定客户需求。\n"
                        "通过邀约客户上门，达成居间服务合同。\n"
                        "有销售工作经验优先，热爱销售职业，提成超高。"}
    dom, n = tagmatch.domain_hit(sales_jd, cfg)
    check("销售中介短语累计命中 ≥2", dom == "销售岗" and n >= 2, f"得到 {dom},{n}")
    legit = {"title": "AI销售SaaS产品经理", "body": "负责销售 SaaS 产品规划，服务销售团队。"}
    check("普通销售 SaaS 产品岗不被单字误杀", tagmatch.domain_hit(legit, cfg)[0] == "")

    print("== 硬事实闸：年龄/学历/年限各走各的 ==")
    resume = {"degree": "本科", "years": 8, "headline": "AI 产品经理",
              "tags": [{"name": "AI产品", "kind": "experience",
                        "evidence": "主导 AI 产品经理工作"}]}
    ok, note = tagmatch._fact_ok(
        {"tag": "18-32岁", "quote": "高中以上学历，18-32岁，有销售工作经验优先。"}, resume)
    check("18-32岁不再被学历分支吞掉", ok and "年龄未提供" in note, note)
    ok, note = tagmatch._fact_ok(
        {"tag": "years", "quote": "本科以上学历，3年以上经验"}, resume)
    check("years 在含学历的句子里仍按年限判", ok and "年限" in note, note)
    ok, note = tagmatch._fact_ok(
        {"tag": "years", "quote": "本科以上学历，10年以上经验"}, resume)
    check("总年限不够照旧拦截", not ok, note)
    ok, note = tagmatch._fact_ok(
        {"tag": "years", "quote": "5年以上人工智能服务架构设计经验"}, resume)
    check("领域年限没有对应证据不放行", not ok and "领域经验证据" in note, note)
    domain_resume = dict(resume, tags=[{"name": "架构设计", "kind": "experience",
                                        "evidence": "主导人工智能服务架构设计"}])
    ok, note = tagmatch._fact_ok(
        {"tag": "years", "quote": "5年以上人工智能服务架构设计经验"}, domain_resume)
    check("领域年限有证据则放行", ok, note)

    print("== bridge：点名技术必须有技术名词证据 ==")
    toks = named_tokens("熟悉大模型调优及蒸馏，如 DPO、PPO、GRPO 等；掌握 SDK")
    check("短大写缩写进入技术名词表", all(t in toks for t in ("dpo", "ppo", "grpo", "sdk")), str(toks))
    check("泛词 AI 不入技术名词表", "ai" not in toks)
    check("熟悉+点名技术不能用泛化证据等效",
          not bridge._level_ok("熟悉 DPO、PPO、GRPO 大模型调优", "模型微调"))
    check("无点名技术的等效仍保留",
          bridge._level_ok("理解前沿 AI 算法", "多模型调度、成本控制与自动降级"))
    check("点名框架不能用流程优化等效",
          not bridge._level_ok("熟悉 Agent Harness 的设计与实现", "流程优化"))

    print("== 核心必备项：listed / 点名技能不许待沟通 ==")
    check("listed + 强程度词算核心缺失",
          tagmatch._is_core_miss({"tag": "Python编程", "ownership": "listed",
                                  "quote": "熟练运用 Python 等软件开发工具"}))
    check("点名技能算核心缺失",
          tagmatch._is_core_miss({"tag": "服务端开发语言", "quote": "熟练掌握至少一门服务端开发语言"}))
    check("点名框架算核心缺失",
          tagmatch._is_core_miss({"tag": "Agent技术框架",
                                  "quote": "熟练掌握 LangGraph、Agents SDK 等框架"}))
    check("普通软项不算核心缺失",
          not tagmatch._is_core_miss({"tag": "文档撰写", "quote": "具备良好的文档撰写能力"}))
    check("弱程度词的 Python 使用不算核心缺失",
          not tagmatch._is_core_miss({"tag": "Python使用",
                                      "quote": "能使用 Python 完成简单原型"}))
    check("泛词 Agent/AIGC 不算核心缺失",
          not tagmatch._is_core_miss({"tag": "AIGC认知",
                                      "quote": "具备对 AIGC 的基本认知"}))
    check("通用办公 Agent 不算核心缺失",
          not tagmatch._is_core_miss({"tag": "通用办公Agent",
                                      "quote": "做过通用办公 Agent"}))
    check("POC 不算硬技术词",
          not tagmatch._is_core_miss({"tag": "联合销售",
                                      "quote": "联合销售、售前及研发，推进产品演示与 POC"}))

    print("== 决策层：点名技能缺失直接 skip ==")
    old_embed = llm_client.embed
    llm_client.embed = lambda texts: [[1.0, 0.0] for _ in texts]
    try:
        m = tagmatch.match(
            {"degree": "本科", "years": 8, "tags": []},
            {"title": "测试岗", "salary": "", "body": "",
             "reqs": [{"tag": "Python编程", "kind": "must",
                       "quote": "熟练运用 Python 等编程语言"}]},
            index={"names": ["AI产品"], "vecs": [[0.0, 1.0]]},
            use_bridge=False, band={"by_city": {}, "min": 0})
        check("点名技能缺失判 skip", m["decision"] == "skip", m["reason"])
        check("理由落到核心技能", "核心技能缺失" in m["reason"], m["reason"])
        check("策略版本已升级", m["policy_version"] == "term-v1")
    finally:
        llm_client.embed = old_embed

    print("== 方向词表：真投暴露的跨行业岗不再漏网 ==")
    # 四条都是 2026-12-07 真投时实际打过招呼的岗位（BD 记录里的原文）。
    # 它们当时靠「缺 3 项以内可投」被放行，理由栏还老老实实写着缺的是什么。
    cross = [
        ("园区招商", "园区经理",
         "负责物流园区仓储项目整体招商工作，制定招商策略，统筹客户开发、商务谈判、签约及项目交付。\n"
         "期望5年以上物流、物流地产或仓储园区相关行业招商经验；\n"
         "对招商签约面积、实际去化及交付结果负责。"),
        ("政府事务", "政府事务经理",
         "负责与政府机构建立和维护良好的合作关系；推动公司政府合作项目的策划与执行。\n"
         "具备丰富的政府机构工作背景；参与投标竞标活动，提升公司在政府事务中的竞争力。"),
        ("制造企划", "产品企划经理",
         "根据重点市场及营销策略评估及企划新品、并输出企划方案。\n"
         "负责所属品类产品的生命周期管理，监控产品的销量、出厂价等经营数据。\n"
         "任职要求：摩托车及相关行业产品企划经验。"),
        ("硬件量产", "硬件产品经理",
         "具备规模化量产经验，能与项目、研发、UI/UX 等团队紧密协作。\n"
         "电子工程、自动化、计算机等相关专业；消费电子、仪表或人机交互产品研发经验。"),
    ]
    for dom, title, body in cross:
        got, n = tagmatch.domain_hit({"title": title, "body": body}, cfg)
        check(f"「{title}」判为 {dom}", got == dom and n >= 2, f"得到 {got},{n}")

    # 反向：真正对口的 AI 产品岗一条都不能被新词表拦住。
    keep = [
        ("AI 智能体产品经理", "负责智能体产品的需求设计与落地，熟悉大模型能力边界，"
                              "与算法团队协同推进 Agent 产品迭代。"),
        ("AI 解决方案架构师", "面向企业客户设计大模型解决方案，输出方案与实施路径，"
                              "配合交付团队完成 POC。"),
    ]
    for title, body in keep:
        got, n = tagmatch.domain_hit({"title": title, "body": body}, cfg)
        check(f"对口岗「{title}」不被拦", got == "", f"得到 {got},{n}")

    print(f"\n判据 31：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
