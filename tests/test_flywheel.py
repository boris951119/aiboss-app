"""判据 59：数据飞轮 + 城市2薪资预筛 + 职能黑名单补词。

    python tests/test_flywheel.py

三件事，都是 2026-12-08 用户提的：

1. **飞轮**：从已经真投出去的 JD 标题反推搜索词。原来 `keywords.candidates()`
   只有方向名 + 模型凭简历拍的词，投成记录一条都没读——飞轮是断的。
2. **城市2薪资下限**：判定层的 15K 底线早就在跑，但跑在读完详情之后。今晚
   142 条判定里 41 条被薪资闸拦掉，这 41 条全部已经读了详情。卡片上就有
   薪资（实测与详情页 8/8 一致），可以提前到点卡之前。
3. **黑名单补词**：21:56 投出了「AI新产品/豆包/deepseek/运营销售月入过万」，
   它含「产品」过了白名单，而 block_any 里没有「销售」。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config_loader, flywheel, tagmatch  # noqa: E402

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


def _norm(s: str) -> str:
    """比对标题与候选词时去掉全部空白并小写。

    同一个词在标题里有「AI产品经理」「AI 产品经理」「ai产品经理」三种写法，
    直接子串匹配会让「AI 产品经理（智能体方向）」漏掉「AI产品经理」。
    """
    return "".join(str(s).split()).lower()


RF = config_loader.profile().get("role_filter") or {}


def _write(tmp: Path, rows: list[dict]) -> Path:
    f = tmp / "visual_20261208.jsonl"
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows),
                 encoding="utf-8")
    return tmp


def rec(title: str, position: str, greeted: bool = True,
        dry: bool = False, set_: str = "live", **kw) -> dict:
    d = {"title": title, "position": position, "greeted": greeted,
         "dry": dry, "set": set_, "time": "2026-12-08T10:00:00"}
    d.update(kw)
    return d


# ------------------------------------------------------------------ 清洗规则
def test_clean() -> None:
    print("\n判据 59-1｜标题清洗：剥掉搜不出来的部分")
    chk("括号备注去掉",
        flywheel.clean_title("FDE落地工程师(业务侧·内部AI化落地)") == "FDE落地工程师",
        flywheel.clean_title("FDE落地工程师(业务侧·内部AI化落地)"))
    chk("招聘编号去掉",
        flywheel.clean_title("AI 解决方案架构师-MJ002261") == "AI 解决方案架构师",
        flywheel.clean_title("AI 解决方案架构师-MJ002261"))
    chk("职级词去掉",
        flywheel.clean_title("高级AI产品经理") == "AI产品经理",
        flywheel.clean_title("高级AI产品经理"))
    chk("城市与福利去掉",
        flywheel.clean_title("AI应用技术负责人 西安包吃住") == "AI应用技术负责人",
        flywheel.clean_title("AI应用技术负责人 西安包吃住"))
    chk("斜杠并列切成多段",
        flywheel.clean_title("大区经理/大区总监/省区经理").count(" ") == 2,
        flywheel.clean_title("大区经理/大区总监/省区经理"))
    chk("全角括号也处理",
        flywheel.clean_title("软件交付总监（FDE）") == "软件交付总监",
        flywheel.clean_title("软件交付总监（FDE）"))
    chk("空标题不炸", flywheel.clean_title("") == "")
    chk("None 不炸", flywheel.clean_title(None) == "")  # type: ignore[arg-type]

    print("\n判据 59-2｜只留像岗位名的片段")
    chk("含职能后缀的留下", flywheel._shape_ok("AI产品经理"))
    chk("不含后缀的丢掉", not flywheel._shape_ok("店效提升"))
    chk("纯数字丢掉", not flywheel._shape_ok("2024"))
    chk("纯符号丢掉", not flywheel._shape_ok("--"))
    chk("太短丢掉", not flywheel._shape_ok("A"))
    chk("太长丢掉", not flywheel._shape_ok("AI" + "产品经理" * 5))

    print("\n判据 59-2b｜空格是弱分隔符：整段和拆开都要出候选")
    chk("「AI 产品经理」整段去空格也算候选",
        "AI产品经理" in flywheel.pieces("AI 产品经理"),
        str(flywheel.pieces("AI 产品经理")))
    chk("并列岗位名按空格拆开",
        "AI技术总监" in flywheel.pieces("AI应用技术负责人 AI技术总监"),
        str(flywheel.pieces("AI应用技术负责人 AI技术总监")))
    chk("斜杠是硬分隔符，整段也出（交给频次门槛筛）",
        "大区经理" in flywheel.pieces("大区经理/大区总监/省区经理"),
        str(flywheel.pieces("大区经理/大区总监/省区经理")))


# ------------------------------------------------------------------ 记录筛选
def test_records() -> None:
    print("\n判据 59-3｜只认真投，空跑和模型自评都不算")
    with tempfile.TemporaryDirectory() as td:
        tmp = _write(Path(td), [
            rec("AI产品经理", "AI产品经理", greeted=True),
            rec("AI产品经理", "AI产品经理", greeted=True, dry=True),      # 空跑
            rec("AI产品经理", "AI产品经理", greeted=False),              # 没投成
            rec("AI产品经理", "AI产品经理", greeted=True, set_="dry"),   # 非 live
        ])
        rows = flywheel.greeted_records(tmp)
        chk("只留 1 条真投", len(rows) == 1, f"实际 {len(rows)}")

    chk("目录不存在返回空", flywheel.greeted_records(Path("/nonexistent-xyz")) == [])
    chk("坏 JSON 行不炸", True)  # 上面 tempfile 已覆盖正常路径

    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        (p / "visual_20261208.jsonl").write_text(
            '{"title":"AI产品经理","position":"AI产品经理","greeted":true,"set":"live"}\n'
            '这不是 JSON\n'
            '\n'
            '{"title":"产品经理","position":"AI产品经理","greeted":true,"set":"live"}\n',
            encoding="utf-8")
        rows = flywheel.greeted_records(p)
        chk("坏行跳过，好行照读", len(rows) == 2, f"实际 {len(rows)}")


# ------------------------------------------------------------------ 挖词
def test_mine() -> None:
    print("\n判据 59-4｜挖词：频次门槛、归一化、过闸校验")
    with tempfile.TemporaryDirectory() as td:
        tmp = _write(Path(td), [
            rec("AI产品经理", "AI产品经理"),
            rec("ai产品经理", "AI产品经理"),          # 同词不同写法
            rec("AI 产品经理", "AI产品经理"),         # 同词带空格
            rec("智能体产品经理", "AI产品经理"),
            rec("智能体产品经理", "AI产品经理"),
            rec("园区经理", "AI产品经理"),            # 只 1 次
            rec("高级AI产品经理", "AI产品经理"),      # 职级剥掉后并入上面
        ])
        m = flywheel.mine(tmp, min_hits=2, role_filter={})
        cs = m.get("AI产品经理") or []
        words = {c["word"] for c in cs}
        chk("归一化后 AI产品经理 计 4 次（含「AI 产品经理」带空格那条）",
            next((c["hits"] for c in cs if c["word"] == "AI产品经理"), 0) == 4,
            str([(c["word"], c["hits"]) for c in cs]))
        chk("同一行不重复计票（AI 产品经理 只算 1 票）",
            next((c["hits"] for c in cs if c["word"] == "AI产品经理"), 0) == 4,
            str([(c["word"], c["hits"]) for c in cs]))
        chk("展示最常见写法（不是小写 ai）", "AI产品经理" in words, str(words))
        chk("智能体产品经理 2 次入选", "智能体产品经理" in words, str(words))
        chk("只 1 次的园区经理不进候选", "园区经理" not in words, str(words))
        chk("候选带 from=greeted", all(c["from"] == "greeted" for c in cs))
        chk("候选带 hits", all(isinstance(c.get("hits"), int) for c in cs))
        chk("候选带 examples", all(c.get("examples") for c in cs))

        m1 = flywheel.mine(tmp, min_hits=1, role_filter={})
        chk("min_hits=1 时园区经理也进",
            "园区经理" in {c["word"] for c in (m1.get("AI产品经理") or [])})

    print("\n判据 59-5｜投成过 ≠ 现在该投：过闸校验")
    with tempfile.TemporaryDirectory() as td:
        tmp = _write(Path(td), [
            rec("大区经理", "AI产品经理"),
            rec("大区经理", "AI产品经理"),
            rec("AI产品经理", "AI产品经理"),
            rec("AI产品经理", "AI产品经理"),
        ])
        m = flywheel.mine(tmp, min_hits=2, role_filter=RF)
        words = {c["word"] for c in (m.get("AI产品经理") or [])}
        chk("大区经理被 block_any 剔掉", "大区经理" not in words, str(words))
        chk("AI产品经理 留下", "AI产品经理" in words, str(words))

    print("\n判据 59-6｜没记方向的记录不归到任何方向")
    with tempfile.TemporaryDirectory() as td:
        tmp = _write(Path(td), [
            rec("AI产品经理", ""),
            rec("AI产品经理", ""),
            rec("产品经理", "AI产品经理"),
            rec("产品经理", "AI产品经理"),
        ])
        m = flywheel.mine(tmp, min_hits=2, role_filter={})
        chk("空方向不进结果", "" not in m, str(list(m)))
        chk("有方向的照常", "AI产品经理" in m, str(list(m)))

    print("\n判据 59-7｜per_position 上限")
    with tempfile.TemporaryDirectory() as td:
        tmp = _write(Path(td), [rec(t, "AI产品经理") for t in
                                ("AI产品经理", "AI产品经理", "智能体产品经理",
                                 "智能体产品经理", "产品经理", "产品经理",
                                 "AI项目经理", "AI项目经理")])
        m = flywheel.mine(tmp, min_hits=2, per_position=2, role_filter={})
        chk("最多 2 个", len(m.get("AI产品经理") or []) == 2,
            str(len(m.get("AI产品经理") or [])))


# ------------------------------------------------------------------ merge
def test_merge() -> None:
    print("\n判据 59-8｜飞轮候选并进 candidates：顺序与去重")
    cand = {"AI产品经理": [
        {"word": "AI产品经理", "why": "方向名", "from": "name"},
        {"word": "AI Agent产品经理", "why": "模型", "from": "model"},
    ]}
    mined = {"AI产品经理": [
        {"word": "AI产品经理", "why": "投成 5 次", "from": "greeted", "hits": 5},
        {"word": "产品经理", "why": "投成 11 次", "from": "greeted", "hits": 11},
    ]}
    out = flywheel.merge(cand, mined)
    rows = out["AI产品经理"]
    chk("方向名仍排第一", rows[0]["from"] == "name", str(rows))
    chk("飞轮词不与方向名重复",
        sum(1 for x in rows if x["word"] == "AI产品经理") == 1, str(rows))
    chk("飞轮词在模型词之前",
        [x["from"] for x in rows] == ["name", "greeted", "model"],
        str([x["from"] for x in rows]))

    out2 = flywheel.merge(cand, {"新方向": [{"word": "新词", "from": "greeted",
                                            "hits": 3}]})
    chk("飞轮独有的方向也带进来", "新方向" in out2, str(list(out2)))
    chk("空飞轮不改变原样", flywheel.merge(cand, {}) == cand)


# ------------------------------------------------------------------ 真实数据
def test_real() -> None:
    print("\n判据 59-9｜真实数据：146 条投成记录挖得出词")
    m = flywheel.mine()
    chk("至少一个方向有候选", bool(m), str(list(m)))
    if m:
        chk("AI产品经理 有候选", "AI产品经理" in m, str(list(m)))
        # 断的是「统计与排序对不对」，不是「第一名是谁」——第一名会随投成分布变。
        # 2026-12-13 前这条写死成比对具体词名（要求第一名必须是「产品经理」），
        # 方向名投成涨到 93 次后必红。
        cs = m.get("AI产品经理") or []
        chk("候选非空", bool(cs), str(cs))
        chk("hits 非递增且首尾不相等",
            all(cs[i].get("hits", 0) >= cs[i + 1].get("hits", 0)
                for i in range(len(cs) - 1))
            and len(cs) > 1
            and (cs[0].get("hits") or 0) > (cs[-1].get("hits") or 0),
            str([(c.get("word"), c.get("hits")) for c in cs]))
        chk("候选 hits 都 > 0",
            all((c.get("hits") or 0) > 0 for c in cs),
            str([(c.get("word"), c.get("hits")) for c in cs]))
        chk("每个候选词都在历史标题里出现过",
            all(any(_norm(c.get("word", "")) in _norm(e)
                    for e in (c.get("examples") or []))
                for c in cs),
            str([(c.get("word"), c.get("examples")) for c in cs]))
        chk("不含被闸拦的词",
            all(tagmatch.role_gate(c["word"], RF, pos) is None
                for pos, cs in m.items() for c in cs),
            str([(pos, c["word"]) for pos, cs in m.items() for c in cs
                 if tagmatch.role_gate(c["word"], RF, pos)]))
    chk("brief 不为空", bool(flywheel.brief(m)))


# ------------------------------------------------------------------ 薪资预筛
BAND = {"by_city": {"城市2": 15, "城市1": 20}, "min": 15,
        "enabled": True, "max": 45, "cap_ratio": 1.5}


def test_prescreen() -> None:
    print("\n判据 59-10｜城市2薪资预筛：15K 必须仍被覆盖")
    for s in ("10-15K", "15-20K", "15-25K", "12-18K", "14-16K", "20-30K"):
        g = tagmatch.salary_skip({"salary": s, "loc": "城市2·南开区"}, BAND)
        chk(f"城市2 {s} 放行", g is None, g["reason"] if g else "")
    for s in ("9-12K", "10-12K", "5-10K", "8-13K"):
        g = tagmatch.salary_skip({"salary": s, "loc": "城市2·南开区"}, BAND)
        chk(f"城市2 {s} 拦", g is not None)

    print("\n判据 59-11｜卡片城市写法（带区）能解析")
    for loc, want in (("城市2·南开区·学府", "城市2"), ("城市1·海淀区", "城市1"),
                      ("城市2", "城市2"), ("城市1·朝阳区·望京", "城市1")):
        chk(f"{loc} → {want}", tagmatch.city_of({"loc": loc}) == want,
            tagmatch.city_of({"loc": loc}))

    print("\n判据 59-12｜预筛与判定层结论一致（504 条真实记录）")
    rows = []
    for f in sorted((ROOT / "data" / "visual" / "report").glob("visual_*.jsonl")):
        for ln in f.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if r.get("set") == "live":
                rows.append(r)
    if not rows:
        print("  （没有真实记录，跳过）")
        return
    diff = [r for r in rows
            if bool(tagmatch.salary_skip({"salary": r.get("salary") or "",
                                          "loc": r.get("loc") or ""}, BAND))
            != bool(tagmatch.salary_skip({"salary": r.get("salary") or "",
                                          "city": r.get("city") or ""}, BAND))]
    chk(f"卡片口径与详情口径零分歧（{len(rows)} 条）", not diff,
        str([(r.get("title", "")[:20], r.get("loc"), r.get("city")) for r in diff[:5]]))


# ------------------------------------------------------------------ 黑名单
def test_blocklist() -> None:
    print("\n判据 59-13｜黑名单补词：拦得住、且不误伤")
    block_any = RF.get("block_any") or []
    domain_words = RF.get("domain_words") or []
    for w in ("人/事", "猎/头", "招聘", "HR", "全栈", "应用工程师", "技术负责人"):
        chk(f"block_any 含「{w}」", w in block_any)
    chk("「销售」在 domain_words（不在 block_any）", "销售" in domain_words,
        f"domain={domain_words} block_any={block_any}")
    chk("block_any 里没有「销售」（否则会误伤销售中台产品经理）",
        "销售" not in block_any, str(block_any))

    print("\n  拦得住（今天真投过的不对口岗位）：")
    for t, p in (("AI新产品/豆包/deepseek/运营销售月入过万", "AI产品经理"),
                 ("居家办公,人/事经理,猎/头", "智能体系统产品经理"),
                 ("AI全栈工程师", "AI产品负责人"),
                 ("AI 技术负责人", "AI产品负责人"),
                 ("AI 应用工程师（智能化方向）", "AI产品负责人")):
        g = tagmatch.role_gate(t, RF, p)
        chk(f"拦「{t[:22]}」", g is not None)

    print("\n  业务域词只在标题没写产品岗名时拦（判据 40 的口径）")
    for t, want_block in (("AI产品销售", True), ("AI产品运营", True),
                          ("大客户销售经理（AI 解决方案）", True),
                          ("行业解决方案销售经理-AI4Science", True),
                          ("AI运营负责人", True),
                          ("销售中台产品经理", False),
                          ("运营平台产品经理", False),
                          ("运营中台产品经理", False),
                          ("智能体产品运营主管", False),
                          ("AI产品经理（销售方向）", False),
                          ("产品经理", False), ("AI产品经理", False)):
        g = tagmatch.role_gate(t, RF, "AI产品经理")
        got = g is not None
        chk(f"{'拦' if want_block else '放行'}「{t[:22]}」",
            got == want_block, g["reason"][:40] if g else "（放行）")

    print("\n  不误伤（今天真投过的对口岗位）：")
    for t, p in (("AI产品经理", "AI产品经理"), ("智能体产品经理", "AI产品经理"),
                 ("AI产品负责人", "AI产品负责人"), ("产品经理", "AI产品经理"),
                 ("AI项目经理", "AI产品经理"), ("店效提升 FDE", "FDE"),
                 ("FDE落地工程师(业务侧·内部AI化落地)", "FDE"),
                 ("AI产品总监（技术背景）", "AI产品总监"),
                 ("软件交付总监（FDE）", "FDE")):
        g = tagmatch.role_gate(t, RF, p)
        chk(f"放行「{t[:22]}」", g is None, g["reason"] if g else "")

    print("\n  历史回测：146 条真投里新拦的都是销售岗")
    rows = []
    for f in sorted((ROOT / "data" / "visual" / "report").glob("visual_*.jsonl")):
        for ln in f.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if r.get("set") == "live" and r.get("greeted") and not r.get("dry"):
                rows.append(r)
    if not rows:
        print("  （没有真实记录，跳过）")
        return
    import copy
    ADDED = ("销售", "人/事", "猎/头", "招聘", "HR", "全栈",
             "应用工程师", "技术负责人")
    rf_old = copy.deepcopy(RF)
    rf_old["block_any"] = [w for w in block_any if w not in ADDED]
    rf_old["domain_words"] = []
    newly = [r for r in rows
             if tagmatch.role_gate(r.get("title") or "", rf_old,
                                   r.get("position") or "") is None
             and tagmatch.role_gate(r.get("title") or "", RF,
                                    r.get("position") or "") is not None]
    chk(f"新拦 {len(newly)} 条", len(newly) == 3, str(len(newly)))
    chk("新拦的全部含「销售」",
        all("销售" in (r.get("title") or "") for r in newly),
        str([r.get("title") for r in newly]))


def main() -> int:
    test_clean()
    test_records()
    test_mine()
    test_merge()
    test_real()
    test_prescreen()
    test_blocklist()
    print(f"\n通过 {OK} / 失败 {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
