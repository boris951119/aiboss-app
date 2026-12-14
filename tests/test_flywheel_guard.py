"""判据 67：飞轮整条链在「搜索失败」时不许产出结论（SPEC 54.3 ③④）。

`test_search_verify.py` 测的是**单个动作**（goto_search 判不判成功）。
这个文件测的是**上游会不会被污染**：

    collect() 把失败记成 ok:False / stats:None
        → pick() 只收有 stats 的城市 → 该方向不进 picked
        → apply_to_card() 找不到 hit → confirmed 一个字节都不动
        → run() 的 brief 必须自己说出「几次搜索失败」

为什么值得单开一个文件：这条链是**隐式**的——没有任何一处写着
"如果搜索失败就别写回"，它是靠各个函数的自然行为串起来的。
隐式链最怕后来人顺手改动一处，所以用测试把它钉住。

运行：`.venv/bin/python tests/test_flywheel_guard.py`
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import autotune, goal, keywords  # noqa: E402

FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def card(i: int) -> dict:
    return {"i": i, "jobid": f"j{i}", "title": f"AI产品经理{i}", "salary": "20-30K",
            "company": f"公司{i}", "loc": "城市1", "applied": False, "x": 700, "y": 400}


class fake_runner:
    """按 (city, word) 决定这次搜索成不成。"""

    def __init__(self, ok_map: dict[tuple[str, str], bool], cards: list[dict]):
        self.ok_map = ok_map
        self.cards = cards
        self.cdp = None
        self.calls: list[tuple[str, str]] = []

    async def goto_search(self, city: str, word: str) -> bool:
        self.calls.append((city, word))
        return bool(self.ok_map.get((city, word), True))

    async def apply_filters(self, pairs):
        return []

    async def dismiss_greet_dialog(self, wait: float = 0):
        return False

    async def list_cards(self):
        return self.cards


# ---------------------------------------------------------------- collect
def t_collect() -> list[dict]:
    print("\n判据 67-7｜collect：搜索失败的城市不许带 stats 回来")
    groups = [{"position": "AI解决方案专家", "cities": ["城市1", "城市2"]}]
    cand = {"AI解决方案专家": [{"word": "AI解决方案专家", "why": "对照组"},
                              {"word": "产品经理", "why": "飞轮候选"}]}
    floors = {"AI解决方案专家": {"城市1": 20, "城市2": 15}}

    ok_map = {
        ("城市1", "AI解决方案专家"): True,
        ("城市2", "AI解决方案专家"): False,     # 城市弹窗里没有城市2
        ("城市1", "产品经理"): False,            # URL 里 query 还是旧词
        ("城市2", "产品经理"): False,
    }
    r = fake_runner(ok_map, [card(i) for i in range(12)])
    rows = asyncio.run(autotune.collect(groups, cand, floors, 45.0, runner=r))

    check("两个候选词都产出了行", len(rows) == 2, str(len(rows)))
    by_word = {x["word"]: x for x in rows}

    first = by_word.get("AI解决方案专家") or {}
    cities1 = {c["city"]: c for c in (first.get("cities") or [])}
    check("成功的城市有 stats", (cities1.get("城市1") or {}).get("stats") is not None,
          str(cities1.get("城市1")))
    check("失败的城市 stats 为 None", (cities1.get("城市2") or {}).get("stats") is None,
          str(cities1.get("城市2")))
    check("failed 只数失败的城", first.get("failed") == 1, str(first.get("failed")))

    second = by_word.get("产品经理") or {}
    check("全失败时 stats 全 None",
          all(c.get("stats") is None for c in (second.get("cities") or [])),
          str(second.get("cities")))
    check("全失败 failed == 2", second.get("failed") == 2, str(second.get("failed")))
    check("失败的城市仍然留档（不静默丢）",
          len(second.get("cities") or []) == 2, str(second.get("cities")))
    return rows


# ---------------------------------------------------------------- pick
def t_pick(rows: list[dict]) -> None:
    print("\n判据 67-8｜pick：全失败的方向不进结果")
    picked = keywords.pick(rows, role_filter=None)
    check("有 stats 的方向被选中", "AI解决方案专家" in picked, str(list(picked)))
    check("选中的词是成功那个（不是失败的「产品经理」）",
          (picked.get("AI解决方案专家") or {}).get("word") == "AI解决方案专家",
          str((picked.get("AI解决方案专家") or {}).get("word")))

    all_fail = [{"position": "AI解决方案专家", "word": "产品经理", "why": "候选",
                 "cities": [{"city": "城市1", "ok": False, "stats": None}], "failed": 1}]
    check("整行全失败 → 该方向完全不出现",
          "AI解决方案专家" not in keywords.pick(all_fail, role_filter=None), "")


# ---------------------------------------------------------------- run
def t_run() -> None:
    print("\n判据 67-9｜run：brief 要说清「几次搜索失败」，且不写回")

    calls: dict = {}
    # run() 会把 rows 落到 data/keywords_raw.json。测试必须把它指到临时目录，
    # 否则一次单测就会把飞轮上一次的真实快照覆盖成假数据
    # （2026-12-09 18:21 真的踩了：跑完这个文件，keywords_raw.json 只剩 1 行
    #   测试数据，test_pick_real 的判据 60-8 当场从 2 条红变 3 条红）。
    tmpdir = Path(tempfile.mkdtemp(prefix="aiboss_test_"))
    orig = (autotune._groups, autotune._candidates, autotune.collect,
            keywords.pick, keywords.save, autotune.apply_to_card,
            autotune.flywheel.mark_run, autotune.flywheel.status, autotune.RAW)

    before = json.dumps(goal.load().get("confirmed") or {}, ensure_ascii=False)

    async def fake_collect(groups, cand, floors, cap, runner=None):
        return [{"position": "AI解决方案专家", "word": "产品经理", "why": "候选",
                 "cities": [{"city": "城市1", "ok": False, "stats": None},
                            {"city": "城市2", "ok": False, "stats": None}],
                 "failed": 2}]

    def fake_mark(total, res):
        calls["res"] = res
        return res

    try:
        autotune._groups = lambda: [{"position": "AI解决方案专家", "cities": ["城市1", "城市2"]}]
        autotune._candidates = lambda g, m: {"AI解决方案专家": [{"word": "产品经理"}]}
        autotune.collect = fake_collect
        keywords.pick = lambda rows, role_filter=None: {}
        keywords.save = lambda picked, rows, criterion="": None
        autotune.apply_to_card = lambda picked: {"ok": True, "changed": [],
                                                 "reason": "（测试替身）"}
        autotune.flywheel.mark_run = fake_mark
        autotune.flywheel.status = lambda every=20: {
            "due": True, "since": 25, "total": 221, "every": every,
            "last_total": 196, "last_run_at": None, "last_result": None,
            "remaining": 0}
        autotune.RAW = tmpdir / "keywords_raw.json"

        res = asyncio.run(autotune.run(force=True))
    finally:
        (autotune._groups, autotune._candidates, autotune.collect,
         keywords.pick, keywords.save, autotune.apply_to_card,
         autotune.flywheel.mark_run, autotune.flywheel.status,
         autotune.RAW) = orig

    check("failed 计数进了结果", res.get("failed") == 2, str(res.get("failed")))
    check("brief 里说明了搜索失败",
          "2 次搜索失败" in (res.get("brief") or ""), res.get("brief") or "")
    check("brief 没有假装给出结论", "结论只基于成功的那部分" in (res.get("brief") or ""),
          res.get("brief") or "")
    check("落盘写到了临时目录（没污染 data/）",
          (tmpdir / "keywords_raw.json").exists(), str(tmpdir))
    written = json.loads((tmpdir / "keywords_raw.json").read_text(encoding="utf-8"))
    check("临时落盘里带着 failed", written.get("failed") == 2, str(written.get("failed")))
    after = json.dumps(goal.load().get("confirmed") or {}, ensure_ascii=False)
    check("confirmed 没被动过", before == after)
    shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------- 落盘
def t_raw(rows: list[dict]) -> None:
    print("\n判据 67-10｜keywords_raw.json 能说清缺了哪几格")
    payload = {"ts": "test", "rows": rows,
               "failed": sum(int(r.get("failed") or 0) for r in rows)}
    dumped = json.loads(json.dumps(payload, ensure_ascii=False))
    check("顶层有 failed", dumped.get("failed") == 3, str(dumped.get("failed")))
    check("每行保留 cities 的 ok 标记",
          all("ok" in c for r in dumped["rows"] for c in r["cities"]), "")


def main() -> int:
    logging.disable(logging.CRITICAL)
    print("判据 67｜飞轮在搜索失败时不许产出结论（SPEC 54）")
    rows = t_collect()
    t_pick(rows)
    t_run()
    t_raw(rows)
    print(f"\n{'全部通过' if not FAIL else f'失败 {FAIL} 条'}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
