"""判据 73/74：卡片预算按「城市」各自记（SPEC §59.3 / §59.4）。

现场（2026-12-10 00:20:28–00:23:05，157 秒，0 投成）：

    池子「城市2 × AI产品经理」：翻 120 张、新 30 张
    池子「城市1 × AI产品经理」：翻 0 张          ← 一张没翻
    池子「城市2 × AI解决方案专家」：翻 72 张、新 14 张
    池子「城市1 × AI解决方案专家」：翻 0 张      ← 一张没翻
    组级日志：「翻 120 张卡」= 城市2把 MAX_CARDS=120 吃光了

根因：预算计数挂在**组级** `gst["cards"]` 上，两个城市共用一份。
城市2吃满 120，城市1进 `_run_list` 时 while 条件立刻为假 → 直接 return。

这组测试量三个数：

  1. 城市2吃满 120 张之后，同一个 runner 换到城市1还能翻到卡（返回 > 0）；
  2. 组级 `cards` 是两城市之和（日志展示口径不变）；
  3. 一张卡都没翻时返回 0，且调用处是「used > 0 才记台账」。

运行：`.venv/bin/python tests/test_city_budget.py`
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


def card(i: int, jobid: bool = True) -> dict:
    """薪资 5-8K：一定被卡片级薪资预筛拦掉，不点开、不判、不落盘。"""
    return {"i": 0,
            "jobid": f"j{i}" if jobid else "",
            "title": f"AI产品经理{i}",
            "salary": "5-8K",
            "company": f"公司{i}",
            "loc": "城市1·朝阳", "applied": False, "x": 700, "y": 400}


class fake_cdp:
    """按屏回答 JS_CARDS；数读了几次、滚了几次。"""

    def __init__(self, screens: list[list[dict]]):
        self.screens = screens
        self.reads = 0
        self.wheels = 0

    @property
    def url(self):
        """SPEC §64 之后 `_run_city` 每张卡前读一次 URL 判断是否还在列表页。"""
        async def _u():
            return "https://www.zhipin.com/web/geek/jobs?query=test"
        return _u()

    async def eval(self, js: str):
        if "job-card-box" in js:
            s = self.screens[min(self.reads, len(self.screens) - 1)]
            self.reads += 1
            return s
        return {}

    async def wheel(self, dy: int, x: float = 800, y: float = 420) -> None:
        self.wheels += 1

    async def human_move(self, x: float, y: float) -> None:
        """真 CDP 有这个方法（`open_card` 点卡前先挪鼠标）。替身不需要动。"""
        return None


# 卡片的薪资范围（SPEC §75）：本文件所有卡都是 5-8K，必须被地板拦掉、不进判定。
# 范围写在组上——投递链路已不再读 profile 的城市表兜底。
GROUP = {"position": "AI产品经理", "cities": ["城市2", "城市1"], "label": "AI产品经理",
         "city_bands": {"城市2": {"min": 13}, "城市1": {"min": 20}}}


def new_runner() -> cdp_run.CdpRunner:
    r = cdp_run.CdpRunner(apply=False)
    # 报告目录隔离（SPEC §59.5）
    r.report_dir = Path(tempfile.mkdtemp(prefix="aiboss_citybudget_"))
    return r


async def _run_city(r: cdp_run.CdpRunner, screens: list[list[dict]],
                    target: int = 20) -> int:
    r.cdp = fake_cdp(screens)
    used = await r._run_list(target=target, total=0, group=dict(GROUP), proxy=True)
    return int(used or 0)


async def two_cities() -> tuple[int, int, dict]:
    """城市2吃满 → 城市1接着跑，返回（城市2张数, 城市1张数, 组级计数）。"""
    real_sleep = asyncio.sleep

    async def nosleep(_t=0, *a, **k):
        await real_sleep(0)

    cdp_run.asyncio.sleep = nosleep
    try:
        r = new_runner()
        # 城市2：10 屏 × 20 张，预算 120 一定先到（第 6 屏就该停）
        tj = [[card(k * 20 + i) for i in range(20)] for k in range(10)]
        used_tj = await _run_city(r, tj)
        # 城市1：全新 jobid，5 张
        bj = [[card(1000 + i) for i in range(5)]]
        used_bj = await _run_city(r, bj)
        st = dict(r._gs("AI产品经理"))
        return used_tj, used_bj, st
    finally:
        cdp_run.asyncio.sleep = real_sleep


async def empty_city() -> tuple[int, int]:
    """列表恒空：一张都翻不到，返回（张数, 滚动次数）。"""
    real_sleep = asyncio.sleep

    async def nosleep(_t=0, *a, **k):
        await real_sleep(0)

    cdp_run.asyncio.sleep = nosleep
    try:
        r = new_runner()
        r.cdp = fake_cdp([[]])
        used = await r._run_list(target=20, total=0, group=dict(GROUP), proxy=True)
        return int(used or 0), r.cdp.wheels
    finally:
        cdp_run.asyncio.sleep = real_sleep


def main() -> int:
    logging.disable(logging.CRITICAL)

    print("== 城市2吃满 120 张之后，城市1还能不能翻 ==")
    tj, bj, st = asyncio.run(two_cities())
    chk("城市2拿满城市预算 120", tj == 120, f"实际 {tj}")
    chk("城市1还能翻到卡（>0）", bj > 0, f"实际 {bj}")
    chk("城市1拿到自己的那一份，不是被城市2挤成 0", bj == 5, f"实际 {bj}")
    chk("组级 cards = 两城市之和（125）", st.get("cards") == 125,
        f"实际 {st.get('cards')}")
    chk("组配额没被城市化：round_success 仍按组算", st.get("round_success") == 0,
        f"实际 {st.get('round_success')}")

    print("\n== 一张都翻不到时返回 0（调用处据此不记台账）==")
    used, wheels = asyncio.run(empty_city())
    chk("返回 0", used == 0, f"实际 {used}")
    chk("滚动到上限 24 次才放弃", wheels == 24, f"实际 {wheels}")

    print("\n== 源码契约：预算用城市级、记账看返回值 ==")
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    chk("while 条件用 city_used < MAX_CARDS",
        "city_used < MAX_CARDS" in src and 'gst["cards"] < MAX_CARDS' not in src)
    chk("内层 break 也用 city_used", "city_used >= MAX_CARDS" in src)
    chk("_run_list 返回 city_used", "return city_used" in src)
    i_if = src.find("if used > 0:")
    i_rec = src.find("self._note_pool(city, kw, n1[0]")
    chk("「used > 0」的判断排在 _note_pool 之前", 0 <= i_if < i_rec,
        f"if={i_if} note={i_rec}")
    chk("预算数值没变：MAX_CARDS = max(60, target * 6)",
        "MAX_CARDS = max(60, target * 6)" in src)
    chk("预算数值没变：MAX_SCROLLS = 24", "MAX_SCROLLS = 24" in src)

    logging.disable(logging.NOTSET)
    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
