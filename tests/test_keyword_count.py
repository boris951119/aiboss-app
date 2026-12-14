"""判据 48：召回探测（--count）的计数口径。

2026-12-08 我用「FDE 召回可能只有个位数」猜了一次，实测 210+，差两个数量级。
SPEC §38 定为纪律：能测就不许猜。这组测试守的是"测出来的数是怎么算的"——
去重按 jobid、停止条件、含词率的含义、搜索失败不许装成 0 张。

    python tests/test_keyword_count.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import keyword_probe as kp  # noqa: E402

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


def card(jid: str, title: str, company: str = "某公司", salary: str = "20-30K") -> dict:
    return {"jobid": jid, "title": title, "company": company, "salary": salary}


def main() -> int:
    _run()
    print(f"\n通过 {OK} / 失败 {FAIL}")
    return 1 if FAIL else 0


def _run() -> None:
    # ------------------------------------------------------------ 词归一化
    print("== _norm：同一个词的不同写法要认成一个 ==")
    check("全角 ＦＤＥ == FDE", kp._norm("ＦＤＥ") == kp._norm("FDE"))
    check("大小写不敏感", kp._norm("Fde") == kp._norm("fde"))
    check("中间空格不算", kp._norm("A I 产品 经理") == kp._norm("AI产品经理"))
    check("空字符串不炸", kp._norm("") == "" and kp._norm(None) == "")  # type: ignore[arg-type]

    # ------------------------------------------------------------ 停止条件
    print("\n== should_stop：连续 3 次不涨才算到底 ==")
    check("刚开始（不足 4 个点）不算到底", not kp.should_stop([15]))
    check("三个数相等但还没满 4 个点 → 继续", not kp.should_stop([15, 15, 15]))
    check("连续四次相等 → 到底", kp.should_stop([15, 15, 15, 15]))
    check("涨一次后连续 3 次不涨 → 到底", kp.should_stop([15, 30, 30, 30, 30]))
    check("涨一次后只停 2 次 → 不算到底（要等第 3 次）",
          not kp.should_stop([15, 30, 30, 30]))
    check("一直在涨 → 不算到底", not kp.should_stop([15, 30, 45, 60]))
    check("涨-停-涨 → 不算到底（加载有间隔，停一次不可信）",
          not kp.should_stop([15, 30, 30, 45]))
    check("自定义 stall=2 时停 2 次即到底", kp.should_stop([15, 30, 30, 30], stall=2))

    # ------------------------------------------------------------ 去重口径
    print("\n== _merge：同 jobid 是重复，同标题不同公司不是 ==")
    pool: dict[str, dict] = {}
    kp._merge(pool, [card("j1", "AI产品经理"), card("j1", "AI产品经理")])
    check("同 jobid 只算一张", len(pool) == 1, str(len(pool)))
    kp._merge(pool, [card("j2", "AI产品经理", "另一家")])
    check("同标题不同公司算两张（同名岗是两家公司发的）", len(pool) == 2, str(len(pool)))
    kp._merge(pool, [{"title": "FDE", "company": "无ID公司", "salary": "面议"}])
    check("没有 jobid 时用「标题|公司」当键", len(pool) == 3, str(len(pool)))
    kp._merge(pool, [{"title": "FDE", "company": "无ID公司"}])
    check("同一个「标题|公司」再去一次不重复", len(pool) == 3, str(len(pool)))
    kp._merge(pool, None)
    check("None 不炸", len(pool) == 3)

    # ------------------------------------------------------------ 汇总口径
    print("\n== summarize：数出来的东西是什么 ==")
    cards = [
        card("j1", "FDE 交付工程师", "A"),
        card("j2", "FDE（前线部署工程师）", "B"),
        card("j3", "AI交付工程师", "C"),               # 不含 FDE
        card("j4", "ＦＤＥ 全栈工程师", "D"),           # 全角，应算含词
        card("j5", "交付总监", "E", "面议"),            # 薪资不可读
        card("j6", "AI产品经理", "F", "30-60K·15薪"),
    ]
    p: dict[str, dict] = {}
    kp._merge(p, cards)
    d = kp.summarize("FDE", "城市1", p, [3, 6])
    check("unique = 6", d["unique"] == 6, str(d["unique"]))
    check("含词率 3/6 = 0.5（全角算命中，AI交付工程师不算）",
          d["word_ratio"] == 0.5, str(d["word_ratio"]))
    check("公司数 6 家", d["companies"] == 6, str(d["companies"]))
    check("「面议」不计入薪资可读", d["salary_parsed"] == 5, str(d["salary_parsed"]))
    check("trail 原样保留（复现增长曲线）", d["trail"] == [3, 6])
    check("从 3 涨到 6 → grew=True", d["grew"] is True)
    check("titles 只留前 12 条", len(d["titles"]) <= 12, str(len(d["titles"])))

    d2 = kp.summarize("FDE", "城市1", {}, [])
    check("空池不炸：unique=0、含词率 0", d2["unique"] == 0 and d2["word_ratio"] == 0.0)
    check("空池 p50 为 None（不能编一个数）", d2["p50_high"] is None, str(d2["p50_high"]))
    check("不给方向时不算过闸（不许凭空填 0）", "gate_pass" not in d2, str(list(d2)))

    # ---------------------------------------------------------- 过闸：能用几张
    print("\n== summarize + position：回答「这词能用几张」 ==")
    from src import config_loader  # noqa: E402

    rf = config_loader.profile().get("role_filter") or {}
    mix = {}
    kp._merge(mix, [
        card("m1", "AI产品总监", "A"),
        card("m2", "AI产品经理", "B"),
        card("m3", "高级管理", "C"),
        card("m4", "行政管理岗", "D"),
    ])
    d3 = kp.summarize("AI产品总监", "城市1", mix, [4], position="高级管理岗", rf=rf)
    check("高级管理岗白名单：总监放、经理拦、通用管理拦",
          d3["gate_pass"] == 1, f"{d3.get('gate_pass')} {d3.get('gate_examples')}")
    check("过闸率 = 1/4", d3["gate_pass_ratio"] == 0.25, str(d3.get("gate_pass_ratio")))
    check("过闸样例只列放行的", d3.get("gate_examples") == ["AI产品总监"],
          str(d3.get("gate_examples")))

    d4 = kp.summarize("AI产品总监", "城市1", mix, [4], position="AI产品经理", rf=rf)
    check("换成产品方向：含「产品」的两条都放（子串口径，总监也算产品岗）",
          d4["gate_pass"] == 2, f"{d4.get('gate_pass')} {d4.get('gate_examples')}")
    check("同一条「AI产品总监」在两个方向下场不同（1 vs 2），说明白名单是按方向判的",
          d3["gate_pass"] != d4["gate_pass"], f"{d3['gate_pass']} vs {d4['gate_pass']}")

    # ------------------------------------------------------------ 真实流程（假 CDP）
    print("\n== count_recall：滚动、停止、失败不许装成 0 张 ==")

    class FakeCdp:
        def __init__(self, batches, ok=True):
            self.batches = list(batches)
            self.wheels = 0
            self.ok = ok

        async def goto_search(self, city, word):
            return self.ok

        async def dismiss_greet_dialog(self, wait=0):
            return None

        async def list_cards(self):
            return self.batches.pop(0) if self.batches else []

        class _C:
            def __init__(self, outer):
                self.outer = outer

            async def wheel(self, a, b, c):
                self.outer.wheels += 1

        @property
        def cdp(self):
            return FakeCdp._C(self)

    # 一屏 3 张，第二屏 +3，之后不再涨 → 应在第 4 次循环判定到底
    b = [
        [card("a1", "FDE"), card("a2", "FDE"), card("a3", "FDE")],
        [card("a4", "FDE"), card("a5", "FDE"), card("a6", "FDE")],
        [card("a4", "FDE"), card("a5", "FDE"), card("a6", "FDE")],
        [card("a4", "FDE"), card("a5", "FDE"), card("a6", "FDE")],
    ]
    r = FakeCdp(b)
    out = asyncio.run(kp.count_recall(r, "城市1", "FDE", max_scrolls=10, pause=0))
    check("到底就停，不滚满 10 屏", r.wheels <= 4, f"wheel={r.wheels}")
    check("去重后 6 张（重复卡不重复计）", out["unique"] == 6, str(out["unique"]))
    check("到底时 hit_limit=False", out.get("hit_limit") is False, str(out.get("hit_limit")))

    # 一直有新卡 → 滚满上限，并明确标"没到底"
    b2 = [[card(f"b{i}", "FDE") for i in range(i * 3, i * 3 + 3)] for i in range(10)]
    r2 = FakeCdp(b2)
    out2 = asyncio.run(kp.count_recall(r2, "城市1", "FDE", max_scrolls=3, pause=0))
    check("滚满上限即停", r2.wheels == 3, f"wheel={r2.wheels}")
    check("没到底时 hit_limit=True（不能说成总数）",
          out2.get("hit_limit") is True, str(out2.get("hit_limit")))
    check("上限 3 屏至少 9 张", out2["unique"] >= 9, str(out2["unique"]))

    r3 = FakeCdp([], ok=False)
    out3 = asyncio.run(kp.count_recall(r3, "城市1", "FDE", max_scrolls=5, pause=0))
    check("搜索失败 → ok=False，不许报 0 张当结论",
          out3["ok"] is False and "reason" in out3, str(out3))
    check("失败时 unique 为 0 但带 reason 区分", out3["unique"] == 0)


if __name__ == "__main__":
    sys.exit(main())
