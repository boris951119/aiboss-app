#!/usr/bin/env python3
"""判据 58｜暂停要当场停、停因要说人话、目标不许静默截断。

2026-12-08 用户点的暂停，实测三处不对：

1. **按了还跑 145 秒**（20:41:14 点 → 20:43:39 才停）。
   根因不是循环没检查暂停，是那一秒正在做**简历分批抽取**：非流式
   `httpx.post` 一整个请求发出去就只能干等（单次上限 240 秒），
   循环里的暂停检查根本轮不到。改成流式后每来一个 token 都是一次
   回头看信号的机会，实测 1.5 秒触发、1.7 秒断开。

2. **停因写成 `no_progress`**（"本轮没投成，换个词再来"）。
   顺序错了：for 循环里检测到暂停 → break → 算这一轮新增 0 个 →
   先落 `no_progress`。用户亲手按的暂停，被他自己的动作说成"程序投不动"。

3. **页面填 150、实际只跑 50**。`runner.start()` 里写死 `min(50, limit)`，
   而 run.json 记的是用户填的原值，页面就显示 150。静默截断比报错更坏。

另外补一条：子进程退出后 `run.json` 停在 `state: pausing` 不再变——
结论只在 `status()` 的内存里算过，从没写回文件。

    ./.venv/bin/python tests/test_pause_fix.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402
from src import llm_client, runner  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


class FakeProc:
    """假的子进程：只为拿到 pid，绝不真起 Python。"""

    returncode = None

    def __init__(self, cmd, **kw):
        self.cmd = cmd
        self.pid = 424242

    def poll(self):
        return None


def iso(sec_ago: float) -> str:
    return (datetime.now() - timedelta(seconds=sec_ago)).isoformat(timespec="seconds")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="pausefix-"))
    # 全套落盘位置指到临时目录：这些测试会写 run.json / PAUSE，
    # 不能碰真正的 data/ui（那会改掉用户正在看的状态）。
    runner.UI_DIR = tmp
    runner.RUN_FILE = tmp / "run.json"
    runner.PAUSE_FILE = tmp / "PAUSE"
    runner.LOG_FILE = tmp / "run.log"
    runner.STOP_FILE = tmp / "stop_reason.json"
    runner.REPORT_DIR = tmp / "report"
    runner.AWAKE_FILE = tmp / "awake.json"
    runner.POPUP_FILE = tmp / "popup.json"

    print("\n判据 58-1｜目标不许静默截断（页面填 150 就得跑 150）")
    started: list[list[str]] = []

    def start_with(limit: int) -> dict:
        """只替换这一次 start 里的 Popen；stop()/reset() 内部还要用真的。"""
        real = runner.subprocess.Popen

        def fake(cmd, **kw):
            started.append(cmd)
            return FakeProc(cmd)

        runner.subprocess.Popen = fake
        try:
            return runner.start(limit=limit)
        finally:
            runner.subprocess.Popen = real

    st = start_with(150)
    lim = started[-1][started[-1].index("--limit") + 1]
    chk("--limit 传 150 而不是被压成 50", lim == "150", f"实际 {lim}")
    chk("run.json 的 limit 是生效值 150", st.get("limit") == 150, str(st.get("limit")))
    chk("run.json 记下用户原值 150", st.get("limit_requested") == 150,
        str(st.get("limit_requested")))

    runner.reset_for_test()    # 不用 stop()：它会 pkill 本机真实的 caffeinate
    st = start_with(9999)
    lim = started[-1][started[-1].index("--limit") + 1]
    chk("超上限按 MAX_LIMIT=500 封顶", lim == "500", f"实际 {lim}")
    chk("原值另存，不丢用户填的数", st.get("limit_requested") == 9999,
        str(st.get("limit_requested")))
    runner.reset_for_test()

    print("\n判据 58-2｜子进程退出后，结论要写回 run.json")
    # UI_DIR 是临时目录，stop() 里 pkill caffeinate 要避开本机真实进程，
    # 所以这里直接手写文件，再让 status() 去纠。
    runner.RUN_FILE.write_text(json.dumps({
        "state": "pausing", "pid": 999999, "paused_by_user": True,
        "limit": 150, "started_at": iso(60), "exit_code": None,
    }), encoding="utf-8")
    st = runner.status()
    chk("内存里的结论是 paused", st["state"] == "paused", st["state"])
    on_disk = json.loads(runner.RUN_FILE.read_text(encoding="utf-8"))
    chk("文件里也写成了 paused（不再卡在 pausing）", on_disk.get("state") == "paused",
        str(on_disk.get("state")))

    print("\n判据 58-3｜「正在停」要有秒数，暂停时刻要能清")
    alive_pid = os.getpid()
    runner.RUN_FILE.write_text(json.dumps({
        "state": "running", "pid": alive_pid, "paused_by_user": True,
        "paused_at": iso(7), "limit": 150,
    }), encoding="utf-8")
    runner.PAUSE_FILE.write_text(iso(7), encoding="utf-8")
    st = runner.status()
    chk("运行中 + 暂停信号 = pausing", st["state"] == "pausing", st["state"])
    chk("pausing_sec 算出来了（≥7 秒）", st.get("pausing_sec", 0) >= 7,
        str(st.get("pausing_sec")))

    st = runner.resume()       # 子进程"活着"（用的是 pytest 自己的 pid）
    on_disk = json.loads(runner.RUN_FILE.read_text(encoding="utf-8"))
    chk("继续后 paused_at 被清掉", "paused_at" not in on_disk, str(on_disk))
    chk("继续后 state 回到 running", st["state"] == "running", st["state"])
    if runner.PAUSE_FILE.exists():
        runner.PAUSE_FILE.unlink()

    print("\n判据 58-4｜叫停异常不能被 `except Exception` 吞掉")
    chk("LLMCancelled 不是 Exception 子类", not issubclass(llm_client.LLMCancelled,
                                                          Exception))
    chk("LLMCancelled 仍是 BaseException", issubclass(llm_client.LLMCancelled,
                                                      BaseException))

    print("\n判据 58-5｜取消判定：命中就抛，且按 0.2 秒节流")
    hit = {"n": 0}
    try:
        llm_client.set_cancel_check(lambda: True)
        llm_client._poll_cancel()
        chk("钩子返回 True 时抛 LLMCancelled", False, "没抛")
    except llm_client.LLMCancelled:
        chk("钩子返回 True 时抛 LLMCancelled", True)
    finally:
        llm_client.set_cancel_check(None)

    def counter() -> bool:
        hit["n"] += 1
        return False

    llm_client.set_cancel_check(counter)
    llm_client.CANCEL_POLL_SEC = 0.2
    llm_client._cancel_polled = time.monotonic()
    for _ in range(50):        # 模拟一个 token 几十毫秒地涌进来
        llm_client._poll_cancel()
    chk("0.2 秒内被问 0 次（节流生效）", hit["n"] == 0, f"问了 {hit['n']} 次")
    llm_client._cancel_polled = time.monotonic() - 1.0
    llm_client._poll_cancel()
    chk("过了节流窗口就会被问", hit["n"] == 1, f"问了 {hit['n']} 次")
    llm_client.set_cancel_check(None)

    print("\n判据 58-6｜停因判定的顺序：暂停优先于「没投成」")
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    i_pause = src.find("if self.risk_hit or self.limit_hit or self._should_pause():")
    i_gain = src.find("if gained <= 0:")
    chk("「是不是被叫停/风控/限额」写在「这轮没投成」前面",
        0 < i_pause < i_gain, f"pause@{i_pause} gained@{i_gain}")
    chk("收工时写得出 paused_by_user", '_write_stop("paused_by_user"' in src)
    chk("主流程显式接住 LLMCancelled", "except LLMCancelled:" in src)
    chk("注册了取消钩子", "set_cancel_check(runner.pause_requested)" in src)
    chk("收工摘钩子（不留给同进程后续调用）",
        "set_cancel_check(None)" in src)

    print("\n判据 58-7｜模型调用必须是流式，否则中途叫不停")
    llm_src = (ROOT / "src" / "llm_client.py").read_text(encoding="utf-8")
    chk("两条路径都 stream=True",
        llm_src.count('"stream": True') == 2, str(llm_src.count('"stream": True')))
    chk("读流时逐行问取消", "for line in resp.iter_lines()" in llm_src)
    chk("read 超时单独收紧（卡住不该干等 240 秒）",
        "STREAM_READ_TIMEOUT" in llm_src and "read=STREAM_READ_TIMEOUT" in llm_src)

    print("\n判据 58-8｜页面文案：暂停不是故障")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    chk("停因里有 paused_by_user 分支", '"paused_by_user"' in js)
    chk("暂停不用告警色",
        'stop.reason === "paused_by_user" ? "runhint" : "runhint warn"' in js)
    chk("正在停显示等待秒数", "pausing_sec" in js)

    print(f"\n{'=' * 50}\n通过 {OK} 条，失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
