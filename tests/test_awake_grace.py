"""判据 44：屏幕在投递中不黑，收工后也别立刻黑。

2026-12-08 用户报「运行起来屏幕还是会黑还是会锁」。查日志得到的真相是：
09:44:52 收工 → 断言随进程释放 → 09:54 按 `displaysleep 10` 黑屏+锁屏，
投递进行中（09:19–09:44）一次输入超时都没有。所以问题不在 caffeinate 没用，
在**保活的寿命只有进程那么长**。

两件事补上：
  1. 心跳：每 120 秒 `caffeinate -u -t 10`，重置 idle 计时。
     与「每 5 分钟物理移动鼠标」效果等价（pmset 里都是 UserIsActive），
     但不需要辅助功能权限、不碰指针、不会把列表 hover 浮层顶出来。
  2. 收工后保活：起 `caffeinate -dimsu -t 1800`（独立会话、自带时限），
     进程退出后断言还在，30 分钟后自己走。

    python tests/test_awake_grace.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402
from src import runner  # noqa: E402

OK = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    print("== 心跳命令 ==")
    cmd = cdp_run._poke_cmd()
    if sys.platform == "darwin":
        check("拼得出 caffeinate", cmd is not None, str(cmd))
        check("带 -u（声明用户活跃，与物理鼠标活动同源）",
              "-u" in (cmd or []), str(cmd))
        check("带 -t（到点自动释放，不长期占着断言）",
              "-t" in (cmd or []), str(cmd))
        check("不绑 -w（心跳不该绑定某个进程的寿命）",
              "-w" not in (cmd or []), str(cmd))
    else:
        check("非 macOS 返回 None", cmd is None)

    print("\n== 收工后保活命令 ==")
    g = cdp_run._grace_cmd(1800)
    if sys.platform == "darwin":
        check("拼得出 caffeinate", g is not None, str(g))
        check("带 -dimsu（和投递期同一套：显示器/系统/磁盘/合盖）",
              "-dimsu" in (g or []), str(g))
        check("用 -t 1800 限时（不能用 -w，绑的是即将退出的进程）",
              g is not None and g[-1] == "1800" and "-w" not in g, str(g))
    else:
        check("非 macOS 返回 None", g is None)
    check("grace=0 时不起（收工即释放）", cdp_run._grace_cmd(0) is None)
    check("默认 30 分钟", cdp_run.AWAKE_GRACE_SEC == 1800, str(cdp_run.AWAKE_GRACE_SEC))
    check("心跳间隔 120 秒（displaysleep 是 600 秒，留 5 倍余量）",
          cdp_run.AWAKE_POKE_SEC == 120, str(cdp_run.AWAKE_POKE_SEC))

    print("\n== 状态文件：run / grace 要区分 ==")
    real_awake = cdp_run.AWAKE_FILE
    tmp = Path("/tmp/aiboss_awake_grace.json")
    try:
        cdp_run.AWAKE_FILE = tmp
        if tmp.exists():
            tmp.unlink()
        cdp_run._write_awake(True, "caffeinate -dimsu", pid=123, mode="run", pokes=0)
        d = json.loads(tmp.read_text(encoding="utf-8"))
        check("mode=run 写进去了", d.get("mode") == "run", str(d))
        check("pokes 初始为 0", d.get("pokes") == 0, str(d))

        cdp_run._bump_poke()
        d = json.loads(tmp.read_text(encoding="utf-8"))
        check("心跳计数 +1", d.get("pokes") == 1, str(d))
        check("记了最近一次心跳时间", bool(d.get("last_poke")), str(d))

        cdp_run._write_awake(True, "收工后保活 30 分钟", pid=456,
                             mode="grace", grace_until="2026-12-08T10:14:52")
        d = json.loads(tmp.read_text(encoding="utf-8"))
        check("mode=grace", d.get("mode") == "grace", str(d))
        check("带到期时间", d.get("grace_until") == "2026-12-08T10:14:52", str(d))

        cdp_run._write_awake(False, "收工结束")
        d = json.loads(tmp.read_text(encoding="utf-8"))
        check("关掉时 on=False", d.get("on") is False, str(d))
        cdp_run._bump_poke()
        d = json.loads(tmp.read_text(encoding="utf-8"))
        check("已关闭时心跳不计数（不该往关掉的状态里加数）",
              d.get("pokes") is None, str(d))

        # 不传新字段时，老的三字段结构不变——别给页面塞一堆 null
        cdp_run._write_awake(True, "caffeinate -dimsu", pid=7)
        d = json.loads(tmp.read_text(encoding="utf-8"))
        check("不传 mode 就不写 mode（保持旧结构）", "mode" not in d, str(d))
    finally:
        cdp_run.AWAKE_FILE = real_awake

    print("\n== 心跳循环真的会跑起来 ==")
    real_poke = cdp_run._poke_cmd
    real_file = cdp_run.AWAKE_FILE
    try:
        cdp_run.AWAKE_FILE = tmp
        cdp_run.AWAKE_FILE.write_text(json.dumps({"on": True, "pokes": 0}), encoding="utf-8")
        cdp_run._poke_cmd = lambda: ["/usr/bin/true"]   # 立即退出的替身

        async def drive() -> int:
            task = asyncio.create_task(cdp_run._poke_loop(interval=0.05))
            await asyncio.sleep(0.25)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return int(json.loads(cdp_run.AWAKE_FILE.read_text(encoding="utf-8")).get("pokes") or 0)

        n = asyncio.run(drive())
        check("跑了几拍，计数在涨", n >= 2, f"pokes={n}")
        check("能被取消（收工不留后台任务）", True)
    finally:
        cdp_run._poke_cmd = real_poke
        cdp_run.AWAKE_FILE = real_file

    print("\n== 收工后真的起了兜底断言 ==")
    real_grace_alive = cdp_run._grace_alive
    real_file = cdp_run.AWAKE_FILE
    try:
        cdp_run.AWAKE_FILE = tmp
        cdp_run._grace_alive = lambda: False
        if sys.platform == "darwin":
            p = cdp_run._spawn_grace(3)
            check("起了一个进程", p is not None and p.poll() is None)
            if p is not None:
                d = json.loads(tmp.read_text(encoding="utf-8"))
                check("状态写成 grace", d.get("mode") == "grace", str(d))
                check("记了 pid", d.get("pid") == p.pid, str(d))
                check("带到期时间", bool(d.get("grace_until")), str(d))
                # -t 3：到点自己退，不留后台残留
                try:
                    p.wait(timeout=8)
                    check("到点自动退出", p.poll() is not None)
                except Exception:  # noqa: BLE001
                    p.terminate()
                    check("到点自动退出", False, "超时未退，已强制结束")
        else:
            check("非 macOS 不起进程", cdp_run._spawn_grace(3) is None)

        cdp_run._grace_alive = lambda: True
        check("已有兜底断言时不重复起", cdp_run._spawn_grace(3) is None)
        check("grace=0 不起", cdp_run._spawn_grace(0) is None)
    finally:
        cdp_run._grace_alive = real_grace_alive
        cdp_run.AWAKE_FILE = real_file

    print("\n== 接在 main_async 的哪里 ==")
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    check("连浏览器前起心跳任务", "asyncio.create_task(_poke_loop())" in src)
    check("收工先取消心跳", "heartbeat.cancel()" in src)
    check("收工后起兜底断言", "_spawn_grace(grace)" in src)
    check("有 --awake-grace 开关", '"--awake-grace"' in src)
    check("--no-caffeinate 时连兜底也不起",
          'if not getattr(args, "no_caffeinate", False):' in src)
    check("兜底用独立会话（Ctrl-C 不带走它）", "start_new_session=True" in src)

    print("\n== 用户点停止就撤掉保活 ==")
    rsrc = (ROOT / "src" / "runner.py").read_text(encoding="utf-8")
    check("runner 有 _stop_grace", "def _stop_grace()" in rsrc)
    stop_src = rsrc[rsrc.index("def stop("):rsrc.index("def reset_for_test(")]
    check("stop 的两条路径都撤保活", stop_src.count("_stop_grace()") == 2, stop_src)
    check("按命令行匹配，不误杀 -w 那种",
          "caffeinate -dimsu -t" in rsrc)

    print("\n== 页面能看到「收工后还在保活」==")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    check("按 mode 区分 grace", 'awake.mode === "grace"' in js)
    check("grace 时显示到期时间", "grace_until" in js)
    check("收工后 chip 不消失", "running || grace" in js)
    check("跑的时候能看到心跳次数", "awake.pokes" in js)

    print(f"\n判据 44：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
