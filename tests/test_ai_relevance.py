"""判据 71 / 72：「这个岗位到底是不是 AI 岗」必须单独判（SPEC §58）。

现场（2026-12-09 23:46 与 23:49，两条已真投出去、撤不回）：

  某农产品公司 · 产品经理（疆内/疆外）
    「协助品牌负责人制定产品上市方案…市场调研、产品定位」= 农产品品牌岗
  某电动车公司 · 产品企划（用户体验）
    「三轮车产品用户体验…用户旅程地图、用户调研」= 电动车用户体验岗

两份 JD 全文没提过 AI。它们能过闸的原因是：`AI产品经理` 的 role_filter 白名单
含「产品」这个宽词，而农业、两轮车都不在 domain_filter.exclude 的 11 个行业里，
整条判定链没有任何一道闸问过「这是不是 AI 岗」。

**这刀的形状是被实测逼出来的**（今日 421 条有正文的判定）：

| 方向 | 标题含 AI 投成 | 标题不含 AI 投成 | 结论 |
|---|---|---|---|
| AI产品经理 | 71 | 2（正文 AI=0，全是误投） | 标题不含的 17 条里没有一条真岗 → 可卡标题 |
| AI产品总监 | 2 | 0 | 同上 |
| AI解决方案专家 | 5 | 0 | 29 条不含里有 4 条正文 AI≥3 是真岗 → **不能卡标题** |
| FDE | 13 | 14（12 条正文有 AI） | 标题本来不写 AI → **不能卡标题** |

本测试量四个数：
  1. 词条边界：`Detail`/`Email`/`maintenance`/`Baidu` 不算命中 `AI`；
  2. 卡片级只卡三个产品方向，FDE 与 AI解决方案专家 一张都不拦；
  3. 判定层回放：91 条「标题含 AI 的 apply」掉 0 条、农产品/电动车两岗被拦、
     FDE 14 条保住 12 条、AI解决方案专家 4 条真岗放行；
  4. 源码顺序：卡片级预筛在 `open_card` 前；判定层闸在 `extract_jd` 前（省一次模型调用）。

运行：`.venv/bin/python tests/test_ai_relevance.py`
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402
from src import config_loader, tagmatch  # noqa: E402

FAIL = 0
SKIP = 0
PROFILE = config_loader.profile()
AI_CFG = PROFILE.get("ai_relevance") or {}
RF = PROFILE.get("role_filter") or {}


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def skip(name: str, why: str = "") -> None:
    global SKIP
    SKIP += 1
    print(f"  SKIP {name}  {why}")


def card(i: int, title: str) -> dict:
    """薪资过得了城市1 20K 地板，只剩 AI 相关性这一关。"""
    return {"i": i, "jobid": f"job{i}", "title": title, "salary": "20-40K",
            "company": f"公司{i}", "loc": "城市1·朝阳", "applied": False,
            "x": 700, "y": 400}


class fake_cdp:
    def __init__(self, screen: list[dict]):
        self.screen = screen
        self.reads = 0
        self.wheels = 0

    async def eval(self, js: str):
        if "job-card-box" in js:
            self.reads += 1
            return self.screen
        return {}

    async def wheel(self, dy: int, x: float = 800, y: float = 420) -> None:
        self.wheels += 1


async def run_list(screen: list[dict], position: str, target: int = 10):
    real_sleep = asyncio.sleep

    async def nosleep(_t=0, *a, **k):
        await real_sleep(0)

    fake = fake_cdp(screen)
    opened: list[str] = []

    async def fake_open(c: dict):
        opened.append(c.get("title") or "")
        # 正文 <30 字 → 走「JD 提取不完整，保守跳过」分支，不调模型
        return {"title": c.get("title") or "", "salary": c.get("salary") or "",
                "body": "", "city": "城市1", "addr": "城市1·朝阳"}

    group = {"position": position, "cities": ["城市1"], "label": position}
    cdp_run.asyncio.sleep = nosleep
    try:
        r = cdp_run.CdpRunner(apply=False)
        r.cdp = fake
        # 报告目录隔离（SPEC §59.5），别把假记录写进生产 jsonl
        r.report_dir = Path(tempfile.mkdtemp(prefix="aiboss_airel_"))
        r._note_exposed = lambda *a, **k: None
        r.open_card = fake_open                      # type: ignore[assignment]

        async def no_risk():
            return False

        r.check_risk = no_risk                       # type: ignore[assignment]
        r._should_pause = lambda: False              # type: ignore[assignment]
        await r._run_list(target=target, total=50, group=group, proxy=True)
        st = dict(r._gs(position))
    finally:
        cdp_run.asyncio.sleep = real_sleep
    return st, fake, opened


def load_day_records(day: str = "2026-12-09") -> list[dict]:
    """读当日有正文的判定记录（只读，不写）。"""
    out: list[dict] = []
    for f in sorted((ROOT / "data/visual/report").glob("visual_*.jsonl")):
        for ln in f.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("set") != "live" or r.get("dry"):
                continue
            if not (r.get("time") or "").startswith(day):
                continue
            if (r.get("body_len") or 0) <= 0:
                continue
            out.append(r)
    return out


def main() -> int:
    logging.disable(logging.CRITICAL)

    print("== 前提：配置读到了 ==")
    chk("ai_relevance.words 非空", bool(AI_CFG.get("words")), str(AI_CFG)[:80])
    chk("body_min_hits == 1", int(AI_CFG.get("body_min_hits", 0)) == 1,
        str(AI_CFG.get("body_min_hits")))
    chk("title_required_by_position 恰好是三个产品方向",
        sorted(AI_CFG.get("title_required_by_position") or [])
        == sorted(["AI产品经理", "AI产品总监", "智能体系统产品经理"]),
        str(AI_CFG.get("title_required_by_position")))
    chk("FDE 不在 title_required_by_position 里（标题本来不写 AI）",
        "FDE" not in (AI_CFG.get("title_required_by_position") or []))
    chk("AI解决方案专家 不在 title_required_by_position 里（「解决方案」是职能词）",
        "AI解决方案专家" not in (AI_CFG.get("title_required_by_position") or []))

    print("\n== 判据 71：词条边界（不加边界会误命中 Detail/Email/Baidu） ==")
    for text in ["Detail", "Email", "maintenance", "Baidu", "railway"]:
        chk(f"「{text}」不算命中 AI（实际 {tagmatch.ai_words_hit(text, AI_CFG)}）",
            tagmatch.ai_words_hit(text, AI_CFG) == 0,
            str(tagmatch.ai_words_hit(text, AI_CFG)))
    for text, want in [("AI产品经理", 1), ("AI 工程师", 1), ("ai产品", 1),
                       ("人工智能解决方案专家", 1), ("大模型产品经理", 1),
                       ("Agent开发工程师", 1), ("深度学习工程师", 1)]:
        chk(f"「{text}」命中 ≥{want}（实际 {tagmatch.ai_words_hit(text, AI_CFG)}）",
            tagmatch.ai_words_hit(text, AI_CFG) >= want,
            str(tagmatch.ai_words_hit(text, AI_CFG)))

    print("\n== 判据 71：空词表 / 缺配置时必须不启用（不许把卡全拦光） ==")
    chk("words=[] 时 ai_relevance_gate 返回 None",
        tagmatch.ai_relevance_gate("产品经理", "随便什么正文", {}, "AI产品经理") is None)
    chk("words=[] 时命中数恒 0", tagmatch.ai_words_hit("AI 人工智能", {}) == 0)

    print("\n== 判据 71：卡片级只卡产品方向，FDE 与 AI解决方案专家 一张都不拦 ==")
    CARD_CASES = [
        # (方向, 标题, 期望被拦?)
        ("AI产品经理", "公司6物产--产品经理（疆内/疆外）", True),
        ("AI产品经理", "产品企划（用户体验）", True),
        ("AI产品经理", "AI产品经理", False),
        ("AI产品经理", "产品经理（大模型方向）", False),
        ("AI产品经理", "智能体产品经理", False),
        ("AI产品总监", "AI产品总监", False),
        ("AI产品总监", "产品总监", True),
        ("FDE", "FDE 前沿部署工程师", False),
        ("FDE", "产品经理", False),          # 交给职能闸，不归这刀管
        ("AI解决方案专家", "解决方案经理", False),
        ("AI解决方案专家", "售前解决方案工程师", False),
    ]
    for pos, title, want in CARD_CASES:
        got = tagmatch.ai_relevance_gate(title, "", AI_CFG, pos) is not None
        chk(f"{pos:<10} {title:<26} -> {'拦' if got else '放行'}（期望{'拦' if want else '放行'}）",
            got == want)

    print("\n== 判据 71：假页面量 open_card 调用次数 ==")
    # 6 张标题不含 AI（AI产品经理 方向该拦）+ 4 张含 AI（该放行）
    bad = [card(i, t) for i, t in enumerate([
        "产品经理", "产品企划（用户体验）", "公司6物产--产品经理",
        "用户研究经理", "品牌产品经理", "资深产品经理",
    ])]
    good = [card(10 + i, t) for i, t in enumerate([
        "AI产品经理", "AI 产品经理（AIGC）", "智能体产品经理", "大模型产品经理",
    ])]
    st, fake, opened = asyncio.run(run_list(bad + good, "AI产品经理", target=10))
    chk(f"open_card 只被调 4 次（实际 {len(opened)}）", len(opened) == 4, str(opened))
    chk("点开的都是标题含 AI 的那 4 张",
        sorted(opened) == sorted(c["title"] for c in good), str(opened))
    chk(f"ai_prescreen 计数 > 0（实际 {st.get('ai_prescreen', 0)}）",
        st.get("ai_prescreen", 0) > 0, str(st.get("ai_prescreen")))
    chk(f"卡数按不同岗位计 10（实际 {st.get('cards')}）", st.get("cards") == 10,
        str(st.get("cards")))

    print("\n== 判据 71：FDE 方向同一批卡不许被拦（不然 14 条投成会被误杀） ==")
    st2, _, opened2 = asyncio.run(run_list(bad + good, "FDE", target=10))
    chk(f"FDE 方向 0 张被 AI 预筛拦（实际 ai_prescreen={st2.get('ai_prescreen', 0)}）",
        st2.get("ai_prescreen", 0) == 0, str(st2.get("ai_prescreen")))

    print("\n== 判据 72：判定层用原始正文，标题没命中时看正文 ==")
    JUDGE_CASES = [
        # (方向, 标题, 正文, 期望被拦?)
        ("AI产品经理", "公司6物产--产品经理（疆内/疆外）",
         "协助品牌负责人制定产品上市方案，统筹项目管理，市场调研及产品定位。", True),
        ("AI产品经理", "产品企划（用户体验）",
         "构建用户需求洞察与体验趋势研究体系，三轮车产品用户体验设计。", True),
        ("FDE", "FDE 前沿部署工程师",
         "负责客户现场部署，参与大模型应用落地，AI 效果调优。", False),
        ("FDE", "FDE-前向部署工程师（生鲜供应链方向）",
         "负责生鲜供应链系统上线与客户培训，梳理门店补货流程。", True),
        ("AI解决方案专家", "解决方案经理",
         "面向客户交付 AI 大模型方案，负责人工智能场景落地与 POC。", False),
        ("AI产品经理", "AI产品经理", "正文随便写，标题已经说明是 AI 岗。", False),
    ]
    for pos, title, body, want in JUDGE_CASES:
        got = tagmatch.ai_relevance_gate(title, body, AI_CFG, pos) is not None
        chk(f"{pos:<10} {title[:22]:<22} -> {'拦' if got else '放行'}（期望{'拦' if want else '放行'}）",
            got == want)

    print("\n== 判据 72：全量回放（今日有正文的判定记录） ==")
    recs = load_day_records()
    if len(recs) < 100:
        skip("全量回放", f"样本不足（{len(recs)} 条）")
    else:
        def blocked(r: dict) -> bool:
            return tagmatch.ai_relevance_gate(
                r.get("title") or "", r.get("body") or "", AI_CFG,
                r.get("keyword") or "") is not None

        ap = [r for r in recs if r.get("decision") == "apply"]
        ap_title_has = [r for r in ap if tagmatch.ai_words_hit(r.get("title") or "", AI_CFG) > 0]
        killed = [r for r in ap if blocked(r)]
        killed_titled = [r for r in killed if tagmatch.ai_words_hit(r.get("title") or "", AI_CFG) > 0]
        chk(f"「标题含 AI 的 apply」一条都不许掉（{len(ap_title_has)} 条，掉 {len(killed_titled)}）",
            len(killed_titled) == 0,
            str([r.get("company") for r in killed_titled])[:120])
        # 2026-12-14：原断言写死真实数据里的公司名（§79 同类毛病，公司名占位后两边对不上）。
        # 改成测结构——拦下的条目里有这两种岗位特征即成立，特征词不是公司名。
        titles = [r.get("title") or "" for r in killed]
        chk("农产品品牌岗被拦（title 含「疆内」）",
            any("疆内" in t for t in titles), str(titles)[:150])
        chk("电动车用户体验岗被拦（title 含「用户体验」）",
            any("用户体验" in t for t in titles), str(titles)[:150])

        fde_noai = [r for r in ap if r.get("keyword") == "FDE"
                    and tagmatch.ai_words_hit(r.get("title") or "", AI_CFG) == 0]
        fde_killed = [r for r in fde_noai if blocked(r)]
        chk(f"FDE 14 条「标题不含 AI」的投成至少保 12 条（实际保 {len(fde_noai) - len(fde_killed)}）",
            len(fde_noai) - len(fde_killed) >= 12,
            f"掉 {[r.get('company') for r in fde_killed]}")

        sol = [r for r in recs if r.get("keyword") == "AI解决方案专家"
               and tagmatch.ai_words_hit(r.get("title") or "", AI_CFG) == 0
               and tagmatch.ai_words_hit(r.get("body") or "", AI_CFG) >= 3]
        chk(f"AI解决方案专家 标题不含 AI 但正文 AI≥3 的 {len(sol)} 条必须放行",
            all(not blocked(r) for r in sol),
            str([r.get("company") for r in sol if blocked(r)]))

        print(f"  （参考：今日 apply {len(ap)} 条，标题含 AI {len(ap_title_has)} 条，"
              f"本闸拦 {len(killed)} 条）")

    print("\n== 源码顺序 ==")
    cdp_src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    jud_src = (ROOT / "src/tagjudge.py").read_text(encoding="utf-8")
    i_ai_card = cdp_src.find("tagmatch.ai_relevance_gate(")
    i_open = cdp_src.find("detail = await self.open_card(card)")
    chk("卡片级 AI 预筛在 open_card 之前", 0 < i_ai_card < i_open,
        f"ai={i_ai_card} open={i_open}")
    chk("卡片级日志文案带「AI 相关性预筛（卡片级，未点开）」",
        "AI 相关性预筛（卡片级，未点开）" in cdp_src)
    chk("卡片级计数写进 gst[\"ai_prescreen\"]", 'gst["ai_prescreen"]' in cdp_src)
    i_ai_judge = jud_src.find("tagmatch.ai_relevance_gate(")
    i_extract = jud_src.find("jt = extract_jd(")
    chk("判定层 AI 闸在 extract_jd 之前（省一次模型调用）",
        0 < i_ai_judge < i_extract, f"ai={i_ai_judge} extract={i_extract}")
    i_role = jud_src.find("gate = tagmatch.role_gate(")
    chk("判定层 AI 闸在 role_gate 之后（职能不对先按职能说）", 0 < i_role < i_ai_judge,
        f"role={i_role} ai={i_ai_judge}")

    print("\n== 边界：没有顺手改掉别的东西 ==")
    chk("MAX_CARDS 仍是 max(60, target * 6)",
        "MAX_CARDS = max(60, target * 6)" in cdp_src)
    chk("薪资预筛仍在", "薪资预筛（卡片级，未点开）" in cdp_src)
    chk("职能预筛仍在（两套卡片级预筛并存）",
        "职能预筛（卡片级，未点开）" in cdp_src)

    logging.disable(logging.NOTSET)
    print(f"\n失败 {FAIL} 条" + (f"，跳过 {SKIP} 条" if SKIP else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
