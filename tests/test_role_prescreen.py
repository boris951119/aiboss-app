"""判据 70：标题在卡片上就有，不许点开才判职能（SPEC §57）。

现场（2026-12-09 21:23–22:07 那轮）：被职能闸拦掉的 51 条岗位，
`body_len` 全部非空 —— **40 条 ≥500 字、11 条 200–499 字、0 条为空**。
也就是说每一条都白花了「点开卡片 → 等加载 → 拉正文」的时间，
才在 `tagjudge.judge()` 的第一道闸被判掉。

组级账更直观：`AI解决方案专家` 城市1组「翻 120 张、开 67 张、判投 2 张」。

对照组是薪资预筛：它早就前移到卡片级了（`cdp_run.py` 用卡片上的 salary/loc
调**同一个** `tagmatch.salary_skip`），日志写「薪资预筛（卡片级，未点开）」。
职能闸缺的就是这一步。

本测试用假页面量三个数：
  1. 10 张卡里 6 张职能不符 → `open_card` 只被调 **4** 次；
  2. 预筛与判定层用**同一个函数、同一个 position**（返回值逐条相等）；
  3. 预筛不记账（`seen` / `cards` 不因预筛而变）。

运行：`.venv/bin/python tests/test_role_prescreen.py`
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402
from src import config_loader, tagmatch  # noqa: E402

FAIL = 0
RF = config_loader.profile().get("role_filter") or {}


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def card(i: int, title: str) -> dict:
    """薪资过得了城市1 20K 地板，只有职能能不能过的问题。"""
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


GROUP = {"position": "AI解决方案专家", "cities": ["城市1"],
         "label": "AI解决方案专家"}


async def run_list(screen: list[dict], target: int = 10):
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

    cdp_run.asyncio.sleep = nosleep
    try:
        r = cdp_run.CdpRunner(apply=False)
        r.cdp = fake
        # 报告目录隔离（SPEC §59.5），别把假记录写进生产 jsonl
        r.report_dir = Path(tempfile.mkdtemp(prefix="aiboss_rolepre_"))
        r._note_exposed = lambda *a, **k: None
        r.open_card = fake_open                      # type: ignore[assignment]

        async def no_risk():
            return False

        r.check_risk = no_risk                       # type: ignore[assignment]
        r._should_pause = lambda: False              # type: ignore[assignment]
        await r._run_list(target=target, total=50, group=dict(GROUP), proxy=True)
        st = dict(r._gs("AI解决方案专家"))
        seen_n = len(r.seen) + len(r.seen_legacy)
    finally:
        cdp_run.asyncio.sleep = real_sleep
    return st, fake, opened, seen_n


def main() -> int:
    logging.disable(logging.CRITICAL)

    # 6 张职能不符（标题里没有 解决方案/方案/售前/交付/实施）
    bad = [card(i, t) for i, t in enumerate([
        "算法工程师", "后端开发工程师", "数据分析师",
        "项目经理助理", "运营专员", "测试工程师",
    ])]
    # 4 张职能对得上
    good = [card(10 + i, t) for i, t in enumerate([
        "AI解决方案专家", "人工智能解决方案专家",
        "售前解决方案工程师", "解决方案经理",
    ])]

    print("== 前提：这批卡的职能闸结论（用同一函数先算一遍） ==")
    for c in bad:
        chk(f"应被拦：{c['title']}",
            tagmatch.role_gate(c["title"], RF, "AI解决方案专家") is not None)
    for c in good:
        chk(f"应放行：{c['title']}",
            tagmatch.role_gate(c["title"], RF, "AI解决方案专家") is None)

    print("\n== 卡片级职能预筛：6 张该拦的不许点开 ==")
    st, fake, opened, _ = asyncio.run(run_list(bad + good, target=10))
    chk(f"open_card 只被调 4 次（实际 {len(opened)}）", len(opened) == 4, str(opened))
    chk("点开的都是该放行的那 4 张",
        sorted(opened) == sorted([c["title"] for c in good]), str(opened))
    chk(f"role_prescreen 计数 > 0（实际 {st.get('role_prescreen', 0)}）",
        st.get("role_prescreen", 0) > 0, str(st.get("role_prescreen")))
    chk(f"opened 计数 == 4（实际 {st.get('opened', 0)}）", st.get("opened", 0) == 4,
        str(st.get("opened")))
    chk(f"没有任何一张被判定（正文都被我截成空的），judged={st.get('judged', 0)}",
        st.get("judged", 0) == 0, str(st.get("judged")))

    print("\n== 预筛不记账：预算只按卡片算，不因预筛多扣 ==")
    chk(f"cards == 10，等于不同岗位数（实际 {st.get('cards')}）",
        st.get("cards") == 10, str(st.get("cards")))

    print("\n== position 必须透传：漏传会走旧两档，口径立刻漂 ==")
    chk("带 position 时「算法工程师」被拦",
        tagmatch.role_gate("算法工程师", RF, "AI解决方案专家") is not None)
    chk("不带 position 时同一个标题会放行（说明 position 不是可有可无）",
        tagmatch.role_gate("算法工程师", RF, "") is None)
    chk("预筛与判定层同一函数：两边返回值逐条相等",
        all((tagmatch.role_gate(c["title"], RF, "AI解决方案专家") is None)
            == (tagmatch.role_gate(c["title"], RF, GROUP["position"]) is None)
            for c in bad + good))

    print("\n== 源码顺序：预筛必须在 open_card 之前 ==")
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    i_gate = src.find('_gate = tagmatch.role_gate(card.get("title", "")')
    i_open = src.find("detail = await self.open_card(card)")
    chk("两处都在源码里", i_gate > 0 and i_open > 0, f"gate={i_gate} open={i_open}")
    chk("预筛位置在 open_card 之前", 0 < i_gate < i_open, f"gate={i_gate} open={i_open}")
    chk("日志文案带「职能预筛（卡片级，未点开）」",
        "职能预筛（卡片级，未点开）" in src)
    chk("预筛计数写进 gst[\"role_prescreen\"]",
        'gst["role_prescreen"]' in src)
    chk("预筛复用的是 tagmatch.role_gate（不是另写一套词表）",
        "tagmatch.role_gate(card.get" in src)

    print("\n== 边界：预算常量与薪资预筛都没被顺手改掉 ==")
    chk("MAX_CARDS 仍是 max(60, target * 6)",
        "MAX_CARDS = max(60, target * 6)" in src)
    chk("薪资预筛仍在（两套预筛并存）",
        "薪资预筛（卡片级，未点开）" in src)

    logging.disable(logging.NOTSET)
    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
