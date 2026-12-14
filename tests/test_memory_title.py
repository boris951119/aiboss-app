"""判据 114：记忆条目带 title，且页面删一条不会把它抹掉（SPEC §74）。

背景（2026-12-11 21:57 用户原话「长记忆的这种显示方式不太好，用户看起来看不懂」）：
页面上 7 条决策原样平铺，3-6 条是施工语（§62.1 / dirty 永真 / by_city），
0/1/2 是同一件事的三个版本，33 字和 130 字同样字号。

钉住五件事：
  1. 给了 title 就原样存、原样读；
  2. 只给 text 时，自动算出的 title ≤20 字、取自首句；
  3. 老格式条目（只有 ts/text）现算 title 非空，text 一字未动；
  4. **往返不丢**：页面删一条走 /api/memory → save_memory 整份重存，
     title 不能在这一步被抹掉（goal.py 原来只认 ts/text）；
  5. memory_brief() 注入 prompt 时只出 title，不出施工语。

    python tests/test_memory_title.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import goal  # noqa: E402

OK = 0
FAIL = 0

# 写临时文件：不许碰 data/ui/goal.json（真实目标卡，投递读它）
_TMP = tempfile.mkdtemp(prefix="aiboss_mem_")
goal.GOAL_FILE = Path(_TMP) / "goal.json"

LONG = ("按供给重定城市底线：城市2 15K → 13K，今日城市2 1310 张曝光、416 个新岗全被 15K 砍掉，"
        "上限中位数 11K；13K 档可放行 17 个。城市1维持 §62.1 卡优先。")


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def reset(memory: dict) -> None:
    goal.save(memory=memory)


def main() -> int:
    print("== 1. 给了 title：原样存、原样读 ==")
    reset({"preferences": [], "decisions": []})
    goal.add_decision(LONG, title="城市2下限降到 13K，城市1不动")
    dec = goal.load()["memory"]["decisions"]
    check("存了 1 条", len(dec) == 1, dec)
    check("title 原样", dec[0]["title"] == "城市2下限降到 13K，城市1不动", dec[0].get("title"))
    check("text 原样", dec[0]["text"] == LONG, dec[0].get("text"))
    check("ts 有值", bool(dec[0]["ts"]), dec[0].get("ts"))
    check("可见标题 = 写入的 title", goal._dec_title(dec[0]) == "城市2下限降到 13K，城市1不动",
          goal._dec_title(dec[0]))

    print("\n== 2. 不给 title：自动算，≤20 字、取自首句 ==")
    reset({"preferences": [], "decisions": []})
    goal.add_decision("目标收敛到AI产品经理，城市为城市1和城市2，薪资范围15-45K。补充一句细节。")
    d = goal.load()["memory"]["decisions"][0]
    title = goal._dec_title(d)
    check(f"自动 title ≤20 字（{len(title)}）", len(title) <= 20, title)
    check("取自首句（不含后面的「补充一句」）", "补充" not in title, title)
    check("auto title 非空", bool(title.strip()), title)
    check("auto title 不是纯空白/标点", title.strip(" ，。、") != "", repr(title))

    print("\n== 3. 老格式（只有 ts/text）：现算不炸，text 不动 ==")
    old = {"ts": "2026-12-04T21:50:00",
           "text": "目标收敛到AI产品经理，城市为城市1和城市2，薪资范围15-45K"}
    t3 = goal._dec_title(old)
    check("老条目 title 非空", bool(t3), t3)
    check(f"老条目 title ≤20 字（{len(t3)}）", len(t3) <= 20, t3)
    check("老条目 text 未被修改", old["text"].startswith("目标收敛到AI产品经理"), old["text"])
    check("空条目不炸", goal._dec_title({}) == "" and goal._dec_title({"text": ""}) == "",
          goal._dec_title({}))

    print("\n== 4. 往返不丢：页面删一条 → save_memory 整份重存 ==")
    reset({"preferences": [], "decisions": []})
    goal.add_decision("A 的原文", title="A 的短标题")
    goal.add_decision("B 的原文", title="B 的短标题")
    goal.add_decision("C 的原文", title="C 的短标题")
    dec_ = goal.load()["memory"]["decisions"]
    check("存了 3 条", len(dec_) == 3, len(dec_))
    # 模拟页面删掉第 2 条：前端把剩余整份 decisions POST 回来
    kept = [d.copy() for d in dec_ if d["text"] != "B 的原文"]
    goal.save_memory({"decisions": kept})
    after = goal.load()["memory"]["decisions"]
    check("删后剩 2 条", len(after) == 2, [x.get("text") for x in after])
    check("A 的 title 还在", after[0].get("title") == "A 的短标题", after[0])
    check("C 的 title 还在", after[1].get("title") == "C 的短标题", after[1])
    check("A 的 text 还在", after[0].get("text") == "A 的原文", after[0])
    check("B 真的没有残留", all(x.get("text") != "B 的原文" for x in after), after)

    print("\n== 5. memory_brief 只出 title，不出施工语 ==")
    reset({"preferences": [], "decisions": []})
    goal.add_decision(LONG, title="城市2下限降到 13K")
    goal.add_decision("把 draft 的 keywords/ai_word 对齐到 confirmed，导致 dirty 永真（SPEC 72）",
                      title="飞轮改词不再自己卡住")
    brief = goal.memory_brief()
    check("brief 含 title 1", "城市2下限降到 13K" in brief, brief)
    check("brief 含 title 2", "飞轮改词不再自己卡住" in brief, brief)
    for bad in ("§62.1", "dirty", "by_city", "keywords", "ai_word", "confirmed"):
        check(f"brief 不含「{bad}」", bad not in brief, brief)
    check("brief 长度 < 120 字（6 条 × 20 上限 + 前缀）", len(brief) < 120, len(brief))

    print(f"\n判据 114：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
