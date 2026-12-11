#!/usr/bin/env python3
"""quote 通道标定：JD 原文 ↔ 简历证据原文 的相似度分布到底长什么样。

为什么需要
----------
tag 通道比的是「两边各自起的 2-8 字短名」：JD 侧叫「ChatGPT产品」，简历侧叫
「多模型调度」，两句话讲的是同一件事，名字却只值 0.60——命名漂移把命中打穿。
quote 通道直接比原文（JD 要求句 vs 简历 evidence 句），绕开命名。

但阈值不能照搬：tag 是词对词（0.68 才叫命中），quote 是句对句，分布整体上移
且噪声更大。这个脚本只读不改，把两通道的分数并排打出来，用来挑阈值。

用法
----
    .venv/bin/python quote_probe.py             # 全量
    .venv/bin/python quote_probe.py --only-miss # 只看当前判缺失的要求
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from src import llm_client, tagmatch
from src.tags import classify_ownership, extract_jd, extract_resume, hit_ok

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "data" / "visual" / "report"
FB_DIR = REPORT / "feedback"
SETS = [f"round{i}" for i in range(1, 9)]


def _iid(r: dict) -> str:
    raw = f"{r.get('time','')}|{r.get('title','')}|{r.get('company','')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _cases() -> list[tuple[str, dict, dict]]:
    """与 regression.py 同口径：岗位去重、评分 id 去重后写覆盖。"""
    recs = []
    for f in sorted(REPORT.glob("visual_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    recs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    byid = {}
    for r in recs:
        k = (r.get("set") or "ungrouped",
             r.get("jobid") or f"{r.get('title')}|{r.get('company')}")
        old = byid.get(k)
        if old is None or (old.get("dry") and not r.get("dry")):
            byid[k] = r
    byid = {_iid(r): r for r in byid.values()}

    out = []
    for ds in SETS:
        path = FB_DIR / f"{ds}.jsonl"
        if not path.exists():
            continue
        latest: dict[str, dict] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            fb = json.loads(line)
            key = fb.get("id") or f"{fb.get('ts')}|{fb.get('title')}"
            latest.pop(key, None)
            latest[key] = fb
        for fb in latest.values():
            r = byid.get(fb.get("id"))
            if r:
                out.append((ds, fb, r))
    return out


def _evidence_index(resume: dict) -> dict:
    rows = []
    for t in resume.get("tags") or []:
        if t.get("kind") == "not_have" or not t.get("name"):
            continue
        ev = " ".join(str(t.get(k) or "") for k in ("evidence", "why")).strip()
        if not ev:
            continue
        rows.append({"name": t["name"], "text": f"{t['name']}：{ev}",
                     "own": classify_ownership(t)})
    vecs = llm_client.embed([r["text"] for r in rows]) if rows else []
    return {"rows": rows, "vecs": vecs}


def main() -> int:
    ap = argparse.ArgumentParser(description="quote 通道分数标定")
    ap.add_argument("--only-miss", action="store_true", help="只看当前判缺失的必备项")
    a = ap.parse_args()

    resume = extract_resume()
    idx = tagmatch.build_index(resume)
    ev_idx = _evidence_index(resume)

    print(f"简历标签 {len(idx['names'])} 条 ｜ 证据行 {len(ev_idx['rows'])} 条\n")

    def best_quote(qvec, own_filter=None):
        bs, bn, bo = 0.0, "", ""
        for rv, row in zip(ev_idx["vecs"], ev_idx["rows"]):
            s = tagmatch._cos(qvec, rv)
            if s > bs:
                bs, bn, bo = s, row["name"], row["own"]
        return bs, bn, bo

    def best_tag(cands):
        bs, bn, bc = 0.0, "", ""
        for c in cands:
            cv = tv.get(c)
            if not cv:
                continue
            for rv, rn in zip(idx["vecs"], idx["names"]):
                s = tagmatch._cos(cv, rv)
                if s > bs:
                    bs, bn, bc = s, rn, c
        return bs, bn, bc

    rows: list[dict] = []
    for ds, fb, r in _cases():
        jd = {"jobid": r.get("jobid"), "title": r.get("title"),
              "company": r.get("company"), "salary": r.get("salary", ""),
              "city": r.get("city") or r.get("loc", ""), "body": r.get("body", "")}
        exp = fb.get("verdict")
        jt = extract_jd(jd)
        # 这里只看两条通道各自的原始分，不跑 bridge、不看最终决定：
        # bridge 是第三道兜底，会把分数分布糊在一起；决定本身由 regression.py 出。
        reqs = tagmatch._merge_same_quote(
            [x for x in (jt.get("reqs") or []) if x.get("kind") in ("must", "fact")])
        must_tag = [x for x in reqs if x.get("kind") == "must"
                    and not tagmatch._is_generic(x.get("tag", ""), x.get("quote", ""))
                    and not tagmatch._is_soft(x.get("tag", ""), x.get("quote", ""))]
        flat = []
        for x in must_tag:
            alts = [al for al in (x.get("alts") or []) if al]
            flat.extend(alts if (x.get("logic") == "or" and alts) else [x.get("tag", "")])
        flat = [x for x in flat if x]
        tv = dict(zip(flat, llm_client.embed(flat))) if flat else {}
        quotes = [(x.get("quote") or "")[:200] for x in must_tag]
        qvecs = dict(zip(range(len(quotes)), llm_client.embed(quotes))) if quotes else {}

        for i, x in enumerate(must_tag):
            q = x.get("quote") or ""
            if not q:
                continue
            alts = [al for al in (x.get("alts") or []) if al]
            cands = [c for c in (alts if (x.get("logic") == "or" and alts) else [x.get("tag", "")]) if c]
            st, nt, _ct = best_tag(cands)
            sq, nq, oq = best_quote(qvecs[i])
            rows.append({
                "ds": ds, "title": r.get("title", "")[:22], "exp": exp,
                "tag": x.get("tag", ""), "gate": bool(x.get("gate")),
                "quote": q[:60], "s_tag": round(st, 3), "hit_tag": nt,
                "ok_tag": bool(st >= 0.68 and hit_ok(x.get("tag", ""), q, nt)),
                "s_quote": round(sq, 3), "hit_quote": nq, "own_quote": oq,
            })

    if a.only_miss:
        rows = [x for x in rows if not x["ok_tag"]]

    # 按「该投但当前判跳」优先看：这里是 quote 通道真正要救的
    rows.sort(key=lambda x: (x["exp"] != "apply", -x["s_quote"]))
    print(f"{'set':8s} {'人':4s} {'门':3s} {'tag':16s} {'s_tag':6s} {'s_quote':7s} "
          f"{'own':12s} 要求")
    for x in rows:
        exp = {"apply": "投", "skip": "跳", "border": "边"}.get(x["exp"], str(x["exp"]))
        print(f"{x['ds']:8s} {exp:4s} {'门' if x['gate'] else ' '}  {x['tag'][:14]:16s} "
              f"{x['s_tag']:<6.3f} {x['s_quote']:<7.3f} {x['own_quote'][:10]:12s} {x['quote'][:34]}")

    # 分档统计：该投 vs 该跳 的 quote 分数分布，用来看阈值有没有区分度
    print("\n分档（只统计当前 tag 通道没命中的要求）：")
    for label in ("apply", "skip"):
        vals = sorted((x["s_quote"] for x in rows if x["exp"] == label and not x["ok_tag"]))
        if not vals:
            continue
        q = lambda p: vals[min(len(vals) - 1, int(len(vals) * p))]  # noqa: E731
        print(f"  人={label:5s} n={len(vals):3d} min={vals[0]:.3f} p25={q(.25):.3f} "
              f"中位={q(.5):.3f} p75={q(.75):.3f} max={vals[-1]:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
