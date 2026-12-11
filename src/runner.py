"""投递引擎：开始 / 暂停 / 状态。

为什么不把 CDP 跑在 Web 进程里
------------------------------
投递要等 2-5 秒一步、要开浏览器、一跑十几分钟，还可能卡住。跑在 Web 进程里
意味着「页面卡住 = 服务卡住 = 连状态都看不到」。所以做成子进程：Web 只负责
发号施令和读结果，进程崩了页面还能显示"已停止"。

暂停为什么用文件
----------------
信号（SIGUSR1）在 asyncio + to_thread 的混合模型里不可靠，而且进程重启就丢。
文件是无状态的：存在=暂停，删掉=继续。子进程在每个安全点看一眼，用户看到
的就是"停了，但刚才那条已经记上了"。

状态机
------
    idle ──start──► running ──pause──► pausing ──(本轮回写)──► paused
                      │                  │
                      └──跑满 limit─────► finished
                      └──异常──────────► error

pausing 是一个真实存在的中间态：用户点了暂停，但子进程还在把手上这一条走完。
把它显示成"正在停…"而不是"已暂停"，是为了不让人以为可以立刻关浏览器。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "data" / "visual" / "report"
UI_DIR = ROOT / "data" / "ui"
RUN_FILE = UI_DIR / "run.json"
PAUSE_FILE = UI_DIR / "PAUSE"
LOG_FILE = UI_DIR / "run.log"
# 停因：cdp_run 写，这里读。它比 run.log 可靠——日志末行不一定是结论，
# 而且用户不该为了知道"为什么停"去翻日志。
STOP_FILE = UI_DIR / "stop_reason.json"
UNREAD_FILE = UI_DIR / "unread.json"
# 两道长跑保险的状态：防睡眠起没起来、自动关掉了几次弹窗。
# cdp_run 写，这里只读——页面不该靠翻日志才知道这轮是不是裸跑。
AWAKE_FILE = UI_DIR / "awake.json"
POPUP_FILE = UI_DIR / "popup.json"
PY = ROOT / ".venv" / "bin" / "python"

# 单轮目标的上限，跟页面输入框的 max 一致（web/index.html #limit）。
# 这里只防"手滑多打一个 0"，不替用户做决定：填多少就跑多少。
MAX_LIMIT = 500

# 本进程亲手起的子进程对象。有它才能拿到真实退出码；
# Web 重启后这个表会空，此时只能按"有没有产出"猜，见 _guess_exit。
_PROCS: dict[int, subprocess.Popen] = {}


def _read() -> dict:
    try:
        return json.loads(RUN_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_stop() -> dict:
    """本轮的停因。没有就是正常跑满/还没跑，不算异常。"""
    try:
        d = json.loads(STOP_FILE.read_text(encoding="utf-8")) or {}
        return d if d.get("reason") else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_unread() -> dict:
    """开跑时的未读读数。`count=null` 表示没读到——不等于 0，别混。"""
    try:
        return json.loads(UNREAD_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_awake() -> dict:
    """防睡眠状态。**空 dict = 这一轮还没写**，不等于"没起来"，页面别乱报。

    这是刻意的：页面在空闲时也会来问状态，这时候不该显示"防睡眠没开"，
    因为压根没有一轮在跑。
    """
    try:
        d = json.loads(AWAKE_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}
    return d if "on" in d else {}


def _read_popup() -> dict:
    """本轮自动关掉的弹窗次数（含分类）。没有就是 0，不是未知。"""
    try:
        d = json.loads(POPUP_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {"count": 0, "by": {}}
    return {"count": int(d.get("count") or 0), "by": d.get("by") or {},
            "last_at": d.get("last_at") or ""}


def _write(data: dict) -> dict:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    RUN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


def _alive(pid) -> bool:
    """进程活着吗。os.kill(pid, 0) 不发信号，只做存在性检查。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    proc = _PROCS.get(pid)
    if proc is not None:
        return proc.poll() is None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 存在但不是我的：也算活着
    return True


