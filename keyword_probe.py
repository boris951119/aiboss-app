#!/usr/bin/env python3
"""智能选词取数：候选词 × 城市真搜一遍，按真实结果挑词。

    ./.venv/bin/python keyword_probe.py              # 出候选 + 真搜 + 选词
    ./.venv/bin/python keyword_probe.py --reuse      # 用已有候选，只重搜重选
    ./.venv/bin/python keyword_probe.py --apply      # 选完直接写回草稿的 keywords
    ./.venv/bin/python keyword_probe.py --count FDE  # 只测召回：这个词到底有多少岗
    ./.venv/bin/python keyword_probe.py --count --from-goal   # 把卡上每个词都测一遍

只搜、不点卡、不判定、不投递。和 market_probe.py 共用一套 CdpRunner/goto_search。
为什么必须真搜：模型给的词看着都合理，但「AI产品经理」搜出来一半是销售岗——
不看真实结果就选词，和岗位名直搜没有区别。

`--count` 是 2026-12-08 加的（SPEC §38 的落地）：那天我用「可能只有个位数」
猜了一个词的召回量，实测是 210+ 张，差两个数量级。猜的成本比测高得多，
所以把"数一遍"做成常驻能力——不选词、不改卡，只回答"这个词有多少岗、杂不杂"。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from statistics import median

import cdp_run
from src import (autotune, config_loader, flywheel, goal, keywords, logger, market,
                 schedule, searchplan, tagmatch, tags)

ROOT = Path(__file__).resolve().parent
CANDIDATES = ROOT / "data" / "keywords_candidates.json"
RAW = ROOT / "data" / "keywords_raw.json"
COUNT_OUT = ROOT / "data" / "keywords_count.json"
CACHE: dict[str, list[dict]] = {}


async def collect(groups: list[dict], cand: dict, floors: dict, cap) -> list[dict]:
    """每个候选词 × 每个城市各搜一次。

    实现委托给 `src.autotune.collect`（2026-12-09）：飞轮闭环接进投递间隙之后，
    探针和闭环必须用同一套取数逻辑——两份实现迟早会分叉，出现「探针说 22/30、
    产品里算出 20/30」这种对不上的数字，而那时没人知道该信哪个。
    """
    return await autotune.collect(groups, cand, floors, cap)


def _norm(s: str) -> str:
    """NFKC + 小写 + 去空白。「ＦＤＥ」「fde」「F D E」要当成同一个词。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or "").lower())


def should_stop(trail: list[int], stall: int = 3) -> bool:
    """连续 stall 次没有新卡 → 认为到底了。

    BOSS 列表是滚一段加载一段，停一次不算到底（中间会有加载间隔），
    连续几次数字不动才可信。这条决定"数到什么时候"，所以要单独可测。
    """
    if len(trail) < stall + 1:
        return False
    tail = trail[-(stall + 1):]
    return len(set(tail)) == 1


def _merge(pool: dict[str, dict], cards: list[dict] | None) -> None:
    """按 jobid 合并。同标题不同公司是两条岗，同 jobid 才是重复。"""
    for c in cards or []:
        jid = str(c.get("jobid") or "").strip()
        key = jid or f"{c.get('title')}|{c.get('company')}"
        if key and key not in pool:
            pool[key] = c


