"""判据 56｜操作台上每个按钮都要连到真功能（SPEC 45）。

用户 12-08 的原话：「这个按钮点击没反应，你现在看一下，确保我们操作台每个按钮
都和自己对应的功能进行链接」。当时点的是「AI 配满」，实际有三层问题：

  1. 按钮是连上的（有 onclick、接口也通）——所以"没反应"不是没接线；
  2. 服务端返回 `ok=false` + `note`（说明原因），前端只读 `error`，
     于是界面弹出的是「配方向失败：HTTP 200」——等于什么都没说；
  3. 模型推的两个方向都在「已删」黑名单里，全被挡掉，所以永远 0 个；
     而那份黑名单界面上哪都看不到，用户连"为什么"都无从查。

教训：**"接线了"不等于"点了有反馈"**。这组测试同时卡三件事：
  A. 静态：页面上的按钮 id、注入的按钮 id、类/属性绑定的可点元素，都有处理器；
     前端调的每个接口，服务端都有对应路由，且 HTTP 方法对得上；
  B. 语义：`api()` 必须把服务端的 `note` 当消息用（不能退化成 HTTP 200）；
  C. 行为：`goal.restore_dismissed` 清两份黑名单；`positions.suggest` 把已否决
     写进提示词，并在全被挡时给出 `reason` + `hint`。

    python tests/test_buttons_wired.py
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import goal, positions  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
PY = (ROOT / "web" / "server.py").read_text(encoding="utf-8")


def server_region(fn: str) -> str:
    """取某个方法（do_GET / do_POST）的函数体文本。"""
    i = PY.find(f"def {fn}")
    if i < 0:
        return ""
    j = PY.find("\n    def do_", i + 10)
    return PY[i:j if j > 0 else len(PY)]


GET_SRC = server_region("do_GET")
POST_SRC = server_region("do_POST")


def api_calls() -> list[tuple[str, str]]:
    """[(path, method)]：把 app.js 里每次 api("...") 的路径与 HTTP 方法挖出来。"""
    out: list[tuple[str, str]] = []
    for m in re.finditer(r'api\(\s*"(/api/[^"]+)"', JS):
        tail = JS[m.end():m.end() + 400]
        method = "POST" if re.search(r'method:\s*"POST"', tail[:300]) else "GET"
        out.append((m.group(1).split("?")[0], method))   # 去掉 ?cached=1 这类查询串
    return out


def main() -> int:
    print("判据 56-1｜页面上的按钮都有处理器（静态 id）")
    static_ids = re.findall(r'<button[^>]*\bid="([^"]+)"', HTML)
    chk("数出 16 个静态按钮", len(static_ids) == 16, str(static_ids))
    for bid in static_ids:
        # 直接绑定：$("#id").onclick = ... / .onchange = ...
        direct = re.search(rf'\$\("#{re.escape(bid)}"\)\.(onclick|onchange|oninput)', JS)
        chk(f"#{bid} 有处理器", bool(direct), "找不到 $(#id).onclick")

    print("\n判据 56-2｜渲染出来的按钮也有处理器（动态 id）")
    dyn = set(re.findall(r'<button[^>]*\bid="([^"]+)"', JS))
    # 2026-12-09：加了「立即修正搜索词」按钮 #fw_run，8 → 9。
    # 数量只是防止漏查的护栏，真正把关的是下面「每个都有处理器」那几条。
    chk("数出 9 个注入按钮", len(dyn) == 9, str(sorted(dyn)))
    for bid in sorted(dyn):
        # 允许两种写法：直接 $("#id").onclick，或先取变量再赋 onclick（g_ai / g_ok）
        direct = re.search(rf'\$\("#{re.escape(bid)}"\)', JS)
        chk(f"#{bid} 被取到并绑定", bool(direct), "找不到 $('#id')")

    print("\n判据 56-3｜类/属性绑定的可点元素（不是 <button>）")
    for sel, why in [(".pdel", "编辑态的删方向 ✕"),
                     ("[data-undel]", "「已删」里点名字恢复"),
                     # 记忆删除用的是 box.querySelectorAll("button")（都是 × 按钮）
                     ("button", "长期记忆的删除 ×"),
                     (".job", "投过的岗位卡（点开原链接）")]:
        why_sel = "renderMemory" if sel == "button" else sel
        ok_bind = (f'querySelectorAll("{sel}")' in JS) and (
            sel != "button" or "function renderMemory" in JS)
        chk(f"{why} 有绑定", ok_bind, f"缺 querySelectorAll({sel}) / {why_sel}")

    print("\n判据 56-4｜前端调的接口，服务端都有路由，且方法对得上")
    calls = api_calls()
    paths = sorted({p for p, _ in calls})
    chk("挖到 >= 12 个接口调用", len(calls) >= 12, str(len(calls)))
    for path in paths:
        chk(f"{path} 服务端有路由", f'"{path}"' in PY, "server.py 里没这个 path")
        methods = {m for p, m in calls if p == path}
        if "GET" in methods:
            chk(f"{path} 有 GET 分支", f'"{path}"' in GET_SRC, "不在 do_GET 里")
        if "POST" in methods:
            chk(f"{path} 有 POST 分支", f'"{path}"' in POST_SRC, "不在 do_POST 里")

    print("\n判据 56-5｜失败时要说人话：note 也算消息")
    chk("api() 读 note", "data.error || data.note" in JS,
        "只读 error → 服务端给 note 时会退化成 HTTP 200")
    chk("失败文案带原文", '"推方向失败：" + e.message' in JS, "失败时说不出原因")
    chk("整包挂在 error 上", "err.data = data" in JS, "调用方拿不到 hint/reason")
    chk("软失败用黄色", "const soft = !!info.reason" in JS, "全用红色会被当成系统坏了")

    print("\n判据 56-6｜「AI 配满」的三种结局都留在卡片里")
    chk("有结果行 #g_ai_msg", 'id="g_ai_msg"' in JS, "")
    chk("有 setAiMsg", "function setAiMsg" in JS, "")
    chk("pending 文案写清要等多久", "10-20 秒" in JS, "")
    chk("成功时说补了几个", "补了 ${got.length} 个" in JS, "")
    chk("失败时带 hint", "d.hint" in JS, "")
    chk("结果行有样式", ".gaimsg" in HTML, "index.html 缺 .gaimsg")
    chk("finally 里恢复按钮可点", re.search(r"finally\s*\{[^}]*g_ai", JS) is not None, "")

    print("\n判据 56-7｜「已删」黑名单可见、可恢复")
    chk("卡片里有「已删」这一行", "dismissedRow(state)" in JS, "")
    chk("恢复按钮带名字", 'data-undel="${esc(n)}"' in JS, "")
    chk("恢复走独立接口", '"/api/goal/restore"' in JS, "")
    chk("服务端有 restore 分支", '"/api/goal/restore"' in POST_SRC, "")
    chk("旧服务端要说清重启", "e.status === 404" in JS, "404 会被当成普通失败")

    # ---------------------------------------------------------------- 行为
    tmp = Path(tempfile.mkdtemp(prefix="btn_"))
    old_file = goal.GOAL_FILE
    goal.GOAL_FILE = tmp / "goal.json"
    try:
        print("\n判据 56-8｜恢复一个方向：草稿和生效两份都要清")
        goal.GOAL_FILE.write_text(json.dumps({
            "draft": {"roles": ["AI产品经理"], "positions": [
                {"name": "AI产品经理", "source": "user"}],
                "dismissed": ["AI负责人", "高级管理岗"]},
            "confirmed": {"roles": ["AI产品经理"], "positions": [
                {"name": "AI产品经理", "source": "user"}],
                "dismissed": ["AI负责人", "智能体系统产品经理"]},
        }, ensure_ascii=False), encoding="utf-8")

        st = goal.restore_dismissed("AI负责人")
        chk("草稿里没了", "AI负责人" not in st["draft"]["dismissed"], str(st["draft"]["dismissed"]))
        chk("生效里也没了", "AI负责人" not in st["confirmed"]["dismissed"],
            str(st["confirmed"]["dismissed"]))
        chk("只清点名的那个", st["draft"]["dismissed"] == ["高级管理岗"],
            str(st["draft"]["dismissed"]))
        chk("别的不动", st["confirmed"]["dismissed"] == ["智能体系统产品经理"],
            str(st["confirmed"]["dismissed"]))
        chk("位置卡不受影响", [p["name"] for p in st["draft"]["positions"]] == ["AI产品经理"],
            str(st["draft"]["positions"]))

        before = json.loads(goal.GOAL_FILE.read_text(encoding="utf-8"))
        try:
            goal.restore_dismissed("  ")
            chk("空名字要拒绝", False, "没抛 ValueError")
        except ValueError:
            chk("空名字要拒绝", True)
        after = json.loads(goal.GOAL_FILE.read_text(encoding="utf-8"))
        chk("空名字不改盘", before == after, "")

        st2 = goal.restore_dismissed("不存在的方向")
        chk("恢复没删过的名字不报错", st2["draft"]["dismissed"] == ["高级管理岗"], "")

        print("\n判据 56-9｜AI 精配：已否决写进提示词，全被挡时给原因")
        goal.GOAL_FILE.write_text(json.dumps({
            "draft": {"roles": ["AI产品经理"], "cities": ["城市1"],
                      "positions": [{"name": "AI产品经理", "source": "user",
                                     "cities": ["城市1"]}],
                      "dismissed": ["AI负责人", "AI解决方案架构师"]},
        }, ensure_ascii=False), encoding="utf-8")

        seen: list[str] = []

        def fake_chat(msgs, **kw):
            seen.append(msgs[-1]["content"])
            # 故意推两个都被删过的：这就是 12-08 的实际情形
            return {"positions": [
                {"name": "AI负责人", "why": "带过 20 人团队", "cities": ["城市1"],
                 "keywords": ["AI负责人"], "salary_min": 35},
                {"name": "AI解决方案架构师", "why": "做过政企方案", "cities": ["城市1"],
                 "keywords": ["AI解决方案架构师"], "salary_min": 30},
            ]}

        from src import llm_client
        old_chat = llm_client.chat
        llm_client.chat = fake_chat
        try:
            r = positions.suggest(n=2)
        finally:
            llm_client.chat = old_chat

        prompt = seen[0] if seen else ""
        chk("提示词带「已否决」", "已否决" in prompt, prompt[-120:])
        chk("提示词点名 AI负责人", "AI负责人" in prompt, "")
        chk("提示词点名 AI解决方案架构师", "AI解决方案架构师" in prompt, "")
        chk("结果 ok=False", r["ok"] is False, str(r))
        chk("reason=all_dropped", r.get("reason") == "all_dropped", str(r.get("reason")))
        chk("有 hint 指路", "已删" in (r.get("hint") or ""), str(r.get("hint")))
        chk("note 说清拒了几个", "拒了 2 个" in r["note"], r["note"])
        chk("一个都没进卡", r["positions"] == [], str(r["positions"]))

        print("\n判据 56-10｜AI 精配：正常推得出的时候不带 reason")
        def fake_chat2(msgs, **kw):
            return {"positions": [
                {"name": "AI产品运营", "why": "做过增长与内容，带过 5 人小组",
                 "cities": ["城市1"], "keywords": ["AI产品运营"], "salary_min": 25}]}

        llm_client.chat = fake_chat2
        try:
            r2 = positions.suggest(n=2)
        finally:
            llm_client.chat = old_chat
        chk("ok=True", r2["ok"] is True, str(r2))
        chk("补了 1 个", [p["name"] for p in r2["positions"]] == ["AI产品运营"], str(r2))
        chk("不带 reason", "reason" not in r2, str(r2.get("reason")))
        chk("新卡是 ai 来源", r2["positions"][0]["source"] == "ai", "")

        print("\n判据 56-11｜卡满了也要说清楚（这条以前是 HTTP 200）")
        goal.GOAL_FILE.write_text(json.dumps({
            "draft": {"roles": ["AI产品经理"], "cities": ["城市1"],
                      "positions": [{"name": n, "source": "user", "cities": ["城市1"]}
                                    for n in ["A岗", "B岗", "C岗", "D岗", "E岗"]]},
        }, ensure_ascii=False), encoding="utf-8")
        r3 = positions.suggest(n=2)
        chk("ok=True 但 0 个", r3["ok"] is True and r3["positions"] == [], str(r3))
        chk("note 说满了", "满了" in r3["note"], r3["note"])

    finally:
        goal.GOAL_FILE = old_file

    print(f"\n{'='*46}\n  通过 {OK} 条，失败 {FAIL} 条\n{'='*46}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
