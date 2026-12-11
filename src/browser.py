"""调试浏览器：检测 / 拉起。

为什么要单独一个模块
--------------------
页面上的「开始投递」失败，最常见的原因只有一个：Chrome 调试端口没开。
以前的报错是子进程退出后从日志里捞出来的一行 RuntimeError，用户看到的是
"点了没反应"。所以把这件事提到服务层：页面能看见端口状态，也能一键拉起。

和 start.command 用的是同一个 profile、同一个端口，纯浏览器启动，
不带任何投递动作 —— 拉起浏览器和开始投递是两件事。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "data" / "chrome-real-profile"
LOG = ROOT / "data" / "chrome-start.log"

CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]

# 打开列表页而不是「沟通」页：判定和投递都要读列表卡，
# 停在列表页可以省掉开跑时点导航那一步。
# 2026-12-09 实测：BOSS 真实路由是复数 `/web/geek/jobs`（单数会重定向），
# 原来写单数时"新开的标签 vs 已有的标签"判定对不上，见 SPEC 44.8。
HOME_URL = "https://www.zhipin.com/web/geek/jobs"

# 列表页判定用的两个片段：复数（现行）、单数（旧路由/重定向中途）。
JOBS_HINT = "/web/geek/jobs"
JOBS_HINT_LEGACY = "/web/geek/job"

# 「消息」页。盯新回复只读这一页的角标；没有它就等于瞎着盯。
CHAT_URL = "https://www.zhipin.com/web/geek/chat"

BOSS_HINT = "zhipin.com"
CHAT_HINT = "/web/geek/chat"


def _is_list(url: str) -> bool:
    """这个 URL 是不是职位**列表**页。

    为什么不能只判 `zhipin.com`（2026-12-09 实撞）：消息页、职位详情页都含
    `zhipin.com`，用泛匹配时"只剩消息页"也会被判成"BOSS 页还在"，于是启动器
    一个列表页都不补，投递起来就找不到列表卡。详情页同理：`/web/geek/job_detail/`
    含 `/web/geek/job` 前缀，必须先排掉。
    """
    u = url or ""
    if "job_detail" in u:
        return False
    return JOBS_HINT in u or JOBS_HINT_LEGACY in u



def chrome_path() -> str | None:
    for p in CANDIDATES:
        if Path(p).exists():
            return p
    return None


def alive(port: int = 9222) -> bool:
    from src.cdp import port_alive

    return port_alive(port)


def _tabs(port: int) -> list[dict]:
    from src.cdp import list_pages

    try:
        return [t for t in list_pages(port) if t.get("type") == "page"]
    except Exception:  # noqa: BLE001
        return []


def _new_tab(port: int, url: str) -> dict:
    """用 DevTools 的 HTTP 口开一个标签。新版本 Chrome 只认 PUT。"""
    q = urllib.parse.quote(url, safe="")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{q}", method="PUT")
    d = json.loads(urllib.request.urlopen(req, timeout=8).read())
    return {"opened": True, "id": d.get("id", ""), "url": d.get("url", url)}


def ensure_tab(port: int = 9222, url: str = HOME_URL,
               hint: str = BOSS_HINT, is_hit=None) -> dict:
    """有就返回，没有就补一个标签。

    匹配规则（2026-12-09 收紧，SPEC 44.8）：

    · 默认（`hint=BOSS_HINT`）用 `_is_list()` 判——只认职位**列表**页，
      消息页 / 详情页 / 求职台都不算；
    · 显式传了别的 `hint`（如 `CHAT_HINT`）才退回子串匹配，
      `ensure_chat()` 就靠这条路；
    · 也可以直接给 `is_hit`，给测试或将来加页用。

    为什么不继续用 `zhipin.com` 泛匹配：用户把列表页关掉、只留消息页时，
    端口照样通、URL 里照样有 zhipin.com，旧逻辑就打印"✓ 已连接"却没补列表页，
    投递起来必然找不到列表卡（2026-12-09 凌晨三次启动失败的同源问题）。

    `tabs` 为空也补开（SPEC 13.5.1）：这时是「窗口被关光、进程还在」，2026-12-10
    实测 `PUT /json/new` 能建出一个真窗口（截图确认）。以前这里直接返回
    `opened: False` 且退出码 0，启动器照常打印「✓ 已就绪」，用户看到的却是
    「只开了求职台、BOSS 没开」。
    """
    def hit(u: str) -> bool:
        if is_hit is not None:
            return bool(is_hit(u))
        if hint == BOSS_HINT:
            return _is_list(u)
        return hint in (u or "")

    tabs = _tabs(port)
    hits = [t for t in tabs if hit(t.get("url") or "")]
    if hits:
        return {"opened": False, "tabs": len(hits), "url": hits[0].get("url", "")}
    try:
        return {**_new_tab(port, url), "tabs": 0}
    except Exception as e:  # noqa: BLE001
        return {"opened": False, "tabs": 0,
                "error": f"补开标签失败（窗口可能已经被关光）：{type(e).__name__}: {e}"}


def ensure(port: int = 9222, wait: float = 20.0, chat: bool = False) -> dict:
    """确保调试端口可用，且**里面真有一个 BOSS 页**。

    `chat=True` 时顺带补「消息」页。给「开始投递」用：启动器不再碰浏览器之后
    （2026-12-08），消息页只能在这一刻补——后台盯消息要读它的角标，没有这一页
    就等于瞎着盯。放这里而不是放启动器，是为了"动浏览器"永远发生在用户点了
    某个按钮之后。
    """
    if alive(port):
        tab = ensure_tab(port)
        info = {"alive": True, "started": False, "port": port, "error": "",
                "opened_tab": bool(tab.get("opened")),
                "tab_error": tab.get("error", ""),
                "tab_url": tab.get("url", "")}
        return _maybe_chat(info, port) if chat else info

    exe = chrome_path()
    if not exe:
        return {"alive": False, "started": False, "port": port,
                "error": "没找到 Chrome，请先安装 Google Chrome"}

    PROFILE.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
        with LOG.open("a", encoding="utf-8") as log:
            log.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 拉起调试浏览器\n")
            log.flush()
            subprocess.Popen(
                [exe,
                 f"--remote-debugging-port={port}",
                 f"--user-data-dir={PROFILE}",
                 "--no-first-run",
                 "--no-default-browser-check",
                 "--window-size=1440,940",
                 HOME_URL],
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
    except Exception as e:  # noqa: BLE001
        return {"alive": False, "started": False, "port": port,
                "error": f"启动浏览器失败：{type(e).__name__}: {e}"}

    deadline = time.time() + wait
    while time.time() < deadline:
        if alive(port):
            info = {"alive": True, "started": True, "port": port, "error": "",
                    "opened_tab": True, "tab_url": HOME_URL}
            return _maybe_chat(info, port) if chat else info
        time.sleep(0.5)

    return {"alive": False, "started": True, "port": port,
            "error": f"Chrome 起了但 {int(wait)} 秒内调试端口 {port} 没就绪，"
                     f"看 {LOG.relative_to(ROOT)}"}


def _maybe_chat(info: dict, port: int) -> dict:
    """补「消息」页。补不上不算失败——投递本身不靠它，只有盯消息靠它。"""
    c = ensure_chat(port)
    info["chat_opened"] = bool(c.get("opened"))
    info["chat_error"] = c.get("error", "")
    info["chat_url"] = c.get("url", "")
    return info


def ensure_chat(port: int = 9222) -> dict:
    """确保「消息」页那个标签在。盯新回复只读这一页。"""
    if not alive(port):
        return {"opened": False, "error": "调试端口不在，先起浏览器"}
    return ensure_tab(port, url=CHAT_URL, hint=CHAT_HINT)


def open_panel(port: int = 9222, url: str = "http://127.0.0.1:8081/") -> dict:
    """把求职台开成**专用 Chrome 里的一个标签**，并切到前台。

    为什么不 `open <url>`（2026-12-08 用户实问："你通过谷歌浏览器启动了，为什么
    还会额外打开一个夸克浏览器"）：`open` 走的是系统默认浏览器，而投递用的 Chrome
    是另一个（带独立 profile 的）实例。结果就是弹两个 App：一个 Chrome 跑 BOSS，
    一个夸克跑求职台。用户要的是**一个浏览器**。

    所以这里直接用 CDP 开/切标签：新标签落在同一个窗口，`Page.bringToFront`
    把它顶到最前——不用 `open`、不用 AppleScript、不碰默认浏览器设置。

    返回值带 `opened`（新开还是复用）与 `front`（切前台成不成），调用方据此决定
    要不要退回 `open`。

    `tabs` 为空也照样补开（SPEC 13.5.1）：这时 `PORT` 上「没有页」不等于「没有浏览器」，
    只是窗口被关光了；直接返回 `ok: False` 会让 `start.command` 退回系统默认浏览器，
    用户就看不到求职台落在专用 Chrome 里。
    """
    hint = urllib.parse.urlsplit(url).netloc or "127.0.0.1:8081"
    tabs = _tabs(port)
    hit = [t for t in tabs if hint in (t.get("url") or "")]
    if hit:
        tid, opened = hit[0].get("id", ""), False
    else:
        try:
            d = _new_tab(port, url)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "opened": False, "front": False, "id": "",
                    "error": f"开求职台标签失败（窗口可能已经被关光）：{type(e).__name__}: {e}"}
        tid, opened = d.get("id", ""), True

    front = _bring_front(port, tid) if tid else False
    # 标签开出来了但没顶到前面：窗口还在后台，用户会以为"没打开"。
    return {"ok": True, "opened": opened, "front": front, "id": tid,
            "url": url, "error": "" if front else "标签已开，但没切到前台"}


def _bring_front(port: int, target_id: str) -> bool:
    """把某个标签切到前台。失败返回 False，不抛——前台失败不该让启动中断。"""
    import asyncio

    from src.cdp import Cdp

    async def go() -> bool:
        c = Cdp(port)
        await c.connect(target_id=target_id, front=False)
        try:
            await c.send("Page.bringToFront")
            return True
        finally:
            await c.close()

    try:
        return asyncio.run(go())
    except Exception:  # noqa: BLE001
        return False


def selftest() -> int:
    """纯函数自测：把「读标签」「开标签」换成假的，不连浏览器。"""
    global _tabs, _new_tab, _bring_front
    orig = (_tabs, _new_tab, _bring_front)
    cases: list[tuple[str, bool]] = []
    calls: list[str] = []
    try:
        _bring_front = lambda p, tid: True  # noqa: E731 —— 不连真浏览器
        _tabs = lambda p: [{"type": "page", "url": HOME_URL, "id": "a"}]  # noqa: E731
        r = ensure_tab(9222)
        cases.append(("已有 BOSS 页就不新开", r["opened"] is False and r["tabs"] == 1))

        _tabs = lambda p: [{"type": "page", "url": "http://127.0.0.1:8081/",  # noqa: E731
                            "id": "c"}]
        _new_tab = lambda p, u: (calls.append(u) or  # noqa: E731
                                 {"opened": True, "id": "n", "url": u})
        r = ensure_tab(9222)
        cases.append(("只剩求职台时补开 BOSS 列表页",
                      r["opened"] is True and calls == [HOME_URL]))
        r = ensure_tab(9222, url=CHAT_URL, hint=CHAT_HINT)
        cases.append(("补「消息」页用的是聊天 URL",
                      r["opened"] is True and calls[-1] == CHAT_URL))

        # 2026-12-10 实撞：窗口被关光、进程还在时，旧逻辑返回 opened=False 且退出码 0，
        # 启动器打印「✓ 已就绪」却一张 BOSS 页都没开。实测 PUT /json/new 能建出真窗口。
        _tabs = lambda p: []  # noqa: E731
        calls.clear()
        r = ensure_tab(9222)
        cases.append(("一个页面都没有时也补开（窗口被关光）",
                      r["opened"] is True and calls == [HOME_URL]))

        calls.clear()
        r = open_panel(9222, "http://127.0.0.1:8081/")
        cases.append(("open_panel 零页面时补开并切前台",
                      r["ok"] is True and r["opened"] is True and r["front"] is True))

        def boom(p, u):  # noqa: ANN001
            raise RuntimeError("Chrome 拒绝")

        _new_tab = boom
        _tabs = lambda p: [{"type": "page", "url": "about:blank", "id": "x"}]  # noqa: E731
        r = ensure_tab(9222)
        cases.append(("开标签失败要说出来，不当成功", not r["opened"] and "拒绝" in r["error"]))
    finally:
        _tabs, _new_tab, _bring_front = orig

    bad = [n for n, v in cases if not v]
    for n, v in cases:
        print(f"  {'✓' if v else '✗'} {n}")
    print(f"浏览器补标签：{len(cases) - len(bad)}/{len(cases)}")
    return 0 if not bad else 1


if __name__ == "__main__":  # 手工排查：python -m src.browser [port] [--chat] [--panel URL]
    import argparse

    ap = argparse.ArgumentParser(description="专用 Chrome：探活 / 补 BOSS 页 / 开求职台标签")
    ap.add_argument("port", nargs="?", type=int, default=9222)
    ap.add_argument("--chat", action="store_true", help="顺带补「消息」页（盯消息要读它）")
    ap.add_argument("--panel", metavar="URL", default="",
                    help="把求职台开成同一个 Chrome 里的标签并切到前台")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        raise SystemExit(selftest())

    info = ensure(a.port, chat=a.chat)
    if not info["alive"]:
        print("✗ 浏览器没起来：%s" % info["error"])
        raise SystemExit(1)
    # 端口活着、页却补不上（窗口被关光 + PUT 被拒）：以前这里照样打印「✓ 已就绪」，
    # 用户以为浏览器好了，实际一张 BOSS 页都没有（2026-12-10 实撞）。必须退非 0。
    if info.get("tab_error"):
        print("✗ 端口在，但 BOSS 页补不上：%s" % info["tab_error"])
        raise SystemExit(1)
    # 带 --panel 时启动器已经在前一步打过一次"已就绪"，这里别重复刷一行
    if not a.panel:
        print("✓ BOSS 浏览器已就绪（调试端口 %d）" % a.port
              + ("，刚补开列表页" if info.get("opened_tab") and not info.get("started")
                 else ""))
    if a.chat and info.get("chat_error"):
        print("  「消息」页没补上：%s" % info["chat_error"])
    elif a.chat and info.get("chat_opened"):
        print("  补开「消息」页：%s" % info.get("chat_url", CHAT_URL))

    if a.panel:
        p = open_panel(a.port, a.panel)
        if not p["ok"]:
            print("✗ 没能在专用 Chrome 里开求职台：%s" % p["error"])
            raise SystemExit(1)
        print("  %s求职台标签（同一个 Chrome，不另起浏览器）%s"
              % ("已开" if p["opened"] else "切到已有的",
                 "" if p["front"] else "，但没切到前台"))
    raise SystemExit(0)
