#!/usr/bin/env python3
"""CDP 主通道：在你自己已登录的 Chrome 里读 JD → 判断 → 打招呼 → 记一条记录。

为什么不走 Playwright
--------------------
实测（2026-12-03）：Playwright 的 connect_over_cdp 一连上，BOSS 在 5-8 秒内就把页面
踢回 /web/geek/chat（列表卡 15 → 0）。换成原生 CDP 后 15 秒内页面纹丝不动。
所以这里只用 Runtime.evaluate + Input.dispatchMouseEvent，和 F12 手动操作一样。

安全设计
--------
1. **默认不投递**：不加 --apply 就只读 JD、只判断，绝不点「立即沟通」。
2. 点之前核对详情标题是不是刚点的卡（防"读错岗位、投错人"）。
3. 每个动作之间按 strategy.yaml 的 anti_detect 随机停顿，点击前后有轻微滑动。
4. 页面上出现验证码/限流文案立刻停，本轮剩余岗位全部放弃。
5. 连续 3 张卡定位失败立刻停：继续试只会反复动页面、招风控。
6. **绝不 goto 刷新页面**；页面不对只点顶部「职位」导航走前端路由。
7. 一条一条写 jsonl，中途崩了前面判过的不会丢。

用法
----
    bash start.command                                             # 浏览器 + 求职台
    .venv/bin/python cdp_run.py --set round1 --limit 1 --dry-run   # 空跑 1 条
    .venv/bin/python cdp_run.py --set round1 --limit 10            # 真投
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
from contextlib import suppress
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from src import (config_loader, dedupe, goal, llm_client, logger, pools,
                 schedule, searchplan, tagjudge, tagmatch)
from src.browser import _is_list
from src.cdp import Cdp, list_pages, port_alive, _is_input_timeout
from src.llm_client import LLMCancelled
from src.textfix import decode_pua

# 上一次打印过的薪资口径，用来避免每轮都刷同一条日志
_BAND_DESC = ""


def _group_quota(per_round: int, group: dict | None) -> int:
    """这一组本轮能投几个（SPEC §71）。

    「每个方向每轮 N 个」是**方向**的预算，不是词的。一张卡配了 2 个词就是 2 组，
    若每组都拿满 N，这个方向的配额会翻倍，把后面的方向挤掉。所以按词均分，
    余数给第一个词——**同方向各词 quota 之和恒等于 N**。

    2026-12-11 实撞：算出来的 10 只写进日志显示，组内跨城市的停组条件仍在比
    `per_round`，于是 2 词 × 2 城 = 每城 10、合计 20（日志「投成 20/10」）。
    """
    words = max(1, int((group or {}).get("card_words") or 1))
    if words == 1:
        return per_round
    quota = max(1, per_round // words)
    if (group or {}).get("is_first_word"):
        quota += per_round % words
    return quota


def _judge_band(group: dict | None = None) -> dict:
    """本轮判定用的薪资约束：**这一组自己的卡**说了算（SPEC §75）。

    2026-12-11 之前这里是「卡 > 目标卡分城市表 > 目标卡全局 > profile」四层，
    高的那个赢、赢了还不说——22:57 用户问「我这些设置没起作用吗」就是因此。
    现在只有一层：组里带的 `city_bands`（{城市: {min, max}}）。
    没有 group 的路径（单条复评、回归）才退回 profile 的 salary_band。

    **空 band 必须说出来**：三张卡的范围用户留空自己填，此状态下不筛薪资。
    静默放行等于让所有低薪岗涌进来，日志得留下这一行（SPEC §75.3）。
    """
    global _BAND_DESC
    if group:
        who = str(group.get("position") or group.get("keyword") or "")
        band = goal.bands_of(group)
        desc = goal.band_text({"city_bands": group.get("city_bands") or {}})
        if not band.get("enabled"):
            logger.warning("「%s」薪资范围未设：本轮不筛薪资，全部放行", who)
            desc += "（未设，不筛薪资）"
        if desc != _BAND_DESC:
            # 只在口径变了的时候打一次。`_run_list` 每张卡前都会重读一次，
            # 每次都打的话，同一张卡会在日志里刷十几行。
            logger.info("本轮薪资约束（来自岗位卡「%s」）：%s", who, desc)
            _BAND_DESC = desc
        return band

    band = dict(config_loader.profile().get("salary_band") or {})
    floors = band.get("by_city") or {}
    if floors:
        desc = "分城市 " + "、".join(f"{k}{float(v):g}K" for k, v in floors.items())
    else:
        desc = f"不分城市，统一 {float(band.get('min') or 0):g}K"
    cap = float(band.get("max") or 0)
    desc += f" 起；上限 {cap:g}K（下限超 {cap:g}K 即跳）"
    if desc != _BAND_DESC:
        logger.info("本轮薪资约束（来自%s）：%s", "配置文件 profile.yaml", desc)
        _BAND_DESC = desc
    return band



ROOT = Path(__file__).resolve().parent
REPORT_DIR = ROOT / "data" / "visual" / "report"

# 本轮为什么停的——给页面读的。风控/限额/跑满都写这里，
# 否则用户只能去翻 run.log 猜"是投完了还是出事了"。
STOP_FILE = ROOT / "data" / "ui" / "stop_reason.json"
UNREAD_FILE = ROOT / "data" / "ui" / "unread.json"
# 两道保险的运行状态，也给页面读：防睡眠到底起没起来、自动关掉了几次弹窗。
# 只在日志里说，等于用户不翻日志就不知道这轮是不是裸跑。
AWAKE_FILE = ROOT / "data" / "ui" / "awake.json"
POPUP_FILE = ROOT / "data" / "ui" / "popup.json"


def _awake_cmd(pid: int) -> list[str] | None:
    """跑投递期间钉住系统不休眠的命令；非 macOS 返回 None。

    为什么必须有：2026-12-07 23:52 那轮跑到 00:14，mouseWheel 连续 3 次输入超时，
    整轮以 `input_timeout` 结束。不是代码问题——屏幕一睡，页面就不合成帧，
    CDP 的输入事件等不到响应，所有点击静默失效（表现出来像"窗口被挡住"）。

    `caffeinate -dimsu -w <pid>`：d=显示器、i=系统、m=磁盘都不睡，s=接电源时
    连合盖也挡；-w 绑定进程号，进程一退它自己退出，不留后台残留。
    """
    if sys.platform != "darwin" or not shutil.which("caffeinate"):
        return None
    return ["caffeinate", "-dimsu", "-w", str(pid)]


# 收工后保留断言的时长（秒）。进程一退断言就释放，屏幕按 displaysleep 到点
# 就黑+锁——2026-12-08 就是这么被报上来的：09:44:52 收工，09:54 黑屏，
# 用户 09:59 回来看到的是黑的，以为"跑的时候也黑"。30 分钟是折中：
# 够回来看一眼、又不至于让机器整夜不睡。`--awake-grace 0` 可关。
AWAKE_GRACE_SEC = 1800
# 心跳间隔（秒）。`caffeinate -u` 声明"人刚动了一下"（就是 pmset 里那条
# UserIsActive 断言，与物理鼠标键盘活动同源），不需要任何系统权限、
# 也不碰指针。displaysleep 最短档是 1 分钟，120 秒仍安全且不吵日志。
AWAKE_POKE_SEC = 120


def _poke_cmd() -> list[str] | None:
    """一次"用户还在"的心跳：声明活跃 10 秒后自动释放。"""
    if sys.platform != "darwin" or not shutil.which("caffeinate"):
        return None
    return ["caffeinate", "-u", "-t", "10"]


def _grace_cmd(seconds: int) -> list[str] | None:
    """收工后的兜底断言：自带时限，到点自己退，不留后台残留。

    不能用 `-w <pid>`：caffeinate 要保活的对象正是**即将退出的**投递进程，
    绑上去等于刚起来就释放。所以用 `-t` 自己管寿命。
    """
    if seconds <= 0 or sys.platform != "darwin" or not shutil.which("caffeinate"):
        return None
    return ["caffeinate", "-dimsu", "-t", str(int(seconds))]


def _write_awake(on: bool, why: str = "", pid: int | None = None, *,
                 mode: str = "", pokes: int | None = None,
                 last_poke: str = "", grace_until: str = "") -> None:
    """把防睡眠状态落盘，让页面能显示"这轮有没有钉住系统"。

    为什么不直接让页面去跑 `pmset -g assertions`：那是另一个进程、另一个
    权限面，而且它答的是"系统有没有断言"，不是"我们这轮起没起来"。

    `mode` 区分两种活着的方式，页面要靠它决定显示什么：
      run   —— 投递进程自己钉着（`-w <pid>`）；
      grace —— 已经收工，靠一个自带时限的 caffeinate 撑到 `grace_until`。
    两者 `on` 都是 true，只写一个布尔值的话页面分不清"还在跑"还是"跑完了没收"。
    """
    try:
        AWAKE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "on": bool(on), "why": why, "pid": pid,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        if mode:
            data["mode"] = mode
        if pokes is not None:
            data["pokes"] = int(pokes)
        if last_poke:
            data["last_poke"] = last_poke
        if grace_until:
            data["grace_until"] = grace_until
        AWAKE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError as e:  # noqa: BLE001
        logger.warning("防睡眠状态没写出去（%s），页面会看不到", e)


def _bump_poke() -> None:
    """心跳成功一次就在状态文件里 +1。

    这个计数是"心跳真在跑"的唯一外部证据：断言本身在 pmset 里一闪而过
    （10 秒），页面看不到，用户也没法判断。
    """
    try:
        data = json.loads(AWAKE_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return
    if not data.get("on"):
        return
    data["pokes"] = int(data.get("pokes") or 0) + 1
    data["last_poke"] = datetime.now().isoformat(timespec="seconds")
    try:
        AWAKE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _note_popup(kind: str) -> None:
    """记一次"自动关掉的弹窗"，累计给页面看。

    这件事值得计数：弹窗是静默的（点了没反应、不报错），用户唯一能确认
    "这套保险真在干活"的方式就是看到次数在涨。
    """
    data: dict = {}
    try:
        data = json.loads(POPUP_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        data = {}
    by = data.get("by") if isinstance(data.get("by"), dict) else {}
    by[kind] = int(by.get(kind) or 0) + 1
    try:
        POPUP_FILE.parent.mkdir(parents=True, exist_ok=True)
        POPUP_FILE.write_text(json.dumps({
            "count": int(data.get("count") or 0) + 1, "by": by,
            "last_at": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _hold_awake() -> subprocess.Popen | None:
    cmd = _awake_cmd(os.getpid())
    if not cmd:
        _write_awake(False, "这台机器没有 caffeinate（只对 macOS 有效）")
        return None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError as e:  # noqa: BLE001
        logger.warning("防睡眠没起来（%s），长跑可能被系统睡眠打断", e)
        _write_awake(False, f"启动失败：{e}")
        return None
    logger.info("已开启防睡眠（caffeinate -dimsu，随进程退出自动释放）")
    _write_awake(True, "caffeinate -dimsu", pid=proc.pid, mode="run", pokes=0)
    return proc


async def _poke_loop(interval: float = AWAKE_POKE_SEC) -> None:
    """定时声明"用户还在"。

    为什么长断言之外还要这个：`-dimsu` 只保证"系统不主动睡"，
    但显示器被手动关、外接屏休眠、策略撤销这些情况下断言可能不在了；
    而 idle 计时是另一套。每 120 秒重置一次 idle，等于有人一直在动鼠标——
    区别是它不碰指针，不会把 BOSS 列表的 hover 浮层顶出来（真实指针移动会）。

    失败不退出：这只是一道保险，起不来就记一笔，别把整轮投递带崩。
    """
    cmd = _poke_cmd()
    if not cmd:
        logger.warning("没有 caffeinate，心跳保活不跑（只对 macOS 有效）")
        return
    while True:
        await asyncio.sleep(interval)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            await proc.wait()
            _bump_poke()
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError) as e:  # noqa: BLE001
            logger.debug("心跳没发出去（%s），下一拍再试", e)


def _grace_alive() -> bool:
    """已经有一个收工后的兜底断言在跑了吗。

    为什么用 pgrep 而不是记 pid：`runner.start` 开新一轮前会清 `awake.json`
    （上一轮的 pid 就没了），而那个 caffeinate 还在。断言并存本身无害，
    但连点几次会攒出一串 30 分钟的进程，看着像泄漏。
    """
    try:
        r = subprocess.run(["pgrep", "-f", "caffeinate -dimsu -t"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=3)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _spawn_grace(seconds: int = AWAKE_GRACE_SEC) -> subprocess.Popen | None:
    """收工前把断言交给一个自带时限的 caffeinate。

    2026-12-08 09:44:52 收工、进程退出、断言释放，09:54 屏幕按 `displaysleep 10`
    黑掉并锁屏——用户回来看到的黑屏其实是这个，不是投递中睡的。
    """
    cmd = _grace_cmd(seconds)
    if not cmd:
        return None
    if _grace_alive():
        logger.info("已有一个收工后续命的断言在跑，不重复起")
        return None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                # 独立会话：Ctrl-C / 父进程退出不该把它带走，
                                # 它存在的意义正是"父进程已经没了"。
                                start_new_session=True)
    except OSError as e:  # noqa: BLE001
        logger.warning("收工后保活没起来（%s）", e)
        return None
    until = (datetime.now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    span = f"{int(seconds // 60)} 分钟" if seconds >= 60 else f"{int(seconds)} 秒"
    logger.info("收工后保活 %s（至 %s），到点自动释放", span, until[11:19])
    _write_awake(True, f"收工后保活 {span}", pid=proc.pid,
                 mode="grace", grace_until=until)
    return proc



def _write_unread(n: int | None, where: str = "", kind: str = "") -> None:
    """把最近的未读读数交给页面。`None` = 没读到，跟 `0` 是两件事。"""
    try:
        UNREAD_FILE.parent.mkdir(parents=True, exist_ok=True)
        UNREAD_FILE.write_text(json.dumps(
            {"count": n, "at": datetime.now().isoformat(timespec="seconds"),
             "where": where, "kind": kind},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _write_stop(reason: str, text: str = "") -> None:
    try:
        STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STOP_FILE.write_text(json.dumps(
            {"reason": reason, "text": text,
             "at": datetime.now().isoformat(timespec="seconds")},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass          # 页面读不到就当没这回事，不能因为落盘失败影响投递

# 风控信号：出现这些字样就停手，别硬刚
RISK_MARKERS = (
    "安全验证", "人机验证", "拖动滑块", "滑动验证", "请完成验证",
    "操作过于频繁", "操作太频繁", "请稍后再试", "访问受限", "异常流量",
    "环境异常", "验证码", "当前行为异常",
)

# 平台自己的每日额度用完了。这不是风控，别混为一谈：
# 风控是"你可能被封"，要停手反省；限额是"今天到此为止"，明天照常。
# 混在一起会让用户以为账号出事了，然后白折腾半天改配置。
#
# 用正则不用字面量：同一件事平台有好几种说法（"今日沟通人数已达上限" /
# "你今日的沟通次数已达上限" / "今日沟通已达上限"），逐个列举必然漏。
LIMIT_PATTERNS = (
    r"今日.{0,3}沟通.{0,4}上限",
    r"今日.{0,3}(投递|打招呼).{0,4}上限",
    r"已达.{0,2}今日.{0,3}上限",
    r"沟通.{0,3}(次数|人数).{0,4}已达上限",
    r"明天再来",
)

# ---------------------------------------------------------------- JS 片段
# 每次 evaluate 都是独立作用域，所以公共函数（dec/g）在每个片段里重复定义。
_DEC = ("const dec = s => Array.from(s||'').map(ch=>{const k=ch.charCodeAt(0);"
        "return (k>=0xE031&&k<=0xE03A)?String(k-0xE031):ch;}).join('');")

JS_STATE = """(() => ({
  url: location.href,
  title: document.title,
  cards: document.querySelectorAll('li.job-card-box').length,
  detail: !!document.querySelector('.job-detail-container'),
  need_login: !!document.querySelector('a[href*="login"], .btn-login, .login-tip')
}))()"""

JS_NAV_JOBS = """(() => {
  const a = document.querySelector('a[href*="/web/geek/jobs"]');
  if (!a) return 'no-nav';
  a.click();
  return 'clicked';
})()"""

JS_CARDS = """(() => {
  %s
  return Array.from(document.querySelectorAll('li.job-card-box')).map((c,i) => {
    const g = s => c.querySelector(s);
    const r = c.getBoundingClientRect();
    // 岗位唯一 id 在卡片 a[href="/job_detail/xxx.html"] 里。
    // 列表里会出现多张同名卡（如三条「AI产品经理」），只靠标题会点错人、投错岗。
    const href = ((g('.job-name')||{}).getAttribute
                  ? (g('.job-name').getAttribute('href')||'') : '');
    const m = href.match(/job_detail\\/([^.]+)/);
    return {
      i: i,
      jobid: m ? m[1] : '',
      title: ((g('.job-name')||{}).innerText||'').trim(),
      salary: dec(((g('.job-salary')||{}).textContent)||''),
      company: ((g('.boss-name')||{}).innerText||'').trim(),
      loc: ((g('.company-location')||{}).innerText||'').trim(),
      // BOSS 自己会在卡片上标「已沟通」。这是投递过最硬的证据，比本地记录还准
      applied: /已沟通|已投递|沟通中|已申请/.test((c.innerText||'').slice(0,300)),
      x: Math.round(r.left + r.width/2),
      y: Math.round(r.top + r.height/2)
    };
  }).filter(c => c.title);
})()""" % _DEC

JS_CLICK_CARD = """(() => {
  const jid = %s, t = %s;
  const norm = s => (s||'').replace(/[\\s\\u3000]/g,'');
  const name = c => ((c.querySelector('.job-name')||{}).innerText||'').trim();
  const href = c => { const a = c.querySelector('.job-name');
                      return a ? (a.getAttribute('href')||'') : ''; };
  const cards = Array.from(document.querySelectorAll('li.job-card-box'));
  // 优先按 jobid 精确锁定，避免同名卡点错
  let el = jid ? cards.find(c => href(c).includes(jid)) : null;
  if (!el) el = cards.find(c => name(c) === t)
          || cards.find(c => norm(name(c)).includes(norm(t).slice(0, 6)));
  if (!el) return null;
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  // 直接触发点击：这个 Chrome 实例的 Input 域每次要等 5 秒，
  // 一条岗位两次点击就 10 秒，还会偶发 20 秒超时。JS 点击 0.04 秒完成。
  const a = el.querySelector('a');
  if (a) a.click(); else el.click();
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2),
          clicked: true};
})()"""

# 和 JS_CLICK_CARD 用同一套 jobid 定位，但只滚动+返回坐标，不点击。
# 先让鼠标沿弧线走过去，再触发点击——视觉上和真人操作一致，又不牺牲点击可靠性。
JS_LOCATE_CARD = """(() => {
  const jid = %s, t = %s;
  const norm = s => (s||'').replace(/[\\s\\u3000]/g,'');
  const name = c => ((c.querySelector('.job-name')||{}).innerText||'').trim();
  const href = c => { const a = c.querySelector('.job-name');
                      return a ? (a.getAttribute('href')||'') : ''; };
  const cards = Array.from(document.querySelectorAll('li.job-card-box'));
  let el = jid ? cards.find(c => href(c).includes(jid)) : null;
  if (!el) el = cards.find(c => name(c) === t)
          || cards.find(c => norm(name(c)).includes(norm(t).slice(0, 6)));
  if (!el) return null;
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)};
})()"""

JS_DETAIL = """(() => {
  %s
  const c = document.querySelector('.job-detail-container') || document;
  const g = s => c.querySelector(s);
  // 正文在 p.desc；.job-detail-body 里还混着「举报 / 微信扫码分享 / 职位描述」，
  // 直接取整个容器会把噪音吃进来（复盘台看起来很难受）。
  const desc = g('.job-detail-body .desc') || g('.job-sec-text') || g('.job-detail-body');
  const labels = Array.from(c.querySelectorAll('.job-label-list li'))
      .map(e => (e.innerText || '').trim()).filter(Boolean);
  // 详情区内部的 job_detail 链接带 id，用来反查「当前展示的是不是我要点的那条」
  const dl = c.querySelector('a[href*="job_detail"]');
  const dm = dl ? (dl.getAttribute('href')||'').match(/job_detail\\/([^.]+)/) : null;
  // 城市：详情头部的城市名是链接 /c<编码>/（在 .job-header-info 的标签行里），
  // 比卡片上的「城市·区」更可靠。地址段落只作兜底，由调用方拿它跟目标城市对。
  const cityA = c.querySelector('.job-header-info a[href^="/c"]')
             || c.querySelector('.job-address a[href^="/c"]');
  const addr = ((g('.job-address-desc')||{}).innerText||'').trim();
  return {
    jobid: dm ? dm[1] : '',
    title: ((g('.job-name')||{}).innerText||'').trim(),
    salary: dec(((g('.job-salary')||{}).textContent)||''),
    labels: labels,
    body: ((desc||{}).innerText||'').trim(),
    city: cityA ? ((cityA.innerText||'').trim()) : '',
    addr: addr,
    url: location.href
  };
})()""" % _DEC

JS_GREET_BTN = """(() => {
  let b = document.querySelector('a.op-btn.op-btn-chat');
  if (!b) {
    // 兜底：按文字找，仍不接受「继续沟通」
    b = Array.from(document.querySelectorAll('a,button'))
      .find(e => ((e.innerText||'').trim() === '立即沟通')
                 && e.offsetParent !== null);
  }
  if (!b) return null;
  b.scrollIntoView({block: 'center', behavior: 'instant'});
  const r = b.getBoundingClientRect();
  return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2),
          text: (b.innerText||'').trim()};
})()"""

JS_GREET_DIALOG = """(() => {
  const txt = (document.body ? document.body.innerText : '') || '';
  const marked = txt.includes('已向BOSS发送') || txt.includes('已向 BOSS 发送');
  if (!marked) return null;
  const vis = e => e && e.offsetParent !== null;
  const cand = Array.from(document.querySelectorAll('a,button,span,div'))
    .filter(e => vis(e) && ((e.innerText||'').trim() === '留在此页'));
  if (!cand.length) return {found: true, stay: null};
  cand.sort((a, b) => {
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    return ra.width * ra.height - rb.width * rb.height;   // 取最内层元素
  });
  const r = cand[0].getBoundingClientRect();
  return {found: true,
          stay: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
})()"""

JS_FEEDBACK_DIALOG = """(() => {
  // 「对搜索结果是否满意?」这个弹窗和投递弹窗不是一套结构：它没有
  // 「留在此页」那种固定按钮，只有右上角一个 ×。所以先按文字认出整个弹窗盒，
  // 再在盒子里找关闭控件。
  const MARK = ['对搜索结果是否满意', '请填写更多反馈意见'];
  const norm = t => (t || '').replace(/\\s+/g, '');
  const vis = e => !!e && e.offsetParent !== null;
  const want = MARK.map(norm);

  // 先取"含标记文字的最小可见容器"，再往上爬到整张卡片。
  // 为什么不直接用最小的那个：标题那一行 <div> 也含这行字，但 × 在卡片右上角、
  // 不在标题行里，只找最小容器就永远找不到关闭键（实测踩到，close 返回 null）。
  let node = null;
  for (const el of document.querySelectorAll('div,section,form,article,aside')) {
    if (!vis(el)) continue;
    const t = norm(el.innerText);
    if (!want.some(w => t.includes(w))) continue;
    if (!node || t.length < norm(node.innerText).length) node = el;
  }
  if (!node) return null;
  // 爬到"像弹窗卡片"的那一层：高度够、且里面有输入框或按钮。
  let box = node;
  for (let i = 0; i < 8; i++) {
    const r = box.getBoundingClientRect();
    const hasCtrl = !!box.querySelector('textarea,input,button');
    if (r.height >= 120 && hasCtrl) break;
    if (!box.parentElement || box.parentElement === document.body) break;
    box = box.parentElement;
  }

  // 关闭控件候选：class 含 close / aria 写关闭 / 文本是 ×✕╳x
  // 文本判定要求长度 ≤ 2：否则任何含字母 x 的文案都会被当成关闭键。
  const cand = [];
  for (const e of box.querySelectorAll('i,span,div,a,button,svg,img')) {
    if (!vis(e)) continue;
    const cls = String(e.className || '') + ' ' + String((e.parentElement || {}).className || '');
    const aria = (e.getAttribute('aria-label') || '') + (e.getAttribute('title') || '');
    const txt = (e.innerText || '').trim();
    let score = 0;
    if (/close/i.test(cls)) score += 3;
    if (aria.includes('关闭')) score += 3;
    if (txt.length <= 2 && '×✕╳xX✖'.includes(txt) && txt.length > 0) score += 2;
    if (!score) continue;
    const r = e.getBoundingClientRect();
    if (r.width < 6 || r.height < 6) continue;
    // 关闭键在弹窗右上角：右侧优先，面积小的优先（图标外层容器也含 close）
    cand.push({score, area: r.width * r.height, right: r.right,
               x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)});
  }
  cand.sort((a, b) => b.score - a.score || b.right - a.right || a.area - b.area);
  const br = box.getBoundingClientRect();
  return {found: true, close: cand[0] || null,
          // 找不到关闭键时给调用方一个几何兜底：× 永远在弹窗右上角。
          corner: {x: Math.round(br.right - 16), y: Math.round(br.top + 16)},
          text: norm(box.innerText).slice(0, 30)};
})()"""

# 通用遮罩探测（SPEC §61.3）：**不认文案、不认类名**，只认形状。
#
# 为什么要有这一个：上面两个 JS_FEEDBACK / JS_GREET 都是白名单，文案不在表里
# 就等于不存在。2026-12-10 11:30 弹出来的 `.upload-resume-dialog`（上传附件简历）
# 谁都不认识，全屏遮罩把点击全吃掉，日志却一路报「没搜成 / 判 0 条 / 没岗可投」，
# 最后记成 no_progress 让用户去换搜索词——词根本没问题。
#
# 判据（全满足）：fixed/absolute + z-index≥100 + 可见 + 宽>视口60% + 高>视口50%。
# `.dialog-layer` 要排掉：它是纯遮罩，身份（upload-resume / city-select）在
# `.dialog-wrap` 上，两层都收会让同一弹窗算两次。
JS_MASK = """(() => {
  // 可见性**不能**用 offsetParent 判：position:fixed 的元素 offsetParent 恒为
  // null（规范如此），而全屏遮罩恰恰都是 fixed。写成 `if (!e.offsetParent) return false`
  // 会把所有遮罩判成不可见——2026-12-10 14:27 真机复现时就踩了这个坑，
  // 弹窗明明 1425×853 铺满屏幕，探测却返回 []。改为看 rect 尺寸。
  const vis = e => {
    if (!e || !e.isConnected) return false;
    const cs = getComputedStyle(e);
    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (parseFloat(cs.opacity || '1') <= 0.1) return false;
    const r = e.getBoundingClientRect();
    return r.width >= 1 && r.height >= 1;
  };
  const seen = new Set();
  const out = [];
  const sel = '[class*="dialog-wrap"], [class*="mask"], [class*="popup"], .modal, .boss-popup';
  for (const e of document.querySelectorAll(sel)) {
    const cls = String(e.className || '');
    // 纯遮罩层跳过：没有身份信息，跟着 wrap 一起关
    if (/(^|\\s)dialog-layer(\\s|$)/.test(cls)) continue;
    if (!vis(e)) continue;
    const cs = getComputedStyle(e);
    if (cs.position !== 'fixed' && cs.position !== 'absolute') continue;
    const z = parseInt(cs.zIndex, 10) || 0;
    if (z < 100) continue;
    const r = e.getBoundingClientRect();
    if (r.width <= innerWidth * 0.6 || r.height <= innerHeight * 0.5) continue;
    const k = cls + '|' + Math.round(r.width) + 'x' + Math.round(r.height);
    if (seen.has(k)) continue;
    seen.add(k);
    // 关闭键只在自己这一层里找，按面积升序：外层容器也带 close，取大的会点到容器
    let close = null, minArea = Infinity;
    for (const c of e.querySelectorAll('[class*="close"], .icon-close, i.close')) {
      if (!vis(c)) continue;
      const cr = c.getBoundingClientRect();
      if (cr.width < 6 || cr.height < 6) continue;
      const area = cr.width * cr.height;
      if (area < minArea) {
        minArea = area;
        close = {x: Math.round(cr.left + cr.width / 2), y: Math.round(cr.top + cr.height / 2)};
      }
    }
    out.push({
      cls: cls, z: cs.zIndex,
      w: Math.round(r.width), h: Math.round(r.height),
      close: close,
      text: (e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 30)
    });
  }
  return out;
})()"""


def _mask_kind(cls: str) -> str:
    """从遮罩的 className 取一个短名，做台账 key 和日志里的称呼。

    不直接用整个 className：`dialog-wrap upload-resume-dialog v-transfer-dom`
    写进 popup.json 会把台账撑成流水账，看不到「哪一类弹窗在捣乱」。
    """
    for name in ("upload-resume", "upload-select", "city-select"):
        if name in cls:
            return name
    m = re.search(r"([a-z][a-z0-9]+)-dialog", cls)
    return m.group(1) if m else "mask"

JS_RISK = """(() => {
  // 只在"真的被拦"时报警。旧版直接全文匹配关键词，
  // 结果某个 JD 正文里写了"验证码"三个字就误判风控停机——正文不是风控。
  const url = location.href || '';
  if (/\\/safe\\/|\\/verify|captcha|security-check|web\\/geek\\/security/i.test(url)) return ['URL 跳到验证页'];

  const compSel = ['.geetest_panel', '.geetest_holder', '#nc_1_wrapper', '.nc-container',
                   '.captcha-box', '.verify-wrap', '[class*="captcha"]', '[class*="geetest"]'];
  for (const s of compSel) { if (document.querySelector(s)) return ['出现验证码组件']; }

  const MARKERS = %s;
  // 弹层/遮罩里出现提示词 → 真风控
  // 遍历所有弹层：querySelector 取第一个会取到常驻的空 .toast 空壳，
  // 真正的拦截提示在后面，结果风控一条都认不出来（实测踩到过）。
  const layers = document.querySelectorAll('.dialog-wrap, .boss-popup, .modal, ' +
    '.mask, [class*="dialog"], [class*="popover"]');
  for (const el of layers) {
    const t = (el.innerText || '').replace(/\\s+/g, '');
    const hits = MARKERS.filter(k => t.includes(k));
    if (hits.length) return hits;
  }
  // 整页几乎被清空、只剩一句提示 → 真风控（正常列表页正文远不止这些字）
  const plain = (document.body.innerText || '').replace(/\\s+/g, '');
  if (plain.length < 600) {
    const hits = MARKERS.filter(k => plain.includes(k));
    if (hits.length) return hits;
  }
  return [];
})()""" % json.dumps(list(RISK_MARKERS), ensure_ascii=False)

# 平台每日额度用完的提示。和 JS_RISK 一样只在弹层/短页里认——
# JD 正文里写"明天再来"是完全可能的，正文不是提示框。
JS_LIMIT = """(() => {
  const PATT = %s;
  const norm = t => (t || '').replace(/\\s+/g, '');
  const scan = t => {
    const s = norm(t);
    const out = [];
    for (const p of PATT) {
      const m = s.match(new RegExp(p));
      if (m && !out.includes(m[0])) out.push(m[0]);
    }
    return out;
  };
  // 必须遍历所有弹层，不能 querySelector 取第一个：页面上常驻一堆空的
  // .toast / [class*="dialog"] 空壳，只取第一个就取到空壳，提示明明在眼前
  // 却认不出来（实测踩到：.toast 是空的，真提示在后面）。
  const layers = document.querySelectorAll('.dialog-wrap, .boss-popup, .modal, ' +
    '.mask, .toast, [class*="dialog"], [class*="toast"], [class*="popover"]');
  for (const el of layers) {
    const h = scan(el.innerText);
    if (h.length) return h;
  }
  const plain = norm(document.body.innerText);
  if (plain.length < 600) return scan(plain);
  return [];
})()""" % json.dumps(list(LIMIT_PATTERNS), ensure_ascii=False)

JS_TABS = """(() => Array.from(document.querySelectorAll('a.expect-item')).map(e => {
  const r = e.getBoundingClientRect();
  return {
    text: (e.innerText || '').trim(),
    active: e.classList.contains('active'),
    x: Math.round(r.left + r.width/2),
    y: Math.round(r.top + r.height/2)
  };
}))()"""

# ---------------------------------------------------------------- 搜索页控件
# 页面结构（2026-12-04 在真实页面上探出来的）：
#   搜索框   .search-input-box input.input        提交按钮 a.search-btn
#   城市     .city-label 点开 → .city-select-dialog，热门城市是一串 <li>
#   筛选项   .condition-filter-select / .condition-industry-select，
#            点开后在 .filter-select-dropdown 里出选项
#
# 两个坑：
#   1) 选项文本要用 textContent 取。未展开的下拉是 display:none，
#      对隐藏元素读 innerText 拿到的是空串，会误判"下拉里没有这个选项"。
#   2) 所有下拉都预先渲染在 DOM 里（8 个 .filter-select-dropdown 并存），
#      必须只认当前可见的那个，否则读到的是别的筛选项的选项。
JS_SEARCH_INPUT = """(() => {
  const i = document.querySelector('.search-input-box input.input');
  if (!i) return null;
  const r = i.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          val: i.value || '', ph: i.placeholder || ''};
})()"""

JS_SEARCH_BTN = """(() => {
  const b = document.querySelector('a.search-btn');
  if (!b) return null;
  const r = b.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          text: (b.textContent || '').trim()};
})()"""

JS_SEARCH_SET = """(() => {
  const i = document.querySelector('.search-input-box input.input');
  if (!i) return '';
  i.focus();
  i.value = %s;
  // Vue 受控组件不认直接赋 value，必须派发 input 事件才会同步到组件状态
  i.dispatchEvent(new Event('input', {bubbles: true}));
  i.dispatchEvent(new Event('change', {bubbles: true}));
  return i.value;
})()"""

JS_CITY_CTRL = """(() => {
  const lab = document.querySelector('.city-label');
  if (!lab) return null;
  const cur = lab.querySelector('.cur-city-label');
  const el = cur || lab;
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          cur: (cur ? (cur.textContent || '') : '').trim()};
})()"""

JS_CITY_PICK = """(() => {
  const dlg = document.querySelector('.city-select-dialog');
  if (!dlg) return null;
  const t = %s;
  const all = Array.from(dlg.querySelectorAll('a, li, span'));
  const el = all.find(e => (e.textContent || '').trim() === t);
  if (!el) {
    return {miss: t, have: [...new Set(all.map(e => (e.textContent || '').trim())
                 .filter(x => x && x.length <= 6))].slice(0, 12)};
  }
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          tag: el.tagName};
})()"""

JS_FILTER_OPEN = """(() => {
  const t = %s;
  const box = Array.from(document.querySelectorAll(
      '.condition-filter-select, .condition-industry-select'))
    .find(e => (e.textContent || '').trim().startsWith(t));
  if (!box) return null;
  const r = box.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          now: (box.textContent || '').trim().slice(0, 24)};
})()"""

JS_FILTER_PICK = """(() => {
  const vis = e => {
    const s = getComputedStyle(e), r = e.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden'
           && r.height > 20 && r.width > 80;
  };
  const target = %s;
  for (const d of document.querySelectorAll('.filter-select-dropdown')) {
    if (!vis(d)) continue;
    for (const el of d.querySelectorAll('a, li')) {
      if ((el.textContent || '').trim() === target) {
        const r = el.getBoundingClientRect();
        return {x: Math.round(r.left + r.width / 2),
                y: Math.round(r.top + r.height / 2)};
      }
    }
    return {miss: target,
            have: [...new Set(Array.from(d.querySelectorAll('a, li'))
                    .map(x => (x.textContent || '').trim()).filter(Boolean))].slice(0, 12)};
  }
  return null;
})()"""


def _norm(s: str) -> str:
    return re.sub(r"[\s\u3000（）()【】\[\]·•\-—/、,，.。:：!！?？]", "", s or "")


def _legacy_key(title: str, company: str) -> str:
    """兜底去重键：公司 + 岗位，归一化后比对。

    不能只看标题——列表里可能同时出现三条「AI产品经理」，那是三家不同公司。
    也不能只看字面——「AI产品经理（双休/五险一金）」和「AI 产品经理」在 BOSS
    上是同一个岗位的两种写法，字面比对会当成两条，于是同一家公司被投两次。
    归一化口径统一在 src/dedupe.py，这里只做转发，避免两套规则各自演化。
    """
    return dedupe.pair_key(company, title)


def _card_key(card: dict) -> str:
    """一张卡的去重键。jobid 优先，没有就用「公司+岗位」兜底。

    判据 66（翻卡预算）与判据 67（搜索指纹）必须用同一把尺，
    否则两处对「是不是同一批卡」会给出不同答案。
    """
    return card.get("jobid") or ("L:" + _legacy_key(card.get("title") or "",
                                                    card.get("company") or ""))


def _gate_sig(band: dict, rf: dict, ai_cfg: dict, pos_name: str) -> str:
    """四道闸判据的指纹（SPEC 78.1）：签名一变，跳过缓存整体作废。

    必须覆盖三闸的全部输入：`band` 决定薪资、`role_filter` + `position` 决定
    职能、`ai_cfg` + `position` 决定 AI 相关性。性质闸只看标题，与设置无关，
    跟着签名一起重算也无所谓（子串匹配，最便宜的一道）。
    """
    raw = json.dumps([pos_name, band, rf, ai_cfg], sort_keys=True,
                     ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _query_of(url: str) -> str:
    """取 URL 里 `query` 参数的值（已 decode）。取不到返回空串。

    只认这一个参数名：BOSS 的搜索结果路由是 `/web/geek/jobs?query=…`，
    别的参数（city/jobType/degree）都跟"搜的什么词"无关。
    """
    from urllib.parse import parse_qs, unquote, urlparse

    try:
        qs = parse_qs(urlparse(url).query)
    except ValueError:
        return ""
    vals = qs.get("query") or []
    # parse_qs 已经把 %E4%BA%A7 解成中文了；再 unquote 一次是为了兜住
    # 被解两遍的 URL（`%25E4`），不会改变正常情况的结果。
    return unquote(vals[0]).strip() if vals else ""


def _search_ok(keyword: str, url: str) -> bool:
    """搜索是否真的生效：URL 的 `query` 参数与目标词**全等**。

    2026-12-09 实撞：这里以前写的是 `keyword not in url`，于是
    「产品经理」在 `?query=AI产品经理` 里被子串匹配放行，飞轮拿上一批卡
    当新词的结果打分，给两个方向写出了完全相同的 101/130，并写回了配置。
    子串语义在这里一律不许用。
    """
    want = (keyword or "").strip()
    if not want:
        return True
    return _query_of(url) == want


def _clean_body(s: str) -> str:
    """正文清洗：还原私有字符、去掉空行和相邻重复行。"""
    s = decode_pua(s or "")
    out: list[str] = []
    prev = ""
    for line in s.splitlines():
        t = line.strip()
        if not t or t == prev:
            continue
        out.append(t)
        prev = t
    return "\n".join(out)


def _title_match(a: str, b: str) -> bool:
    """卡片标题 vs 详情标题。宁可判不一致，也不能判错。"""
    x, y = _norm(a), _norm(b)
    if not x or not y:
        return False
    if x == y or x in y or y in x:
        return True
    short, long = (x, y) if len(x) <= len(y) else (y, x)
    if len(short) >= 5 and long.startswith(short[:5]) and len(long) - len(short) <= 14:
        return True
    return SequenceMatcher(None, x, y).ratio() >= 0.72


def _pick_tab(tabs: list[dict], roles: list[dict]) -> tuple[int, float, str]:
    """按 profile.yaml 的 target_roles 给页面上的期望岗位标签打分，挑最像的一个。

    为什么不用 LLM：标签只有 3-5 个、文本和画像几乎同名（"AI产品经理(城市2)" vs
    "AI产品经理"），这是"选择"不是"生成"。规则匹配确定、可解释、零成本；
    真遇到两边名字完全不同（"人工智能产品专家"）时再让 LLM 兜底也不迟。
    """
    best_i, best_s, best_why = 0, 0.0, "无匹配"
    for i, t in enumerate(tabs):
        txt = _norm(t.get("text", ""))
        if not txt:
            continue
        for r in roles:
            name = _norm(r.get("name", ""))
            if not name:
                continue
            ratio = SequenceMatcher(None, txt, name).ratio()
            if name in txt or (len(name) >= 4 and txt.startswith(name[:4])):
                ratio = max(ratio, 0.9)
            kws = [_norm(k) for k in r.get("keywords", []) if k]
            hit = sum(1 for k in kws if k and k in txt)
            weight = float(r.get("weight", 0.8))
            score = min(1.0, ratio + 0.03 * hit) * weight
            if score > best_s:
                best_i, best_s = i, score
                best_why = f"≈「{r.get('name')}」相似度 {ratio:.2f} × 权重 {weight}"
    return best_i, best_s, best_why


class CdpRunner:
    def __init__(self, dataset: str = "round1", apply: bool = False,
                 cdp_port: int = 9222, pause_file: str = "",
                 per_position: int | None = None):
        self.dataset = dataset
        self.apply = apply
        self.cdp_port = cdp_port
        # 每个方向一轮投成功几个（SPEC 20，默认 20）。
        # `run(limit)` 里的 limit 是**整轮累计目标**（默认 150）。
        self.per_position = max(1, int(per_position or 20))
        # 暂停信号文件：前端点「暂停」就创建它，这里在每个安全点消费一次。
        # 用文件而不是信号，是因为信号处理在 asyncio + 多线程（judge 走
        # to_thread）里不可靠，而文件检查是无状态的，进程重启也不会丢。
        self.pause_file = Path(pause_file) if pause_file else None
        self.paused = False
        self.cdp: Cdp | None = None
        self.seen: set[str] = set()        # 真投过的 jobid（决定要不要再点「立即沟通」）
        self.judged: set[str] = set()      # 判过的 jobid（含空跑，决定采样要不要重判）
        self.judged_legacy: set[str] = set()
        self.seen_legacy: set[str] = set()  # 老记录没有 jobid，用 公司|标题 兜底
        self.results: list[dict] = []
        self.risk_hit = ""
        # 未读门读数：None = 没读到（不能当成 0），0 = 确实没有未读。
        # 给 status() 带出去，页面上能看见"开跑时有没有人在等我回"。
        self.unread: int | None = None
        # 平台每日沟通额度用完了。和 risk_hit 分开：结局一样（停），
        # 但性质不同——限额明天就好，风控要先收手观察。
        self.limit_hit = ""
        # 通用遮罩（SPEC §61）：本轮关掉过几个、最后一次有没有关不掉的。
        # 这两个数是收尾判停因的唯一依据——只看 gained 会把「被挡住」误报成「没岗」。
        self.mask_closed = 0
        self.mask_blocked = ""
        # 只允许「因遮罩假死而多跑一轮」一次，否则反复弹窗会变成死循环。
        self._mask_retried = False
        # 同一个遮罩关不掉的告警只打一次：每张卡都探一次，不节流会刷满整页。
        self._mask_warned: set[str] = set()
        # 上一次成功生效的搜索：{"keyword": str, "ids": set[str]}。
        # 用来识别「换了词但列表没刷新」——URL 对了不代表结果集换了。
        self._last_search: dict = {}
        # 报告目录（SPEC §59.5）：默认 None = 用模块级 `REPORT_DIR`（生产路径）。
        # 测试构造真 runner 跑 `_run_list` 时**必须**设成 tmp——否则 `_save`
        # 会把 `公司10` 这类假记录写进 data/visual/report/，被 `_load_seen`
        # 当成「历史投过」占坑（12-09/12-10 两天实撞 48 条）。
        self.report_dir: Path | None = None

        # 曝光台账：列表里出现过的每一张卡都记一次（按 jobid 去重）。
        # 用途只有一个——回答"这工具到底替我省了多少无效曝光"。
        # 只做 jobid 去重只能保证不重复投，看不出推荐流里有多少是垃圾。
        self.hist_seen: set[str] = set()     # 开跑前的历史 jobid 快照
        self.hist_judged: set[str] = set()   # 开跑前「判过」的 jobid 快照（采样去重用）
        self.hist_legacy: set[str] = set()
        # 公司级 72 小时窗口用：近 72h 的真实投递记录（空跑不算）。
        # 只留窗口内的，历史再长也不占内存。2026-12-05 新增，见 SPEC 11.3b。
        self.hist_records: list[dict] = []
        _dd = (config_loader.strategy() or {}).get("dedupe") or {}
        self.dense_n = int(_dd.get("dense_n") or 3)
        # None = 不拦。这是用户拍板的口径，不是漏配——不许在代码里兜底成 1。
        self.company_max = _dd.get("company_72h_max")
        self.acted_keys: set[str] = set()    # 本轮已经处理过的（不算"历史重复"）
        self.exposed: dict[str, dict] = {}   # 曝光去重表：key → 卡片
        # 跨方向去重（SPEC 16 之后新增）：同一个岗位会同时出现在「AI产品经理」和
        # 「智能体系统产品经理」两个搜索结果里。jobid 去重本来就能拦住它，
        # 但拦下来时要说清是「跨组重复」而不是「以前投过」——两者性质不同，
        # 一个是方向之间撞车（可以合并方向），一个是历史（正常跳过）。
        self.seen_group: dict[str, str] = {}  # key → 第一次见到它的方向名
        # 跳过缓存（SPEC 78）：同一张卡在同一份设置下只判一次，之后静默。
        # 只活在本进程里，**不写 seen**——被预筛跳过的卡不算「投过」，
        # 否则用户调高薪资后那些卡会被永久当成历史，再也捞不回来。
        self._skip_cache: dict[str, tuple[str, str]] = {}   # 卡片键 → (签名, 类别)
        self._skip_sig: str = ""                            # 当前生效的判据指纹
        self.group_stats: dict[str, dict] = {}

    # ---------------------------------------------------------- 去重
    def _unread_cfg(self) -> dict:
        """看多勤、要不要因为未读而停。配置在 strategy.yaml 的 reply 段。"""
        cfg = config_loader.strategy().get("reply", {}) or {}
        try:
            every = max(1, int(cfg.get("unread_every", 5)))
        except (TypeError, ValueError):
            every = 5
        return {"every": every, "pause": bool(cfg.get("pause_apply_on_unread", False))}

    async def observe_unread(self, where: str) -> dict | None:
        """看一眼「消息」那一项的角标：有没有提示 / 红点 / 数字。

        用户口径（2026-12-05）：「每一次投递任务的时候都得观察消息两个字的地方
        有没有出现提示或者红色标题等」。所以不是只在开跑前看一次，而是
        开跑前、每投 N 条、收工各看一拍，逐条落 `data/ui/unread_trace.jsonl`。

        三条纪律：
        · **只读，不点会话**（SPEC 10.2）——点开会不可逆地清空未读；
        · 读不到 = None，**不当 0**，也不因此拦流程；
        · 默认只提示不擅自停：要不要停由 `reply.pause_apply_on_unread` 决定。

        2026-12-05 追加：走 `unread.note_state`，也就是每一拍都和**上一次**的
        读数比（上一次可能是上一轮投递留下的，也可能是「看新回复」那一拍留下的）。
        单看"现在 3 条"说不了是不是刚来的，两次一减才知道。
        """
        try:
            from agents.reply import unread as _unread
            st = await _unread.note_state(self.cdp, where)
        except Exception as e:  # noqa: BLE001
            logger.info("未读角标读不到（%s），这一拍跳过", type(e).__name__)
            return None

        d = st.get("delta") or {}
        # `note_state` 已经把读数写进 data/ui/unread.json（页面读那份），这里不再重复写。

        cur, prev = st.get("count"), self.unread
        if st.get("kind") == "dot-only":
            logger.warning("「消息」只有红点、读不到条数，按 1 条算（%s）", where)
        rose = bool(d.get("new")) or bool(cur and (prev is None or cur > prev))
        if rose:
            al = _unread.alert(prev, cur, where)
            pause = self._unread_cfg()["pause"]
            logger.warning("%s（%s，和上一次比：%s）%s", al["msg"], where,
                           d.get("state") or "—",
                           "；按配置先回消息，投完这一条就停" if pause else "；本轮继续")
            if pause:
                self.paused = True
        else:
            logger.info("「消息」%s（%s）：%s", cur, where, d.get("msg") or "无变化")
        self.unread = cur
        return st

    def pause_requested(self) -> bool:
        """只读地看一眼"该不该停"，随时可问，无副作用。

        跟 `_should_pause` 的分工：
          - `_should_pause` 是**消费**信号：置 self.paused、打日志，
            只能在"这条记录已落盘"的安全点调（见它自己的注释）。
          - 这个只是**看**：LLM 读流时一秒问五次，不能每次都置状态打日志。
        """
        if self.paused:
            return True
        return bool(self.pause_file and self.pause_file.exists())

    def _should_pause(self) -> bool:
        """消费一次暂停信号。只能在安全点调用。

        安全点的定义：这一条的记录已经写进 jsonl。绝不能在"已经点了立即沟通、
        但还没落盘"的中间态停——那种情况这条既投出去了又没记账，下一轮还会
        再投一次，用户看到的就是"同一个人给我发了两次招呼"。
        """
        if self.paused:
            return True
        if self.pause_file and self.pause_file.exists():
            self.paused = True
            logger.info("收到暂停信号，已落盘 %d 条，本轮在此停下", len(self.results))
            return True
        return False

    def _load_seen(self) -> None:
        """从历史记录恢复「已处理过哪些岗位」，避免重跑时把同一岗再投一次。"""
        d = self._report_dir()
        if not d.exists():
            return
        cut72 = datetime.now() - timedelta(hours=72)
        for f in sorted(d.glob("*.jsonl")):
            try:
                lines = f.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                jid = str(r["jobid"]) if r.get("jobid") else ""
                lk = _legacy_key(r.get("title", ""), r.get("company", ""))
                if jid:
                    self.judged.add(jid)
                self.judged_legacy.add(lk)
                # 空跑只是预览，不占「投递」位，之后仍可真投；
                # 但它确实已经判过、也已经进了样本，采样时不能再判一遍。
                if r.get("dry"):
                    continue
                if jid:
                    self.seen.add(jid)
                self.seen_legacy.add(lk)
                # 公司级窗口只认**真的发出去了**的记录。
                # 非空跑 ≠ 投成功：判定 apply 但点击失败、弹窗没消失、限额打断，
                # 都会留下 greeted=False 的记录（73 条非空跑里只有 24 条真发出去）。
                # 风控看的是"这家公司的 HR 到底有没有收到招呼"，所以只数 greeted。
                _t = dedupe._as_dt(r.get("time"))
                if _t and _t >= cut72 and r.get("greeted"):
                    self.hist_records.append(r)
        logger.info("历史投过 %d 个岗位，判过 %d 个（含空跑）",
                    len(self.seen) + len(self.seen_legacy), len(self.judged))
        # 快照：后面 self.seen 会随本轮处理增长，混在一起就把"本轮新看的"
        # 也算成"历史投过的"，重复率虚高。
        self.hist_seen = set(self.seen)
        self.hist_legacy = set(self.seen_legacy)
        self.hist_judged = set(self.judged) | set(self.judged_legacy)

    # ---------------------------------------------------------- 曝光台账
    def _note_exposed(self, card: dict, jobid: str, lkey: str) -> str:
        """登记一张曝光卡，返回它的类别（首次出现时判定，之后不再改）。"""
        ek = jobid or ("L:" + lkey)
        old = self.exposed.get(ek)
        if old:
            return old["kind"]
        if card.get("applied"):
            kind = "boss_applied"      # BOSS 自己标的「已沟通」，最硬
        elif jobid and jobid in self.acted_keys:
            kind = "dup_session"       # 本轮已看过，滚动后又翻回来
        elif lkey in self.acted_keys:
            kind = "dup_session"
        elif ((jobid and (jobid in self.hist_seen or jobid in self.hist_judged))
              or lkey in self.hist_legacy or lkey in self.hist_judged):
            # 投过的和判过的（含空跑）都算历史重复：对用户来说一样是「白翻一张」
            kind = "dup_history"
        else:
            kind = "new"
        self.exposed[ek] = {"jobid": jobid, "kind": kind,
                            "title": card.get("title", ""),
                            "company": card.get("company", "")}
        return kind

    def _note_pool(self, city: str, kw: str, exposed: int, new: int) -> None:
        """一个「城市 × 关键词」跑完了，记进池子台账。

        台账的意思是**给池子打时间标签**：这轮翻了几张、其中几张是新岗位、
        连续几轮没出新的。捞干的池子会被记一条冷却，到期前不再捞
        （见 `src/pools.py` 的说明：岗位会刷新，所以只按时间看，不按历史下结论）。
        """
        try:
            e = pools.record(city, kw, exposed=exposed, new=new)
        except Exception as ex:  # noqa: BLE001
            # 台账写不进去不该让整轮投递挂掉——它只是记账，不是判据
            logger.warning("池子台账写入失败（%s），本轮继续", type(ex).__name__)
            return
        ratio = e.get("last_new_ratio")
        tail = f"{ratio * 100:.0f}%" if ratio is not None else "—"
        logger.info("池子「%s × %s」：翻 %d 张、新 %d 张（新增率 %s），"
                    "连续 %d 轮没出新的%s",
                    city or "当前", kw, exposed, new, tail,
                    e.get("dry_streak") or 0,
                    f"；{e['cooldown_reason']}，冷却至 "
                    f"{str(e.get('cooldown_until'))[5:16].replace('T', ' ')}"
                    if e.get("cooled") else "")

    def _exposure_counts(self) -> tuple[int, int]:
        """(曝光张数, 其中新岗位张数)。池子台账每跑完一个「城市×词」就取一次差。"""
        total = len(self.exposed)
        new = sum(1 for v in self.exposed.values() if v["kind"] == "new")
        return total, new

    def exposure_stats(self) -> dict:
        """曝光构成：多少张是新的，多少张是重复的。"""
        cnt = {"new": 0, "boss_applied": 0, "dup_history": 0, "dup_session": 0}
        for v in self.exposed.values():
            cnt[v["kind"]] = cnt.get(v["kind"], 0) + 1
        total = sum(cnt.values())
        dup = total - cnt["new"]
        return {
            "time": datetime.now().isoformat(),
            "dataset": self.dataset,
            "apply": self.apply,
            "exposed": total,
            "new": cnt["new"],
            "boss_applied": cnt["boss_applied"],
            "dup_history": cnt["dup_history"],
            "dup_session": cnt["dup_session"],
            "dup": dup,
            "dup_rate": round(dup / total, 4) if total else None,
            "processed": len(self.results),
            "greeted": sum(1 for r in self.results if r.get("greeted")),
            "per_new": round(total / cnt["new"], 2) if cnt["new"] else None,
        }

    def save_stats(self) -> dict:
        """落一份漏斗数据，便于跨轮累计（不进 *.jsonl，避免被当成投递记录）。"""
        st = self.exposure_stats()
        if not st["exposed"]:
            return st
        d = self._report_dir() / "funnel"
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"{datetime.now():%Y%m%d_%H%M%S}_{self.dataset}.json"
        out.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        st["file"] = str(out)
        return st

    # ---------------------------------------------------------- 启动
    async def start(self) -> None:
        self._load_seen()
        # 上一轮留下的停因要清掉，否则这一次跑满了页面还显示"上次为什么停"
        try:
            STOP_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        if not port_alive(self.cdp_port):
            raise RuntimeError(
                f"Chrome 调试端口 {self.cdp_port} 没开。"
                "双击 start.command 会连浏览器一起拉起。")
        # 只连职位**列表**页（SPEC 44.8 / 52.2）：默认 prefer="zhipin" 是泛匹配，
        # 消息页、职位详情页都含 zhipin——连错了之后那一步"点顶部职位导航"必然点空，
        # 表现为白等 16 秒才报"没有列表卡"（12-09 凌晨三次启动失败）。
        # 确实没有列表页时才退回 zhipin，绝不直接取 pages[0]（那可能是求职台）。
        try:
            _urls = [p.get("url") or "" for p in list_pages(self.cdp_port)
                     if p.get("type") == "page"]
        except Exception:  # noqa: BLE001 —— 读不到列表就让 connect 自己抛
            _urls = []
        _prefer = "/web/geek/jobs" if any("/web/geek/jobs" in u for u in _urls) else "zhipin"
        self.cdp = await Cdp(self.cdp_port).connect(prefer=_prefer)

        st = await self.cdp.eval(JS_STATE)
        if "login" in st["url"] or "passport" in st["url"] or st["need_login"]:
            raise RuntimeError("登录态失效，请先在 Chrome 里登录 BOSS")

        # 不 goto、不刷新：页面不对只点顶部「职位」导航（前端路由）
        # 判定用 `_is_list` 而不是子串：`/web/geek/job_detail/` 含 `/web/geek/job`
        # 前缀，子串判定会把详情页当成列表页，于是跳过导航再去白等 16 秒
        # （同样症状的另一半，2026-12-09 实现时发现，见 SPEC 52.2）。
        if not _is_list(st["url"]):
            logger.info("页面停在 %s，点顶部「职位」导航切回列表", st["url"][-30:])
            nav = await self.cdp.eval(JS_NAV_JOBS)
            # 「点了但没点上」必须当场说出来（SPEC 52.2）。`no-nav` 以前没人接，
            # 于是错误信息指向"列表没渲染"，真正原因（页面不在 BOSS 列表页）
            # 一个字都没有——每次误导一轮排查。
            if nav != "clicked":
                raise RuntimeError(
                    f"页面停在 {st['url'][-40:]}，找不到顶部「职位」导航"
                    f"（返回 {nav!r}）。请在浏览器里手动点回职位列表再跑。")
            await asyncio.sleep(random.uniform(2.0, 3.0))

        # 搜索模式下不碰期望岗位标签：搜索会自己把关键词打进搜索框，
        # 而标签是推荐流的入口，点它等于把刚搜的结果丢掉。
        # 只有没启用搜索（回退旧行为）时才靠标签定向。
        plan = searchplan.plan()
        if plan.get("enabled") and plan.get("keyword"):
            logger.info("走搜索模式，跳过标签切换")
        else:
            await self.ensure_tab()

        # 列表是懒渲染的，给它时间；等不到就报错，不刷页面
        for _ in range(8):
            st = await self.cdp.eval(JS_STATE)
            if st["cards"] > 0 and "/web/geek/job" in st["url"]:
                logger.info("列表就绪：%d 张卡", st["cards"])
                # 上次若残留下投递弹窗，遮罩会吃掉所有点击，先关掉
                if await self.dismiss_greet_dialog(wait=0):
                    logger.info("已清理残留的投递弹窗")
                if await self.dismiss_feedback_dialog():
                    logger.info("已清理残留的搜索满意度弹窗")
                # 不认识的全屏遮罩（如 upload-resume-dialog）也在这里兜一次：
                # 上一轮如果被它挡住收工，遮罩会留到这一次（SPEC §61.5 检测点 1）
                await self.dismiss_mask()
                return
            await asyncio.sleep(2)
        raise RuntimeError(
            f"页面在 {st['url'][-40:]}，等了 16 秒没有列表卡。"
            "请在 Chrome 里手动点回「职位」列表再跑。")

    # ---------------------------------------------------------- 搜索
    async def _close_popup(self) -> None:
        """关掉可能挡住的浮层。用 Escape 而不是点空白：空白处可能落着卡片。"""
        assert self.cdp
        try:
            await self.cdp.send("Input.dispatchKeyEvent",
                                {"type": "keyDown", "key": "Escape",
                                 "windowsVirtualKeyCode": 27})
            await self.cdp.send("Input.dispatchKeyEvent",
                                {"type": "keyUp", "key": "Escape",
                                 "windowsVirtualKeyCode": 27})
        except Exception:  # noqa: BLE001
            await self.cdp.eval("document.body.click(); 1")
        await asyncio.sleep(0.4)

    async def _type_and_submit(self, keyword: str) -> bool:
        """写搜索词 + 点搜索按钮。不切城市、不核对结果。

        单独抽出来，是为了「被遮罩挡住 → 关掉 → 原样重试一次」能复用同一段
        动作（SPEC §61.6）。两份拷贝迟早会改歪一份：重试那份少写一个 select()，
        就会拼成「AI产品经理AI解决方案专家」还不报错。
        """
        assert self.cdp
        inp = await self.cdp.eval(JS_SEARCH_INPUT)
        if not inp:
            logger.warning("搜索框不在页面上，改用当前列表")
            return False

        await self.cdp.human_move(inp["x"], inp["y"])
        await asyncio.sleep(0.1)
        await self.cdp.click(inp["x"], inp["y"])
        # 先全选：连着搜第二个城市时，旧词不清掉会拼成「AI产品经理AI产品经理」
        await self.cdp.eval(
            "(() => {const i = document.querySelector('.search-input-box input.input');"
            " if (i) { i.focus(); i.select(); } return 1;})()")

        typed = False
        try:
            # 走真实键盘输入路径，比直接赋 value 更接近用户行为
            await self.cdp.send("Input.insertText", {"text": keyword})
            await asyncio.sleep(0.35)
            cur = await self.cdp.eval(
                "(() => {const i = document.querySelector("
                "'.search-input-box input.input'); return i ? i.value : '';})()")
            typed = (cur or "").strip() == keyword
        except Exception as e:  # noqa: BLE001
            logger.warning("键盘输入失败（%s），改用赋值", type(e).__name__)

        if not typed:
            got = await self.cdp.eval(
                JS_SEARCH_SET % json.dumps(keyword, ensure_ascii=False))
            if (got or "").strip() != keyword:
                logger.warning("搜索框写不进「%s」（当前值 %r）", keyword, got)
                return False
            await asyncio.sleep(0.35)

        btn = await self.cdp.eval(JS_SEARCH_BTN)
        if not btn or "搜索" not in (btn.get("text") or ""):
            logger.warning("找不到搜索按钮（拿到 %s）", btn)
            return False
        await self.cdp.human_move(btn["x"], btn["y"])
        await asyncio.sleep(random.uniform(0.10, 0.20))
        await self.cdp.click(btn["x"], btn["y"])
        await asyncio.sleep(random.uniform(3.0, 4.5))
        return True

    async def goto_search(self, city: str, keyword: str) -> bool:
        """切城市 → 填关键词 → 提交，并核对结果集真的换了。

        为什么必须核对：上一轮就吃过这个亏——日志写「切换标签 → AI产品经理(城市2)」，
        实际页面还在推荐流，URL 干干净净。点击动作"看起来成功"和"真生效"是两件事，
        所以这里查三样：URL 带上了关键词、城市对得上、列表有卡。

        导航一律走界面：点城市控件、点搜索按钮。不拼 URL 直接跳转——
        拼出来的页面看起来一样，但走了非用户路径，容易触发风控，
        而且会丢掉页面上的筛选状态。
        """
        assert self.cdp

        # ---- 城市 ----
        if city:
            ctrl = await self.cdp.eval(JS_CITY_CTRL)
            if not ctrl:
                logger.warning("页面上找不到城市控件，按当前城市搜索")
            elif city in (ctrl.get("cur") or ""):
                logger.info("城市已是「%s」，不重复切换", city)
            else:
                await self.cdp.human_move(ctrl["x"], ctrl["y"])
                await asyncio.sleep(random.uniform(0.10, 0.25))
                await self.cdp.click(ctrl["x"], ctrl["y"])
                await asyncio.sleep(random.uniform(1.0, 1.6))

                pos = await self.cdp.eval(
                    JS_CITY_PICK % json.dumps(city, ensure_ascii=False))
                if not pos or "miss" in pos:
                    logger.warning("城市弹窗里没有「%s」（可见：%s）",
                                   city, (pos or {}).get("have"))
                    await self._close_popup()
                    return False

                await self.cdp.human_move(pos["x"], pos["y"])
                await asyncio.sleep(random.uniform(0.10, 0.20))
                await self.cdp.click(pos["x"], pos["y"])
                # 切城市会整屏重拉，给足时间；等太短会读到上一城的旧卡
                await asyncio.sleep(random.uniform(2.6, 3.8))

        # ---- 关键词 ----
        # 写词 + 点按钮抽到 `_type_and_submit`：被遮罩挡住后要能原样重试一次
        # （SPEC §61.6），不能复制一份「改一半」的第二段。
        if keyword and not await self._type_and_submit(keyword):
            return False

        # ---- 核对 ----
        url = await self.cdp.eval("decodeURIComponent(location.href)") or ""
        if keyword and not _search_ok(keyword, url):
            # 先分清「没提交成功」和「被遮罩挡了」（SPEC §61.6）。
            # 11:30 那次就是被 upload-resume 挡着：词写进框了（input.value 已经是
            # 新词），点搜索打在遮罩上，URL 一直是上一个词，日志报「没搜成」——
            # 用户照着去改搜索词，而词根本没问题。
            if await self.dismiss_mask() > 0 and await self._type_and_submit(keyword):
                url = await self.cdp.eval("decodeURIComponent(location.href)") or ""
                if _search_ok(keyword, url):
                    logger.info("被遮罩挡住，关掉后搜索已生效（关键词=%s）", keyword)
                else:
                    logger.warning("被遮罩挡住，关掉重试仍未生效（要搜「%s」，"
                                   "URL 是 query=%r）", keyword, _query_of(url) or "(空)")
                    return False
            else:
                logger.warning("点了搜索但 URL 里的关键词对不上（要搜「%s」，URL 是 query=%r），"
                               "没提交成功", keyword, _query_of(url) or "(空)")
                return False

        for _ in range(6):
            cards = await self.list_cards()
            if cards:
                # 搜索完 BOSS 常弹「对搜索结果是否满意?」，遮罩会吃掉后续点击。
                # 在这里先清一次，不要等第一张卡点不动才发现。
                if await self.dismiss_feedback_dialog():
                    logger.info("已关闭「搜索结果满意度」弹窗")
                # 换了词但列表一模一样 = 页面根本没刷新。
                # URL 对了还不够：BOSS 的搜索是前端路由，同一批卡可能原地不动。
                # 只在「关键词变了」时比——重复搜同一个词，结果一样是正常的。
                ids = {_card_key(c) for c in cards if _card_key(c)}
                prev = self._last_search or {}
                if (keyword and prev.get("keyword")
                        and prev["keyword"] != keyword
                        and ids and ids == (prev.get("ids") or set())):
                    logger.warning("换了词「%s」→「%s」但列表没刷新（%d 张卡完全相同），"
                                   "判定未生效", prev["keyword"], keyword, len(ids))
                    return False
                self._last_search = {"keyword": keyword, "ids": ids}
                logger.info("搜索就绪：城市=%s 关键词=%s | %d 张卡 | %s",
                            city or "当前", keyword or "-", len(cards), url[-70:])
                return True
            await asyncio.sleep(1.5)

        logger.warning("搜索后列表一直是空的：%s", url[-80:])
        return False

    async def apply_filters(self, pairs: list[dict]) -> list[dict]:
        """按计划逐个点筛选项，并核对 URL 参数真的变了。

        只看「点到了」不算数：这些下拉里都有「不限」，点错了等于把条件清空；
        点对了才会在 URL 上多出一个参数（jobType / degree / experience / salary…）。
        用 URL 变化当证据，是因为它是页面自己写的，比我们的判断可信。
        """
        assert self.cdp
        applied: list[dict] = []
        for p in pairs or []:
            group, item = p.get("group"), p.get("item")
            if not group or not item:
                continue

            before = await self.cdp.eval("location.search") or ""
            pos = await self.cdp.eval(
                JS_FILTER_OPEN % json.dumps(group, ensure_ascii=False))
            if not pos:
                logger.warning("筛选条上没有「%s」，跳过", group)
                continue

            await self.cdp.human_move(pos["x"], pos["y"])
            await asyncio.sleep(random.uniform(0.10, 0.20))
            await self.cdp.click(pos["x"], pos["y"])
            await asyncio.sleep(random.uniform(0.7, 1.1))

            pick = await self.cdp.eval(
                JS_FILTER_PICK % json.dumps(item, ensure_ascii=False))
            if not pick or "miss" in pick:
                logger.warning("「%s」里没有选项「%s」（现有：%s）",
                               group, item, (pick or {}).get("have"))
                await self._close_popup()
                continue

            await self.cdp.human_move(pick["x"], pick["y"])
            await asyncio.sleep(random.uniform(0.10, 0.20))
            await self.cdp.click(pick["x"], pick["y"])
            await asyncio.sleep(random.uniform(2.2, 3.2))

            after = await self.cdp.eval("location.search") or ""
            if after == before:
                logger.warning("点了「%s = %s」但 URL 没变化，可能没生效", group, item)
            else:
                logger.info("筛选生效：%s = %s", group, item)
                applied.append({"group": group, "item": item})
        return applied

    # ---------------------------------------------------------- 标签
    async def ensure_tab(self) -> str | None:
        """确保页面停在最匹配的期望岗位标签下。已经是目标就绝不重复点击。"""
        assert self.cdp
        tabs: list[dict] = []
        for _ in range(5):
            tabs = await self.cdp.eval(JS_TABS) or []
            if tabs:
                break
            await asyncio.sleep(1.5)
        if not tabs:
            logger.info("页面上没有期望岗位标签，保持当前列表")
            return None

        idx, score, why = _pick_tab(
            tabs, config_loader.profile().get("target_roles", []))
        chosen = tabs[idx]
        if score < 0.55:
            logger.warning("没有足够匹配的标签（最高 %.2f：%s），保持当前",
                           score, chosen["text"])
            return None
        if chosen["active"]:
            logger.info("当前标签已是「%s」，不重复点击", chosen["text"])
            return chosen["text"]

        logger.info("切换标签 →「%s」（%s，得分 %.2f）", chosen["text"], why, score)
        await self.cdp.micro_scroll(60, 120)
        await self.cdp.click(chosen["x"], chosen["y"])
        await asyncio.sleep(random.uniform(2.5, 4.0))
        return chosen["text"]

    # ---------------------------------------------------------- 读
    async def list_cards(self) -> list[dict]:
        assert self.cdp
        return await self.cdp.eval(JS_CARDS) or []

    async def check_risk(self) -> str:
        assert self.cdp
        hits = await self.cdp.eval(JS_RISK) or []
        if hits:
            self.risk_hit = hits[0]
            logger.warning("检测到风控信号「%s」，停止本轮", hits[0])
            _write_stop("risk", hits[0])
        return self.risk_hit

    async def check_limit(self) -> str:
        """平台每日沟通额度是否已满。

        为什么要单独认这件事：额度满了以后每次点「立即沟通」都点不动，
        一条条试只会白等，而且最后那句"点了没反应"会被当成程序坏了。
        认出来就整轮收工，并把原因落到 stop_reason.json，让页面说人话。
        """
        assert self.cdp
        if self.limit_hit:
            return self.limit_hit
        hits = await self.cdp.eval(JS_LIMIT) or []
        if hits:
            self.limit_hit = hits[0]
            logger.warning("平台提示「%s」——今天的沟通额度用完了，本轮结束"
                           "（不是出错，明天照常）", hits[0])
            _write_stop("platform_limit", hits[0])
        return self.limit_hit

    async def open_card(self, card: dict) -> dict | None:
        """点开指定卡，返回详情。按 jobid 定位，点后核对标题，不一致就放弃。"""
        assert self.cdp
        title = card["title"]
        for attempt in (1, 2):
            args = (json.dumps(card.get("jobid", "")), json.dumps(title))
            where = await self.cdp.eval(JS_LOCATE_CARD % args)
            if not where:
                n = len(await self.list_cards())
                logger.warning("列表里找不到「%s」（共 %d 张卡，页面 %s）",
                               title[:16], n, (await self.cdp.url)[-30:])
                return None

            # 鼠标沿弧线、变速移到卡片上，再触发点击
            await self.cdp.human_move(where["x"], where["y"])
            await asyncio.sleep(random.uniform(0.05, 0.2))
            pos = await self.cdp.eval(JS_CLICK_CARD % args)
            if not pos:
                return None

            await asyncio.sleep(random.uniform(1.2, 2.2))

            d = await self.cdp.eval(JS_DETAIL)
            want = card.get("jobid") or ""
            got = d.get("jobid") or ""
            # jobid 双方都有就以它为准（列表里有多条同名岗位，标题不足以区分）
            ok = (want == got) if (want and got) else _title_match(title, d.get("title", ""))
            if ok:
                d["body"] = _clean_body(d.get("body", ""))
                d["title"] = d.get("title") or title
                d["company"] = card.get("company", "")
                return d

            logger.warning("详情不符（期望 %s/%s 实际 %s/%s），%s",
                           title[:12], want[:8], (d.get("title") or "")[:12], got[:8],
                           "重点一次" if attempt == 1 else "放弃该卡")
            if "/web/geek/job" not in d.get("url", ""):
                # 被踢去聊天页了，后面几张卡肯定也点不到
                return None
            await asyncio.sleep(random.uniform(1.0, 1.8))
        return None

    async def dismiss_feedback_dialog(self) -> bool:
        """关掉「对搜索结果是否满意?」弹窗，返回是否出现过。

        这个弹窗和「已向BOSS发送消息」不是一套结构：它没有固定按钮，
        只有右上角一个 ×，还带全屏遮罩——一旦出现，后面每张卡的点击都会
        打在遮罩上，但**不会报错**，只会表现为"点开了但没反应/超时"。
        2026-12-08 用户截图报的就是它。

        关不掉时退到 Escape：点空白处可能落在卡片上，把卡片点开反而更乱。
        """
        assert self.cdp
        dlg = await self.cdp.eval(JS_FEEDBACK_DIALOG)
        if not dlg:
            return False

        pos = dlg.get("close") or dlg.get("corner")
        if not pos:
            logger.warning("出现了「搜索结果满意度」弹窗，但找不到关闭键（文本：%s）",
                           dlg.get("text", ""))
            await self._close_popup()
            _note_popup("search")
            return True
        if not dlg.get("close"):
            # 认不出关闭键就用位置兜底：× 一定在弹窗右上角。
            logger.info("满意度弹窗没识别出关闭键，点右上角兜底（%s）",
                        dlg.get("text", ""))

        await self.cdp.human_move(pos["x"], pos["y"])
        await asyncio.sleep(random.uniform(0.08, 0.18))
        await self.cdp.click(pos["x"], pos["y"])
        await asyncio.sleep(random.uniform(0.5, 0.8))
        if await self.cdp.eval(JS_FEEDBACK_DIALOG):
            logger.warning("点了 × 但满意度弹窗还在，用 Escape 兜底")
            await self._close_popup()
        _note_popup("search")
        return True

    async def dismiss_mask(self, allow: tuple[str, ...] = ()) -> int:
        """探测并关掉挡住点击的遮罩，返回**这一轮关掉了几个**。

        和 `dismiss_feedback_dialog` / `dismiss_greet_dialog` 的分工（SPEC §61.4）：
        那两个**按文案**认特定弹窗，只管自己认识的那一个；这个方法**按形状**认
        所有全屏遮罩，是「兜住不认识的弹窗」的最后一道。

        分类处置，不是见着就关：
        - `city-select` 是我们自己打开的正常交互，默认**跳过**，
          除非调用方显式 `allow=("city",)`；
        - 其余（含未知）一律点 × 关掉——留着只会让后面所有点击静默失效。

        关没关掉要**复测**，不能假定点过就没了。三次都关不掉就告警并记
        `self.mask_blocked`，让收尾能把停因写成 `blocked` 而不是 `no_progress`。
        """
        assert self.cdp
        self.mask_blocked = ""
        masks = await self.cdp.eval(JS_MASK) or []
        # 防御：eval 可能因为页面跳转、注入失败返回字符串/None。
        # 不为一个探测把整轮打断——拿不到形状就当「没有遮罩」，让后面的
        # 点击自己去失败（那会在别的日志里暴露）。
        if not isinstance(masks, list):
            return 0
        closed = 0
        for m in masks:
            cls = m.get("cls") or ""
            kind = _mask_kind(cls)
            # 切城市的弹窗关掉等于自残：后面「城市弹窗里没有城市1（可见：[]）」
            # 就是这么来的（SPEC §61.4）
            if kind == "city-select" and "city" not in allow:
                continue

            _note_popup(kind)
            pos = m.get("close")
            if pos:
                await self.cdp.human_move(pos["x"], pos["y"])
                await asyncio.sleep(random.uniform(0.08, 0.18))
                await self.cdp.click(pos["x"], pos["y"])
            else:
                logger.info("「%s」遮罩没有关闭键（文本：%s），退到 Escape",
                            kind, m.get("text", ""))
                await self._close_popup()
            await asyncio.sleep(random.uniform(0.5, 0.8))

            if any(_mask_kind(x.get("cls") or "") == kind
                   for x in (await self.cdp.eval(JS_MASK) or [])):
                await self._close_popup()
                await asyncio.sleep(0.4)
                if any(_mask_kind(x.get("cls") or "") == kind
                       for x in (await self.cdp.eval(JS_MASK) or [])):
                    self.mask_blocked = kind
                    # 每张卡都会探一次，同一个遮罩关不掉只告警一次（不节流会刷屏）
                    if kind not in self._mask_warned:
                        self._mask_warned.add(kind)
                        logger.warning("「%s」遮罩关不掉（已试 × 和 Escape），"
                                       "后续点击可能失效", kind)
                    continue

            closed += 1
            self.mask_closed += 1
            logger.info("已关闭「%s」遮罩（%s）", kind, (m.get("text") or "")[:20])
        return closed

    async def dismiss_greet_dialog(self, wait: float = 0.0) -> bool:
        """处理后「已向BOSS发送消息」弹窗：点「留在此页」继续留在列表。

        这个弹窗带全屏遮罩，不关掉后面所有点击都会打在遮罩上。
        返回是否出现过弹窗。
        """
        assert self.cdp
        dlg = None
        rounds = int(max(wait, 0) / 0.8) + 1
        for _ in range(rounds):
            dlg = await self.cdp.eval(JS_GREET_DIALOG)
            if dlg:
                break
            if wait <= 0:
                break
            await asyncio.sleep(0.8)
        if not dlg:
            return False

        stay = dlg.get("stay")
        if not stay:
            logger.warning("投递弹窗出现了，但找不到「留在此页」按钮")
            _note_popup("greet")
            return True
        await self.cdp.click(stay["x"], stay["y"])
        await asyncio.sleep(random.uniform(0.5, 0.9))
        if not await self.cdp.eval(JS_GREET_DIALOG):
            logger.info("已点「留在此页」，弹窗关闭，留在列表页")
        else:
            logger.warning("点了「留在此页」但弹窗仍在，后续可能点不动")
        _note_popup("greet")
        return True

    async def greet(self) -> bool:
        """点「立即沟通」。只有确认发出去了才返回 True。"""
        assert self.cdp
        pos = await self.cdp.eval(JS_GREET_BTN)
        if not pos:
            logger.warning("详情页没找到「立即沟通」按钮")
            return False

        text = pos.get("text", "")
        if "立即沟通" not in text:
            # 「继续沟通」= 之前已经投过，再点只是打开会话，不能算新投递
            logger.warning("按钮是「%s」而不是「立即沟通」，视为已沟通过，不计入投递",
                           text[:12])
            return False

        await self.cdp.micro_scroll()
        await self.cdp.click(pos["x"], pos["y"])

        # 投递成功会弹「已向BOSS发送消息」——这既是成功的硬证据，
        # 也必须点「留在此页」关掉，否则遮罩会挡住后续所有点击。
        if await self.dismiss_greet_dialog(wait=6.0):
            return True

        # 额度用完时弹的是另一句话（不是"已向BOSS发送"），会掉到这里。
        # 先认一下，别把它记成"点了没反应"。
        if await self.check_limit():
            return False

        await asyncio.sleep(random.uniform(1.0, 2.0))

        after = await self.cdp.url
        if "/web/geek/chat" in after:
            logger.info("已跳到聊天页，招呼确认发出")
            return True

        # 有的岗位不跳页，右侧直接弹聊天面板
        opened = await self.cdp.eval(
            "(() => !!document.querySelector('.chat-editor, .chat-input-area, "
            ".chat-conversation, .dialog-container textarea'))()")
        if opened:
            logger.info("聊天面板已弹出，招呼确认发出")
            return True

        # 最常见的真实情况：不跳页，只把按钮置灰（已沟通），这是最可靠的信号
        state = await self.cdp.eval(
            "(() => {const b = document.querySelector('a.op-btn-chat');"
            "return b ? {cls: (b.className||''), t: (b.innerText||'').trim()} : null;})()")
        if state:
            cls = state.get("cls") or ""
            t = (state.get("t") or "").strip()
            if "is-disabled" in cls or "继续沟通" in t:
                logger.info("按钮已变为「%s」（%s），招呼确认发出",
                            t or "不可点", "置灰" if "is-disabled" in cls else "已沟通")
                return True

        logger.warning("点了「立即沟通」但没看到跳转/聊天面板/置灰（%s），请人工确认",
                       after[-24:])
        return False

    # ---------------------------------------------------------- 主循环
    def _report_dir(self) -> Path:
        """报告目录：实例没指定就用生产路径（SPEC §59.5）。

        测试里给 `runner.report_dir` 赋 tmp 目录即可完全隔离，
        不用再去改模块级变量（改了还要记得还原，漏一处就污染生产数据）。
        """
        return self.report_dir or REPORT_DIR

    def _save(self, rec: dict) -> None:
        d = self._report_dir()
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"visual_{datetime.now():%Y%m%d}.jsonl"
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()

    async def run(self, limit: int) -> list[dict]:
        await self.start()

        # 未读门（SPEC 10.1）：开跑前读一次角标，**只读不点**。
        # 硬约束见 SPEC 10.2——点开会话会不可逆地清空未读，所以这里绝不点。
        # 有未读只提示、不阻断：这一刀还不发消息（S3 才发），拦着没意义。
        # 2026-12-05 用户追加：每一次投递任务都得观察「消息」有没有冒提示，
        # 所以这里只是第一拍，后面每投 N 条还会看（见 _run_list）。
        st = await self.observe_unread("开跑前")
        if st is None:
            self.unread = None
            _write_unread(None)
            logger.info("未读角标读不到，这道门本轮跳过")
        elif self.unread:
            logger.warning("有 %d 个未读会话，建议先回复再投（不影响本轮继续）",
                           self.unread)
        else:
            logger.info("未读 0，可以放心投")

        plan = searchplan.plan()
        cities = [c for c in (plan.get("cities") or []) if c] or [""]
        use_search = bool(plan.get("enabled") and plan.get("keyword"))

        if use_search:
            logger.info("本轮搜索计划：%s", searchplan.brief())
        else:
            logger.info("未启用搜索，按页面当前列表投递")

        # 2026-12-06 用户口径（SPEC 20）：一直循环投，累计投成功 N 个才停。
        # 每个方向一轮投成功 per_position 个就换下一个方向；
        # 所有方向走完一轮**不停**，回到第一个方向继续下一轮。
        # 循环回来不会重复投——BOSS 上投过的会写「继续沟通」，卡片也有 applied。
        if use_search:
            groups: list[dict | None] = [g for g in searchplan.plan_all() if g]
            logger.info("搜索计划：%s", schedule.brief(groups))
        else:
            groups = [None]
        target = max(1, int(limit))
        per_round = self.per_position
        proxy = not self.apply
        if proxy:
            logger.warning("空跑：拿不到真实投递成功信号，按「判为可投」当成功数代理，"
                           "日志里的成功数不是真投递数")
        logger.info("投递目标：累计投成功 %d 个才停；每个方向一轮 %d 个；"
                    "共 %d 个方向，循环推进", target, per_round, len(groups))

        # 全部池子都在冷却时这一轮必然空转。直接说清楚，而不是让程序翻 0 张卡
        # 然后报「整轮没投成」——那看起来像坏了，其实是在等岗位刷新。
        if use_search:
            # 开跑前先把旧冷却按当前配置重算一遍：用户 12-09 把冷却从 72 改成 24，
            # 台账里那些按 72 写下的到期时间必须立刻回挪，否则配置改了等于没改。
            migrated = pools.migrate()
            if migrated:
                logger.info("冷却口径已迁移：%d 个池子的到期时间按当前配置重算", migrated)
            pairs = [(c, (g or {}).get("keyword") or plan.get("keyword") or "")
                     for g in groups
                     for c in ((g or {}).get("cities") or cities or [""])]
            all_cool, until = pools.all_cooling(pairs)
            if all_cool:
                logger.warning("所有 %d 个池子都在冷却（最早 %s 解冻），本轮不搜。"
                               "岗位会刷新，到期后再跑；要立刻重搜某个池子，"
                               "删掉 data/ui/pools.json 里对应条目即可",
                               len(pairs), until)
                return self.results

        rounds = 0
        while self._total_success() < target:
            if self._should_pause() or self.risk_hit or self.limit_hit:
                break
            rounds += 1
            before_round = self._total_success()
            logger.info("── 第 %d 轮开始（累计 %d/%d）", rounds, before_round, target)

            for idx, group in enumerate(groups, 1):
                if self._should_pause() or self.risk_hit or self.limit_hit:
                    break
                if self._total_success() >= target:
                    break
                # 一张卡可能配多个词（一词一组）。计数键用 `label`（`高级管理岗·AI产品总监`）
                # 让两组各记各的；`position` 仍是方向名，跨方向去重和职能闸认它，
                # 否则同一张卡的两个词搜到同一个岗位会被误判成"跨方向重复"。
                position = ((group or {}).get("position")
                            or (group or {}).get("keyword") or "")
                name = ((group or {}).get("label") or position
                        or plan.get("keyword") or "当前列表")
                st = self._gs(name)
                # 「每个方向每轮 N 个」是**方向**的预算，不是词的。一张卡配了 3 个词
                # 就是 3 组，若每组都拿满 N，这个方向的配额会翻 3 倍，把后面
                # 的方向挤掉。按词均分，余数给第一组，合计仍是 N（SPEC §71）。
                words = max(1, int((group or {}).get("card_words") or 1))
                quota = _group_quota(per_round, group)
                st["target"] = quota
                st["round_success"] = 0
                st["cards"] = 0          # 每轮重新给翻卡/判定预算，不让上一轮的上限卡死
                st["judged"] = 0
                city_list = [c for c in ((group or {}).get("cities") or cities) if c] or [""]
                if len(groups) > 1:
                    logger.info("第 %d/%d 组「%s」：%s，本轮目标 %d 个%s",
                                idx, len(groups), name,
                                "→".join(city_list) or "当前", quota,
                                f"（这张卡 {words} 个词，每轮共 {per_round} 个按词均分）"
                                if words > 1 else "")

                for city in city_list:
                    # 跨城市合计不超过该词的份额（SPEC §71）：比 quota，不比 per_round。
                    if st["round_success"] >= quota or self._total_success() >= target:
                        break
                    if self._should_pause():
                        break
                    kw = ((group or {}).get("keyword") or plan["keyword"]
                          if use_search else "")
                    # 池子冷却：「城市 × 关键词」捞干过就歇三天。
                    # 岗位会刷新，所以干过不代表永远干；但也别在它干的当天反复白翻。
                    if use_search:
                        cool, why = pools.is_cooling(city, kw)
                        if cool:
                            logger.info("池子「%s × %s」%s，本轮跳过"
                                        "（岗位会刷新，到期再捞）", city or "当前", kw, why)
                            st["cooling_skip"] = int(st.get("cooling_skip") or 0) + 1
                            continue
                    n0 = self._exposure_counts()
                    if use_search:
                        if not await self.goto_search(city, kw):
                            logger.warning("「%s」×「%s」没搜成，跳过这个城市",
                                           kw, city or "当前")
                            continue
                        await self.apply_filters(
                            (group or {}).get("filters") or plan.get("filters") or [])
                        # 搜索结果里可能残留上一次的投递弹窗，遮罩会吃掉所有点击
                        await self.dismiss_greet_dialog(wait=0)
                    used = await self._run_list(quota, len(self.results), group, proxy)
                    if use_search:
                        n1 = self._exposure_counts()
                        # 一张卡都没翻不许记台账（SPEC §59.4）：翻 0 张和
                        # 「捞过但没货」在台账里长得一模一样，会把 dry_streak
                        # 推高、提前触发冷却。没翻过就是没证据，不占这条。
                        if used > 0:
                            self._note_pool(city, kw, n1[0] - n0[0], n1[1] - n0[1])
                        else:
                            logger.info("池子「%s × %s」一张卡都没翻，不记台账",
                                        city or "当前", kw)
                    if self.risk_hit:
                        logger.warning("触发风控（%s），本轮提前结束", self.risk_hit)
                        break
                    if self.limit_hit:
                        logger.warning("今日额度已满，不再搜下一个城市")
                        break

                if len(groups) > 1:
                    tail = "（空跑，按判投数代理）" if proxy else ""
                    # 分母是这组的配额（quota），不是 per_round：一张卡 2 个词时
                    # 每组只管一半，写 20 会让人以为差 19 个。`st["success"]` 是
                    # **本组**累计，别写成"累计"——多组时看着像总量在掉。
                    logger.info("第 %d/%d 组「%s」本轮投成 %d/%d 个（本组累计 %d，"
                                "总累计 %d/%d）"
                                "（翻 %d 张卡、判 %d 条、已沟通 %d）%s",
                                idx, len(groups), name, st["round_success"], quota,
                                st["success"], self._total_success(), target,
                                st["cards"], st["judged"], st["already"], tail)

            gained = self._total_success() - before_round
            logger.info("── 第 %d 轮结束：本轮新增 %d 个，累计 %d/%d",
                        rounds, gained, self._total_success(), target)
            # 顺序很重要：先看「是不是用户叫停 / 风控 / 限额」，再看「这轮没投成」。
            # 反过来的话，用户点暂停打断了本轮 → gained=0 → 落一个 no_progress
            # （"本轮没投成，换个词再来"），把"你自己点的暂停"说成"程序投不动"，
            # 用户看到只会更困惑——上一轮就是这么被误报的。
            if self.risk_hit or self.limit_hit or self._should_pause():
                break
            if gained <= 0:
                # 收尾再探一次遮罩（SPEC §61.5 检测点 4）：整轮一张都没投成时，
                # 先排除「点击全打在遮罩上」这种假死，再让用户去改搜索词。
                await self.dismiss_mask()
                if self.mask_blocked:
                    _write_stop("blocked",
                                f"被「{self.mask_blocked}」遮罩挡住（关不掉），本轮翻卡全废")
                    logger.warning("整轮没投成是被「%s」遮罩挡住的，不是池子没货；"
                                   "把弹窗点掉再跑", self.mask_blocked)
                    break
                # 刚清掉遮罩：这一轮的 0 投成是假死，再给一轮看真实产出。
                # 只给一次——万一有东西反复弹，第二轮照样 0 投成就照常收工，
                # 不会变成「关弹窗→再跑→再关」的死循环。
                if self.mask_closed > 0 and not self._mask_retried:
                    self._mask_retried = True
                    logger.info("本轮 0 投成是遮罩导致的（累计关闭 %d 次），"
                                "再跑一轮看真实产出", self.mask_closed)
                    continue
                extra = f"（本轮关闭遮罩 {self.mask_closed} 次）" if self.mask_closed else ""
                logger.warning("整轮一个都没投成（4 个方向都搜过了），停止循环；"
                               "再跑一遍只会重复翻同样的卡")
                _write_stop("no_progress",
                            f"整轮没投成，累计 {self._total_success()}/{target}{extra}")
                break

        if self._total_success() >= target and not self.risk_hit and not self.limit_hit:
            _write_stop("target_reached", f"累计投成功 {self._total_success()} 个，达到目标 {target}")
            logger.info("✓ 达到目标：累计投成功 %d/%d 个，共跑 %d 轮",
                        self._total_success(), target, rounds)
        elif self.pause_requested():
            # 用户按的暂停就写"用户暂停"：页面上的停因是给人看的，
            # 不能拿"跑满/没投成"去覆盖一个他亲手做的动作。
            _write_stop("paused_by_user",
                        f"你点了暂停，已投成 {self._total_success()}/{target} 个；"
                        f"点继续接着跑，已投的不会重复")
            logger.info("收到暂停：本轮收工，累计投成 %d/%d", self._total_success(), target)

        self._log_groups()
        # 收工再拍一次：投递途中冒出的未读，至少要在这里留下一笔。
        await self.observe_unread("本轮收工")
        # 数据飞轮：收工后（**投递间隙**）看够不够 20 条，够了就自动修正搜索词。
        # 放这里而不是循环中间：真搜要占浏览器 7 分半，塞进投递循环会把正在投的
        # 那一轮打断。复用同一个 CDP 连接，不另开标签页。
        await self._maybe_autotune()
        return self.results

    async def _maybe_autotune(self) -> None:
        """飞轮到点就跑一次。失败只记日志，不影响已经投完的这一轮。"""
        # 空跑（dry）不触发：飞轮的输入是「真投成的标题」，空跑一条都不算，
        # 跑它等于拿模型的判断喂自己。
        if not self.apply:
            return
        try:
            from src import autotune, flywheel
        except Exception as e:  # noqa: BLE001
            logger.warning("飞轮模块加载失败，跳过：%s", e)
            return
        try:
            st = flywheel.status()
        except Exception as e:  # noqa: BLE001
            logger.warning("读飞轮状态失败，跳过：%s", e)
            return
        if not st.get("due"):
            logger.info("飞轮：真投成 %d 条，距上次修正新增 %d/%d 条，未到点不跑",
                        st.get("total", 0), st.get("since", 0), st.get("every", 0))
            return
        logger.info("飞轮到点（新增 %d 条 ≥ %d），开始自动修正搜索词……",
                    st.get("since", 0), st.get("every", 0))
        try:
            res = await autotune.run(apply=True, runner=self)
        except Exception as e:  # noqa: BLE001
            logger.warning("飞轮修正失败：%s", e)
            return
        if res.get("skipped"):
            logger.info("飞轮：%s", res.get("brief"))
        elif res.get("ok"):
            logger.info("飞轮：%s", res.get("brief"))
            for c in res.get("changed") or []:
                logger.info("  %s：%s → %s", c["position"],
                            "、".join(c["before"]) or "（空）", "、".join(c["after"]))
            if not (res.get("changed") or []):
                logger.info("  %s", res.get("apply_reason") or "没有需要改的词")
        else:
            logger.warning("飞轮：%s", res.get("brief"))

    def _gs(self, name: str) -> dict:
        """一组的计数。`success` 是投成功数（空跑时是判投数代理）。"""
        return self.group_stats.setdefault(
            name or "当前列表",
            {"target": 0, "success": 0, "round_success": 0, "cards": 0, "judged": 0,
             "opened": 0, "apply": 0, "dup": 0, "already": 0, "proxy": 0,
             # scan = 遍历次数（含重复），四个预筛计数器 = 不同岗位数（SPEC 78.3）。
             # 拆开是因为 test_card_budget 曾把 salary_prescreen 当「遍历次数」的
             # 代理用；静默重复后这两个数会分叉，必须各归各的。
             "scan": 0, "skip_repeat": 0})

    def _total_success(self) -> int:
        """整轮累计投成功数（空跑时是判投数代理）。"""
        return sum(int(v.get("success") or 0) for v in self.group_stats.values())

    def _log_groups(self) -> None:
        rows = [(k, v) for k, v in self.group_stats.items() if v.get("opened") or v.get("dup")]
        if not rows:
            return
        logger.info("分方向小结：%s", "；".join(
            f"{k} 投成 {v['success']}/{v['target']} 开 {v['opened']} "
            f"判投 {v['apply']} 翻 {v['cards']}"
            + (f" 已沟通 {v['already']}" if v["already"] else "")
            + (f" 跨向重复 {v['dup']}" if v["dup"] else "")
            + (f"（空跑代理 {v['proxy']}）" if v["proxy"] else "")
            + (f" 遍历 {v.get('scan', 0)} 静默 {v.get('skip_repeat', 0)}"
               if v.get("skip_repeat") else "")
            for k, v in rows))

    async def _recover_left_list(self) -> bool:
        """取卡为空时调用：页面若已离开列表路由，点顶部「职位」切回（SPEC §64）。

        返回 `True` = 已切回列表，调用方应 `continue` 重新取卡，**不要**扣滚动
        预算；`False` = 还在列表页（或这次没点动），按原逻辑滚轮加载。

        为什么单独这一步（2026-12-10 21:32 实撞）：投成之后 BOSS 会跳到
        `/web/geek/chat`，主循环不知道，继续在聊天页上 `list_cards()` → 空 →
        滚轮 → 空…… 24 次（`MAX_SCROLLS`）烧完就报「池子枯了」，把「页面站错」
        伪装成「没岗位」。启动时那条切回（§52.2）只在 `start()` 跑一次，管不到这里。

        聊天页上确实有个搜索框，但 placeholder 是「搜索30天内的联系人」
        （2026-12-10 21:35 实测），拿岗位词去搜等于把职位关键词打进聊天记录。
        所以这里不兜底搜索，点不动就如实报错（§64.2）。
        """
        url_now = await self.cdp.url  # type: ignore[union-attr]
        if _is_list(url_now):
            # 真在列表页：没卡是池子的事，不是页面的事，清零后交回原逻辑。
            self._nav_backs = 0
            return False
        nav = await self.cdp.eval(JS_NAV_JOBS)  # type: ignore[union-attr]
        if nav == "clicked":
            self._nav_backs = 0
            logger.info("页面离开列表页（%s），点顶部「职位」切回", url_now[-30:])
            await asyncio.sleep(random.uniform(2.0, 3.0))
            return True
        self._nav_backs = getattr(self, "_nav_backs", 0) + 1
        logger.warning("页面离开列表页（%s），点不动顶部「职位」导航"
                       "（第 %d 次，返回 %r）", url_now[-30:], self._nav_backs, nav)
        if self._nav_backs >= 2:
            raise RuntimeError(
                f"页面停在 {url_now[-40:]}，连续 2 次找不到/点不动顶部「职位」"
                f"导航（返回 {nav!r}）。请在浏览器里手动点回职位列表再跑。")
        return False

    async def _run_list(self, target: int, total: int, group: dict | None = None,
                        proxy: bool = False) -> None:
        """在当前列表上投，直到**投成功** target 个或翻/判到上限。

        2026-12-06 用户改口径（SPEC 20）：预算单位是「投成功」，不是「判过」。
        `proxy=True` 时空跑用「判为可投」当成功数代理，日志要写明。

        `group` 是这张岗位卡（SPEC 15）：判定用的薪资地板、城市白名单、
        跨方向去重的归属，都从它来。不传 = 老口径（目标卡全局 + profile 城市）。
        """
        anti = config_loader.strategy().get("anti_detect", {})
        smin, smax = anti.get("step_min_sec", 5), anti.get("step_max_sec", 10)
        # 计数键认 `label`（同卡多词各记各的），跨方向归属仍认 `position`。
        gname = str((group or {}).get("label") or (group or {}).get("position") or "")
        pos_name = str((group or {}).get("position") or "")
        gst = self._gs(gname)
        gst["proxy"] = 1 if proxy else 0

        acted = 0              # 本城落盘条数，只用来安排「每 N 条看一眼消息」
        fails = 0
        # 本**城市**自己的预算（SPEC §59.3，2026-12-10）：
        # 组级 gst["cards"] 是两个城市共用的，城市2把 120 张用光，城市1进函数时
        # while 条件立刻为假 → 一张不翻。12-10 00:20 那轮 4 个城市组合里
        # 城市1两次都是「翻 0 张」，根因就在这里。预算改成城市级，
        # 组级计数照旧累加，只用于日志展示（「翻 N 张卡」= 两城市之和）。
        city_used = 0
        city_judged = 0
        click_timeouts = 0     # 连续点击超时（SPEC 22.2-3）：跳过该卡，不中止整轮
        MAX_CLICK_TIMEOUTS = 5  # 连续 5 张都点不动才停，多半是窗口真被遮挡了
        MAX_FAILS = 3          # 连续定位失败 3 张就停，别反复动页面
        MAX_CARDS = max(60, target * 6)     # 一个城市最多翻多少张卡（SPEC §59.3）
        MAX_JUDGE = max(30, target * 3)     # 一个城市最多判多少条
        # 滚动上限：列表是虚拟滚动，滚一次只换掉顶上几张，DOM 里大半还在。
        # 2026-12-09 实测 120 张预算 ÷ 每次约推进 5 个新岗位 ≈ 24 次，所以放宽到 24；
        # 原来的 12 会让「按不同岗位计预算」之后滚动先停、预算没用完。
        MAX_SCROLLS = 24
        scroll_rounds = 0
        # 离开列表页后连续点不动顶部「职位」导航的次数（SPEC 64.3）。每城市重置：
        # 上一个城市页面坏了不该连累下一个城市。只在 clicked 时清零——一次点不动
        # 可能是页面还在加载，连着两次就是真坏了。
        self._nav_backs = 0
        # 本组已计入预算的岗位键。预算数的是**不同岗位**，不是遍历次数——
        # 同一屏来回扫几次不该重复扣预算（2026-12-09 那轮 112 次遍历只有 27 个岗位，
        # 于是 120 张预算 55 秒烧完、0 判定、no_progress）。
        counted: set[str] = set()
        band = _judge_band(group)
        while (gst["round_success"] < target and city_used < MAX_CARDS
               and city_judged < MAX_JUDGE and scroll_rounds < MAX_SCROLLS
               and fails < MAX_FAILS and not self.limit_hit):
            if self._should_pause():
                break
            # 每轮重读：跑一半时用户在页面上改了目标并确认，下一张卡就按新口径，
            # 不用等他停掉重开。
            band = _judge_band(group)
            # 职能白名单：与 tagjudge.judge() 里读的是同一处配置。
            # 每轮读一次（与 band 同频），用户在页面上改了词表不用重启。
            # ai_relevance 共用这次读盘 —— 同一份 profile 读两次是白白的两次 IO。
            _prof = config_loader.profile()
            rf_now = _prof.get("role_filter") or {}
            ai_cfg = _prof.get("ai_relevance") or {}
            # 跳过缓存签名（SPEC 78.1）：四道闸的判据全在这四个东西里。
            # 每屏重算一次，与 band / rf_now 的读盘同频——用户在页面上改了设置，
            # 下一屏签名就变，缓存整体作废，被判死的卡重新过闸。
            _sig = _gate_sig(band, rf_now, ai_cfg, pos_name)
            if _sig != self._skip_sig:
                if self._skip_cache:
                    logger.info("设置已变更，清空跳过缓存（%d 条）：%s",
                                len(self._skip_cache), pos_name or "当前列表")
                self._skip_cache.clear()
                self._skip_sig = _sig
            cards = await self.list_cards()
            if not cards:
                # 页面可能被投递跳页带走（SPEC §64，2026-12-10 实撞）：投成之后
                # BOSS 直接跳到 /web/geek/chat，主循环还在同一个标签上找卡，于是
                # 把 24 次滚动预算全烧在聊天页上，最后报「池子枯了」——把「页面
                # 站错了」伪装成「没岗位了」。先判路由，站错了就切回去，切回去
                # 这一步不扣滚动预算（预算数的是"滚到底了"，不是"站错页了"）。
                if await self._recover_left_list():
                    continue
                logger.info("列表暂时没有卡片，滚动加载")
                await self.cdp.wheel(900, 340, 430)  # type: ignore[union-attr]
                await asyncio.sleep(random.uniform(1.5, 2.5))
                scroll_rounds += 1
                continue

            progressed = False
            for card in cards:
                if (gst["round_success"] >= target or city_used >= MAX_CARDS
                        or city_judged >= MAX_JUDGE or fails >= MAX_FAILS):
                    break
                key = card.get("jobid") or ""
                lkey = _legacy_key(card["title"], card.get("company", ""))
                # 先记账再看要不要跳：被跳过的卡也是曝光，正是我们要量的成本
                self._note_exposed(card, key, lkey)
                # 预算只对**第一次见到的**岗位加 1。同一屏被反复遍历时不再重复扣，
                # 否则「翻 120 张」实际只看了二三十个岗位（2026-12-09 实撞）。
                _ck = _card_key(card)
                if _ck not in counted:
                    counted.add(_ck)
                    gst["cards"] += 1
                    city_used += 1
                # 遍历次数：每见到一次就 +1，**含重复**。与 `cards`（不同岗位）
                # 分开记——判据 131 靠这两个数说明「重复卡没被重复扣预算」。
                gst["scan"] = gst.get("scan", 0) + 1
                if card.get("applied"):
                    # BOSS 自己标了「已沟通 / 沟通中 / 已投递」= 按钮会变「继续沟通」。
                    # 这是去重最硬的信号，比本地账本还准——不猜、不点、不计成功。
                    gst["already"] += 1
                    logger.info("BOSS 已沟通（继续沟通），跳过：%s", card["title"][:20])
                    continue
                # 同一张卡在同一份设置下已经判死过 → 静默跳过（SPEC 78）。
                # 放在 applied **之后**：BOSS 标记由页面决定，不归本地缓存管（78.2）。
                _cached = self._skip_cache.get(_ck)
                if _cached and _cached[0] == self._skip_sig:
                    gst["skip_repeat"] = gst.get("skip_repeat", 0) + 1
                    continue
                # 卡片级岗位性质预筛（2026-12-11，SPEC §69.2）。
                #
                # 放在三闸**最前面**：纯标题子串匹配，是全链最便宜的判断，
                # 这类岗（兼职/实习/讲师）不该再花薪资解析的功夫。
                #
                # 口径与判定层同一个函数（`tagmatch.nature_gate`），不另写词表。
                # 判定层不接此闸是有意的（SPEC §69.4）：卡片级已经拦掉，
                # 这些岗走不到判定；接进去只会让历史样本重放口径变动，收益为 0。
                _nat = tagmatch.nature_gate(card.get("title", ""))
                if _nat:
                    gst["nature_prescreen"] = gst.get("nature_prescreen", 0) + 1
                    self._skip_cache[_ck] = (self._skip_sig, "性质")
                    logger.info("岗位性质预筛（卡片级，未点开）：%s · %s",
                                card["title"][:20], _nat["reason"][:44])
                    continue
                # 卡片级薪资预筛（2026-12-08 用户要求「某城市加薪资下限，低薪岗仍要覆盖」）。
                #
                # 判定层的分城市底线早就在跑（每座城市各有一条），但它跑在
                # **读完详情、抽完标签之后**——当晚 142 条判定里 41 条被薪资闸
                # 拦掉，这 41 条**全部**已经读了详情（body_len 41/41 非空）。
                # 也就是说每一条都白花了「点开卡片 + 拉正文」的时间。
                #
                # 卡片上就写着薪资和城市，实测与详情页 8/8 一致（探针
                # /tmp/probe_salary.py，2026-12-08），所以可以提前到点卡之前。
                # 口径与判定层**完全同一个函数**（tagmatch.salary_skip），
                # 不另发明一套阈值——预筛只省时间，不改变判定结果。
                #
                # 「低薪岗仍覆盖」已核对：城市底线看的是**上限**，
                # 10-15K / 15-20K / 12-18K 都放行，9-12K / 10-12K 才拦。
                _card_jd = {"salary": card.get("salary", ""),
                            "loc": card.get("loc", "")}
                _sal = tagmatch.salary_skip(_card_jd, band)
                if _sal:
                    gst["salary_prescreen"] = gst.get("salary_prescreen", 0) + 1
                    self._skip_cache[_ck] = (self._skip_sig, "薪资")
                    logger.info("薪资预筛（卡片级，未点开）：%s · %s",
                                card["title"][:20], _sal["reason"][:44])
                    continue
                # 卡片级职能预筛（2026-12-09，SPEC §57 / 判据 70）。
                #
                # 和上面薪资预筛同一个理由：标题在卡片上就写着，不必点开才知道。
                # 12-09 那 51 条被职能闸拦掉的岗位，body_len 全部非空
                # （40 条 ≥500 字、11 条 200–499、0 条为空）——每条都白点开一次；
                # 「AI解决方案专家」城市1组一晚「翻 120 张、开 67 张、投 2 张」。
                #
                # 口径与判定层**完全同一个函数、同一份 cfg、同一个 position**
                # （tagjudge.judge 的第 79 行），不另发明一套词表。
                # position 必须透传：省略会让 role_gate 走「不启用白名单」的旧两档
                # 分支，预筛口径立刻和判定层不一致。
                _gate = tagmatch.role_gate(card.get("title", ""), rf_now, pos_name)
                if _gate:
                    gst["role_prescreen"] = gst.get("role_prescreen", 0) + 1
                    self._skip_cache[_ck] = (self._skip_sig, "职能")
                    logger.info("职能预筛（卡片级，未点开）：%s · %s",
                                card["title"][:20], _gate["reason"][:44])
                    continue
                # 卡片级 AI 相关性预筛（2026-12-09，SPEC §58 / 判据 71）。
                #
                # 只对 `ai_relevance.title_required_by_position` 里的方向生效：
                # 标题里没有 AI 类词的卡直接不点开。FDE 与 AI解决方案专家 **不在此列**——
                # FDE 标题本来就不写 AI（今日 14 条投成标题不含 AI，12 条正文提 AI），
                # AI解决方案专家 的「解决方案」是职能词，标题不含 AI 的真岗实测有 4 条
                # （公司9 9 次、公司10 5 次、某中型人工智能机器人 3 次、公司22 3 次）。
                #
                # 只传标题、body 传空：这时正文恒 0 命中，等价于「只按标题判」。
                # 与判定层同一个函数、同一份 cfg、同一个 position，不另写词频。
                _ai = tagmatch.ai_relevance_gate(
                    card.get("title", ""), "", ai_cfg, pos_name)
                if _ai:
                    gst["ai_prescreen"] = gst.get("ai_prescreen", 0) + 1
                    self._skip_cache[_ck] = (self._skip_sig, "AI相关")
                    logger.info("AI 相关性预筛（卡片级，未点开）：%s · %s",
                                card["title"][:20], _ai["reason"][:44])
                    continue
                if (key and key in self.seen) or lkey in self.seen_legacy:
                    # 分清两种「跳过」：跨方向撞车 vs 以前投过。
                    # 前者说明两张卡的方向可能重叠（该合并卡），后者是正常的历史去重。
                    prev = self.seen_group.get(key) or self.seen_group.get(lkey) or ""
                    # seen 只增不减，判死不会复活 → 可以放心缓存（SPEC 78.2）。
                    self._skip_cache[_ck] = (
                        self._skip_sig,
                        "跨方向" if (prev and pos_name and prev != pos_name) else "存量")
                    if prev and pos_name and prev != pos_name:
                        gst["dup"] += 1
                        logger.info("跨方向重复（「%s」组已见过），跳过：%s",
                                    prev, card["title"][:20])
                    else:
                        logger.info("已处理过，跳过：%s", card["title"][:20])
                    continue
                # 公司级 72 小时：默认 None = **不拦**（用户 2026-12-05 拍板
                # 「岗位不同、匹配度高就不限制」）。只有把 config 里
                # company_72h_max 改成数字才走到这个分支。见 SPEC 11.3b。
                if self.company_max is not None:
                    _gw = dedupe.company_gate(
                        self.hist_records + [x for x in self.results if x.get("greeted")],
                        card.get("company", ""),
                        max_in_window=self.company_max,
                        dense_n=self.dense_n)
                    if _gw["dup"]:
                        logger.info("同公司 72h 内已投 %d 条（上限 %s），跳过：%s",
                                    _gw["count"], self.company_max,
                                    card["title"][:20])
                        continue
                # 采样模式（空跑）下，判过就不再判：同一个岗位重判一次，
                # 既浪费一次模型调用，也会让样本里出现同一个岗位两份标注。
                # 真投模式不这样跳——空跑过的岗位还要真的投出去。
                if not self.apply and (
                        (key and key in self.judged) or lkey in self.judged_legacy):
                    logger.info("已判过（采样去重），跳过：%s", card["title"][:20])
                    continue
                if key:
                    self.seen.add(key)
                    self.judged.add(key)
                self.seen_legacy.add(lkey)
                self.judged_legacy.add(lkey)
                self.acted_keys.add(key or ("L:" + lkey))
                if pos_name:
                    # 记下这张卡是哪个方向先开的：下一组再撞到它时，
                    # 才说得出「跨方向重复」而不是笼统的「处理过」。
                    # 用方向名不用 label：同一张卡的两个词撞到同一岗位不算跨方向。
                    self.seen_group[key or ("L:" + lkey)] = pos_name

                await asyncio.sleep(random.uniform(smin, smax))
                # 满意度弹窗带全屏遮罩，出现后点击静默失效（不报错，表现为
                # "点开了但没反应"）。每张卡前问一次，没有就是一次几十毫秒的 eval。
                if await self.dismiss_feedback_dialog():
                    logger.info("已关闭「搜索结果满意度」弹窗")
                # 再兜一次**不认识**的遮罩（SPEC §61.5 检测点 3）。上面那行只认
                # 满意度弹窗；upload-resume 这类未知弹窗就是从这里漏进来的。
                await self.dismiss_mask()
                try:
                    detail = await self.open_card(card)
                except Exception as e:  # noqa: BLE001
                    if not _is_input_timeout(e):
                        raise
                    # 点击超时（多为窗口被遮挡）：重试已由 cdp.click 内部做过，
                    # 这里只跳过该卡继续，不让单点故障中止整轮（SPEC 22.2-3）。
                    click_timeouts += 1
                    logger.warning("点击超时跳过「%s」（连续 %d/%d）：%s",
                                   card.get("title", "")[:16], click_timeouts,
                                   MAX_CLICK_TIMEOUTS, str(e)[:70])
                    if click_timeouts >= MAX_CLICK_TIMEOUTS:
                        logger.error("连续 %d 张卡点击超时，停止本轮（窗口可能被遮挡/系统睡眠）",
                                     click_timeouts)
                        _write_stop("input_timeout", "连续多张卡点击超时，检查窗口是否被遮挡或系统睡眠")
                        break
                    continue
                click_timeouts = 0   # 点成功就清零，不是连续故障
                if detail is None:
                    fails += 1
                    if fails >= MAX_FAILS:
                        logger.error("连续 %d 张卡定位失败，停止本轮（选择器或页面状态有问题）",
                                     fails)
                        break
                    continue
                fails = 0
                gst["opened"] += 1

                if await self.check_risk():
                    # 风控要整轮停，不是只停这个城市：继续搜下一个城市等于
                    # 换个页面接着点，只会让情况更糟。risk_hit 由 run 检查。
                    return

                jd = {"title": detail["title"], "salary": detail["salary"],
                      "company": card.get("company", ""), "body": detail["body"],
                      "jobid": card.get("jobid", "")}

                # 城市硬过滤：推荐流会塞外地岗位。详情页头部的城市链接最准，
                # 退化用地址段落里出现的城市名，最后用卡片上的「城市·区」。
                # 不看公司名：公司注册地可能在外地，而岗位在本市。
                #
                # 2026-12-05：白名单改成**这张卡的城市**。卡上只写了城市1，
                # 就不该把城市2岗位放进来——那是另一张卡的事，两张卡各有各的地板。
                allowed = ([c for c in ((group or {}).get("cities") or []) if c]
                           or (config_loader.profile().get("locations") or {}).get("cities")
                           or [])
                city = (detail.get("city") or "").strip()
                if not city:
                    addr = detail.get("addr") or ""
                    city = next((c for c in allowed if c and c in addr), "")
                if not city:
                    city = (card.get("loc", "") or "").split("·")[0].strip()
                jd["city"] = city
                jd["loc"] = card.get("loc", "")
                if allowed and city and not any(c in city for c in allowed):
                    verdict = {"decision": "skip", "score": {"total": None},
                               "reason": f"城市不符（{city}，只投 {'/'.join(allowed)}）",
                               "evidence": [], "flags": ["城市过滤"]}
                elif len(jd["body"]) < 30:
                    logger.warning("JD 正文过短(%d 字)，保守跳过", len(jd["body"]))
                    verdict = {"decision": "skip", "score": None,
                               "reason": "JD 提取不完整，保守跳过"}
                else:
                    # 单条判定失败不能让整轮崩掉：模型超时、JSON 抽不出来都发生过，
                    # 一条出问题就退出等于把前面投的一半记录卡在半路。
                    gst["judged"] += 1
                    city_judged += 1
                    try:
                        verdict = await asyncio.to_thread(
                            tagjudge.judge, jd, band=band, position=pos_name)
                    except Exception as e:  # noqa: BLE001
                        logger.error("判定异常，本条跳过：%s: %s", type(e).__name__, e)
                        verdict = {"decision": "skip", "score": {"total": None},
                                   "reason": f"判定失败，保守跳过：{e}"[:140],
                                   "evidence": [], "flags": ["判定异常"]}

                greeted = False
                if verdict["decision"] == "apply" and self.apply:
                    await asyncio.sleep(random.uniform(2.0, 5.0))
                    greeted = await self.greet()
                    if await self.check_risk():
                        break
                    if self.limit_hit:
                        # 额度已满：这一条按"没投成"记下去，然后由 while 条件收工。
                        # 不继续点——继续点只会把页面点成"看起来坏了"，
                        # 而额度明天才回来，不是这一次能解决的事。
                        verdict = {**verdict, "decision": "skip",
                                   "reason": f"平台今日沟通额度已满"
                                             f"（{self.limit_hit}），未投成",
                                   "flags": list(verdict.get("flags") or [])
                                            + ["平台限额"]}

                # 成功数只认真发出的那一下。空跑拿不到信号，用「判投」代理，
                # 并在 gst["proxy"] 上留痕，免得空跑数字被当成真投递数汇报。
                if greeted or (proxy and verdict["decision"] == "apply"):
                    gst["success"] += 1
                    gst["round_success"] += 1

                # dense 记账：这家公司 72h 内已经投到第 dense_n 条了。
                # **只记一笔，不停发也不跳过**——这是观察口，不是闸门。
                # 拿 dense 当跳过依据，等于把默认放开的口径又偷偷收紧了。
                #
                # 只数真正发出去的：本轮 results 里混着"判定 apply 但没投成"的
                # （greeted=False），拿它们计数会把窗口算虚，dense 就报警报。
                _flags = list(verdict.get("flags") or [])
                _probe = self.hist_records + [x for x in self.results if x.get("greeted")]
                if greeted:
                    _probe = _probe + [{"company": jd["company"], "title": jd["title"],
                                        "time": datetime.now().isoformat()}]
                if dedupe.company_window(_probe, jd["company"],
                                         dense_n=self.dense_n)["dense"]:
                    _flags.append(f"dense:{jd['company']}")

                rec = {
                    "time": datetime.now().isoformat(),
                    "jobid": card.get("jobid", ""),
                    "title": jd["title"], "salary": jd["salary"],
                    "company": jd["company"],
                    "loc": card.get("loc", ""),
                    "city": city,
                    # 这一条是按哪张卡判的、按多少钱的门槛判的。
                    # 事后复盘「为什么这条城市1岗被拦」时，只看得见 city 不够。
                    "position": pos_name,
                    # 具体是哪个搜索词搜出来的。2026-12-08 加：一张卡可以配多个词
                    # （一词一组），只记 position 的话事后分不清「AI负责人」和
                    # 「AI产品总监」各自的转化率——飞轮要按词算，这里必须先有词。
                    "keyword": str((group or {}).get("keyword") or ""),
                    "salary_floor": (band.get("by_city") or {}).get(city) or band.get("min"),
                    "labels": detail.get("labels", []),
                    "decision": verdict["decision"],
                    "reason": verdict.get("reason", ""),
                    "evidence": verdict.get("evidence") or [],
                    "flags": _flags,
                    "score": (verdict.get("score") or {}).get("total"),
                    "greeted": greeted,
                    "body_len": len(jd["body"]),
                    "body": jd["body"],
                    "set": self.dataset,
                    "via": "cdp",
                    "policy_version": verdict.get("policy_version", ""),
                    "dry": not self.apply,
                }
                self.results.append(rec)
                self._save(rec)
                acted += 1
                progressed = True
                if verdict["decision"] == "apply":
                    gst["apply"] += 1
                logger.info("[%d/%d] %s | %s | %s | 正文 %d 字%s%s",
                            gst["round_success"], gst["target"], verdict["decision"],
                            jd["title"][:20], jd["salary"], len(jd["body"]),
                            f" | {gname}" if gname else "",
                            "（空跑代理）" if proxy and verdict["decision"] == "apply" else "")
                logger.log_event("cdp_applied", rec)

                # 「消息」观测（用户 2026-12-05）：每投 N 条看一眼「消息」那一项
                # 有没有冒提示/红点。只读角标、不点会话；投递本身已有 5-10 秒间隔，
                # 这一拍只多一次 eval，不额外拉长节奏。
                if acted % self._unread_cfg()["every"] == 0:
                    await self.observe_unread(f"投递第{len(self.results)}条后")

                # 暂停只在这里生效：记录已经落盘，停在下一张卡之前。
                if self._should_pause():
                    break

            if not progressed and fails < MAX_FAILS:
                # 坐标必须落在左侧列表区：默认 (800,420) 在右侧详情面板上，
                # 滚的是详情不是列表，列表滚不动 → 卡片数永不增加 → 循环空转到上限。
                await self.cdp.wheel(random.randint(600, 900), 340, 430)  # type: ignore[union-attr]
                await asyncio.sleep(random.uniform(1.5, 2.5))
                scroll_rounds += 1

        # 返回**本城市**翻到的卡数（SPEC §59.4）：调用处据此决定要不要记池子台账。
        # 返回 0 = 这个城市一张都没翻（预算被挤占 / 列表空 / 一进就暂停），
        # 这种情况没有证据可说「捞过了」，不许占一条台账。
        return city_used


async def main_async(args) -> int:
    runner = CdpRunner(dataset=args.dataset, apply=apply_mode(args),
                       cdp_port=args.port,
                       pause_file=getattr(args, "pause_file", "") or "",
                       per_position=getattr(args, "per_position", None) or None)
    code = 0
    results: list[dict] = []
    # 弹窗计数每轮从 0 开始：上一轮的次数留着会让页面以为这轮也关了那么多。
    try:
        POPUP_FILE.unlink()
    except OSError:
        pass
    # 防睡眠要在连浏览器之前起：它挡的就是"跑到一半机器睡了"。
    # argparse 里加 --no-caffeinate 可以关掉（比如临时调试不想改电源状态）。
    heartbeat: asyncio.Task | None = None
    if getattr(args, "no_caffeinate", False):
        awake = None
        _write_awake(False, "本轮用 --no-caffeinate 关了")
    else:
        awake = _hold_awake()
        # 长断言 + 定时心跳，两件事解决的不是同一个问题：
        # 断言保证"系统不主动睡"，心跳保证"idle 计时一直没攒够"。
        heartbeat = asyncio.create_task(_poke_loop())
    # 「叫停」钩子：模型读流时每 0.2 秒靠它看一眼暂停信号。
    # 只挂在这一次 run 上，收工就摘掉——否则之后同一进程里别的
    # 一次性调用（比如手工重抽简历）也会被这个判据牵着。
    llm_client.set_cancel_check(runner.pause_requested)
    try:
        results = await runner.run(args.limit)
    except LLMCancelled:
        # 暂停落在一次模型调用中途：流被打断，这一条既没判完、也没点沟通，
        # 不存在"点了但没记账"的重复风险——这正是敢当场断的原因。
        print("收到暂停：正在跑的模型调用已中断，本轮收工")
        _write_stop("paused_by_user",
                    f"你点了暂停，模型调用当场中断；已投成 "
                    f"{runner._total_success()} 个，点继续接着跑")
        code = 0
    except Exception as e:  # noqa: BLE001
        if _is_input_timeout(e):
            # 输入通道被遮挡/睡眠打断（SPEC 22）：已投的记录有效，按部分完成收工，
            # 不报故障。真正该停的原因写进 stop_reason 给页面看。
            print(f"输入通道中断，按部分完成收工：{e}")
            _write_stop("input_timeout",
                        "窗口被遮挡或系统睡眠打断了点击；已投记录有效，重跑会跳过已投岗位")
            code = 0
        else:
            print(f"中止：{type(e).__name__}: {e}")
            code = 1
    finally:
        llm_client.set_cancel_check(None)
        if heartbeat is not None:
            heartbeat.cancel()         # 收工了就别再声明"人还在"
            with suppress(asyncio.CancelledError):
                await heartbeat
        if awake is not None:
            awake.terminate()          # 进程已退出它也会自己走，这里只是即时释放
        _write_awake(False, "本轮已结束")
        # 断言释放的那一刻就是"屏幕开始按设置睡"的起点（displaysleep 10 分钟），
        # 用户走开一会儿回来看到黑屏+锁屏，会以为投递中睡过。留 30 分钟。
        if not getattr(args, "no_caffeinate", False):
            grace = int(getattr(args, "awake_grace", AWAKE_GRACE_SEC) or 0)
            if grace > 0:
                _spawn_grace(grace)
        if runner.cdp:
            await runner.cdp.close()
        # 中途崩了也要把已曝光的卡记下来——曝光成本本来就是沉没的
        _print_funnel(runner.save_stats())

    print(f"\n本轮 {len(results)} 个岗位：")
    for r in results:
        flag = "✓投" if r["greeted"] else ("—跳" if r["decision"] != "apply" else "·判投未发")
        print(f"  {flag} {r['title'][:24]:26s} {r['salary']:14s} "
              f"{r['company'][:12]:14s} 正文 {r['body_len']} 字"
              + (f"  [{r['position']}]" if r.get("position") else ""))
    if runner.group_stats:
        print("\n投递反馈（累计投成功 %d 个）：" % runner._total_success())
        for name, s in runner.group_stats.items():
            print(f"  {name[:16]:18s} 投成 {s['success']:>3d}  开 {s['opened']:>3d}  "
                  f"判投 {s['apply']:>3d}  翻卡 {s['cards']:>3d}"
                  + (f"  已沟通 {s['already']}" if s["already"] else "")
                  + (f"  跨向重复 {s['dup']}" if s["dup"] else "")
                  + ("  （空跑代理，不是真投递）" if s["proxy"] else ""))
        stop = STOP_FILE.read_text(encoding="utf-8") if STOP_FILE.exists() else "{}"
        try:
            why = json.loads(stop)
            if why.get("reason") in ("target_reached", "no_progress", "blocked",
                                     "input_timeout", "paused_by_user",
                                     "platform_limit", "risk"):
                print(f"  停因：{why.get('reason')} · {why.get('text') or ''}")
        except json.JSONDecodeError:
            pass
    if runner.risk_hit:
        print(f"\n⚠ 触发风控信号「{runner.risk_hit}」，已停止")
        return 2
    print(f"\n记录已写入 data/visual/report/visual_{datetime.now():%Y%m%d}.jsonl"
          f"（测试集 {args.dataset}）")
    return code


def _funnel_total() -> dict:
    """累计漏斗：把历史各轮的 funnel/*.json 加起来。"""
    d = REPORT_DIR / "funnel"
    agg = {"runs": 0, "exposed": 0, "new": 0, "dup": 0,
           "boss_applied": 0, "dup_history": 0, "dup_session": 0}
    if not d.exists():
        return agg
    for f in sorted(d.glob("*.json")):
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not s.get("exposed"):
            continue
        agg["runs"] += 1
        for k in ("exposed", "new", "dup", "boss_applied",
                  "dup_history", "dup_session"):
            agg[k] += int(s.get(k) or 0)
    return agg


def _print_funnel(st: dict) -> None:
    """把「翻了多少张卡、其中多少是旧的」打在屏幕上。

    这是唯一能回答"工具值不值"的数字：重复率越高，说明推荐流里
    我们自己投过的越多，人工翻列表的时间就越是纯浪费。
    """
    if not st.get("exposed"):
        return
    print("\n曝光构成（按 jobid 去重）：")
    print(f"  新岗位        {st['new']:>5d}")
    print(f"  BOSS 已沟通   {st['boss_applied']:>5d}")
    print(f"  本地记录投过  {st['dup_history']:>5d}")
    print(f"  本轮重复翻到  {st['dup_session']:>5d}")
    print(f"  合计曝光 {st['exposed']} 张 → 重复率 {st['dup_rate'] * 100:.1f}%"
          f"，每找到 1 个新岗位要翻 {st['per_new']} 张卡")

    agg = _funnel_total()
    if agg["runs"] > 1 and agg["exposed"]:
        print(f"  累计 {agg['runs']} 轮：曝光 {agg['exposed']} 张，"
              f"新 {agg['new']} 张，重复率 {agg['dup'] / agg['exposed'] * 100:.1f}%")
    if st.get("file"):
        print(f"  漏斗数据 → {st['file']}")


def apply_mode(args) -> bool:
    """--apply 才真投；--dry-run 优先。"""
    return bool(args.apply) and not args.dry_run


def main() -> int:
    ap = argparse.ArgumentParser(description="CDP 主通道：读 JD → 判断 → 打招呼")
    ap.add_argument("--limit", type=int, default=150,
                    help="整轮累计投成功几个才停（默认 150；空跑按判投数代理）")
    ap.add_argument("--set", dest="dataset", default="round1",
                    choices=["live", "dry", "dry2", "round1", "round2", "round3",
                             "round4", "round5", "round6", "round7", "round8"],
                    help="测试集标签（live 为前端投递台发起的真实投递；"
                         "dry 为空跑/链路验证，与校准批次分开；"
                         "round4-8 为每轮 20 条的校准批次）")
    ap.add_argument("--apply", action="store_true", help="真的点「立即沟通」")
    ap.add_argument("--dry-run", action="store_true", help="强制不投递（优先于 --apply）")
    ap.add_argument("--no-caffeinate", action="store_true",
                    help="不开启防睡眠（默认开启：跑投递期间钉住系统不休眠）")
    ap.add_argument("--awake-grace", type=int, default=AWAKE_GRACE_SEC,
                    help="收工后继续挡住睡眠的秒数（默认 1800；0 = 收工即释放）")
    ap.add_argument("--port", type=int, default=9222, help="Chrome 调试端口")
    ap.add_argument("--pause-file", default="",
                    help="暂停信号文件：存在则在本条落盘后停下（投递台用）")
    ap.add_argument("--per-position", type=int, default=20,
                    help="每个方向一轮投成功几个（默认 20；到数就换下一个方向）")
    args = ap.parse_args()
    print(f"测试集 {args.dataset} · "
          f"{'真投' if apply_mode(args) else '空跑（不点立即沟通）'} · "
          f"累计目标 {args.limit} 个 · 每方向每轮 {args.per_position or 20} 个")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
