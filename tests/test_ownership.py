"""判据 27：证据三档——「独立主导 / 参与过 / 只在技能表里」。

四格实验里 14B 与 DS 的两处分歧，根因都不是模型大小，是证据强度口径：
- 「卫星设计、布局、走线工具」在 JD 里，但简历只在技能表写过类似词；
- 「方案规划 + 客户交付」≈ 售前，DS 接受，14B 要「做过 TOB 售前」的直接证据。

这套判定只认**证据原文里的动作**，不猜、不靠模型自由发挥。
判不出来留空，**空不参与门槛**——老标签不会被新规则突然否掉。

    python tests/test_ownership.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import tags, tagmatch  # noqa: E402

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


def main() -> int:
    print("判据 27-1｜从证据原文分档，不从标签名称猜")
    cases = [
        ("主导过两个多智能体产品", "experience", "led"),
        ("独立负责完整链路", "experience", "led"),
        ("牵头证据筛选模块", "experience", "led"),
        ("参与过 RAG 链路搭建", "experience", "contributed"),
        ("协助完成模型评测", "experience", "contributed"),
        ("RAG", "tech", "listed"),
        ("Docker", "tool", "listed"),
        ("擅长用评测驱动产品迭代：推动闭环", "tech", ""),
        ("", "experience", ""),
    ]
    for ev, kind, want in cases:
        got = tags.classify_ownership({"kind": kind, "evidence": ev})
        chk(f"{kind}「{ev[:12]}」→ {want or '空'}", got == want, f"got {got!r}")

    print("\n判据 27-2｜人工改过的不许被回填覆盖")
    tmp = Path(tempfile.mkdtemp(prefix="own_"))
    old_dir = tags.TAG_DIR
    tags.TAG_DIR = tmp
    try:
        (tmp / "resume_tags.json").write_text(json.dumps({"tags": [
            {"name": "甲", "kind": "experience", "evidence": "主导过", "ownership": "contributed"},
            {"name": "乙", "kind": "tech", "evidence": "Docker", "ownership": ""},
        ]}), encoding="utf-8")
        n = tags.backfill_ownership()
        data = json.loads((tmp / "resume_tags.json").read_text(encoding="utf-8"))
        chk("只补空的", n == 1, str(n))
        chk("人工写的 contributed 保住", data["tags"][0]["ownership"] == "contributed",
            str(data["tags"][0]))
        chk("空的补成 listed", data["tags"][1]["ownership"] == "listed",
            str(data["tags"][1]))
        chk("再跑一次不重复写", tags.backfill_ownership() == 0)
    finally:
        tags.TAG_DIR = old_dir

    print("\n判据 27-3｜匹配时按证据强度拦，不让技能表冒充做过")
    old_embed = tagmatch.llm_client.embed
    old_profile = tagmatch.config_loader.profile

    def fake_embed(texts):
        return [[1.0, 0.0] if t == "RAG 技术" else [0.0, 1.0] for t in texts]

    tagmatch.llm_client.embed = fake_embed  # type: ignore[assignment]
    tagmatch.config_loader.profile = lambda: {}  # type: ignore[assignment]

    def check(own: str, quote: str = "RAG 技术") -> dict:
        resume = {"headline": "", "years": 8, "degree": "本科", "cities": ["城市1"],
                  "tags": [{"name": "RAG 技术", "kind": "tech",
                            "evidence": "主导过", "ownership": own}]}
        jd = {"title": "AI产品经理", "salary": "30-50K", "city": "城市1", "body": "",
              "reqs": [{"tag": "RAG 技术", "kind": "must", "quote": quote,
                        "gate": True, "logic": "single"}]}
        return tagmatch.match(resume, jd,
                              index={"names": ["RAG 技术"], "vecs": [[1.0, 0.0]]},
                              band={"enabled": False}, use_bridge=False)

    try:
        r = check("listed")
        chk("只在技能表里 → gate 不满足", r["decision"] == "skip", r["reason"])
        chk("理由说清是技能表问题", any("技能表" in (m.get("ownership_note") or "")
                                    for m in r["missing"]), str(r["missing"]))

        r = check("led")
        chk("独立主导 → 通过", r["decision"] == "apply", r["reason"])

        r = check("contributed", "有 RAG 技术经验")
        chk("参与过 + 普通要求 → 通过", r["decision"] == "apply", r["reason"])

        r = check("contributed", "需独立主导 RAG 技术")
        chk("参与过 + 要求独立主导 → 不通过", r["decision"] == "skip", r["reason"])
        chk("理由说清是参与过", any("参与过" in (m.get("ownership_note") or "")
                                 for m in r["missing"]), str(r["missing"]))

        r = check("")
        chk("老标签没写证据强度 → 不拦（向后兼容）", r["decision"] == "apply", r["reason"])

        print("\n判据 27-4｜证据强度被判掉的项不许被能力等效救回来")
        import src.bridge as bridge_mod

        old_bridge = bridge_mod.bridge

        def boom(*a, **k):
            raise AssertionError("不该走桥接")

        bridge_mod.bridge = boom  # type: ignore[assignment]
        try:
            r = tagmatch.match(
                {"headline": "", "years": 8, "degree": "本科", "cities": ["城市1"],
                 "tags": [{"name": "RAG 技术", "kind": "tech",
                           "evidence": "RAG", "ownership": "listed"}]},
                {"title": "AI产品经理", "salary": "30-50K", "city": "城市1", "body": "",
                 "reqs": [{"tag": "RAG 技术", "kind": "must", "quote": "RAG 技术",
                           "gate": True, "logic": "single"}]},
                index={"names": ["RAG 技术"], "vecs": [[1.0, 0.0]]},
                band={"enabled": False}, use_bridge=True)
            chk("no bridge call / 仍然 skip", r["decision"] == "skip", r["reason"])
        finally:
            bridge_mod.bridge = old_bridge  # type: ignore[assignment]
    finally:
        tagmatch.llm_client.embed = old_embed  # type: ignore[assignment]
        tagmatch.config_loader.profile = old_profile  # type: ignore[assignment]

    print(f"\n{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
