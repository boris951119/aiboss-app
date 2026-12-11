#!/usr/bin/env python3
"""判据 94：页面离开列表页必须切回，切回不扣滚动预算，切不回当场报错。

对应 SPEC §64.3（2026-12-10 那轮 3 分 31 秒只投成 1 个、整轮 no_progress 的根因）。

跑法：.venv/bin/python tests/test_nav_back.py
不碰真机、不连 Chrome：`_recover_left_list` 只依赖 `self.cdp.url` / `.eval`。
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cdp_run                       # noqa: E402
from cdp_run import JS_NAV_JOBS      # noqa: E402

CHAT = "https://www.zhipin.com/web/geek/chat"
JOBS = "https://www.zhipin.com/web/geek/jobs?city=101030100&query=AI产品经理"
DETAIL = "https://www.zhipin.com/web/geek/job_detail/?securityId=abc"

ok = 0
bad = 0


def chk(cond: bool, name: str, extra: str = "") -> None:
    global ok, bad
    if cond:
        ok += 1
        print(f"  ok   {name}")
    else:
        bad += 1
        print(f"  FAIL {name} {extra}")


class FakeCdp:
    """url 固定，eval 只回答 JS_NAV_JOBS 那一条，其余一律记下来。"""

    def __init__(self, url: str, nav: str = "clicked"):
        self._url = url
        self.nav = nav
        self.scripts: list[str] = []
        self.wheels = 0

    @property
    async def url(self):
        return self._url

    async def eval(self, script: str, *a, **k):
        self.scripts.append(script)
        if script is JS_NAV_JOBS:
            return self.nav
        return None

    async def wheel(self, *a, **k):
        self.wheels += 1


def new_runner(cdp) -> "cdp_run.CdpRunner":
    r = object.__new__(cdp_run.CdpRunner)     # 绕过 __init__ 的 IO
    r.cdp = cdp
    r._nav_backs = 0
    return r


def call(runner) -> tuple:
    """跑一次 _recover_left_list，返回 (结果 or 异常, 异常)。"""
    try:
        return asyncio.run(runner._recover_left_list()), None
    except Exception as e:      # noqa: BLE001
        return None, e


# ---------------------------------------------------------------- 场景 1
print("场景 1：页面在聊天页 + 导航点得动 → 切回，且不扣滚动预算")
cdp = FakeCdp(CHAT, nav="clicked")
r = new_runner(cdp)
real_uniform = cdp_run.random.uniform
cdp_run.random.uniform = lambda a, b: 0.0        # 2-3 秒等待压成 0，别让测试等
try:
    got, err = call(r)
finally:
    cdp_run.random.uniform = real_uniform
chk(err is None, "不抛异常", repr(err))
chk(got is True, "返回 True（调用方据此 continue）", repr(got))
chk(cdp.scripts == [JS_NAV_JOBS], "只点了一次导航，没干别的", str(len(cdp.scripts)))
chk(cdp.wheels == 0, "没有滚轮（切回不该往下走到滚动加载）", str(cdp.wheels))
chk(any(JS_NAV_JOBS is s for s in cdp.scripts), "确实调了 JS_NAV_JOBS")

# 详情页也算离开列表（§52.2 第 2 条：/web/geek/job_detail/ 含 /web/geek/job 前缀）
print("场景 1b：页面在职位详情页 → 也要切回")
cdp = FakeCdp(DETAIL, nav="clicked")
r = new_runner(cdp)
cdp_run.random.uniform = lambda a, b: 0.0
try:
    got, err = call(r)
finally:
    cdp_run.random.uniform = real_uniform
chk(got is True and err is None, "详情页判为离开列表", f"{got!r} {err!r}")

# ---------------------------------------------------------------- 场景 2
print("场景 2：页面在聊天页 + 连续 2 次点不动 → 第 2 次要抛错")
cdp = FakeCdp(CHAT, nav="no-nav")
r = new_runner(cdp)
got1, err1 = call(r)
chk(got1 is False and err1 is None, "第 1 次不抛，返回 False（允许一次加载中）",
    f"{got1!r} {err1!r}")
got2, err2 = call(r)
chk(err2 is not None, "第 2 次抛异常", "没抛")
if err2 is not None:
    msg = str(err2)
    chk(isinstance(err2, RuntimeError), "异常类型是 RuntimeError", type(err2).__name__)
    chk("web/geek/chat" in msg, "消息里带当前 URL", msg[:60])
    chk("职位" in msg, "消息里说清少的是「职位」导航", msg[:60])

print("场景 2b：点不动一次之后又点得动 → 计数清零，不误报")
cdp = FakeCdp(CHAT, nav="no-nav")
r = new_runner(cdp)
call(r)
cdp.nav = "clicked"
cdp_run.random.uniform = lambda a, b: 0.0
try:
    got, err = call(r)
finally:
    cdp_run.random.uniform = real_uniform
chk(got is True and err is None, "clicked 之后回到正常切回", f"{got!r} {err!r}")
chk(r._nav_backs == 0, "计数已清零", str(r._nav_backs))

# ---------------------------------------------------------------- 场景 3
print("场景 3：页面在列表页但没卡 → 交回原逻辑（滚轮），不许点导航")
cdp = FakeCdp(JOBS, nav="clicked")
r = new_runner(cdp)
got, err = call(r)
chk(got is False and err is None, "列表页返回 False（调用方继续走滚轮）", f"{got!r} {err!r}")
chk(cdp.scripts == [], "列表页上没点任何导航", str(len(cdp.scripts)))
chk(r._nav_backs == 0, "计数保持 0", str(r._nav_backs))

# ---------------------------------------------------------------- 场景 4
print("场景 4：主循环里切回之后必须 continue，不许落到滚轮那一行")
src = Path(cdp_run.__file__).read_text(encoding="utf-8")
i = src.index("if not cards:")
seg = src[i:i + 900]
chk("_recover_left_list()" in seg, "取卡为空的分支里调了 _recover_left_list")
chk("continue" in seg.split("列表暂时没有卡片")[0], "切回成功就 continue（在滚轮之前）")
j_rec = seg.index("_recover_left_list()")
j_scroll = seg.index("scroll_rounds += 1")
chk(j_rec < j_scroll, "切回判定在 scroll_rounds += 1 之前", f"{j_rec} vs {j_scroll}")

# 聊天页上那个搜索框是「搜索30天内的联系人」，不许拿它搜职位
chk("search-input" not in src[i:i + 900], "取卡为空的分支里没有碰搜索框")
chk("fill" not in src[i:i + 900] and "insertText" not in src[i:i + 900],
    "取卡为空的分支里没有打字动作")

print()
print(f"通过 {ok}，失败 {bad}")
raise SystemExit(0 if bad == 0 else 1)
