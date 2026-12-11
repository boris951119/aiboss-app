"""判据 62：任职条件按「且」判、硬条件不满足就拒（SPEC 51）。

2026-12-09 真跑验收：30-60K 段真投 47 条里 36 条带 must 缺失。
「年龄30-40，有四大咨询公司经验」抽取层抽对了两个 tag，却被
`_merge_same_quote` 合并成 or，四大咨询被吞进 alts——既不单独判，
也不出现在证据里。这一刀拆开并列条件，并让硬条件不满足直接拒。

纯函数测试，不调模型（embed 打桩）。

    python tests/test_hard_requirements.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import llm_client, tagmatch, tags  # noqa: E402

OK = 0
FAIL = 0
BAND = {"by_city": {}, "min": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}" + (f"   {detail}" if detail else ""))


RESUME = {"degree": "本科", "years": 8, "headline": "AI 产品经理",
          "tags": [{"name": "多智能体产品", "kind": "experience",
                    "evidence": "主导智能体产品设计与落地"},
                   {"name": "产品规划", "kind": "experience",
                    "evidence": "负责产品规划、需求分析"}]}

_NAMES = ["多智能体产品", "产品规划"]
_VECS = [[1.0, 0.0], [1.0, 0.0]]
_HIT_WORDS = ("需求分析", "产品规划", "产品策略", "数据分析", "多智能体", "智能体")


def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [[1.0, 0.0] if any(w in t for w in _HIT_WORDS) else [0.0, 1.0]
            for t in texts]


def _index() -> dict:
    return {"names": _NAMES, "vecs": _VECS}


def _req(tag: str, kind: str = "must", quote: str = "") -> dict:
    return {"tag": tag, "kind": kind, "quote": quote or tag,
            "logic": "single", "alts": [], "gate": False}


def test_merge_and() -> None:
    print("\n[合并] 并列条件不许合并成或")
    reqs = [_req("年龄30-40", quote="年龄30-40，有四大咨询公司经验。"),
            _req("四大咨询公司经验", quote="年龄30-40，有四大咨询公司经验。")]
    merged = tagmatch._merge_same_quote(reqs)
    check("两条独立，不合并", len(merged) == 2, str(merged))
    check("没有 logic=or", all(x.get("logic") != "or" for x in merged))
    check("四大咨询仍独立成条", any("四大咨询" in x["tag"] for x in merged))


def test_merge_or() -> None:
    print("\n[合并] 真「或」列举保持合并")
    q = "有 A、B 或 C 经验"
    reqs = [_req("A经验", quote=q), _req("B经验", quote=q), _req("C经验", quote=q)]
    merged = tagmatch._merge_same_quote(reqs)
    check("或列举合并成一条", len(merged) == 1, str(merged))
    check("logic=or", merged[0].get("logic") == "or")
    check("alts 三条齐全", len(merged[0].get("alts") or []) == 3)


def test_headers() -> None:
    print("\n[标题] 基本条件补进要求段标题")
    check("含任职条件", "任职条件" in tags.REQ_HEADERS_STRONG)
    check("含任职要求", "任职要求" in tags.REQ_HEADERS_STRONG)
    check("含基本条件", "基本条件" in tags.REQ_HEADERS_STRONG)


def test_hard_reject() -> None:
    print("\n[拒] 硬条件不满足直接 skip")
    old = llm_client.embed
    llm_client.embed = _fake_embed
    try:
        jd = {"title": "AI人工智能总监", "salary": "30-60K",
              "reqs": [_req("四大咨询公司经验", quote="有四大咨询公司经验。")]}
        r = tagmatch.match(RESUME, jd, _index(), band=BAND, position="AI产品总监")
        check("判 skip", r["decision"] == "skip", str(r["decision"]))
        check("理由含四大咨询", "四大咨询" in r["reason"], r["reason"])
        check("缺失里能看到四大咨询",
            any("四大咨询" in (e.get("tag") or "") for e in r["missing"]))
    finally:
        llm_client.embed = old


def test_default_ok() -> None:
    print("\n[豁免] 国籍与外派默认满足")
    old = llm_client.embed
    llm_client.embed = _fake_embed
    try:
        for tag, word in [("中国国籍", "国籍"), ("外派接受度", "外派")]:
            jd = {"title": "AI产品经理", "salary": "20-30K",
                  "reqs": [_req(tag, quote=f"要求：{word}相关。")]}
            r = tagmatch.match(RESUME, jd, _index(), band=BAND, position="AI产品经理")
            check(f"{tag} 不拒", r["decision"] == "apply", r["reason"])
            check(f"{tag} 标 default_ok",
                any(x.get("via") == "default_ok" for x in r["matched"]))
    finally:
        llm_client.embed = old


def test_no_false_reject() -> None:
    print("\n[不误杀] 能命中的硬条件照常 apply")
    old = llm_client.embed
    llm_client.embed = _fake_embed
    try:
        jd = {"title": "AI产品经理", "salary": "20-30K",
              "reqs": [_req("产品规划", quote="负责产品规划、需求分析")]}
        r = tagmatch.match(RESUME, jd, _index(), band=BAND, position="AI产品经理")
        check("命中硬条件判 apply", r["decision"] == "apply", r["reason"])
    finally:
        llm_client.embed = old


def test_four_consulting_real() -> None:
    print("\n[真JD] 缓存里的四大咨询条目")
    cache = ROOT / "knowledge" / "tags" / "jd"
    found = None
    for f in cache.glob("*.json"):
        import json
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for r in d.get("reqs") or []:
            if "四大咨询" in str(r.get("tag") or ""):
                found = r
                break
        if found:
            break
    check("缓存里有四大咨询 tag", found is not None)
    if found:
        merged = tagmatch._merge_same_quote(
            [_req("年龄30-40", "must", found["quote"]),
             _req("四大咨询公司经验", "must", found["quote"])])
        check("真JD的quote不被合并", len(merged) == 2, str(merged))


def main() -> None:
    test_merge_and()
    test_merge_or()
    test_headers()
    test_hard_reject()
    test_default_ok()
    test_no_false_reject()
    test_four_consulting_real()
    print(f"\n通过 {OK} / 失败 {FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
