"""判据 34：专业事实核对（「我是否符合任职要求」上最后一个静默放行口）。

改前：`_fact_ok` 末尾一句 `return True, "未识别的事实要求，按满足处理"`。
JD 写「本科及以上学历，计算机相关专业」，简历专业是物流工程，照样判满足，
而且理由里连提都不提。这是"分析结果不准"里最难被发现的一种——**不是判错，
是根本没判**。

改后：专业是可核对的硬事实（简历里有 major 字段），判得清就判；
判不清（专业归不到门类、要求没点名专业）仍放行，不拿未知信息卡人。

纯函数，不调模型。

    python tests/test_major_fact.py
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
from src.tags import _major_group, _major_ok, is_major_fact  # noqa: E402

OK = 0
FAIL = 0

# 真实简历：城市2大学仁爱学院 物流工程（工学门类）
RESUME = {"degree": "本科", "years": 8, "major": "物流工程", "tags": []}


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    print("== 认得出来：哪些 fact 是专业要求 ==")
    check("「计算机相关专业」是专业要求",
          is_major_fact("计算机相关专业", "本科及以上学历，计算机相关专业"))
    check("「临床医学」是专业要求", is_major_fact("临床医学", "临床医学专业，本科以上"))
    check("「计算机科学」是专业要求", is_major_fact("计算机科学", "本科及以上学历，计算机科学、工学或相关领域"))
    check("「熟悉计算机基础」不是专业要求（那是技能）",
          not is_major_fact("计算机", "熟悉计算机基础，能做数据分析"))
    check("degree / years 不被当成专业",
          not is_major_fact("degree", "本科及以上学历，计算机相关专业"))
    check("福利类 fact 不会被误认", not is_major_fact("五险一金", "五险一金、双休"))

    print("== 判得准：门类比对 ==")
    check("物流工程归到工学", _major_group("物流工程") == "工学", _major_group("物流工程"))
    check("临床医学归到医学", _major_group("临床医学") == "医学", _major_group("临床医学"))
    ok, note = _major_ok("计算机科学", "本科及以上学历，计算机科学、工学或相关领域", RESUME)
    check("「工学或相关领域」→ 物流工程满足", ok, note)
    ok, note = _major_ok("计算机相关专业", "本科及以上学历，计算机相关专业", RESUME)
    check("「计算机相关专业」→ 物流工程不符", not ok, note)
    check("理由写清简历专业与要求门类", not ok and "物流工程" in note and "计算机" in note, note)
    ok, note = _major_ok("金融", "经济、金融相关专业，硕士以上", RESUME)
    check("「经济、金融相关专业」→ 不符，且「相关」不是万能放行", not ok, note)
    ok, note = _major_ok("计算机相关专业", "本科及以上学历，计算机相关专业优先", RESUME)
    check("写了「优先」就是加分项，不卡人", ok and "加分" in note, note)

    print("== 判不了就放行：不拿未知信息卡人 ==")
    ok, note = _major_ok("计算机专业", "计算机专业", {"major": ""})
    check("简历没写专业 → 放行", ok and "未写专业" in note, note)
    ok, note = _major_ok("计算机专业", "计算机专业", {"major": "某某交叉学科"})
    check("专业归不到门类 → 放行", ok and "归不到门类" in note, note)
    ok, note = _major_ok("理工类", "理工类专业，本科以上", RESUME)
    check("要求只写「理工类」这类泛称 → 放行", ok, note)

    print("== 判定层：专业不符记待沟通，不单独否决 ==")
    old = llm_client.embed
    llm_client.embed = lambda texts: [[1.0, 0.0] for _ in texts]
    try:
        idx = {"names": [], "vecs": []}
        # 只有学历 + 专业两条事实：学历过、专业不符 → 应判可投并写"专业待沟通"
        m = tagmatch.match(
            RESUME,
            {"title": "AI产品经理", "salary": "", "body": "", "outsourcing": False,
             "reqs": [{"tag": "degree", "kind": "fact", "quote": "本科及以上学历"},
                      {"tag": "计算机相关专业", "kind": "fact",
                       "quote": "本科及以上学历，计算机相关专业"}]},
            idx, use_bridge=False, band={"enabled": False})
        check("专业不符不单独否决", m["decision"] == "apply", m["reason"])
        check("理由里点名专业待沟通", "专业待沟通" in m["reason"], m["reason"])
        check("专业这条不标成硬闸",
              all(not x.get("gate") for x in m["missing"] if x.get("major")),
              str([(x["tag"], x["gate"]) for x in m["missing"]]))
        check("学历/年限仍是硬闸（不能被专业一起放宽）",
              tagmatch._fact_ok({"tag": "degree", "quote": "硕士及以上学历"},
                                RESUME)[0] is False)
    finally:
        llm_client.embed = old

    print(f"\n判据 34：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
