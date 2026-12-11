#!/usr/bin/env python3
"""判据 55｜一键启动：一个浏览器两个标签，求职台切前台（SPEC 44）。

2026-12-08 一天里三轮反馈，前两轮我都读偏了，记在这里当反面教材：

    1. 「一件启动时工作台和 boss 网站同时打开」→ 我改成"启动器不碰浏览器"；
    2. 「还是只启动了 8081，boss 没有启动」→ 我改成"两个窗口 + 求职台在前"；
    3. 「你通过谷歌浏览器启动了，为什么还会额外打开一个夸克」→ 定稿。

第三轮才是真需求：**一个浏览器**。根因是 `open "$URL"` 走系统默认浏览器（本机夸克），
而投递用的 Chrome 是另一个实例——两个 App、两个 Dock 图标。改成用 CDP 把求职台
开成那个 Chrome 里的标签并 `Page.bringToFront`，既不多开浏览器，也不碰默认浏览器设置。

这组测试锁六件事：
  · 启动器三步顺序（浏览器 → 服务 → 求职台标签），以及"不再 open 默认浏览器"；
  · `open_panel` 的四种情形：没有就开、已有就切、端口空、开标签失败；
  · `ensure(chat=)` 的三种组合；
  · 浏览器没起来时，后台盯消息不算"盯失败"。

跑法：`./.venv/bin/python tests/test_launch_lazy.py`
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "web"))

from src import browser  # noqa: E402

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


class fake_cdp:
    """把 browser 的三个外部依赖换成假的：读标签、开标签、端口探活。"""

    def __init__(self, tabs: list[dict], alive: bool = True):
        self.tabs = tabs
        self.up = alive
        self.opened: list[str] = []
        self._orig = (browser._tabs, browser._new_tab, browser.alive,
                      browser.chrome_path, browser._bring_front)

    def __enter__(self):
        browser._tabs = lambda p: list(self.tabs)                     # noqa: E731
        browser._new_tab = lambda p, u: (                             # noqa: E731
            self.opened.append(u) or {"opened": True, "id": "n", "url": u})
        browser.alive = lambda p=9222: self.up                       # noqa: E731
        browser.chrome_path = lambda: None                           # noqa: E731
        return self

    def __exit__(self, *exc):
        (browser._tabs, browser._new_tab, browser.alive,
         browser.chrome_path, browser._bring_front) = self._orig


LIST = {"type": "page", "url": browser.HOME_URL, "id": "a"}
CHAT = {"type": "page", "url": browser.CHAT_URL, "id": "b"}
# 求职台标签：和 open_panel 的默认 URL 同一个来源，改端口时不会残留一个假常量
PANEL = {"type": "page", "url": "http://127.0.0.1:8081/", "id": "c"}


def main() -> int:
    src = (ROOT / "start.command").read_text(encoding="utf-8")
    sh = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))

    print("\n判据 55-1｜启动器三步顺序，且不再开系统默认浏览器")
    order = ["-m src.browser \"$CDP\"", "web/server.py --port",
             "-m src.browser \"$CDP\" --panel"]
    pos = {k: sh.find(k) for k in order}
    chk("三步都在", all(v >= 0 for v in pos.values()), str(pos))
    chk("浏览器在服务之前", pos[order[0]] < pos[order[1]], str(pos))
    chk("求职台标签在服务之后（否则显示无法连接）", pos[order[1]] < pos[order[2]], str(pos))
    chk("不再 open 默认浏览器（那正是夸克的来源）", 'open "$URL"' not in sh, "还在 open 求职台")
    chk("退回分支用的是 open \"$PANEL\"", 'open "$PANEL"' in sh, "没有兜底")
    chk("不点 osascript", "osascript" not in sh, "")
    chk("不用 open -b 拉默认浏览器", "open -b" not in sh, "还在前置默认浏览器")
    chk("兜底分支在 --panel 失败之后", sh.find('open "$PANEL"') > pos[order[2]], "顺序不对")

    print("\n判据 55-2｜浏览器段不带 --chat：只开职位页和求职台（SPEC 44.8）")
    chk("调用不带 --chat", '-m src.browser "$CDP" --chat' not in sh,
        "带 --chat 就会多开一个「消息」页（2026-12-09 用户拍板只开两页）")

    print("\n判据 55-3｜求职台标签的四种情形")
    with fake_cdp([LIST]) as f:
        f.front = []
        browser._bring_front = lambda p, t: (f.front.append(t) or True)
        r = browser.open_panel(9222, "http://127.0.0.1:8081/")
    chk("没有求职台标签就开一个", r["ok"] and r["opened"] is True, str(r))
    chk("开的是求职台 URL", f.opened == ["http://127.0.0.1:8081/"], str(f.opened))
    chk("开完把它切到前台", f.front and r["front"] is True, str(f.front))

    with fake_cdp([LIST, PANEL]) as f:
        f.front = []
        browser._bring_front = lambda p, t: (f.front.append(t) or True)
        r = browser.open_panel(9222, "http://127.0.0.1:8081/")
    chk("已有求职台标签就不再开", r["opened"] is False and f.opened == [], str(f.opened))
    chk("复用时也切前台", r["front"] is True and f.front == ["c"], str(f.front))

    # 2026-12-10 改口径（SPEC 13.5.1）：端口在、页为 0 是「窗口被关光」，
    # 不再是「如实报错」，而是补开一个。实测 PUT /json/new 能建出真窗口。
    with fake_cdp([]) as f:
        r = browser.open_panel(9222)
    chk("端口上没页面时补开求职台，不再直接报错",
        r["ok"] is True and r["opened"] is True and f.opened == ["http://127.0.0.1:8081/"], str(r))

    with fake_cdp([LIST]) as f:
        browser._new_tab = lambda p, u: (_ for _ in ()).throw(RuntimeError("Chrome 拒绝"))
        r = browser.open_panel(9222)
    chk("开标签失败要说出来，不当成功", r["ok"] is False and "拒绝" in r["error"], str(r))

    print("\n判据 55-4｜ensure(chat=True) 补「消息」页")
    with fake_cdp([LIST]) as f:
        info = browser.ensure(chat=True)
    chk("端口在时不重启浏览器", info["alive"] and info["started"] is False, str(info))
    chk("补了「消息」页，且只补这一页", f.opened == [browser.CHAT_URL], str(f.opened))
    chk("返回值里能看出补没补", info.get("chat_opened") is True, str(info))

    print("\n判据 55-5｜只点「启动浏览器」时不多开标签（chat=False）")
    with fake_cdp([LIST]) as f:
        info = browser.ensure()
    chk("一个标签都没多开", f.opened == [], str(f.opened))
    chk("不带 chat_* 字段，页面别误读", "chat_opened" not in info, str(info))

    print("\n判据 55-6｜「消息」页已经在就不重复开")
    with fake_cdp([LIST, CHAT]) as f:
        info = browser.ensure(chat=True)
    chk("没有多开", f.opened == [], str(f.opened))
    chk("chat_opened=False 表示本来就有", info.get("chat_opened") is False, str(info))

    print("\n判据 55-7｜浏览器起不来时不硬补标签")
    with fake_cdp([LIST], alive=False) as f:
        info = browser.ensure(chat=True, wait=0.1)
    chk("如实报没起来", info["alive"] is False and "Chrome" in info["error"], str(info))
    chk("没有开任何标签", f.opened == [], str(f.opened))
    chk("不带 chat_* 字段", "chat_opened" not in info, str(info))

    print("\n判据 55-8｜/api/run 的 start **不**再补「消息」页（SPEC 44.8 改口径）")
    srv_src = (ROOT / "web" / "server.py").read_text(encoding="utf-8")
    chk("start 时 ensure 不带 chat 参数",
        "chat=bool(watch_state()[\"on\"])" not in srv_src,
        "server.py 的 start 分支还在传 chat=，点开始投递会弹消息页")
    chk("start 分支 still 调 ensure（缺页能补回来）",
        "browser.ensure(port=" in srv_src, "连补页都没了，中途关掉 BOSS 页补不回来")

    print("\n判据 55-9｜浏览器没起来时盯消息不喊「盯失败」")
    import server  # noqa: E402

    calls = {"badge": 0, "fail": 0}

    unread = types.SimpleNamespace()

    def check_sync():
        calls["badge"] += 1
        return {"ok": True, "badge": {"count": 0}, "delta": {"state": "quiet"}}

    unread.check_sync = check_sync
    watch = types.SimpleNamespace()
    watch.FAIL_WARN = 3
    watch._busy_reason = lambda: ""
    watch.note_ok = lambda s: None
    watch.note_fail = lambda r, k="": (calls.__setitem__("fail", calls["fail"] + 1)
                                       or {"fails": 1, "reason": r})
    watch.take_lock = lambda: True
    watch.drop_lock = lambda: None
    watch.cycle = lambda **kw: {"ok": True}
    watch._summary = lambda r: "ok"

    import agents.reply as ar
    old_u, old_w = getattr(ar, "unread", None), getattr(ar, "watch", None)
    ar.unread, ar.watch = unread, watch
    old = (server._market_status, server.WATCH_BOOT_DELAY,
           getattr(server, "_browser_up", None), server.WATCH_FILE)
    server._market_status = lambda: {}
    server.WATCH_BOOT_DELAY = 0.01
    server._browser_up = lambda port=9222: False
    server.WATCH_FILE = Path(tempfile.mkdtemp()) / "watch.json"
    server.set_watch(on=True)
    try:
        stop = threading.Event()
        th = threading.Thread(target=server._auto_watch, args=(stop, 600), daemon=True)
        th.start()
        time.sleep(0.4)
        stop.set()
        th.join(timeout=2)
    finally:
        server._market_status, server.WATCH_BOOT_DELAY, up, server.WATCH_FILE = old
        if up is not None:
            server._browser_up = up
        for name, val in (("unread", old_u), ("watch", old_w)):
            if val is None:
                if hasattr(ar, name):
                    delattr(ar, name)
            else:
                setattr(ar, name, val)

    chk("不读角标（没浏览器，读了也是错）", calls["badge"] == 0, str(calls))
    chk("不记失败，页面不会挂红", calls["fail"] == 0, str(calls))

    print(f"\n失败 {FAIL} 条")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