def _live_records(since: str = "") -> list[dict]:
    """前端发起的真实投递记录（set=live，非空跑）。"""
    out: list[dict] = []
    for f in sorted(REPORT_DIR.glob("visual_*.jsonl")):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("set") != "live" or r.get("dry"):
                continue
            if since and (r.get("time") or "") < since:
                continue
            out.append(r)
    return out


def log_tail(n: int = 40) -> list[str]:
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    return [x for x in lines if x.strip()][-n:]


def _guess_exit(data: dict) -> int:
    """拿不到真实退出码时的保守判断（Web 重启过的场景）。

    有产出就算 0，否则算 1。不假装精确——页面上只显示"异常退出"，
    具体原因让用户看日志。
    """
    return 0 if _live_records(data.get("started_at") or "") else 1


def status() -> dict:
    """对外状态：真实状态以进程是否活着为准，不信文件里写的。"""
    data = _read()
    pid = data.get("pid")
    alive = _alive(pid)
    state = data.get("state") or "idle"
    started = data.get("started_at") or ""

    if alive and PAUSE_FILE.exists() and state == "running":
        state = "pausing"
    elif alive and not PAUSE_FILE.exists() and state == "pausing":
        state = "running"

    if not alive and state in ("running", "pausing"):
        proc = _PROCS.get(int(pid)) if pid else None
        code = proc.returncode if proc is not None else data.get("exit_code")
        if code is None:
            code = _guess_exit(data)
        # 停在 paused 还是跑满，看是不是用户按的暂停
        if data.get("paused_by_user"):
            state = "paused"
        else:
            state = "finished" if code == 0 else "error"
        # 结论要**写回文件**。只改内存里的 state，页面一没人看就没人纠；
        # 子进程退出后 run.json 会一直停在 "running"/"pausing"，
        # 下回打开页面、或别的程序读这个文件，看到的都是假的。
        data.update({"state": state, "exit_code": code})
        _write(data)

    mine = _live_records(started)
    # 「正在停」已经等了多久：模型调用中途被叫停后要等它把流断掉，
    # 这段时间页面上得有个数字，否则只能靠反复点暂停发泄。
    pausing_sec = 0
    if state == "pausing" and data.get("paused_at"):
        try:
            pausing_sec = max(0, int((datetime.now()
                                      - datetime.fromisoformat(data["paused_at"])
                                      ).total_seconds()))
        except ValueError:
            pausing_sec = 0

    data.update({
        "state": state,
        "alive": alive,
        "pausing_sec": pausing_sec,
        "paused_requested": PAUSE_FILE.exists(),
        "applied_now": len(mine),          # 本轮已投
        "applied_total": len(_live_records()),
        "log": log_tail(),
        "stop": _read_stop(),              # 为什么停：限额 / 风控 / 跑满
        "unread": _read_unread(),          # 开跑时有没有人在等我回
        "awake": _read_awake(),            # 防睡眠起没起来（空=本轮还没写）
        "popup": _read_popup(),            # 本轮自动关掉了几次弹窗
    })
    return data


