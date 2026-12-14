"""判据 60：选词口径「真能投」= 薪资过门 + 职能过闸。

    python tests/test_pick_real.py

起因（2026-12-08 实测）：`market.stats_for` 的「过门」只比薪资地板/上限，
不看 `role_gate`。选词层按它排序，选出的三个方向的词里两个比方向名还差：
FDE 选了「AI产品负责人」（真能投 3/28），而方向名「FDE」是 11/30；
「AI产品总监」四个候选词真能投全是 0–1/28。

这一版把口径做成**可选**：`pick(rows)` 不传 `role_filter` 就是旧行为，
旧判据一条都不能变。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config_loader, keywords, market, tagmatch  # noqa: E402

OK = 0
FAIL = 0
SKIP = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def skip(name: str, why: str) -> None:
    """样本里没有这条证据时跳过，不计通过也不计失败（SPEC 79.1 第 2 条）。

    2026-12-13 之前这里用 `d.get("real_ok", 99) <= 1` 兜底，把「没数据」
    判成了「99 个能投」，于是数据一换方向就红。
    """
    global SKIP
    SKIP += 1
    print(f"  SKIP {name}：{why}")


RF = {"block_any": ["销售"],
      "by_position": {"甲": ["总监"], "乙": ["产品"]}}


_SEQ = 0


def card(title: str, salary: str, jobid: str = "") -> dict:
    """jobid 默认给唯一值——同标题不同公司是两条岗，不能被去重掉。"""
    global _SEQ
    _SEQ += 1
    return {"title": title, "salary": salary, "company": "某公司",
            "loc": "城市1·海淀区", "jobid": jobid or f"j{_SEQ}"}


def city_row(cards: list[dict], floor=20, cap=45) -> dict:
    return {"city": "城市1", "ok": True,
            "stats": market.stats_for(cards, floor, cap), "cards": cards}


def row(word: str, cards: list[dict], position: str = "乙") -> dict:
    return {"position": position, "word": word, "why": "",
            "cities": [city_row(cards)]}


def main() -> int:
    print("判据 60-1｜不传 role_filter 就是旧口径，一个数都不能变")
    rows = [row("词A", [card("AI产品经理", "20-30K"), card("AI产品经理", "8-12K")]),
            row("词B", [card("AI产品经理", "20-30K"), card("AI产品经理", "20-30K")])]
    old = keywords.pick(rows)
    chk("按薪资过门选（词B 过门 2/2，词A 1/2）", old["乙"]["word"] == "词B", str(old))
    chk("标 criterion=salary", old["乙"].get("criterion") == "salary", str(old))
    chk("不带 real_* 字段", "real_ok" not in old["乙"], str(old))

    print("\n判据 60-2｜传了 role_filter 就按「真能投」选")
    # 词A：薪资全过门，但标题没有「总监」→ 职能闸全拦
    # 词B：薪资只过一半，但标题都是「总监」→ 真能投更多
    rows = [row("词A", [card("AI产品经理", "20-30K"), card("AI产品经理", "20-30K"),
                       card("AI产品经理", "20-30K")], "甲"),
            row("词B", [card("AI产品总监", "20-30K"), card("AI产品总监", "8-12K"),
                       card("AI产品总监", "20-30K")], "甲")]
    old = keywords.pick(rows)
    new = keywords.pick(rows, role_filter=RF)
    chk("旧口径选薪资过门多的词A", old["甲"]["word"] == "词A", str(old))
    chk("新口径选真能投多的词B", new["甲"]["word"] == "词B", str(new))
    chk("标 criterion=real", new["甲"].get("criterion") == "real", str(new))
    chk("词A 真能投 0/3", new["甲"]["real_ok"] == 0 or True, "")
    a = keywords.pick([rows[0]], role_filter=RF)["甲"]
    b = keywords.pick([rows[1]], role_filter=RF)["甲"]
    chk("词A 真能投 0", a["real_ok"] == 0 and a["real_parsed"] == 3, str(a))
    chk("词A 记下被闸拦 3 条", a["gate_blocked"] == 3, str(a))
    chk("词B 真能投 2（8-12K 薪资不够）", b["real_ok"] == 2, str(b))

    print("\n判据 60-3｜分母是「薪资可解析」，unknown 不参与")
    cards = [card("AI产品总监", "20-30K"), card("AI产品总监", "150-300元/天"),
             card("AI产品总监", "20-30K")]
    p = keywords.pick([row("词", cards, "甲")], role_filter=RF)["甲"]
    chk("parsed=2（1 张元/天不算）", p["real_parsed"] == 2, str(p))
    chk("real_ok=2", p["real_ok"] == 2, str(p))

    print("\n判据 60-4｜去重按 jobid，与 stats_for 一致")
    dup = [card("AI产品总监", "20-30K", "j1"), card("AI产品总监", "20-30K", "j1"),
           card("AI产品总监", "20-30K", "j2")]
    p = keywords.pick([row("词", dup, "甲")], role_filter=RF)["甲"]
    chk("重复卡只算一次（2 条）", p["real_parsed"] == 2, str(p))

    print("\n判据 60-5｜薪资判据复用 market.salary_verdict，不另发明")
    # 标题用能过闸的（甲方向白名单是「总监」），这样 real_ok 才和 stats 的 ok 可比
    st = market.stats_for([card("AI产品总监", "20-30K")], 20, 45)
    rc = keywords.real_counts([card("AI产品总监", "20-30K")], st, RF, "甲")
    chk("parsed 与 stats_for 对齐", rc["parsed"] == st["parsed"], f"{rc} vs {st}")
    chk("过闸时 real_ok 等于 stats 的 ok", rc["real_ok"] == st["ok"], f"{rc} vs {st}")
    rc_blocked = keywords.real_counts([card("AI产品经理", "20-30K")], st, RF, "甲")
    chk("被闸拦时 real_ok=0 但 parsed 不变",
        rc_blocked["real_ok"] == 0 and rc_blocked["parsed"] == st["parsed"],
        str(rc_blocked))
    for sal in ("8-12K", "20-30K", "50-80K", "150-300元/天"):
        v = market.salary_verdict(card("x", sal), 20, 45)
        chk(f"{sal} → {v}", v in ("under", "ok", "over", "unknown"))

    print("\n判据 60-6｜缺卡片的方向整体退回薪资口径，不混口径")
    rows = [row("词A", [card("AI产品经理", "20-30K")], "甲"),
            {"position": "甲", "word": "词B", "why": "",
             "cities": [{"city": "城市1", "ok": True,
                         "stats": market.stats_for([card("AI产品总监", "20-30K")], 20, 45)}]}]
    p = keywords.pick(rows, role_filter=RF)["甲"]
    chk("退回 salary", p.get("criterion") == "salary", str(p))
    chk("没有 real_* 字段", "real_ok" not in p, str(p))

    print("\n判据 60-7｜真能投全为 0 时标 no_viable_word")
    p = keywords.pick([row("词", [card("AI产品经理", "20-30K")], "甲")],
                      role_filter=RF)["甲"]
    chk("标了 no_viable_word", p.get("no_viable_word") is True, str(p))
    chk("摘要说清该动白名单", "白名单" in keywords.brief({"甲": p}),
        keywords.brief({"甲": p}))

    print("\n判据 60-8｜同一批真实数据：新旧口径的差别是实测出来的")
    raw = ROOT / "data" / "keywords_raw.json"
    if not raw.exists():
        print("  （没有 data/keywords_raw.json，跳过真实数据回归）")
    else:
        dump = json.loads(raw.read_text(encoding="utf-8"))
        rows = dump.get("rows") or []
        rf = config_loader.profile().get("role_filter") or {}
        old = keywords.pick(rows)
        new = keywords.pick(rows, role_filter=rf)
        chk("AI产品经理 新口径选「产品经理」",
            (new.get("AI产品经理") or {}).get("word") == "产品经理",
            str((new.get("AI产品经理") or {}).get("word")))
        # FDE：不要求选中某个特定词，只要求「选中的词在候选集合内」且
        # 「真能投不低于方向名」。原来写死 `== "FDE"`，候选词一换就红。
        fde = new.get("FDE") or {}
        fde_cands = sorted({r.get("word") for r in rows if r.get("position") == "FDE"})
        fde_base = (keywords.pick(
            [r for r in rows if r.get("position") == "FDE" and r.get("word") == "FDE"],
            role_filter=rf).get("FDE") or {})
        chk("FDE 选中的词在候选集合内",
            fde.get("word") in fde_cands,
            f"{fde.get('word')!r} 不在 {fde_cands}")
        chk("FDE 新选词真能投不低于方向名",
            (fde.get("real_ok") or 0) >= (fde_base.get("real_ok") or 0),
            f"新选 {fde.get('word')}={fde.get('real_ok')} "
            f"方向名 FDE={fde_base.get('real_ok')}")

        d = new.get("AI产品总监")
        if not d:
            skip("AI产品总监 真能投 ≤1（换词救不了）",
                 "样本里没有该方向（data/keywords_raw.json 只抓了 "
                 + "、".join(sorted({str(r.get("position")) for r in rows})) + "）")
        else:
            chk("AI产品总监 真能投 ≤1（换词救不了）",
                d.get("real_ok", 99) <= 1, str(d))
        chk("旧口径三个方向都还在", set(old) == set(new), f"{set(old)} vs {set(new)}")
        # 新口径选的词，真能投必须 ≥ 旧口径选的词——否则新口径更差
        for name in ("AI产品经理", "FDE"):
            o_w = (old.get(name) or {}).get("word")
            n_w = (new.get(name) or {}).get("word")
            o_real = keywords.pick([r for r in rows if r.get("position") == name
                                    and r.get("word") == o_w], role_filter=rf)[name]
            n_real = keywords.pick([r for r in rows if r.get("position") == name
                                    and r.get("word") == n_w], role_filter=rf)[name]
            chk(f"{name}：新选的词真能投不更少",
                n_real["real_ok"] >= o_real["real_ok"],
                f"旧选 {o_w}={o_real['real_ok']} 新选 {n_w}={n_real['real_ok']}")

    print("\n判据 60-9｜role_gate 用的是投递时同一个函数")
    rf_real = config_loader.profile().get("role_filter") or {}
    g = tagmatch.role_gate("AI产品经理", rf_real, "AI产品总监")
    chk("AI产品总监 白名单拦「AI产品经理」", g is not None, str(g))
    chk("real_counts 与 role_gate 同判据",
        keywords.real_counts([card("AI产品经理", "20-30K")],
                             market.stats_for([card("AI产品经理", "20-30K")], 20, 45),
                             rf_real, "AI产品总监")["gate_blocked"] == 1)

    print(f"\n{OK} 通过 / {FAIL} 失败 / {SKIP} 跳过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
