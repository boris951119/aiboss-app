"""判据 89/90/92 的离线部分：打分校验、落盘、回读、重复打分取最新（SPEC §63）。

真机部分（页面上点 20 条）由用户完成，判据 89 的 ①③④ 在那边核；
这里只测不依赖浏览器和网络的部分。

    python tests/test_feedback_rate.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import feedback  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


REC = {
    "jobid": "8aa9d8cea87fe18f0nxz3t2-FlFY",
    "title": "GEO 产品经理",
    "company": "知乎",
    "time": "2026-12-08T22:13:02.254468",
    "decision": "apply",
    "position": "AI产品经理",
    "policy_version": "term-v1",
}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="fb_test_"))
    feedback.FB_DIR = tmp
    feedback.LIVE = tmp / "live.jsonl"

    print("— 判据 90：id 与历史集同口径（sha1(time|title|company)[:12]）")
    import hashlib
    want = hashlib.sha1(
        f"{REC['time']}|{REC['title']}|{REC['company']}".encode("utf-8")
    ).hexdigest()[:12]
    chk("id 可复现", feedback.item_id(REC) == want,
        f"得到 {feedback.item_id(REC)}，期望 {want}")
    chk("key 用 jobid", feedback.record_key(REC) == REC["jobid"],
        "没 jobid 时才该退化到 title|company")

    print("— 判据 89 ②：score/verdict 映射")
    for s, v in [(5, "fit"), (4, "fit"), (3, "border"), (2, "unfit"), (1, "unfit")]:
        chk(f"{s} 分 → {v}", feedback.verdict_of(s) == v, f"实际 {feedback.verdict_of(s)}")

    print("— 判据 89 ③：1-2 分不填原因必须被拒")
    for s in (1, 2):
        try:
            feedback.build(REC, s, "")
            chk(f"{s} 分空原因被拒", False, "居然放行了")
        except feedback.RateError:
            chk(f"{s} 分空原因被拒", True)
    try:
        feedback.build(REC, 3, "")
        chk("3 分空原因放行", True)
    except feedback.RateError as e:
        chk("3 分空原因放行", False, f"被拒了：{e}")

    print("— score 越界/非数字必须被拒")
    for bad in (0, 6, -1, "abc", None):
        try:
            feedback.build(REC, bad, "x")
            chk(f"拒绝 score={bad!r}", False, "居然放行了")
        except feedback.RateError:
            chk(f"拒绝 score={bad!r}", True)

    print("— 判据 92：追加不覆盖，重复打分取 ts 最新")
    feedback.add(REC, 1, "明显不该投")
    feedback.add(REC, 5, "")
    rows = feedback.load()
    chk("写了两行（留痕）", len(rows) == 2, f"实际 {len(rows)} 行")
    chk("set 固定 live", all(r["set"] == "live" for r in rows),
        f"出现了 {[r['set'] for r in rows]}")
    last = feedback.latest().get(REC["jobid"])
    chk("回读到 5 分", bool(last) and last["score"] == 5,
        f"实际 {last and last.get('score')}")
    chk("回读 verdict=fit", bool(last) and last["verdict"] == "fit")

    print("— 判据 91：不许写进历史集")
    for name in ("round1.jsonl", "round5.jsonl", "recheck.jsonl", "ungrouped.jsonl"):
        chk(f"没碰 {name}", not (tmp / name).exists())
    chk("只写了 live.jsonl", sorted(p.name for p in tmp.iterdir()) == ["live.jsonl"],
        f"实际 {sorted(p.name for p in tmp.iterdir())}")

    print("— 落盘行字段完整")
    row = json.loads(feedback.LIVE.read_text(encoding="utf-8").splitlines()[0])
    need = ["id", "key", "set", "score", "verdict", "note", "title", "company",
            "decision", "position", "policy_version", "ts"]
    missing = [k for k in need if k not in row]
    chk("字段齐全", not missing, f"缺 {missing}")

    print(f"\n{OK} ok / {FAIL} FAIL")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
