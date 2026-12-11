#!/usr/bin/env python3
"""判据 54｜后台「盯消息」必须可见、可关、不在启动瞬间点会话（SPEC 43）。

2026-12-08 实撞：用户打开求职台什么都没点，浏览器自己跳到「消息」页、点开了
六个会话，未读从 10 变成 4。查下来是 `web/server.py` 的 `_auto_watch` 线程——
它随服务启动、十分钟一拍，探到变化就 `watch.cycle(make_page=True)`。

线程本身是 12-05 定的口径（「盯消息本来就得是自动的」），错的是两件事：
  · 它在界面上完全不可见，也没有开关；
  · 服务刚起 5 秒就替你点开会话（点开即已读，未读数是唯一的"谁回我了"信号）。

这组测试锁三件事：开关能落盘、关掉时一次都不碰浏览器、第一拍只立基线。
跑法：`./.venv/bin/python tests/test_watch_switch.py`
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "web"))

import server  # noqa: E402

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def fresh_state(tmp: Path) -> None:
    server.WATCH_FILE = tmp / "watch.json"


def main() -> int:
    tmp = Path(tempfile.mkdtemp())

    print("\n判据 54-1｜开关默认开，能落盘、能读回")
    fresh_state(tmp)
    w = server.watch_state()
    chk("没有文件时默认开", w["on"] is True and w["every"] == 600, str(w))
    d = server.set_watch(on=False)
    chk("写 false 后立刻返回 false", d["on"] is False, str(d))
    chk("重新读回来还是 false", server.watch_state()["on"] is False)
    raw = json.loads(server.WATCH_FILE.read_text(encoding="utf-8"))
    chk("文件里带 at 时间戳", bool(raw.get("at")), str(raw))
    server.set_watch(on=True)
    chk("再打开能回来", server.watch_state()["on"] is True)

    print("\n判据 54-2｜间隔有地板，脏文件不炸")
    server.set_watch(every=5)
    chk("间隔最小 30 秒（防手抖写成 0 变忙等）",
        server.watch_state()["every"] == 30, str(server.watch_state()))
    server.WATCH_FILE.write_text("{坏 json", encoding="utf-8")
    w = server.watch_state()
    chk("坏文件回默认开 + 600", w["on"] is True and w["every"] == 600, str(w))

    print("\n判据 54-3｜关掉时一次都不碰浏览器")
    calls = {"badge": 0, "cycle": 0}

    def make_fakes():
        unread = types.SimpleNamespace()

        def check_sync():
            calls["badge"] += 1
            return {"ok": True, "badge": {"count": 3},
                    "delta": {"state": "rise", "new": True, "msg": "涨了"}}
        unread.check_sync = check_sync

        watch = types.SimpleNamespace()
        watch.FAIL_WARN = 3

        def cycle(**kw):
            calls["cycle"] += 1
            return {"ok": True}
        watch.cycle = cycle
        watch._busy_reason = lambda: ""
        watch.note_ok = lambda s: None
        watch.note_fail = lambda r, k="": {"fails": 1, "reason": r}
        watch.take_lock = lambda: True
        watch.drop_lock = lambda: None
        watch._summary = lambda r: "ok"
        return unread, watch

    unread, watch = make_fakes()
    import agents.reply as ar
    # 这个包没被 import 过时，属性还不存在——先记住"有没有"，再决定还原方式
    old_u = getattr(ar, "unread", None)
    old_w = getattr(ar, "watch", None)
    ar.unread, ar.watch = unread, watch
    old_status, old_delay = server._market_status, server.WATCH_BOOT_DELAY
    server._market_status = lambda: {}
    server.WATCH_BOOT_DELAY = 0.01
    # 浏览器"在不在"要按测试给，不能真去连 9222：这台机器上 Chrome 起没起
    # 决定了用例能不能过，那就成随机测试了。
    old_up = getattr(server, "_browser_up", None)
    server._browser_up = lambda port=9222: True

    try:
        fresh_state(tmp)
        server.set_watch(on=False)
        stop = threading.Event()
        th = threading.Thread(target=server._auto_watch, args=(stop, 600), daemon=True)
        th.start()
        time.sleep(0.5)
        stop.set()
        th.join(timeout=2)
        chk("关掉时读角标 0 次", calls["badge"] == 0, str(calls))
        chk("关掉时开会话 0 次", calls["cycle"] == 0, str(calls))

        print("\n判据 54-4｜打开时第一拍只立基线，不点会话")
        calls["badge"] = calls["cycle"] = 0
        server.set_watch(on=True)
        stop = threading.Event()
        th = threading.Thread(target=server._auto_watch, args=(stop, 600), daemon=True)
        th.start()
        time.sleep(0.6)
        stop.set()
        th.join(timeout=2)
        chk("第一拍读了角标（基线）", calls["badge"] == 1, str(calls))
        chk("第一拍没有开标签页点到会话（这是「没点开始却跑起来」的来源）",
            calls["cycle"] == 0, str(calls))

        print("\n判据 54-5｜状态接口带出开关，页面才画得出 chip")
        fresh_state(tmp)
        server.set_watch(on=False)
        st = server._state()
        chk("state 里有 watch", isinstance(st.get("watch"), dict), str(type(st.get("watch"))))
        chk("watch.on 与文件一致", st["watch"]["on"] is False, str(st.get("watch")))
    finally:
        for name, old in (("unread", old_u), ("watch", old_w)):
            if old is None:
                if hasattr(ar, name):
                    delattr(ar, name)
            else:
                setattr(ar, name, old)
        server._market_status = old_status
        server.WATCH_BOOT_DELAY = old_delay
        if old_up is not None:
            server._browser_up = old_up

    print(f"\n失败 {FAIL} 条")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
