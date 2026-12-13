"""行业簇门禁：同行业经验可迁移，跨行业不可（判据 37）。

背景：`微信生态`「小智」「企业办公AI」三个岗位人判该投，规则却以
「核心条件不满足：<标题词>」判跳；而「功率件」「车队」「具身智能」
确实该跳。区别不在词本身，在于**跨不跨行业**。

这条替代了「标题里出现什么词就当门槛」——后者会把对方公司内部产品名
（小智）也变成门槛。离线实测：一律降级净亏 2 条（放开 3 条漏投的同时
放进 3 条真不符），按行业簇判净 +2 且不放进任何一条真不符。

用 `python3 tests/test_industry_gate.py` 跑，全部断言为真时退出码 0。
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

from src.tagmatch import _fact_ok  # noqa: E402
from src.tags import (industry_foreign, industry_of,  # noqa: E402
                      resume_industry)


FAILED = []


def check(name: str, got, want=True) -> None:
    ok = got == want
    if not ok:
        FAILED.append(name)
    print(f"{'PASS' if ok else 'FAIL'}  {name}"
          + ("" if ok else f"   got={got!r} want={want!r}"))


print("--- 简历属于哪个行业 ---")
check("简历行业 = AI软件", resume_industry(), "AI软件")

print("\n--- 同行业：产品能力可迁移，不按硬门槛 ---")
for w in ("微信生态", "企业办公AI", "企业级办公AI", "AI 大模型应用"):
    check(f"{w} 不是跨行业", industry_foreign(w), False)

print("\n--- 认不出行业的词：不拿未知信息卡人 ---")
check("小智（对方内部产品名）不判跨行业", industry_foreign("小智"), False)
check("小智认不出行业簇", industry_of("小智"), "")

print("\n--- 跨行业：真缺，仍按硬门槛拦 ---")
for w in ("功率件", "二三极管", "电子元器件", "车队", "具身智能", "半导体"):
    check(f"{w} 是跨行业", industry_foreign(w), True)

print("\n--- 年限的领域证据要看简历全文，不能只看标签 ---")
R = {"degree": "本科", "years": 8, "major": "物流工程"}
check("3年以上企业级办公AI经验（简历写的是「独立研发」，在全文里）",
      _fact_ok({"tag": "years", "kind": "fact",
                "quote": "本科及以上学历，3年以上企业级办公AI、数字化办公、"
                         "企业SaaS AI相关研发管理经验"}, R)[0])
check("年限不够仍然判缺",
      _fact_ok({"tag": "years", "kind": "fact",
                "quote": "10年以上研发管理经验"}, R)[0], False)

print(f"\n{'全部通过' if not FAILED else '失败 ' + str(len(FAILED)) + ' 条'}：{FAILED}")
sys.exit(1 if FAILED else 0)
