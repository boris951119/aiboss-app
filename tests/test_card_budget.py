"""判据 66：翻卡预算按「不同岗位」计，不许被重复卡吃光（SPEC 20.3）。

现场（2026-12-09 11:57:32–11:58:27 那一轮）：

    卡片级薪资预筛 112 次，只覆盖 27 个不同岗位（≈ 每岗遍历 4.1 次）
    目标 20 → MAX_CARDS 120 → 6 轮 × 20 张遍历 = 120 张预算用光
    每滚 900px 只换约 5 张新卡 → 实际只推进 27 个岗位
    结局：0 判定、0 投成，55 秒 no_progress 停

根因在 `_run_list` 的 `gst["cards"] += 1`：它对**每次遍历**都加，
包括上几轮已经看过、还在 DOM 里的那批。预算因此烧得比推进快四倍。

这组测试用假 CDP 造「多屏、相邻重叠」的列表，直接量三个数：

  1. 预算数的是不同岗位（遍历 75 次 → cards 60，不是 75）；
  2. 没有 jobid 时用「标题+公司」兜底（同一张卡重复 20 次只算 1 个）；
  3. 滚动上限 24 次（原 12 会让「按岗位计预算」之后滚动先停、预算没用完）。

运行：`.venv/bin/python tests/test_card_budget.py`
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

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def card(i: int, jobid: bool = True, title: str | None = None,
         company: str | None = None) -> dict:
    """一张低于城市1 20K 地板的卡：一定被卡片级薪资预筛拦掉，不进判定。"""
    return {"i": 0,
            "jobid": f"j{i}" if jobid else "",
            "title": title if title is not None else f"AI产品经理{i}",
            "salary": "5-8K",
            "company": company if company is not None else f"公司{i}",
            "loc": "城市1·朝阳", "applied": False, "x": 700, "y": 400}


class fake_cdp:
    """按屏回答 JS_CARDS；数滚了几次、读了几次列表。"""

    def __init__(self, screens: list[list[dict]]):
        self.screens = screens
        self.reads = 0        # 读列表次数
        self.wheels = 0       # 滚了几次

    @property
    def url(self):
        """SPEC §64 之后 `_run_city` 每张卡前读一次 URL 判断是否还在列表页。"""
        async def _u():
            return "https://www.zhipin.com/web/geek/jobs?query=test"
        return _u()

    async def eval(self, js: str):
        if "job-card-box" in js:          # JS_CARDS（含 jobid/标题/薪资）
            s = self.screens[min(self.reads, len(self.screens) - 1)]
            self.reads += 1
            return s
        return {}

    async def wheel(self, dy: int, x: float = 800, y: float = 420) -> None:
        self.wheels += 1

    async def human_move(self, x: float, y: float) -> None:
        """真 CDP 有这个方法（`open_card` 点卡前先挪鼠标）。替身不需要动。
        2026-12-11 补：薪资闸失效后卡会被点开，缺这个方法会报一个和预算
        毫无关系的 AttributeError，把真正的失败信息埋掉。"""
        return None


# 卡片的薪资范围（SPEC §75）：本文件所有卡都是 5-8K，必须被城市1 20K 地板拦掉、
# 不进判定。范围写在组上而不是靠 profile 兜底——投递链路已不再读 profile。
GROUP = {"position": "AI产品经理", "cities": ["城市1"], "label": "AI产品经理",
         "city_bands": {"城市1": {"min": 20}}}


async def run_list(screens: list[list[dict]], target: int = 10) -> tuple[dict, fake_cdp]:
    """跑一遍 `_run_list`，返回（该组计数, 假 CDP）。"""
    real_sleep = asyncio.sleep

    async def nosleep(_t=0, *a, **k):
        await real_sleep(0)

    fake = fake_cdp(screens)
    cdp_run.asyncio.sleep = nosleep
    try:
        r = cdp_run.CdpRunner(apply=False)
        r.cdp = fake
        # 报告目录必须隔离（SPEC §59.5）：否则 _save 会把假记录写进
        # data/visual/report/，下一轮 _load_seen 会当成「历史投过」占坑。
        r.report_dir = Path(tempfile.mkdtemp(prefix="aiboss_cardbudget_"))
        r._note_exposed = lambda *a, **k: None      # 曝光台账不写盘
        await r._run_list(target=target, total=50, group=dict(GROUP), proxy=True)
        st = dict(r._gs("AI产品经理"))
    finally:
        cdp_run.asyncio.sleep = real_sleep
    return st, fake


def go(screens: list[list[dict]], target: int = 10) -> tuple[dict, fake_cdp]:
    """把 async 的 run_list 拉成同步：每组断言单独跑一个事件循环。"""
    return asyncio.run(run_list(screens, target))


def main() -> int:
    logging.disable(logging.CRITICAL)

    print("== 多屏相邻重叠：预算只数不同岗位 ==")
    s1 = [card(i) for i in range(20)]           # j0-19
    s2 = [card(i) for i in range(15, 35)]       # 与 s1 重叠 5，新 15
    s3 = [card(i) for i in range(30, 50)]       # 与 s2 重叠 5，新 15
    s4 = [card(i) for i in range(45, 65)]       # 与 s3 重叠 5，新 15
    st, fake = go([s1, s2, s3, s4])
    # 遍历次数读 `scan`，不再借 `salary_prescreen`（SPEC 78.3）：静默重复之后
    # 预筛计数器只数「不同岗位」，拿它当遍历次数会把这条断言变成假红。
    traversed = st.get("scan", 0)
    chk("cards 停在预算上限 60（target 10 → max(60, 60)）", st["cards"] == 60,
        str(st["cards"]))
    chk("遍历次数多于预算（重复卡没被重复计）", traversed > st["cards"],
        f"遍历 {traversed} 次，cards {st['cards']}")
    chk("旧实现会到 75：这里必须 < 75", st["cards"] < traversed,
        f"cards={st['cards']} traversed={traversed}")
    chk("滚了 4 次（每轮结束滚一次）", fake.wheels == 4, str(fake.wheels))
    chk("一张都没进判定（全是低薪卡）", st.get("judged", 0) == 0,
        str(st.get("judged")))
    chk("重复的卡被静默（skip_repeat > 0）", st.get("skip_repeat", 0) > 0,
        str(st.get("skip_repeat")))
    chk("预筛计数只数不同岗位（≤ 预算 60）",
        st.get("salary_prescreen", 0) <= st["cards"],
        f"salary_prescreen={st.get('salary_prescreen', 0)} cards={st['cards']}")

    print("\n== 回放 11:57 那轮：27 个岗位被反复遍历 ==")
    same = [card(i) for i in range(27)]
    st2, fake2 = go([same], target=10)
    tr2 = st2.get("scan", 0)
    chk("cards 应等于 27（不是遍历次数）", st2["cards"] == 27, str(st2["cards"]))
    chk("遍历次数远多于 27", tr2 > 27, str(tr2))
    chk("滚动上限 24 生效（原 12 会早早停）", fake2.wheels == 24, str(fake2.wheels))

    print("\n== 没有 jobid 时用「标题+公司」兜底 ==")
    dup = [card(0, jobid=False, title="AI产品经理", company="同一家公司")
           for _ in range(20)]
    st3, fake3 = go([dup], target=10)
    chk("同一张无 id 的卡重复 20 次只算 1 个", st3["cards"] == 1, str(st3["cards"]))
    chk("无 id 也不影响滚动上限", fake3.wheels == 24, str(fake3.wheels))

    print("\n== 空白列表仍然滚一次（这条老行为不许丢） ==")
    st4, fake4 = go([[], [], [card(0)], same], target=10)
    chk("空屏触发滚动", fake4.wheels >= 2, str(fake4.wheels))
    chk("空屏之后还能读到卡并计数", st4["cards"] >= 1, str(st4["cards"]))

    print("\n== 上限公式没被改 ==")
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    chk("MAX_CARDS 仍是 max(60, target * 6)",
        "MAX_CARDS = max(60, target * 6)" in src)
    chk("MAX_JUDGE 仍是 max(30, target * 3)",
        "MAX_JUDGE = max(30, target * 3)" in src)
    chk("滚动上限是 MAX_SCROLLS = 24", "MAX_SCROLLS = 24" in src)
    chk("while 条件用 MAX_SCROLLS 不再写死 12",
        "scroll_rounds < MAX_SCROLLS" in src and "scroll_rounds < 12" not in src)

    logging.disable(logging.NOTSET)
    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
