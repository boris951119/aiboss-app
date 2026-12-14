"""外包用工形式的两级判定（SPEC §66 / 判据 98）。

背景：2026-12-10 21:32 投出公司5「ai产品经理」，正文首句就是「外包岗位」，
而 `outsourcing` 当时只扫标题 → 硬开关没触发。本测试盯三件事：

1. 标题四词仍然拦（原有行为不许退化）；
2. 正文 11 个「用工形式短语」命中就拦（新行为）；
3. 甲方语义（管理外包团队 / 外包选型 / 外包等成本）和 FDE 的「驻场」不许被拦
   —— 这是 1150 条实测里 66/72 的误杀来源。

用 `python3 tests/test_outsource.py` 跑，全部断言为真时退出码 0。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import tagmatch  # noqa: E402
from src.tags import (  # noqa: E402
    OUTSOURCE_BODY_PHRASES, _apply_core_gate, _is_outsourcing)

FAILED = []


def check(name: str, got, want=True) -> None:
    ok = got == want
    if not ok:
        FAILED.append(name)
    print(f"{'PASS' if ok else 'FAIL'}  {name}"
          + ("" if ok else f"   got={got!r} want={want!r}"))


# ---------------------------------------------------------------- 标题级
print("--- ① 标题四词：原有行为不许退化 ---")
for word in ("外包", "驻场", "劳务派遣", "派遣"):
    check(f"标题含「{word}」",
          _is_outsourcing({"title": f"AI产品经理（{word}）", "body": ""}))
check("标题干净、正文也干净 → 不是外包",
      _is_outsourcing({"title": "AI产品经理", "body": "负责产品规划与落地。"}), False)


# ---------------------------------------------------------------- 正文短语
print("--- ② 正文 11 个用工形式短语 ---")
SAMPLE = {
    "外包岗位": "外包岗位 岗位简介 负责 AI 产品的指标建设、日常用户支持。",
    "外包性质": "岗位性质：外包性质，与第三方公司签约。",
    "项目外包": "项目外包 | 线上面试 | 10-19 特殊节点需要加班。",
    "以外包": "现急需一位实操型专家加入，以外包/兼职（项目制）的形式交付。",
    "外包/兼职": "合作形式为外包/兼职，按项目结算。",
    "外包形式": "用工采用外包形式，驻甲方办公。",
    "外包驻场": "本岗位为外包驻场，需长期在客户现场。",
    "驻场外包": "驻场外包岗位，base 城市1，需长期在客户现场。",
    "劳务派遣": "【特别说明】：本岗位为劳务派遣岗位，需与劳务公司签合同。",
    "第三方外包": "本岗位属于第三方外包编制。",
    "BPO外包": "【BPO外包岗位，base 城市1，接受者投递】。",
}
assert set(SAMPLE) == set(OUTSOURCE_BODY_PHRASES), "样本必须覆盖短语表全部 11 条"
for phrase, body in SAMPLE.items():
    check(f"正文含「{phrase}」", _is_outsourcing({"title": "AI产品经理", "body": body}))


# ---------------------------------------------------------------- 不许误杀
print("--- ③ 甲方语义 / FDE 驻场：必须放行 ---")
ALLOW = {
    "管理外包、众包人员": "组织管理外包、众包人员，充分发挥团队成员专业优势。",
    "自研/外包选型": "统筹 AI 算力、模型采购、自研/外包选型等资源预算。",
    "外包等成本管理": "建立模型调用、Token、人力、外包等成本管理体系。",
    "客户现场驻场调优": "主导客户现场 POC 与驻场调优，建立幻觉率等指标。",
    "阶段性驻场或出差": "根据项目需要出差或阶段性驻场。",
}
for name, body in ALLOW.items():
    check(f"放行：{name}", _is_outsourcing({"title": "AI产品经理", "body": body}), False)
check("放行：FDE 标题 + 正文写「驻场在客户业务里」",
      _is_outsourcing({"title": "FDE 前沿部署工程师",
                       "body": "FDE 驻场在客户业务里，自己写生产代码。"}), False)


# ---------------------------------------------------------------- 缓存不许冻死规则
print("--- ④ 旧缓存里的 outsourcing=False 要被重算 ---")
cached = {"outsourcing": False, "reqs": [], "core": "产品"}
jd = {"title": "ai产品经理", "body": "外包岗位 岗位简介 负责 AI 产品指标建设。"}
out = _apply_core_gate(cached, jd)
check("缓存旧值 False + 正文「外包岗位」→ 重算成 True", out["outsourcing"])


# ---------------------------------------------------------------- 集成：理由要写对外包
print("--- ⑤ tagmatch 硬开关：理由是「外包/驻场」不是「职能不对」 ---")
jd_full = {"title": "ai产品经理", "salary": "15-17K",
           "body": "外包岗位 岗位简介 负责 AI 产品的指标建设。",
           "outsourcing": True, "reqs": [], "core": "产品"}
r = tagmatch.match({"tags": []}, jd_full, band={"enabled": False})
check("decision=skip", r.get("decision"), "skip")
check("reason 里有「外包」", "外包" in (r.get("reason") or ""))
check("rule 指向外包硬开关", "外包" in (r.get("rule") or ""))

print()
if FAILED:
    print(f"FAILED {len(FAILED)}: {FAILED}")
    sys.exit(1)
print("ALL PASS")
