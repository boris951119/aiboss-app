"""投递目标卡不能把聊天区挤没（判据 35）。

这是纯前端布局约束，用文本断言守住三条线。真实页面效果靠截图核对，
这里只防"以后改样式时把限制删了"——这类回归在单测里看不见，在页面上
要用户开口说"挡住了"才会发现。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "web" / "index.html").read_text()
JS = (ROOT / "web" / "app.js").read_text()

fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  ' + detail if detail and not ok else ''}")
    if not ok:
        fails.append(name)


def css_block(selector: str) -> str:
    """取 .goalbox 这类选择器的声明块原文。"""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", HTML)
    return m.group(1) if m else ""


goal_css = css_block(".goalbox")
chat_css = css_block(".chat")

check("目标卡有高度上限", "max-height" in goal_css, goal_css[:80])
check("目标卡内部可滚动", "overflow-y: auto" in goal_css, goal_css[:80])
check("目标卡不参与拉伸", "flex: 0 0 auto" in goal_css, goal_css[:80])

chat_min = re.search(r"min-height:\s*(\d+)px", chat_css)
check("聊天区有保底高度", bool(chat_min) and int(chat_min.group(1)) >= 140,
      chat_css[:80])

# 上限不能反过来把聊天区吃掉：38vh 是经验值，超过 60vh 就失去意义
limit = re.search(r"max-height:\s*min\((\d+)vh", goal_css)
check("上限不超过 60vh", bool(limit) and int(limit.group(1)) <= 60,
      goal_css[:80])

check("折叠态有独立样式", ".goalbox.collapsed" in HTML)
check("溢出提示存在", ".goalbox.more::after" in HTML)

check("折叠按钮绑定", 'S.goalOpen = !S.goalOpen' in JS)
check("收起时有摘要行", 'class="sum"' in JS)
check("滚动时检测是否还有内容", 'classList.toggle("more"' in JS)
check("折叠状态不写进业务数据", "state.goal.goalOpen" not in JS
      and "goal.goalOpen" not in JS)

print()
if fails:
    raise SystemExit(f"{len(fails)} 项未过: {', '.join(fails)}")
print("全部通过")