def start(limit: int = 150, port: int = 9222) -> dict:
    st = status()
    if st["alive"]:
        raise RuntimeError("已经在跑了，要先停")

    # 单轮目标上限，和页面上输入框的 max 对齐（web/index.html #limit）。
    # 以前这里写死 min(50)：用户填 150，页面显示 150，实际只跑 50——
    # 静默截断比报错更坏，它看起来完全正常，只是某天你发现"怎么就到这儿了"。
    want = max(1, int(limit))
    eff = min(MAX_LIMIT, want) if MAX_LIMIT else want
    UI_DIR.mkdir(parents=True, exist_ok=True)
    # 上一轮的暂停信号必须清掉，否则一开跑就立刻停
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    # 停因同理：不清掉的话，这一轮明明在跑，页面还挂着上次"额度已满"
    if STOP_FILE.exists():
        STOP_FILE.unlink()
    # 两道保险的状态也要清：上一轮的「已结束」和新一轮的「已开启」混在一起，
    # 页面就会在跑着的时候显示"防睡眠没开"。
    for f in (AWAKE_FILE, POPUP_FILE):
        if f.exists():
            f.unlink()

    # 不带 --no-caffeinate：页面起的这轮和命令行一样，默认钉住系统不休眠
    # （2026-12-07 那轮直接睡死在 input_timeout 上，不能再靠人记得加参数）。
    cmd = [str(PY), str(ROOT / "cdp_run.py"),
           "--apply", "--set", "live",
           "--limit", str(eff),
           "--port", str(port),
           "--pause-file", str(PAUSE_FILE)]

    log = LOG_FILE.open("a", encoding="utf-8")
    log.write(f"\n{'=' * 60}\n[{datetime.now():%Y-%m-%d %H:%M:%S}] "
              f"投递台启动：{' '.join(cmd[1:])}\n")
    log.flush()

    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    _PROCS[proc.pid] = proc
    _write({
        # limit 写**实际生效**的值：页面拿这个数当"本轮目标"，
        # 写用户填的原值就会出现"显示 150、跑到 50 就停"的鬼故事。
        "state": "running", "pid": proc.pid, "limit": eff,
        "limit_requested": want,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "paused_by_user": False, "exit_code": None, "port": port,
    })
    return status()


def pause() -> dict:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat(timespec="seconds")
    PAUSE_FILE.write_text(now, encoding="utf-8")
    data = _read()
    data["paused_by_user"] = True
    # 记下按下的时刻：页面"正在停（已等 N 秒）"靠它算，也方便事后对日志。
    data["paused_at"] = now
    if data.get("state") == "running":
        data["state"] = "pausing"
    _write(data)
    return status()


def resume() -> dict:
    """继续：删掉暂停信号，子进程还在就接着跑，不在就重开一轮。"""
    st = status()
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    if st["alive"]:
        data = _read()
        data["state"] = "running"
        data["paused_by_user"] = False
        # 暂停时刻一起清：不清的话，下一轮再点暂停前页面会挂着上回的等待秒数。
        data.pop("paused_at", None)
        _write(data)
        return status()
    return start(limit=int(st.get("limit") or 150), port=int(st.get("port") or 9222))


def _stop_grace() -> None:
    """用户主动停止时，把「收工后保活」也撤掉。

    那个断言的意义只是"人走开一会儿别有黑屏"，用户点停就是要收工，
    留着它属于后台残留（虽然到点会自己退）。
    `caffeinate -dimsu -t` 是本工具 grace 的固定写法，按命令行匹配不会
    碰到 `-w <pid>` 那种投递期断言，也不会碰用户自己开的 caffeinate。
    """
    try:
        subprocess.run(["pkill", "-f", "caffeinate -dimsu -t"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        d = _read_awake()
        if d and d.get("mode") == "grace":
            AWAKE_FILE.write_text(
                json.dumps({"on": False, "why": "已手动停止"}, ensure_ascii=False),
                encoding="utf-8")
    except OSError:
        pass


def stop() -> dict:
    """硬停：先发暂停（让它自己收尾），3 秒后还活着就终止。"""
    st = status()
    pid = st.get("pid")
    if not _alive(pid):
        data = _read()
        data["state"] = "stopped"
        _write(data)
        _stop_grace()
        return status()

    pause()
    for _ in range(6):
        time.sleep(0.5)
        if not _alive(pid):
            break
    else:
        try:
            os.kill(int(pid), 15)      # SIGTERM：留出 flush 日志的机会
        except ProcessLookupError:
            pass

    data = _read()
    data["state"] = "stopped"
    data["paused_by_user"] = False
    data.pop("paused_at", None)
    _write(data)
    _stop_grace()
    return status()


def reset_for_test() -> dict:
    """清掉运行状态（自测用，不碰记录）。"""
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    data = _read()
    data.update({"state": "idle", "pid": None, "paused_by_user": False})
    data.pop("paused_at", None)
    _write(data)
    return status()
