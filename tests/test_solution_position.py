"""判据 68：目标方向的名字必须过得了自己的职能闸（SPEC §55）。

现场（2026-12-09 21:31–21:46 那轮）：

    21:35:04 公司18   AI解决方案专家   → 标题没有「产品、AI负责人、Agent开发、项目经理」
    21:35:16 公司19     AI解决方案专家   → 同上
    21:35:55 公司20   人工智能解决方案专家 → 同上
    21:44:54 公司21   人工智能解决方案专家 → 同上

标题与目标卡上的方向名**一字不差**，却被判「不是这个方向的岗」。根因是
`role_filter.by_position` 里配了 `AI解决方案架构师`，唯独没配 `AI解决方案专家`——
这张卡落到 `default_must_words`（产品/AI负责人/Agent开发/项目经理），
四个词里没有「解决方案」。

用户 12-02 的标注集里其实早就定了口径：
`labels.csv:19  jd_18.md,yes,…,AI解决方案专家 | 20-40K` —— 该投。
而那份 JD 的正文就是「技术咨询 + 方案设计 + 售前交流」。

运行：`.venv/bin/python tests/test_solution_position.py`
"""

from __future__ import annotations

import csv
import glob
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import config_loader, tagmatch  # noqa: E402

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


RF = config_loader.profile().get("role_filter") or {}
BP = RF.get("by_position") or {}
WANT = ["解决方案", "方案", "售前", "交付", "实施"]

# 12-09 那 51 条被误拦的判定条件：reason 以「标题没有」开头 + 标题含「解决方案」
SKIP_HEAD = "标题没有"


def today_blocked() -> list[dict]:
    out = []
    for f in sorted(glob.glob(str(ROOT / "data/visual/report/visual_*.jsonl"))):
        try:
            lines = open(f, encoding="utf-8")
        except OSError:
            continue
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("set") != "live" or r.get("dry"):
                continue
            if not (r.get("time") or "").startswith("2026-12-09"):
                continue
            if r.get("decision") != "skip":
                continue
            if not (r.get("reason") or "").startswith(SKIP_HEAD):
                continue
            if "解决方案" not in (r.get("title") or ""):
                continue
            out.append(r)
    return out


def main() -> int:
    logging.disable(logging.CRITICAL)

    print("== 词表本身 ==")
    chk("by_position 里有 AI解决方案专家", "AI解决方案专家" in BP, str(list(BP)))
    got = BP.get("AI解决方案专家")
    chk(f"词表 == {WANT}", got == WANT, str(got))
    chk("**不含「产品」**（带了会退化成第二张产品卡）",
        "产品" not in (got or []), str(got))
    chk("default_must_words 未动",
        RF.get("default_must_words") == ["产品", "AI负责人", "Agent开发", "项目经理"],
        str(RF.get("default_must_words")))

    print("\n== 同名岗位必须放行 ==")
    for title in ("AI解决方案专家", "人工智能解决方案专家",
                  "AI 解决方案专家（政务智能体方向）", "AI解决方案工程师",
                  "售前解决方案专家（石油）", "解决方案经理"):
        g = tagmatch.role_gate(title, RF, "AI解决方案专家")
        chk(f"放行：{title}", g is None, (g or {}).get("reason", ""))

    print("\n== 方向隔离：别的方向不许因此变宽 ==")
    chk("「AI解决方案专家」进不了产品方向",
        tagmatch.role_gate("AI解决方案专家", RF, "AI产品经理") is not None)
    chk("「AI解决方案专家」进不了 FDE 方向？FDE 词表本含「解决方案」—— 应放行",
        tagmatch.role_gate("AI解决方案专家", RF, "FDE") is None)
    chk("产品岗在自己方向仍放行",
        tagmatch.role_gate("AI产品经理", RF, "AI产品经理") is None)
    chk("总监岗进不了解决方案方向",
        tagmatch.role_gate("产品总监（液冷）", RF, "AI解决方案专家") is not None)

    print("\n== 其他方向词表逐字未变 ==")
    expect = {
        "AI产品经理": ["产品", "AI负责人", "Agent开发", "项目经理"],
        "AI产品负责人": ["产品", "AI负责人", "Agent开发", "项目经理"],
        "智能体系统产品经理": ["产品", "AI负责人", "Agent开发", "项目经理"],
        "AI解决方案架构师": ["解决方案", "方案架构", "售前", "架构", "交付"],
        "AI产品总监": ["总监"],
        "FDE": ["FDE", "交付", "部署", "实施", "解决方案", "客户成功"],
    }
    for k, v in expect.items():
        chk(f"{k} 词表未变", BP.get(k) == v, str(BP.get(k)))

    print("\n== 用户 12-02 的标注：jd_18 是 yes，新口径必须放行 ==")
    labels = ROOT / "data/samples/expected/labels.csv"
    if labels.exists():
        rows = list(csv.DictReader(open(labels, encoding="utf-8")))
        row = next((r for r in rows if "解决方案" in (r.get("岗位参考(勿改)") or "")), None)
        if row:
            chk("labels.csv 里那条是 yes", row["should_apply"] == "yes", row["should_apply"])
            title = (row["岗位参考(勿改)"].split("|")[0]).strip()
            chk(f"role_gate 放行「{title}」（改动前是拦）",
                tagmatch.role_gate(title, RF, "AI解决方案专家") is None)
        else:
            print("  skip 标注集里没有「解决方案」相关条目")
    else:
        print("  skip 标注集不存在（CI 环境）")

    print("\n== 回放今日 51 条：应放行 36、应被方向闸拦 15 ==")
    recs = today_blocked()
    if not recs:
        print("  skip 没有今日投递记录（CI 或新环境）")
    else:
        df = config_loader.profile().get("domain_filter") or {}
        band = config_loader.profile().get("salary_band") or {}
        passed, gate_blocked, sal_blocked = 0, 0, 0
        doms: dict[str, int] = {}
        for r in recs:
            jd = {"title": r.get("title") or "", "salary": r.get("salary") or "",
                  "city": r.get("city") or "", "loc": r.get("loc") or "",
                  "body": r.get("body") or ""}
            if tagmatch.role_gate(jd["title"], RF, "AI解决方案专家"):
                gate_blocked += 1
                continue
            dom, _n = tagmatch.domain_hit(jd, df)
            if dom:
                doms[dom] = doms.get(dom, 0) + 1
                continue
            if tagmatch.salary_skip(jd, band):
                sal_blocked += 1
                continue
            passed += 1
        chk(f"样本条数是 51（实际 {len(recs)}）", len(recs) == 51, str(len(recs)))
        chk(f"放行进判定 36（实际 {passed}）", passed == 36, str(passed))
        chk("被方向闸拦的是 15 条", sum(doms.values()) == 15, str(doms))
        chk("被拦的全部落在 医疗/教育/金融/电商交易/硬件量产 五类",
            set(doms) <= {"医疗", "教育", "金融", "电商交易", "硬件量产"}, str(doms))
        chk(f"职能闸不再拦任何一条（改前 51 条全拦，现在 {gate_blocked}）",
            gate_blocked == 0, str(gate_blocked))
        chk(f"薪资闸也不该拦（实际 {sal_blocked}）", sal_blocked == 0, str(sal_blocked))

    logging.disable(logging.NOTSET)
    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
