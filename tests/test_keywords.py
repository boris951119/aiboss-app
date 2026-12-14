"""判据 29：智能选词——词由真实搜索结果算出来，不由模型拍板。

    python tests/test_keywords.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import keywords  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def row(word: str, n: int, ok: int, parsed: int, high: float) -> dict:
    return {"position": "甲", "word": word, "why": "",
            "cities": [{"city": "城市1",
                        "stats": {"n": n, "ok": ok, "parsed": parsed,
                                  "p50_high": high}}]}


def main() -> int:
    print("判据 29-1｜方向名永远在候选里（对照组不能被模型删掉）")
    old_chat = keywords.llm_client.chat
    keywords.llm_client.chat = lambda *a, **k: {"words": []}  # type: ignore[assignment]
    try:
        c = keywords.candidates([{"position": "AI产品经理"}, {"position": "智能体系统产品经理"}])
        chk("两个方向都在", set(c) == {"AI产品经理", "智能体系统产品经理"}, str(c))
        chk("各有一条方向名候选", all(len(v) == 1 for v in c.values()), str(c))
        chk("标成 name 来源", all(v[0]["from"] == "name" for v in c.values()), str(c))
    finally:
        keywords.llm_client.chat = old_chat  # type: ignore[assignment]

    print("\n判据 29-2｜模型给的词要验过才算，不能自己拍板")

    def fake_chat(*a, **k):
        return {"words": [{"position": "甲", "candidates": [
            {"word": "甲", "why": "对照"},
            {"word": "乙词", "why": "更具体"},
            {"word": "多智能体协作", "why": "能力词"},
            {"word": "", "why": "空词"},
        ]}]}

    keywords.llm_client.chat = fake_chat  # type: ignore[assignment]
    try:
        c = keywords.candidates([{"position": "甲"}])
        words = [x["word"] for x in c["甲"]]
        chk("方向名排第一", words[0] == "甲", str(words))
        chk("模型词进候选", "乙词" in words, str(words))
        chk("空词被丢", "" not in words, str(words))
        chk("重复的对照词不重复加", words.count("甲") == 1, str(words))
    finally:
        keywords.llm_client.chat = old_chat  # type: ignore[assignment]

    print("\n判据 29-3｜选词看真实过门率，不看模型给了几个")
    picked = keywords.pick([row("甲", 15, 2, 15, 13),
                            row("乙词", 15, 14, 15, 40)])
    chk("选过门率高的", picked["甲"]["word"] == "乙词", str(picked))
    chk("带上依据", picked["甲"]["ok_ratio"] == 0.933 and
        picked["甲"]["p50_high"] == 40.0, str(picked))
    chk("n 带出来对账", picked["甲"]["n"] == 15, str(picked))

    print("\n判据 29-4｜过门率相同才比薪资")
    picked = keywords.pick([row("甲", 10, 8, 10, 50), row("乙词", 10, 8, 10, 30)])
    chk("同过门率选高薪", picked["甲"]["word"] == "甲", str(picked))

    print("\n判据 29-5｜_model 失败时仍能选方向名")
    picked = keywords.pick([row("甲", 15, 7, 15, 20)])
    chk("只剩一个也选得出来", picked["甲"]["word"] == "甲", str(picked))
    chk("摘要能说清", "甲" in keywords.brief(picked) and "过门" in keywords.brief(picked),
        keywords.brief(picked))
    chk("空结果有兜底话", keywords.brief({}) != "", keywords.brief({}))

    print(f"\n{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
