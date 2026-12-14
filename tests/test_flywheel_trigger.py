"""判据 61：飞轮自动闭环（每 20 条触发 + 小方向降级 + 写回目标卡）。

    python tests/test_flywheel_trigger.py

2026-12-09 用户定：「50 条确实有点多，那就 20 条然后混合吧」。
「混合」= 全局计数到 20 就跑，跑的时候把所有攒够 min_hits 的方向一起修
——大方向频繁修，小方向慢但至少会动。

这一刀补的是**触发和写回**。到它之前 `flywheel.mine()` 能挖词、
`keywords.pick()` 能选词，但没有任何东西会去调它们：全仓只有
`keyword_probe.py` 这个手工脚本用，`web/server.py` 只有一个只读的
`GET /api/keywords`。投成记录一直在长，搜索词永远是人手填的那几个。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import autotune, flywheel, goal  # noqa: E402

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


def rec(title: str, position: str, **kw) -> dict:
    d = {"title": title, "position": position, "greeted": True, "dry": False,
         "set": "live", "time": "2026-12-09T10:00:00"}
    d.update(kw)
    return d


def _write(tmp: Path, rows: list[dict]) -> Path:
    (tmp / "visual_20261209.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return tmp


def _rows(n: int, position: str = "AI产品经理",
          title: str = "AI产品经理") -> list[dict]:
    return [rec(title, position) for _ in range(n)]


# ------------------------------------------------------------------ 计数与触发
def test_count() -> None:
    print("\n[计数] 只数真投成的 live 记录")
    with tempfile.TemporaryDirectory() as d:
        p = _write(Path(d), [
            rec("AI产品经理", "AI产品经理"),                       # 算
            rec("AI产品经理", "AI产品经理", greeted=False),         # 没发出去，不算
            rec("AI产品经理", "AI产品经理", dry=True),              # 空跑，不算
            rec("AI产品经理", "AI产品经理", **{"set": "dry"}),      # 空跑集，不算
            rec("AI产品经理", ""),                                  # 没记方向，仍算一条
        ])
        chk("5 条里只数出 2 条真投成", flywheel.total_greeted(p) == 2,
            str(flywheel.total_greeted(p)))


def test_trigger() -> None:
    print("\n[触发] 增量到 20 才跑，且跑完清零")
    with tempfile.TemporaryDirectory() as d:
        p = _write(Path(d), _rows(19))
        old = flywheel.STATE_FILE
        flywheel.STATE_FILE = Path(d) / "fw.json"
        try:
            st = flywheel.status(p)
            chk("19 条时 due=False", st["due"] is False, str(st))
            chk("19 条时 remaining=1", st["remaining"] == 1, str(st["remaining"]))

            _write(p, _rows(20))
            st = flywheel.status(p)
            chk("20 条时 due=True", st["due"] is True, str(st))
            chk("20 条时 remaining=0", st["remaining"] == 0, str(st["remaining"]))

            flywheel.mark_run(20, {"ok": True, "at": "2026-12-09T10:00:00",
                                   "brief": "测试"})
            st = flywheel.status(p)
            chk("跑完后 since 归零", st["since"] == 0, str(st["since"]))
            chk("跑完后 due=False", st["due"] is False, str(st))
            chk("跑完后 remaining 回到 20", st["remaining"] == 20, str(st["remaining"]))

            # 关键：触发看的是**增量**，不是总数。总数只会越来越大，
            # 拿总数比阈值的话第二次永远不会再触发。
            _write(p, _rows(25))
            st = flywheel.status(p)
            chk("再投 5 条：since=5、due=False（不是拿总数 25 比 20）",
                st["since"] == 5 and st["due"] is False, str(st))

            _write(p, _rows(40))
            st = flywheel.status(p)
            chk("再投够 20 条：due 再次为真", st["due"] is True, str(st))
        finally:
            flywheel.STATE_FILE = old


def test_shrink() -> None:
    print("\n[触发] 记录被删导致总数变小，基准要跟着降")
    with tempfile.TemporaryDirectory() as d:
        p = _write(Path(d), _rows(30))
        old = flywheel.STATE_FILE
        flywheel.STATE_FILE = Path(d) / "fw.json"
        try:
            flywheel.mark_run(30, {"ok": True, "at": "x", "brief": "y"})
            _write(p, _rows(5))          # 换口径/清数据后只剩 5 条
            st = flywheel.status(p)
            chk("since 不会变成负数", st["since"] >= 0, str(st["since"]))
            chk("last_total 被拉回当前值", st["last_total"] == 5, str(st["last_total"]))
        finally:
            flywheel.STATE_FILE = old


def test_fail_also_marks() -> None:
    print("\n[触发] 失败也要记账，否则每轮收工都白搜一遍")
    with tempfile.TemporaryDirectory() as d:
        p = _write(Path(d), _rows(25))
        old = flywheel.STATE_FILE
        flywheel.STATE_FILE = Path(d) / "fw.json"
        try:
            flywheel.mark_run(25, {"ok": False, "at": "x",
                                   "error": "搜索没成功", "brief": "失败"})
            st = flywheel.status(p)
            chk("失败后 since 归零", st["since"] == 0, str(st["since"]))
            chk("失败后不会立刻又 due", st["due"] is False, str(st))
            chk("失败记进 history", st["history"][-1]["ok"] is False,
                str(st["history"][-1]))
        finally:
            flywheel.STATE_FILE = old


# ------------------------------------------------------------------ 小方向降级
def test_adaptive() -> None:
    print("\n[降级] 样本 <10 的方向降到 min_hits=1 并标低置信")
    with tempfile.TemporaryDirectory() as d:
        rows = _rows(12, "AI产品经理", "AI产品经理")
        # 小方向必须用**不同标题**：同一个标题投 3 次会让那个词 hits=3，
        # min_hits=2 拦不住，测不出降级。真实数据里 FDE 那 3 条就是三个不同
        # 标题（「FDE落地工程师」「软件交付总监」…），每词各 1 票。
        rows += [rec("FDE落地工程师", "FDE"), rec("软件交付总监", "FDE"),
                 rec("AI交付工程师", "FDE")]
        rows += [rec("AI产品总监", "AI产品总监")]
        p = _write(Path(d), rows)

        strict = flywheel.mine(p, min_hits=2)
        chk("严格口径下 FDE 提不出词", "FDE" not in strict, str(list(strict)))
        chk("严格口径下 AI产品总监 提不出词", "AI产品总监" not in strict,
            str(list(strict)))
        chk("严格口径下大方向正常出词", "AI产品经理" in strict, str(list(strict)))

        loose = flywheel.mine(p, min_hits=2, adaptive=True)
        chk("降级后 FDE 出词了", "FDE" in loose, str(list(loose)))
        chk("降级后 AI产品总监 出词了", "AI产品总监" in loose, str(list(loose)))
        chk("FDE 的词标了低置信",
            all(c["low_confidence"] for c in loose["FDE"]), str(loose.get("FDE")))
        chk("大方向的词不标低置信",
            all(not c["low_confidence"] for c in loose["AI产品经理"]),
            str(loose["AI产品经理"][:1]))
        # 降级只影响小方向：12 条的大方向仍按 min_hits=2 算，
        # 不会出现「adaptive 把所有方向的门槛都松了」。
        big = {c["word"]: c["hits"] for c in loose["AI产品经理"]}
        chk("大方向仍卡 min_hits=2（只出 12 次的词）",
            all(h >= 2 for h in big.values()), str(big))


# ------------------------------------------------------------------ 候选与写回
def test_candidates() -> None:
    print("\n[候选] 方向名永远第一（对照组），飞轮候选跟在后面")
    groups = [{"position": "AI产品经理", "cities": ["城市1"]},
              {"position": "FDE", "cities": ["城市2"]}]
    mined = {"AI产品经理": [{"word": "产品经理", "from": "greeted", "hits": 11},
                            {"word": "智能体产品经理", "from": "greeted", "hits": 5}],
             "FDE": [{"word": "FDE落地工程师", "from": "greeted", "hits": 1}]}
    cand = autotune._candidates(groups, mined)
    chk("两个方向都有候选", set(cand) == {"AI产品经理", "FDE"}, str(list(cand)))
    chk("第一个是方向名本身", cand["AI产品经理"][0]["word"] == "AI产品经理",
        str(cand["AI产品经理"][0]))
    chk("方向名标 from=name", cand["AI产品经理"][0]["from"] == "name",
        str(cand["AI产品经理"][0]))
    chk("飞轮候选跟在后面",
        [c["word"] for c in cand["AI产品经理"][1:]] == ["产品经理", "智能体产品经理"],
        str([c["word"] for c in cand["AI产品经理"]]))
    # 没挖出词的方向不进候选：没有对照组的比较毫无意义。
    cand2 = autotune._candidates(groups, {"AI产品经理": mined["AI产品经理"]})
    chk("没挖出词的方向不进候选", "FDE" not in cand2, str(list(cand2)))


def test_apply() -> None:
    print("\n[写回] 写 confirmed、记 ai_word、有未确认改动时不动")
    old_file = goal.GOAL_FILE
    with tempfile.TemporaryDirectory() as d:
        goal.GOAL_FILE = Path(d) / "goal.json"
        try:
            card = {"roles": ["AI产品经理"], "cities": ["城市1"],
                    "salary_min": 20, "salary_max": 45, "city_floors": {"城市1": 20},
                    "positions": [{"name": "AI产品经理",
                                   "keywords": ["AI产品经理"],
                                   "cities": ["城市1"], "salary_min": 20,
                                   "source": "user", "locked": True, "why": "",
                                   "ai_word": {}}],
                    "dismissed": [], "exclude_directions": [],
                    "exclude_companies": [], "search_keywords": [], "notes": ""}
            goal.save(draft=card, confirmed=card)

            picked = {"AI产品经理": {"word": "产品经理", "criterion": "real",
                                     "ok_ratio": 0.7, "p50_high": 30,
                                     "real_ok": 22, "real_parsed": 30,
                                     "why": "已投成 11 次"}}
            r = autotune.apply_to_card(picked)
            chk("写回成功", r["ok"] and len(r["changed"]) == 1, str(r))
            chk("记下改之前的词", r["changed"][0]["before"] == ["AI产品经理"],
                str(r["changed"][0]))
            after = goal.load()["confirmed"]["positions"][0]
            chk("confirmed 的第一关键词换成了新词",
                after["keywords"][0] == "产品经理", str(after["keywords"]))
            chk("ai_word 记了依据", "飞轮自动修正" in (after["ai_word"].get("why") or ""),
                str(after["ai_word"]))
            chk("ai_word 记了时间", bool(after["ai_word"].get("at")),
                str(after["ai_word"]))

            # 选出来的还是原来那个词 → 不算改动，不写盘。
            # 先把草稿同步成已确认，否则 dirty=True 会被上一条规则拒掉，
            # 测的就不是「同词」这条分支了。
            goal.save(draft=goal.load()["confirmed"],
                      confirmed=goal.load()["confirmed"])
            r2 = autotune.apply_to_card({"AI产品经理": {"word": "产品经理",
                                                        "criterion": "real"}})
            chk("同词不算改动", r2["ok"] and not r2["changed"], str(r2))
            chk("同词时不写盘", goal.load()["confirmed"]["positions"][0]["keywords"][0]
                == "产品经理", str(goal.load()["confirmed"]["positions"][0]["keywords"]))

            # draft ≠ confirmed 时必须拒绝：用户正在改口径，
            # 这时候写 confirmed，他一确认就被草稿覆盖，白改一场。
            goal.save_draft({"cities": ["城市2"]})
            r3 = autotune.apply_to_card(picked)
            chk("有未确认改动时拒绝写回", r3["ok"] is False, str(r3))
            chk("拒绝时说清原因", "未确认" in (r3.get("reason") or ""), str(r3))
            chk("拒绝时不改 confirmed",
                goal.load()["confirmed"]["positions"][0]["keywords"][0] == "产品经理",
                str(goal.load()["confirmed"]["positions"][0]["keywords"]))
        finally:
            goal.GOAL_FILE = old_file


def test_plan() -> None:
    print("\n[干跑] 不搜索不写盘，说清会搜几次")
    p = autotune.plan()
    chk("计划里带触发状态", "due" in p and "remaining" in p, str(list(p)[:8]))
    chk("计划里带会搜的组", isinstance(p.get("groups"), list), str(type(p.get("groups"))))
    chk("搜索次数按 词数 × 城市数 算",
        p["will_search"] == sum(len(g["words"]) * g["cities"] for g in p["groups"]),
        f"{p['will_search']} vs {sum(len(g['words']) * g['cities'] for g in p['groups'])}")
    # 只有一个候选词且和方向名同名时不能重复计一次搜索。
    for g in p["groups"]:
        chk(f"{g['position']} 的词已去重", len(g["words"]) == len(set(g["words"])),
            str(g["words"]))


def main() -> int:
    test_count()
    test_trigger()
    test_shrink()
    test_fail_also_marks()
    test_adaptive()
    test_candidates()
    test_apply()
    test_plan()
    print(f"\n通过 {OK} / 失败 {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
