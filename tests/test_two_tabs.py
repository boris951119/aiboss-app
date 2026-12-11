"""判据 63：只开职位页和求职台，连错页当场报错（SPEC 44.8 / 52）。

这一刀的形状是"少做一件事"（不再自动开消息页），所以测试分三层：

1. **入口文本**：启动器与 `/api/run` 的 start 都不许再传 chat；
2. **列表页判定**：`_is_list()` 认复数路由、不认详情页和消息页；
3. **启动导航**：连页首选列表页；`JS_NAV_JOBS` 返回 `no-nav` 必须当场抛错，
   不允许再走那 8 次 × 2 秒的等待。

运行：`.venv/bin/python tests/test_two_tabs.py`
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402
import web.server as server  # noqa: E402
from src import browser  # noqa: E402

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


# ---------------------------------------------------------------- 假浏览器
class fake_tabs:
    """把 browser 的读标签/开标签/探活换成假的。"""

    def __init__(self, tabs: list[dict]):
        self.tabs = tabs
        self.opened: list[str] = []
        self._orig = (browser._tabs, browser._new_tab)

    def __enter__(self):
        browser._tabs = lambda p: list(self.tabs)                     # noqa: E731
        browser._new_tab = lambda p, u: (                             # noqa: E731
            self.opened.append(u) or {"opened": True, "id": "n", "url": u})
        return self

    def __exit__(self, *exc):
        browser._tabs, browser._new_tab = self._orig


LIST = {"type": "page", "url": "https://www.zhipin.com/web/geek/jobs?ka=header-jobs",
        "id": "a"}
CHAT = {"type": "page", "url": browser.CHAT_URL, "id": "b"}
PANEL = {"type": "page", "url": "http://127.0.0.1:8081/", "id": "c"}


# ---------------------------------------------------------------- 假 CDP
class fake_cdp:
    """按脚本回答 eval；记录 connect 的 prefer 与 eval 过的脚本。"""

    def __init__(self, answers: list, prefer_ok: bool = True):
        self.answers = answers          # 依次返回给 eval
        self.prefer: list[str] = []
        self.scripts: list[str] = []

    async def connect(self, prefer: str = "zhipin", target_id=None, front=True):
        self.prefer.append(prefer)
        return self

    async def eval(self, script: str, *a, **k):
        self.scripts.append(script)
        return self.answers.pop(0) if self.answers else None

    async def close(self):
        pass


def run_start(url: str, nav_result: str, cards_after: int = 1,
              tabs: list[dict] | None = None):
    """跑一次 CdpRunner.start()，返回 (异常, fake_cdp 实例)。"""
    r = object.__new__(cdp_run.CdpRunner)     # 绕过 __init__ 的一堆 IO
    r.dataset = "round1"
    r.cdp_port = 9222
    r.cdp = None
    r.paused = False
    r.risk_hit = ""
    r._load_seen = lambda: None
    r.dismiss_greet_dialog = lambda wait=0: _async(False)
    r.dismiss_feedback_dialog = lambda: _async(False)
    # 通用遮罩探测（SPEC §61）在这个脚本里不测：fake_cdp 是按 eval 调用顺序
    # 出答案的队列，多插一次 eval 会让后面所有 state 错位。这里遮蔽成「没遮罩」，
    # 遮罩本身由 tests/test_mask_block.py 单独测。
    r.dismiss_mask = lambda allow=(): _async(0)
    r.mask_closed = 0
    r.mask_blocked = ""

    state = {"url": url, "title": "t", "cards": 0, "detail": False,
             "need_login": False}
    ok_state = {"url": "https://www.zhipin.com/web/geek/jobs", "title": "t",
                "cards": cards_after, "detail": False, "need_login": False}
    # 只有"不在列表页"时才会 eval JS_NAV_JOBS，答案要按这个顺序排
    seq = [state]
    if not cdp_run._is_list(url):
        seq.append(nav_result)
    fake = fake_cdp(seq + [ok_state, ok_state, ok_state])

    orig = (cdp_run.Cdp, cdp_run.list_pages, cdp_run.port_alive,
            cdp_run.random.uniform)
    cdp_run.Cdp = lambda port=9222: fake            # noqa: ARG005
    cdp_run.list_pages = lambda port=9222: (tabs if tabs is not None
                                            else [LIST])   # noqa: ARG005
    cdp_run.port_alive = lambda port=9222: True     # noqa: ARG005
    cdp_run.random.uniform = lambda a, b: 0.0       # noqa: ARG005
    err = None
    try:
        asyncio.run(r.start())
    except Exception as e:  # noqa: BLE001
        err = e
    finally:
        (cdp_run.Cdp, cdp_run.list_pages, cdp_run.port_alive,
         cdp_run.random.uniform) = orig
    return err, fake


async def _async(v):
    return v


def main() -> int:
    print("\n判据 63-1｜入口都不再传 chat（只开职位页和求职台）")
    sh = "\n".join(l for l in (ROOT / "start.command").read_text(
        encoding="utf-8").splitlines() if not l.strip().startswith("#"))
    chk("启动器不带 --chat", '-m src.browser "$CDP" --chat' not in sh,
        "还在补「消息」页")
    srv = inspect.getsource(server)
    chk("/api/run 不再传 chat=", "chat=bool(watch_state()" not in srv,
        "点开始投递还会弹消息页")
    chk("ensure(chat=True) 这个能力还在", "def ensure(" in inspect.getsource(
        browser) and "chat: bool = False" in inspect.getsource(browser),
        "能力本身保留，只是默认路径不再用它")

    print("\n判据 63-2｜_is_list 只认职位列表页")
    yes = [
        "https://www.zhipin.com/web/geek/jobs",
        "https://www.zhipin.com/web/geek/jobs?ka=header-jobs",
        "https://www.zhipin.com/web/geek/job?city=101010100",
    ]
    no = [
        "https://www.zhipin.com/web/geek/job_detail/abc.html",
        "https://www.zhipin.com/web/geek/chat",
        "http://127.0.0.1:8081/",
        "",
    ]
    chk("复数路由为真", all(browser._is_list(u) for u in yes), str(yes))
    chk("详情页/消息页/求职台为假", not any(browser._is_list(u) for u in no), str(no))
    chk("HOME_URL 用复数路由", browser.HOME_URL.endswith("/web/geek/jobs"),
        browser.HOME_URL)

    print("\n判据 63-3｜只剩消息页时也要补列表页")
    with fake_tabs([CHAT, PANEL]) as f:
        r = browser.ensure_tab(9222)
    chk("补开了列表页", r["opened"] is True and len(f.opened) == 1, str(r))
    chk("补的是列表页 URL", f.opened and "/web/geek/jobs" in f.opened[0], str(f.opened))

    with fake_tabs([LIST, PANEL]) as f:
        r = browser.ensure_tab(9222)
    chk("已有列表页时一个都不多开", r["opened"] is False and f.opened == [], str(f.opened))

    with fake_tabs([{"type": "page",
                     "url": "https://www.zhipin.com/web/geek/job_detail/x.html",
                     "id": "d"}, PANEL]) as f:
        r = browser.ensure_tab(9222)
    chk("详情页不算列表页", r["opened"] is True, str(r))

    print("\n判据 63-4｜connect 首选列表页，没有才退回 zhipin")
    err, fake = run_start("https://www.zhipin.com/web/geek/jobs",
                          nav_result="clicked", tabs=[CHAT, LIST, PANEL])
    chk("没有异常", err is None, repr(err))
    chk("prefer 是 /web/geek/jobs", fake.prefer == ["/web/geek/jobs"], str(fake.prefer))

    err, fake = run_start("https://www.zhipin.com/web/geek/jobs",
                          nav_result="clicked", tabs=[CHAT, PANEL])
    chk("一个列表页都没有时退回 zhipin", fake.prefer == ["zhipin"], str(fake.prefer))

    print("\n判据 63-5｜no-nav 当场抛错，不再白等 16 秒")
    err, fake = run_start("https://www.zhipin.com/web/geek/chat", nav_result="no-nav")
    chk("抛 RuntimeError", isinstance(err, RuntimeError), repr(err))
    chk("消息里带当前页面", err is not None and "/web/geek/chat" in str(err), str(err))
    chk("消息里带人话指引", err is not None and "手动" in str(err), str(err))
    # 只 eval 了 JS_STATE + JS_NAV_JOBS 两次；进循环的话会再多几次 JS_STATE
    chk("没进 8 次等待循环", len(fake.scripts) == 2, str(len(fake.scripts)))

    err, fake = run_start("https://www.zhipin.com/web/geek/job_detail/x.html",
                          nav_result="clicked")
    chk("详情页也会点导航（子串判定会漏掉它）", err is None, repr(err))
    chk("导航只点一次", len(fake.scripts) == 3, str(len(fake.scripts)))

    print("\n判据 63-6｜消息页没开时不算故障（盯消息）")
    src = inspect.getsource(server._auto_watch)
    i_nc = src.find('b.get("kind") == "no-chat-tab"')
    i_fail = src.find("note_fail(")
    chk("no-chat-tab 分支存在", i_nc >= 0, "盯消息会每拍喊一次")
    chk("分支在 note_fail 之前", 0 <= i_nc < i_fail, f"{i_nc} vs {i_fail}")
    block = src[i_nc:i_fail] if i_nc >= 0 and i_fail > i_nc else ""
    chk("分支里不调 watch.note_fail", "watch.note_fail(" not in block, block[:80])
    chk("同一状态只说一次", 'if last != "no-chat"' in block, block[:120])
    chk("重新开页后重新立基线", "first = True" in block, block[:120])

    print(f"\n判据 63：{'全部通过' if not FAIL else f'{FAIL} 条失败'}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