def summarize(word: str, city: str, pool: dict[str, dict],
              trail: list[int], position: str = "",
              rf: dict | None = None) -> dict:
    """把一屏一屏的卡折成一份"这个词有多少岗、杂不杂"的报告。

    `word_ratio` 是标题里直接出现这个词的比例。它只说明"词对得上"，
    **不说明岗位对口**——搜「高级管理」是 100% 对得上，召回的却全是
    行政/储备营销岗（SPEC §38.7b）。两个数要一起看。

    `position` 给了就顺手按那个方向的职能白名单过一遍：`gate_pass` 才是
    "这个词真能投出去几张"。缺了这一步，报告只能回答"有多少"，回答不了
    "能用多少"——而后者才是选词要的答案。
    """
    cards = list(pool.values())
    titles = [str(c.get("title") or "") for c in cards]
    companies = {str(c.get("company") or "") for c in cards if c.get("company")}
    st = market.stats_for(cards, None, None)
    w = _norm(word)
    hit = sum(1 for t in titles if w and w in _norm(t))
    out = {
        "word": word, "city": city,
        "unique": len(titles),
        "titles_with_word": hit,
        "word_ratio": round(hit / len(titles), 3) if titles else 0.0,
        "companies": len(companies),
        "salary_parsed": st.get("parsed", 0),
        "p50_high": st.get("p50_high"),
        "trail": trail,
        "grew": len(trail) > 1 and trail[-1] > trail[0],
        "titles": titles[:12],
    }
    if position and rf is not None:
        kept = [t for t in titles if tagmatch.role_gate(t, rf, position) is None]
        out["position"] = position
        out["gate_pass"] = len(kept)
        out["gate_pass_ratio"] = round(len(kept) / len(titles), 3) if titles else 0.0
        out["gate_examples"] = kept[:8]
    return out


async def count_recall(r, city: str, word: str, max_scrolls: int = 24,
                       pause: float = 0.9, position: str = "",
                       rf: dict | None = None) -> dict:
    """真搜一个词，滚到不再出新卡，数出真实召回规模。只读。"""
    if not await r.goto_search(city, word):
        return {"word": word, "city": city, "ok": False, "unique": 0,
                "titles": [], "reason": "搜索没成功（关键词没进 URL 或列表没卡）"}
    await r.dismiss_greet_dialog(wait=0)      # 满意度弹窗会挡住滚动
    pool: dict[str, dict] = {}
    trail: list[int] = []
    for _ in range(max(1, max_scrolls)):
        _merge(pool, await r.list_cards())
        trail.append(len(pool))
        if should_stop(trail):
            break
        await r.cdp.wheel(1200, 340, 430)     # type: ignore[union-attr]
        await asyncio.sleep(pause)
    _merge(pool, await r.list_cards())
    trail.append(len(pool))
    out = summarize(word, city, pool, trail, position=position, rf=rf)
    out["ok"] = True
    out["hit_limit"] = not should_stop(trail)
    return out


