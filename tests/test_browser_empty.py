"""判据 79：窗口被关光（端口在、页为 0）时，启动器要把 BOSS 列表页补回来。

现场（2026-12-10 09:20）：用户双击 start.command，只看到求职台，BOSS 没开。
9222 端口 200、/json/list 返回 0 个 page。旧逻辑 `if not tabs: return opened=False`
且退出码 0，启动器打印「✓ 已就绪」，`--panel` 又撞同一个空判断退回 `open`
（系统默认浏览器）。

2026-12-10 10:05 实测：这种状态下 `PUT /json/new` 能建出一个真窗口。
本文件只测函数层，不连浏览器。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import browser  # noqa: E402

FAIL = 0


def chk(name, ok, extra=""):
    global FAIL
    print(f"  {'ok  ' if ok else 'FAIL'} {name}" + (f"   [{extra}]" if extra and not ok else ""))
    if not ok:
        FAIL += 1


def with_fakes(tabs, new_tab=None, front=None):
    """替换模块级 _tabs/_new_tab/_bring_front，返回记录调用次数的 list。"""
    calls = []
    browser._tabs = lambda port: list(tabs)
    if new_tab is None:
        def new_tab(port, url):
            calls.append(url)
            return {"opened": True, "id": "new1", "url": url}
    browser._new_tab = new_tab
    browser._bring_front = front if front is not None else (lambda port, tid: True)
    return calls


ORIG = (browser._tabs, browser._new_tab, browser._bring_front)


def main() -> int:
    print("== 甲：tabs=[] （窗口被关光、进程还在）==")
    try:
        calls = with_fakes([])
        r = browser.ensure_tab(9222)
        chk("甲-1 零页面时补开，不再返回 opened=False",
            r.get("opened") is True, str(r))
        chk("甲-2 补开用的是 BOSS 列表页 URL",
            calls == [browser.HOME_URL], str(calls))

        calls = with_fakes([])
        r = browser.open_panel(9222, "http://127.0.0.1:8081/")
        chk("甲-3 open_panel 零页面时也补开（不再 ok=False 退回系统浏览器）",
            r.get("ok") is True and r.get("opened") is True, str(r))
        chk("甲-4 open_panel 补开后切了前台",
            r.get("front") is True, str(r))

        def boom(port, url):
            raise RuntimeError("Chrome 拒绝")
        calls = with_fakes([], new_tab=boom)
        r = browser.ensure_tab(9222)
        err = r.get("error", "")
        chk("甲-5 补开失败要报错，不当作成功", r.get("opened") is False, str(r))
        chk("甲-6 失败文案里说的是「补开」，不再是「端口上没有任何页面」",
            "补开" in err and "没有任何页面" not in err, err)

        print("\n== 乙：幂等没被破坏 ==")
        calls = with_fakes([{"type": "page", "url": browser.HOME_URL, "id": "a"}])
        r = browser.ensure_tab(9222)
        chk("乙-1 已有列表页时不补开", r.get("opened") is False and calls == [], f"{r} {calls}")
        chk("乙-2 顺带报出命中的页数", r.get("tabs") == 1, str(r))

        calls = with_fakes([{"type": "page", "url": "http://127.0.0.1:8081/", "id": "c"}])
        r = browser.ensure_tab(9222)
        chk("乙-3 只剩求职台时补开 BOSS（旧行为回归）",
            r.get("opened") is True and calls == [browser.HOME_URL], f"{r} {calls}")

        print("\n== 丙：失败不许冒充「已就绪」==")
        src = (ROOT / "src" / "browser.py").read_text(encoding="utf-8")
        chk("丙-1 main 里检查了 tab_error",
            'info.get("tab_error")' in src)
        i_tab = src.find('info.get("tab_error")')
        i_ok = src.find('BOSS 浏览器已就绪')
        chk("丙-2 tab_error 判断排在「已就绪」那行之前",
            i_tab != -1 and i_ok != -1 and i_tab < i_ok)

        sc = (ROOT / "start.command").read_text(encoding="utf-8")
        i_check = sc.find('src.browser "$CDP"')
        i_panel = sc.find('--panel')
        chk("丙-3 start.command 先检查浏览器、再开求职台标签",
            i_check != -1 and i_panel != -1 and i_check < i_panel)
        chk("丙-4 兜底文案说清了「补不上」这一种",
            "补不上" in sc)

        print("\n== 丁：selftest 全绿 ==")
        import subprocess
        p = subprocess.run([sys.executable, "-m", "src.browser", "--selftest"],
                           cwd=str(ROOT), capture_output=True, text=True)
        line = [l for l in p.stdout.splitlines() if "浏览器补标签" in l]
        chk("丁-1 selftest 6/6", bool(line) and "6/6" in line[0],
            line[0] if line else p.stdout[-200:])
        chk("丁-2 selftest 退出码 0", p.returncode == 0, str(p.returncode))
    finally:
        browser._tabs, browser._new_tab, browser._bring_front = ORIG

    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
