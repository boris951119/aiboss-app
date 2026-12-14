"""判据 110：飞轮写回后不留 dirty，且第二次仍能写（SPEC §72）。

用临时 goal 文件，不碰真实 data/ui/goal.json。
2026-12-11 实撞：10:34 飞轮写进 confirmed，draft 没动 → dirty=True →
13:18 算完却报「你有未确认的目标改动，飞轮先不动」。
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import autotune, goal  # noqa: E402

ok = fail = 0


def check(name, got, want):
    global ok, fail
    if got == want:
        ok += 1
        print(f"  PASS {name}: {got!r}")
    else:
        fail += 1
        print(f"  FAIL {name}: got {got!r}, want {want!r}")


def card(name, kw):
    # 2026-12-11（SPEC §75）：薪资范围在 city_bands，不再有 salary_min/cities。
    return {"name": name, "keywords": [kw], "city_bands": {"城市1": {}},
            "source": "user", "locked": True,
            "why": "判据 110 构造卡", "ai_word": {}}


def doc():
    cards = [card("FDE", "FDE"), card("AI产品经理", "AI产品经理")]
    return {"confirmed": {"positions": [dict(c) for c in cards],
                          "roles": [c["name"] for c in cards]},
            "draft": {"positions": [dict(c) for c in cards],
                      "roles": [c["name"] for c in cards]},
            "memory": {"preferences": [], "decisions": []}, "said": []}


tmp = Path(tempfile.mkdtemp(prefix="goal110_"))
path = tmp / "goal.json"
orig = goal.GOAL_FILE
goal.GOAL_FILE = path

hit1 = {"word": "FDE工程师", "ok_ratio": 0.79, "p50_high": 30, "why": "真搜验证",
        "criterion": "real", "real_ok": 11, "real_parsed": 14}
hit2 = {"word": "前沿部署工程师", "ok_ratio": 0.71, "p50_high": 30, "why": "真搜验证",
        "criterion": "real", "real_ok": 10, "real_parsed": 14}

try:
    print("== 起点：draft 与 confirmed 一致，dirty=False ==")
    path.write_text(json.dumps(doc(), ensure_ascii=False), encoding="utf-8")
    check("起点 dirty", goal.load()["dirty"], False)

    print("== ① 第一次写回 ==")
    r1 = autotune.apply_to_card({"FDE": hit1})
    check("ok", r1["ok"], True)
    check("changed 条数", len(r1["changed"]), 1)

    print("== ② 写后不留 dirty ==")
    st = goal.load()
    check("dirty", st["dirty"], False)

    print("== ③ 两份 keywords 相等且首词是新的 ==")
    cps = {p["name"]: p for p in st["confirmed"]["positions"]}
    dps = {p["name"]: p for p in st["draft"]["positions"]}
    check("confirmed FDE keywords", cps["FDE"]["keywords"], ["FDE工程师", "FDE"])
    check("draft FDE keywords", dps["FDE"]["keywords"], ["FDE工程师", "FDE"])
    check("两份逐卡相等",
          {n: p["keywords"] for n, p in cps.items()},
          {n: p["keywords"] for n, p in dps.items()})
    check("未动的卡仍是单词", cps["AI产品经理"]["keywords"], ["AI产品经理"])
    check("ai_word 也同步", dps["FDE"]["ai_word"].get("word"), "FDE工程师")

    print("== ④ draft 其它字段未被改 ==")
    # 2026-12-11（SPEC §75）：salary_min/cities/city_salary_min 三键退休，
    # 卡的薪资范围在 city_bands，飞轮改词不该碰它。
    check("draft city_bands 未动", dps["FDE"]["city_bands"], {"城市1": {}})
    check("draft 不带退休键",
          [k for k in ("salary_min", "cities", "city_salary_min")
           if k in dps["FDE"]], [])
    check("draft why", dps["FDE"]["why"], "判据 110 构造卡")

    print("== ⑤ 紧接着第二次仍能写（不被自己造出的 dirty 挡） ==")
    r2 = autotune.apply_to_card({"FDE": hit2})
    check("第二次 ok", r2["ok"], True)
    st2 = goal.load()
    check("第二次 dirty", st2["dirty"], False)
    check("第二次首词", {p["name"]: p for p in st2["confirmed"]["positions"]}["FDE"]["keywords"][0],
          "前沿部署工程师")

    print("== ⑥ dirty 样本（非关键词差异）必须拒写且不动文件 ==")
    d = doc()
    # 只把 draft 的 FDE 城市加一个城市2，confirmed 仍是只投城市1 —— 这才是「用户正在改口径」。
    # 原来改的是 salary_min，那个键 2026-12-11 已退休（SPEC §75），改它不再产生 dirty。
    for p in d["draft"]["positions"]:
        if p["name"] == "FDE":
            p["city_bands"] = {"城市1": {}, "城市2": {}}
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    check("构造后 dirty", goal.load()["dirty"], True)
    before = path.read_text(encoding="utf-8")
    r3 = autotune.apply_to_card({"FDE": hit1})
    check("被拒", r3["ok"], False)
    check("理由含「未确认」", "未确认" in (r3.get("reason") or ""), True)
    check("文件未被写", path.read_text(encoding="utf-8"), before)
finally:
    goal.GOAL_FILE = orig
    for f in tmp.glob("*"):
        f.unlink()
    tmp.rmdir()

print(f"\n合计 {ok + fail} 条，PASS {ok}，FAIL {fail}")
sys.exit(1 if fail else 0)