async def count_main(a) -> int:
    # (词, 方向) 配对：--from-goal 时每个词用它自己方向的白名单，
    # 手动给词时统一用 --position（不给就只数规模、不算过闸）。
    tasks: list[tuple[str, str]] = []
    cities = [a.city.strip()] if a.city.strip() else []
    rf = config_loader.profile().get("role_filter") or {}
    if a.from_goal:
        st = goal.load()
        card = st.get("draft") or st.get("confirmed") or {}
        for p in (card.get("positions") or []):
            name = str(p.get("name") or "")
            for w in (p.get("keywords") or [name]):
                if w:
                    tasks.append((str(w), name))
        cities = cities or [str(c) for c in (card.get("cities") or ["北京"])]
    else:
        tasks = [(str(x).strip(), a.position.strip())
                 for x in (a.count or []) if str(x).strip()]
        cities = cities or ["北京"]
    if not tasks:
        print("没有词可测：给一个词（--count FDE）或 --from-goal 用卡上的关键词")
        return 1
    seen: set[tuple[str, str]] = set()
    tasks = [t for t in tasks if not (t in seen or seen.add(t))]

    rows: list[dict] = []
    r = cdp_run.CdpRunner(dataset="recall-count")
    logger.info("召回探测：%d 个词 × %d 个城市，只搜不投", len(tasks), len(cities))
    await r.start()
    try:
        for city in cities:
            for word, pos in tasks:
                d = await count_recall(r, city, word, a.max_scrolls,
                                       position=pos, rf=rf)
                d["target"] = pos
                rows.append(d)
                if not d.get("ok"):
                    print(f"{word:16} {city:4} 搜索失败：{d.get('reason')}")
                    continue
                gate = ("" if "gate_pass" not in d else
                        f" · 过闸 {d['gate_pass']:3d}（{d['gate_pass_ratio']*100:3.0f}%）")
                print(f"{word:16} {city:4} 去重 {d['unique']:4d} 张 · "
                      f"标题含词 {d['word_ratio']*100:3.0f}%"
                      f"{gate} · 公司 {d['companies']:3d} 家"
                      + ("（到滚动上限仍在新出卡）" if d.get("hit_limit") else ""))
    finally:
        if r.cdp:
            await r.cdp.close()

    COUNT_OUT.write_text(json.dumps(
        {"ts": datetime.now().isoformat(timespec="seconds"), "rows": rows},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n→ {COUNT_OUT}")
    print("注意：含词率只说明「词对得上」，不说明「岗位对口」；"
          "要回答「这词能用几张」看「过闸」那一列（按该方向的职能白名单算）。")
    return 0


def _floors_and_cap(groups: list[dict]):
    floors: dict[str, dict] = {}
    cap = None
    for g in groups:
        band = cdp_run._judge_band(g)
        floors[g["position"]] = dict(band.get("by_city") or {})
        if cap is None and band.get("max") is not None:
            cap = float(band["max"])
    return floors, cap


def _dedupe_by_position(groups: list[dict]) -> list[dict]:
    """按 position 去重，城市取并集。

    探针按 `cand[position]` 取候选词，**不看组里的 keyword**——所以一张卡配了
    2 个词（`plan_all` 一词一组）会变成两组同名 position，同一批候选词被真搜
    两遍：2026-12-08 实测「AI产品经理」卡上有「智能体产品经理」「AI产品经理」
    两个词，不去重就是 2× 的搜索量和一份重复的原始数据。

    `pick()` 按 position 取最优，重复行不会算错结果，纯粹是白搜一遍；
    但白搜会让浏览器多翻一倍页面，也让人对不上「这个数字是搜了几次得的」。
    """
    out: list[dict] = []
    seen: dict[str, dict] = {}
    for g in groups or []:
        name = str(g.get("position") or "").strip()
        if not name:
            continue
        if name in seen:
            for c in (g.get("cities") or []):
                if c not in (seen[name].get("cities") or []):
                    seen[name]["cities"].append(c)
            continue
        seen[name] = g
        out.append(g)
    return out


def apply_to_draft(picked: dict) -> dict:
    """把选出的词写进草稿的 keywords[0]，标记 locked + 写明来源。"""
    st = goal.load()
    draft = dict(st.get("draft") or {})
    ps = list(draft.get("positions") or [])
    for p in ps:
        name = str(p.get("name") or "")
        hit = picked.get(name)
        if not hit:
            continue
        kws = [hit["word"]] + [k for k in (p.get("keywords") or [])
                              if k != hit["word"]][:2]
        p["keywords"] = kws
        p["ai_word"] = {"word": hit["word"], "ok_ratio": hit["ok_ratio"],
                        "p50_high": hit["p50_high"], "why": hit["why"],
                        "at": datetime.now().isoformat(timespec="seconds")}
    draft["positions"] = ps
    return goal.save_draft({"positions": ps})


def rescore_main(a) -> int:
    """用已落盘的原始卡片重算选词，**不再搜一遍**。

    加这个入口的理由：换排序口径不该再花 7 分钟真搜。`data/keywords_raw.json`
    里存着每个候选词 × 城市的卡片和薪资统计，足够重算「真能投」。
    新旧口径在同一批数据上并排比，才看得出差别是口径带来的、不是搜索结果变了。
    """
    if not RAW.exists():
        print(f"没有 {RAW}，先跑一次真搜（不带 --rescore）")
        return 1
    dump = json.loads(RAW.read_text(encoding="utf-8"))
    rows = dump.get("rows") or []
    if not rows:
        print("原始数据里没有候选词")
        return 1
    rf = config_loader.profile().get("role_filter") or {}
    old = keywords.pick(rows)
    new = keywords.pick(rows, role_filter=rf)

    print(f"原始数据：{dump.get('ts')}，{len(rows)} 个候选词（口径并排比，不重新搜索）\n")
    for name in sorted({str(r.get("position") or "") for r in rows}):
        print(f"===== {name} =====")
        print(f"  {'候选词':<20} {'薪资过门':>10} {'真能投':>10} {'真能投中位':>10}")
        for r in rows:
            if str(r.get("position") or "") != name:
                continue
            cs = [c for c in (r.get("cities") or []) if c.get("stats")]
            ok = sum(int(c["stats"].get("ok") or 0) for c in cs)
            parsed = sum(int(c["stats"].get("parsed") or 0) for c in cs)
            parts = [keywords.real_counts(c.get("cards"), c["stats"], rf, name)
                     for c in cs]
            if any(p is None for p in parts):
                print(f"  {r['word']:<20} {ok:>4}/{parsed:<5} {'（无卡片）':>10}")
                continue
            rp = sum(p["parsed"] for p in parts)
            rr = sum(p["real_ok"] for p in parts)
            rh = [p["p50_high"] for p in parts if p["p50_high"] is not None]
            # 与 `keywords.pick` 同一套聚合（各城市中位再取中位），
            # 不然表里的数字和下面「选了什么」那行对不上。
            med = round(median(rh), 1) if rh else 0.0
            marks = []
            if (old.get(name) or {}).get("word") == r["word"]:
                marks.append("旧选")
            if (new.get(name) or {}).get("word") == r["word"]:
                marks.append("新选")
            print(f"  {r['word']:<20} {ok:>4}/{parsed:<5} "
                  f"{rr:>4}/{rp:<5} {med:>9g}K  {'·'.join(marks)}")
        o, n = old.get(name) or {}, new.get(name) or {}
        print(f"  旧口径（薪资过门）→ 「{o.get('word')}」"
              f" 过门 {o.get('ok_ratio', 0)*100:.0f}% · 中位 {o.get('p50_high', 0):g}K")
        extra = "（换词也投不出去，该动的是白名单）" if n.get("no_viable_word") else ""
        print(f"  新口径（真能投）  → 「{n.get('word')}」"
              f" 真能投 {n.get('real_ok', 0)}/{n.get('real_parsed', 0)}"
              f" · 中位 {n.get('real_p50_high', 0):g}K{extra}\n")

    if a.write:
        keywords.save(new, rows, criterion="real")
        print(f"已按新口径写 {keywords.OUT}（目标卡未动，要生效得加 --apply 另跑）")
    else:
        print("（没写盘：加 --write 才更新 data/keywords.json）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="智能选词：候选词真搜一遍，选最优")
    ap.add_argument("--reuse", action="store_true", help="用已有的候选词，不重新问模型")
    ap.add_argument("--apply", action="store_true", help="选完写回草稿的 keywords[0]")
    ap.add_argument("--count", nargs="*", metavar="WORD",
                    help="只测召回：真搜 + 滚动去重，出「有多少岗、杂不杂」；"
                         "不给词时配合 --from-goal 用卡上的关键词")
    ap.add_argument("--from-goal", action="store_true",
                    help="用目标卡上的关键词（draft 优先），每个词带它自己方向的白名单")
    ap.add_argument("--position", default="",
                    help="手动给词时，按这个方向的职能白名单算「过闸」（不填只数规模）")
    ap.add_argument("--city", default="", help="只测这个城市（默认目标卡上的城市）")
    ap.add_argument("--max-scrolls", type=int, default=24,
                    help="最多滚几屏（默认 24，约 360 张；到底会提前停）")
    ap.add_argument("--min-hits", type=int, default=2,
                    help="飞轮候选词至少投成过几次（默认 2；样本少的方向可设 1）")
    ap.add_argument("--criterion", choices=("salary", "real"), default="salary",
                    help="排序口径：salary=只看薪资过门（旧）；"
                         "real=薪资过门 + 职能过闸（真能投）")
    ap.add_argument("--rescore", action="store_true",
                    help="不搜索，用 data/keywords_raw.json 里已存的卡片重算新旧口径并排比")
    ap.add_argument("--write", action="store_true",
                    help="配合 --rescore：把新口径结果写进 data/keywords.json")
    a = ap.parse_args()

    # --count 是只读探测，走独立分支：不选词、不改卡、不判定。
    if a.count is not None or a.from_goal:
        return asyncio.run(count_main(a))

    # --rescore 也不搜索，只重算。
    if a.rescore:
        return rescore_main(a)

    groups = _dedupe_by_position([g for g in searchplan.plan_all() if g])
    if not groups:
        print("没有岗位方向，先在目标卡里配几个")
        return 1

    if a.reuse and CANDIDATES.exists():
        cand = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    else:
        resume = tags.extract_resume()
        cand = keywords.candidates(groups, resume)
        # 数据飞轮：把「已经真投出去」的 JD 标题反推出的词并进来。
        # 2026-12-08 用户提出——原来的候选只有方向名 + 模型凭简历拍的词，
        # 投成记录一条都没读，飞轮是断的。详见 src/flywheel.py。
        mined = flywheel.mine(min_hits=a.min_hits)
        if mined:
            print("飞轮候选（来自已投成的 JD 标题）：")
            for name, items in mined.items():
                print(f"  {name}: " + "、".join(
                    f"{x['word']}（投成 {x['hits']} 次）" for x in items))
            cand = flywheel.merge(cand, mined)
        else:
            print("飞轮没有候选词（投成记录不够，或都被职能闸拦掉了）")
        CANDIDATES.write_text(json.dumps(cand, ensure_ascii=False, indent=2), encoding="utf-8")
        print("候选词（未验证，来源已标）：")
        for name, items in cand.items():
            print(f"  {name}: " + "、".join(
                f"{x['word']}[{x.get('from','')}]" for x in items))

    floors, cap = _floors_and_cap(groups)
    rows = asyncio.run(collect(groups, cand, floors, cap))
    RAW.write_text(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                               "rows": rows}, ensure_ascii=False), encoding="utf-8")

    rf = (config_loader.profile().get("role_filter") or {}
          if a.criterion == "real" else None)
    picked = keywords.pick(rows, role_filter=rf)
    out = keywords.save(picked, rows, criterion=a.criterion)
    print(f"\n智能选词结果（口径：{a.criterion}"
          f"{'＝薪资过门 + 职能过闸' if a.criterion == 'real' else '＝只看薪资过门'}）：")
    for name, p in picked.items():
        orig = next((x["word"] for x in cand.get(name, []) if x.get("from") == "name"), name)
        mark = "（同方向名）" if p["word"] == orig else f"（替换「{orig}」）"
        src = next((x.get("from") for x in cand.get(name, [])
                    if x.get("word") == p["word"]), "")
        src_txt = {"greeted": " · 来自飞轮（已投成的 JD 标题）",
                   "model": " · 来自模型候选",
                   "name": " · 方向名本身"}.get(src, "")
        print(f"  {name} → 「{p['word']}」{mark}{src_txt}")
        if p.get("criterion") == "real":
            note = " · 换词也投不出去，该动的是白名单" if p.get("no_viable_word") else ""
            print(f"    真能投 {p.get('real_ok', 0)}/{p.get('real_parsed', 0)}"
                  f" · 中位 {p.get('real_p50_high', 0):g}K"
                  f" · 薪资过门 {p['ok_ratio']*100:.0f}% · 搜到 {p['n']} 张{note}")
        else:
            print(f"    过门 {p['ok_ratio']*100:.0f}% · 高位中位 {p['p50_high']:g}K · 搜到 {p['n']} 张")
        print(f"    依据：{p['why'] or '真实搜索结果'}")

    if a.apply:
        apply_to_draft(picked)
        print("\n已写回草稿的 keywords；目标卡会标「草稿改过了」，确认后才生效。")
    print(f"\n→ {keywords.OUT}   原始数据 → {RAW}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
