"""判据 41：跑投递时钉住系统不休眠 + 关掉「搜索结果满意度」弹窗。

两件事都是"跑一晚上结果白跑"的类型，不报错、只表现为点不动：
  1. 屏幕一睡，页面不合成帧，CDP 输入事件等不到响应 → 整轮 input_timeout；
  2. 满意度弹窗带全屏遮罩，点击全打在遮罩上 → 表现为"点开了但没反应"。

    python tests/test_keep_awake.py
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402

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
    print("== 防睡眠：命令怎么拼 ==")
    cmd = cdp_run._awake_cmd(4242)
    if sys.platform == "darwin":
        check("macOS 上给出 caffeinate 命令", cmd is not None, str(cmd))
        check("绑定的是传进来的 pid", cmd is not None and cmd[-1] == "4242", str(cmd))
        flags = cmd[1] if cmd else ""
        for f in "dimsu":
            check(f"带 -{f}（{'显示器/系统/磁盘/合盖/活跃'[0:0]}防睡眠）", f in flags, flags)
        check("-w 绑定进程，进程退出自动释放", "-w" in cmd if cmd else False, str(cmd))
    else:
        check("非 macOS 返回 None（不假装能防睡眠）", cmd is None, str(cmd))

    # 模拟别的平台，确认不会硬敲 caffeinate
    real = sys.platform
    try:
        sys.platform = "win32"
        check("Windows 上返回 None", cdp_run._awake_cmd(1) is None)
    finally:
        sys.platform = real

    print("\n== 防睡眠：真的起得来、真的会退 ==")
    # 状态文件指到临时路径：不这样的话跑一次测试就会往真实 awake.json 里
    # 写一条"已开启"（对应的进程随后就被 terminate 了），页面看到的是假状态。
    real_awake_file = cdp_run.AWAKE_FILE
    cdp_run.AWAKE_FILE = Path("/tmp/aiboss_awake_probe2.json")
    if sys.platform == "darwin":
        proc = cdp_run._hold_awake()
        check("起了一个子进程", proc is not None and proc.poll() is None)
        if proc is not None:
            time.sleep(0.4)
            check("起来了还活着", proc.poll() is None)
            proc.terminate()
            proc.wait(timeout=5)
            check("terminate 后退出（不留后台残留）", proc.poll() is not None)
    else:
        check("非 macOS 不起进程", cdp_run._hold_awake() is None)
    cdp_run.AWAKE_FILE = real_awake_file

    print("\n== 命令行开关 ==")
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    check("有 --no-caffeinate 开关", "--no-caffeinate" in src)
    check("默认开启（no_caffeinate 只在显式传时才跳过）",
          'getattr(args, "no_caffeinate", False)' in src)
    check("退出时 terminate", "awake.terminate()" in src)

    print("\n== 满意度弹窗：认不认得出 ==")
    js = cdp_run.JS_FEEDBACK_DIALOG
    check("按标题文字认", "对搜索结果是否满意" in js)
    check("按占位文字认（同一弹窗的另一种问法）", "请填写更多反馈意见" in js)
    check("只扫可见元素", "offsetParent !== null" in js)
    check("从标题行往上爬到卡片（否则 × 不在范围内）",
          "box.parentElement" in js and "hasCtrl" in js)
    check("认 class 含 close 的控件", "close" in js)
    check("认 × / ✕ 这类字符", "×" in js)
    check("文本判定限长，避免把含 x 的文案当关闭键", "txt.length <= 2" in js)
    check("有关闭键缺失时的右上角兜底", "corner" in js)
    check("做过 NFKC 以外的空白归一（否则换行对不上）", "replace(/\\s+/g" in js)

    print("\n== 满意度弹窗：接在哪几处 ==")
    sites = [m.start() for m in re.finditer(r"dismiss_feedback_dialog\(\)", src)]
    check("调用点 ≥3（列表就绪 / 搜索后 / 每张卡前）", len(sites) >= 3, f"{len(sites)} 处")
    check("搜索就绪前清一次", "已关闭「搜索结果满意度」弹窗" in src)
    check("每张卡打开前清一次", src.index("已关闭「搜索结果满意度」弹窗")
          < src.index("detail = await self.open_card(card)"))
    check("有关闭方法本体", "async def dismiss_feedback_dialog" in src)
    check("点不到就退到 Escape", "用 Escape 兜底" in src)
    check("找不到关闭键也不静默跳过（会告警）", "但找不到关闭键" in src)

    print("\n== 页面起的这轮也带上两道保险 ==")
    rsrc = (ROOT / "src" / "runner.py").read_text(encoding="utf-8")
    start_src = rsrc[rsrc.index("def start("):rsrc.index("def pause(")]
    # 只看命令串里有没有这个参数——注释里提到它是为了说明为什么不传，
    # 不能因为注释提到就算失败（写测试时踩过：字面量匹配把注释也算进去了）。
    check("页面启动不传 --no-caffeinate（跟命令行一样默认开）",
          '"--no-caffeinate"' not in start_src, start_src[:200])
    check("启动前清掉上一轮的保险状态（否则跑着还显示「没开」）",
          "AWAKE_FILE, POPUP_FILE" in start_src)

    from src import runner
    st = runner.status()
    check("status 里带 awake 字段", "awake" in st)
    check("status 里带 popup 字段", "popup" in st)
    check("popup 缺省是 0 而不是未知",
          isinstance(st["popup"].get("count"), int), str(st["popup"]))

    # 空 awake 文件 = 这轮还没写，不等于"没起来"
    tmp = Path("/tmp/aiboss_awake_probe.json")
    real_file = runner.AWAKE_FILE
    try:
        if tmp.exists():
            tmp.unlink()
        runner.AWAKE_FILE = tmp
        check("没有文件时返回空 dict（不当成「没开」）", runner._read_awake() == {})
    finally:
        runner.AWAKE_FILE = real_file

    print("\n== 状态落盘：防睡眠 + 弹窗计数 ==")
    real_awake, real_popup = cdp_run.AWAKE_FILE, cdp_run.POPUP_FILE
    try:
        cdp_run.AWAKE_FILE = Path("/tmp/aiboss_awake.json")
        cdp_run.POPUP_FILE = Path("/tmp/aiboss_popup.json")
        for f in (cdp_run.AWAKE_FILE, cdp_run.POPUP_FILE):
            if f.exists():
                f.unlink()

        cdp_run._write_awake(True, "caffeinate -dimsu", pid=999)
        d = json.loads(cdp_run.AWAKE_FILE.read_text(encoding="utf-8"))
        check("写得出「已开启」", d.get("on") is True, str(d))
        check("带上 pid 和原因", d.get("pid") == 999 and "caffeinate" in d["why"], str(d))
        cdp_run._write_awake(False, "本轮已结束")
        check("收尾能改成「已结束」",
              json.loads(cdp_run.AWAKE_FILE.read_text(encoding="utf-8")).get("on") is False)

        cdp_run._note_popup("search")
        cdp_run._note_popup("search")
        cdp_run._note_popup("greet")
        p = json.loads(cdp_run.POPUP_FILE.read_text(encoding="utf-8"))
        check("弹窗按类别累计", p.get("count") == 3 and p["by"] == {"search": 2, "greet": 1}, str(p))
        check("记了最后一次时间", bool(p.get("last_at")), str(p))
    finally:
        cdp_run.AWAKE_FILE, cdp_run.POPUP_FILE = real_awake, real_popup

    page = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    check("页面有「防睡眠」状态位", 'id="awakeChip"' in page)
    check("页面有「自动关弹窗」状态位", 'id="popupChip"' in page)
    check("两枚默认收起，不占地方", page.count('hidden title="这轮') == 1)
    check("前端读 run.awake 并区分「没起来」", "run.awake" in js and "防睡眠 没开" in js)
    check("前端读 run.popup 并分类型说明", "run.popup" in js and "popup.by" in js)
    # 收工后那段也算活着（grace），所以判据从「running」放宽成「running || grace」。
    # 只看 running 的话，收工瞬间 chip 消失，用户看到 10 分钟后黑屏会以为保活没生效。
    check("空闲时不显示（没跑也没有收工保活，就没有「没开」这回事）",
          "(running || grace) && awake.on !== undefined" in js)

    print(f"\n判据 41/42：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
