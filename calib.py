#!/usr/bin/env python3
"""判定存档 + 离线复算：把「每条要求的命中状态」落成快照，之后改规则只在内存里算。

为什么需要
----------
regression.py 跑一次 13 分钟，其中绝大部分是 bridge 的模型调用。为了试一个
「标题词该不该当门禁」的想法等 13 分钟，试三次就是一小时——这不是调参的方式。

事实是：**每条要求的命中与否是相互独立的**，bridge 也是逐条调的。所以可以
先把 65 条样本的「逐条命中状态」冻结成一个快照，之后换规则只是换一个
decide() 的口径，秒级出结果。只有最终定稿才回到 regression.py 做真回归。

用法
----
    .venv/bin/python calib.py dump     # 跑一次，写 /tmp/calib_dump.json
    .venv/bin/python calib.py eval     # 读快照，多种口径并排对比
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from src import tagmatch  # noqa: E402
from src.tagjudge import judge  # noqa: E402
from src.tags import extract_jd, extract_resume, term_hit  # noqa: E402
from quote_probe import _cases  # noqa: E402

DUMP = Path("/tmp/calib_dump.json")


def dump(fresh: bool = False) -> int:
    """逐条样本调 judge，把 match 的明细存下来。

    只包一层 tagmatch.match 抓返回值，判定逻辑本身不复制——快照必须来自真代码，
    否则复算出来的准确率是另一套规则的成绩。

    **每算完一条就落盘**，且失败条目记下来继续跑：本地模型偶发 20s 超时，
    之前一次超时会把已经算完的 10 分钟全部作废（连挂三次）。重跑时默认跳过
    已算过的样本，所以补跑只花失败那几条的时间；规则改了要重算全部，加 --fresh。
    """
    done: dict[tuple, dict] = {}
    if not fresh and DUMP.exists():
        try:
            for c in json.loads(DUMP.read_text(encoding="utf-8")):
                if not c.get("err"):
                    done[(c.get("ds"), c.get("title"))] = c
        except Exception:  # noqa: BLE001
            done = {}
    if done:
        print(f"续跑：已有 {len(done)} 条，跳过")

    orig = tagmatch.match
    box: dict = {}

    def spy(*a, **kw):
        r = orig(*a, **kw)
        box["r"] = r
        return r

    tagmatch.match = spy          # tagjudge 里是 tagmatch.match(...)，会拿到 spy
    out: list[dict] = []
    try:
        for ds, fb, r in _cases():
            key = (ds, r.get("title"))
            if key in done:
                out.append(done[key])
                continue
            box.clear()
            jd = {"jobid": r.get("jobid"), "title": r.get("title"),
                  "company": r.get("company"), "salary": r.get("salary", ""),
                  "city": r.get("city") or r.get("loc", ""), "body": r.get("body", "")}
            try:
                d = judge(jd)
            except Exception as e:  # noqa: BLE001
                # 单条失败不该毁掉整轮：记下来、继续，重跑时只补这条
                out.append({"ds": ds, "exp": fb.get("verdict"),
                            "title": r.get("title", ""), "err": f"{type(e).__name__}: {e}",
                            "decision": "", "reason": "", "core": "", "items": []})
                DUMP.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                encoding="utf-8")
                print(f"  {ds} {r.get('title','')[:22]:24s} 失败: {type(e).__name__}")
                continue
            m = box.get("r") or {}
            items = []
            for flag, group in ((False, m.get("missing") or []),
                                (True, m.get("matched") or [])):
                for x in group:
                    items.append({
                        "kind": x.get("kind"), "tag": x.get("tag", ""),
                        "quote": x.get("quote", ""), "gate": bool(x.get("gate")),
                        "score": x.get("score"), "ownership": x.get("ownership", ""),
                        "own_note": x.get("ownership_note", ""),
                        "bridge_note": x.get("bridge_note", ""),
                        "via": x.get("via", ""), "hit": flag,
                        # major：专业类事实。判定里它不进 gate 硬闸（只记待沟通），
                        # 快照不带上这个字段，复算就会把专业当硬闸，口径和真代码
                        # 差出一截（复算 76.8% vs 实际 85.7% 有一部分就是它）。
                        "major": bool(x.get("major")),
                    })
            out.append({"ds": ds, "exp": fb.get("verdict"), "title": r.get("title", ""),
                        "decision": d["decision"], "reason": d["reason"],
                        "core": (extract_jd(jd).get("core") or ""),
                        "items": items})
            print(f"  {ds} {r.get('title','')[:22]:24s} {d['decision']:5s} "
                  f"miss={len(m.get('missing') or [])} match={len(m.get('matched') or [])}")
            # 每条落盘：本地模型偶发超时，不落盘就意味着一次超时作废十分钟
            DUMP.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    finally:
        tagmatch.match = orig
    DUMP.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    bad = [c for c in out if c.get("err")]
    print(f"\n已写 {len(out)} 条 → {DUMP}（失败 {len(bad)} 条）")
    for c in bad:
        print(f"  失败：[{c['ds']}] {c['title']} — {c['err']}")
    return 0


# ---------------- 离线复算 ----------------

MISS_LIMIT = 3


def _is_core_miss(m: dict) -> bool:
    return tagmatch._is_core_miss(m)


def decide(items: list[dict], *, demote_title_gate: bool = False,
           miss_limit: int = MISS_LIMIT, core_hard: bool = True,
           drop_title_gate: bool = False) -> dict:
    """按给定的口径，从逐条命中状态重算一次决定。

    与 tagmatch.match 尾部同构：gate/事实必须全过 → 点名技能硬闸 → 缺失条数。
    差异只在几个开关上，方便一眼看出「这条规则值几条样本」。
    """
    miss = [x for x in items if not x["hit"]]
    match = [x for x in items if x["hit"]]
    gate_miss = [m for m in miss
                 if (m.get("gate") or m.get("kind") == "fact") and not m.get("major")]
    normal = [x for x in (match + miss)
              if (x.get("kind") == "must" and not x.get("gate")) or x.get("major")]
    normal_miss = [m for m in miss
                   if (m.get("kind") == "must" and not m.get("gate")) or m.get("major")]

    # 开关一：标题词门禁降级。只从标题抽出来、要求段里没有任何一句提到它 →
    # 它不是企业写下来的条件，只是岗位所在的业务语境，不该当硬门槛。
    if demote_title_gate:
        kept = []
        for m in gate_miss:
            if m.get("gate") and m.get("quote") and _title_only(m, items):
                if drop_title_gate:
                    continue
                m = {**m, "gate": False}
                normal_miss.append(m)
                normal.append(m)
                continue
            kept.append(m)
        gate_miss = kept

    if not match and not miss:
        return {"decision": "skip", "why": "空"}
    if not normal and not normal_miss:
        fact_miss = [m for m in miss if m.get("kind") == "fact"]
        return {"decision": "skip" if fact_miss else "apply", "why": "只有事实"}

    if gate_miss:
        return {"decision": "skip", "why": "gate"}
    if core_hard and any(_is_core_miss(m) for m in normal_miss):
        return {"decision": "skip", "why": "core_skill"}
    if len(normal_miss) > miss_limit:
        return {"decision": "skip", "why": f"miss>{miss_limit}"}
    return {"decision": "apply", "why": "ok"}


def _title_only(m: dict, items: list[dict]) -> bool:
    """这条门禁是否只由标题支撑：别的要求的原文里都没出现它的词。"""
    core = str(m.get("tag") or "")
    if not core:
        return False
    probe = core[:2]
    for x in items:
        if x is m or x.get("kind") != "must" or x.get("gate"):
            continue
        if probe and probe in str(x.get("quote") or ""):
            return False
    return True


def _term_rescue(items: list[dict], resume: dict) -> list[dict]:
    """术语命中通道：要求点名了具名术语，且简历原文里真的出现过 → 判满足。

    只在「带强程度词 + 非门禁」的必备项上生效：门禁的 quote 是标题，
    拿标题去查术语是瞎查；没有程度词的句子多是举例（「如 RAG、MCP 之类」），
    按举例放行会把缺失当满足。
    """
    evs = [" ".join(str(t.get(k) or "") for k in ("evidence", "why"))
           for t in (resume.get("tags") or [])
           if t.get("kind") != "not_have"]
    out = []
    for x in items:
        if (not x["hit"] and x["kind"] == "must" and not x.get("gate")
                and tagmatch._STRONG_LEVEL_RX.search(x.get("quote") or "")):
            if any(term_hit(x.get("quote") or "", e) for e in evs):
                x = {**x, "hit": True, "via": "term"}
        out.append(x)
    return out


def eval_(data: list[dict]) -> int:
    resume = extract_resume()
    variants = [
        ("现状", {}),
        ("标题门禁降级为普通必备", {"demote_title_gate": True}),
        ("标题门禁直接不计", {"demote_title_gate": True, "drop_title_gate": True}),
        ("缺1就跳", {"miss_limit": 0}),
        ("缺2就跳", {"miss_limit": 1}),
        ("点名技能不硬闸", {"core_hard": False}),
        ("术语命中放行", {"term_rescue": True}),
        ("降级+术语", {"demote_title_gate": True, "drop_title_gate": True,
                       "term_rescue": True}),
        ("降级+术语+缺2", {"demote_title_gate": True, "drop_title_gate": True,
                           "term_rescue": True, "miss_limit": 1}),
        ("降级+术语+点名技能不硬闸", {"demote_title_gate": True, "drop_title_gate": True,
                                      "term_rescue": True, "core_hard": False}),
    ]
    print(f"{'口径':30s} 对/总  准确率  错例")
    for name, kw in variants:
        kw = dict(kw)
        use_term = kw.pop("term_rescue", False)
        ok = tot = 0
        wrong = []
        for c in data:
            if c["exp"] not in ("apply", "skip"):
                continue
            tot += 1
            items = _term_rescue(c["items"], resume) if use_term else c["items"]
            d = decide(items, **kw)
            good = d["decision"] == c["exp"]
            ok += good
            if not good:
                wrong.append(f"{c['title'][:14]}({c['exp'][0]}→{d['decision'][0]})")
        print(f"{name:30s} {ok}/{tot}  {ok / tot * 100:5.1f}%   {'、'.join(wrong[:5])}")
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "dump":
        return dump(fresh="--fresh" in sys.argv)
    if not DUMP.exists():
        print("先跑 calib.py dump")
        return 1
    return eval_(json.loads(DUMP.read_text(encoding="utf-8")))


if __name__ == "__main__":
    raise SystemExit(main())
