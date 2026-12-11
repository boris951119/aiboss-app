"""自动修正搜索词：把飞轮接成产品里的闭环。

    投成 → 记标题 → 每 20 条触发 → 挖候选词 → 真搜验证 → 写回目标卡

为什么需要这一层（2026-12-09 用户定）
------------------------------------
用户原话：「我们的产品前期预选好职位，客户手动确认开始投递，投递过程中日志会
记录下来相关信息，我们把投出去的 AI 自动分析，这些名字有什么特征，比如我们
以投出去 20 个简历修正一次，那后边我们的产品就会自动修正搜索关键词，从而
提高投递出去的比例。」

到这一层之前，闭环是断的：`flywheel.mine()` 能从 146 条真投标题里挖出
「产品经理(11)」「智能体产品经理(5)」这些真实叫法，`keywords.pick()` 也能按
真搜结果选词——但**没有任何东西会去调它们**。全仓只有 `keyword_probe.py`
这个手工脚本用，`web/server.py` 只有一个只读的 `GET /api/keywords`。
结果就是：投成记录一直在长，搜索词永远是人手填的那几个。

实测这层值多少钱（775 条记录）：AI产品总监 99 张曝光换回 1 个招呼（1%），
而 AI解决方案架构师 88 张换回 38 个（45%）。词不对，后面每一环都在做无用功。

三条硬规矩
----------
1. **只在投递间隙跑**。真搜要占浏览器 7 分半（实测 26 次搜索），塞进投递循环
   中间会把正在投的那一轮打断。所以 `cdp_run` 只在**收工之后**调它。
2. **失败也要记账**。`flywheel.mark_run()` 无论成败都写状态，否则 `since`
   一直停在 20+，每次收工都白搜一遍。
3. **有未确认的改动就不动**。draft 与 confirmed 不一致时用户正在改口径，
   这时候飞轮把词写进 confirmed，等他一确认就被草稿覆盖——白改一场，
   而且他会以为飞轮没生效。

为什么不带模型候选
------------------
`keywords.candidates()` 里模型那一路是「凭简历标签拍的词」，飞轮的是「真投成
过的标题」。自动闭环的目的是让数据说话，所以默认只跑 **方向名（对照组）+
飞轮候选**：搜索量小一半，也不会让模型的猜测混进自动修正里。要带模型候选
用 `keyword_probe.py` 手动跑。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

from . import config_loader, flywheel, goal, keywords, logger, market, searchplan

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "keywords_raw.json"


# ------------------------------------------------------------------ 干跑
def plan(every: int = flywheel.TRIGGER_EVERY) -> dict:
    """不搜索、不写盘，只回答「现在该不该跑、跑的话会拿哪些词去搜」。

    页面和日志都用它：用户点「修正搜索词」之前得先看见会搜什么，
    跑完才发现搜了 26 次、7 分半，就是黑箱。
    """
    st = flywheel.status(every=every)
    mined = flywheel.mine(min_hits=2, adaptive=True)
    card = goal.load().get("confirmed") or {}
    cities_of = {str(p.get("name") or ""): [str(c) for c in (p.get("cities") or [])]
                 for p in (card.get("positions") or [])}
    groups = []
    searches = 0
    for name in [str(p.get("name") or "") for p in (card.get("positions") or [])]:
        cs = mined.get(name) or []
        if not cs:
            continue
        # 候选词里可能有和方向名同名的（只有一个候选词时），去重后再算搜索次数，
        # 否则页面上说「搜 10 次」实际搜 16 次，用户按 7 分半估的时间就对不上。
        words = list(dict.fromkeys([name] + [c["word"] for c in cs]))
        n_city = max(1, len(cities_of.get(name) or []))
        searches += len(words) * n_city
        groups.append({"position": name, "candidates": [c["word"] for c in cs],
                       "words": words, "cities": n_city,
                       "low_confidence": bool(cs and cs[0].get("low_confidence"))})
    return {**st, "mined": mined, "groups": groups, "will_search": searches}


# ------------------------------------------------------------------ 真搜
def _cdp_module():
    """拿**正在跑**的那个 cdp_run 模块，而不是从磁盘再 import 一份（SPEC §68）。

    以脚本运行时模块名是 `__main__`，函数体内 `import cdp_run` 会把 cdp_run.py
    重新执行一遍：新的调用方配的是 `sys.modules` 里**启动时缓存的旧版 `src.*`**，
    于是一个进程里出现两个版本。2026-12-10 23:22 就是这么炸的：

        resolve_floors() takes from 2 to 4 positional arguments but 5 were given

    那轮 21:37 启动，22:25 才给 `resolve_floors` 加了第 5 参——新 cdp_run + 旧
    src.schedule。报错本身只是噪音，真正的问题是收工自动调词静默失效。

    两个属性都齐才算 cdp_run：只认一个的话，pytest 的 `__main__`、`python -m`
    的包装层都可能被误认。
    """
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "_judge_band") and hasattr(main, "CdpRunner"):
        return main
    import cdp_run
    return cdp_run


async def collect(groups: list[dict], cand: dict, floors: dict, cap,
                  runner=None) -> list[dict]:
    """每个候选词 × 每个城市真搜一遍，只读卡片，不点卡、不判定、不投递。

    `runner` 传进来就复用同一个 CDP 连接（投递收工后调用时必须复用：
    另起一个 `CdpRunner` 会再开一个标签页，和投递抢同一个 Chrome）。
    """
    cdp = _cdp_module()

    own = runner is None
    r = runner or cdp.CdpRunner(dataset="flywheel-autotune")
    rows: list[dict] = []
    total = sum(len(cand.get(g["position"]) or []) * len(g.get("cities") or [])
                for g in groups)
    logger.info("飞轮取数：%d 个方向，共 %d 次搜索（只搜不投）", len(groups), total)
    try:
        if own:
            await r.start()
        for g in groups:
            name = g["position"]
            for item in cand.get(name) or []:
                word = item["word"]
                city_rows = []
                for city in g.get("cities") or []:
                    if not await r.goto_search(city, word):
                        logger.warning("「%s」×「%s」没搜成", word, city)
                        city_rows.append({"city": city, "ok": False, "stats": None})
                        continue
                    await r.apply_filters(g.get("filters") or [])
                    await r.dismiss_greet_dialog(wait=0)
                    cards = await r.list_cards()
                    st = market.stats_for(cards, (floors.get(name) or {}).get(city), cap)
                    city_rows.append({"city": city, "ok": True, "stats": st,
                                      "cards": cards})
                    logger.info("%s ×「%s」× %s：%d 张，过门 %d/%d，中位 %sK",
                                name, word, city, st["n"], st["ok"], st["parsed"],
                                st["p50_high"])
                rows.append({"position": name, "word": word,
                             "why": item.get("why", ""), "cities": city_rows,
                             # 这个词有几个城市没搜成。给 run() 汇总用，也让
                             # keywords_raw.json 自己说得清"这次结论缺了哪几格"。
                             "failed": sum(1 for c in city_rows if not c.get("ok"))})
    finally:
        if own and r.cdp:
            await r.cdp.close()
    return rows


def _floors_and_cap(groups: list[dict]):
    """每个方向各城的薪资底线 + 天花板。复用投递时那一份口径，不另发明。"""
    cdp = _cdp_module()

    floors: dict[str, dict] = {}
    cap = None
    for g in groups:
        band = cdp._judge_band(g)
        floors[g["position"]] = dict(band.get("by_city") or {})
        if cap is None and band.get("max") is not None:
            cap = float(band["max"])
    return floors, cap


def _groups() -> list[dict]:
    """要搜的方向。`plan_all()` 一词一组，这里按 position 去重、城市取并集。

    不去重的话，一张配了 2 个词的卡会让同一批候选词被真搜两遍
    （2026-12-08 实测过，纯粹白翻一倍页面）。
    """
    out: list[dict] = []
    seen: dict[str, dict] = {}
    for g in searchplan.plan_all() or []:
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


def _candidates(groups: list[dict], mined: dict) -> dict:
    """方向名（对照组，永远第一个）+ 飞轮候选。

    方向名必须留着：它是「不修正会怎样」的基准。少了它，飞轮选出来的词
    哪怕比方向名差也没人知道——`pick()` 只在候选之间比，不跟"不修"比。
    """
    out: dict[str, list[dict]] = {}
    for g in groups:
        name = str(g.get("position") or "").strip()
        if not name or not (mined.get(name) or []):
            continue
        items = [{"word": name, "why": "当前方向名（对照组）", "from": "name"}]
        have = {flywheel._norm_key(name)}
        for c in mined.get(name) or []:
            k = flywheel._norm_key(c.get("word") or "")
            if not k or k in have:
                continue
            have.add(k)
            items.append(dict(c))
        out[name] = items
    return out


# ------------------------------------------------------------------ 写回
def apply_to_card(picked: dict) -> dict:
    """把选出的词写进**生效**的目标卡（confirmed），并同步 draft（SPEC §72）。

    为什么写 confirmed 而不是 draft：投递读的是 confirmed，写 draft 等于没写
    ——用户不点确认，修正永远不生效，而飞轮以为自己改过了。

    为什么 draft ≠ confirmed 时不动：用户正在改口径，飞轮这时候插一脚，
    他一确认就把修正覆盖掉了。宁可这一轮不修，也不能改完又丢。

    为什么同时写 draft：`dirty` 的定义是 `draft != confirmed`，只写 confirmed
    就等于**自己造出一个「用户正在改口径」的假信号**，下一轮必定被自己挡住，
    而用户一旦点确认，`confirm()` 又用 draft 把刚写的词盖回去 —— 飞轮只能生效
    一次。2026-12-11 实撞：10:34 写进去，13:18 算完却报「你有未确认的目标改动」。
    两边同步之后，飞轮写完 draft 与 confirmed 一致，下一次还能继续改。
    """
    st = goal.load()
    if st.get("dirty"):
        return {"ok": False, "reason": "你有未确认的目标改动，飞轮先不动；"
                                       "确认后再跑一次", "changed": []}
    card = dict(st.get("confirmed") or {})
    ps = [dict(p) for p in (card.get("positions") or [])]
    draft = dict(st.get("draft") or {})
    dps = [dict(p) for p in (draft.get("positions") or [])]
    dmap = {str(p.get("name") or ""): p for p in dps}
    changed: list[dict] = []
    for p in ps:
        name = str(p.get("name") or "")
        hit = picked.get(name)
        if not hit or not hit.get("word"):
            continue
        old = [str(k) for k in (p.get("keywords") or [])]
        new_word = str(hit["word"])
        if old and old[0] == new_word:
            continue                       # 已经是这个词，不算改动
        new = [new_word] + [k for k in old if k != new_word][:2]
        p["keywords"] = new
        p["ai_word"] = {
            "word": new_word,
            "ok_ratio": hit.get("ok_ratio"),
            "p50_high": hit.get("p50_high"),
            "why": (f"飞轮自动修正（真投成记录 → 候选词 → 真搜验证）：{hit.get('why') or ''}"
                    f"；真能投 {hit.get('real_ok', 0)}/{hit.get('real_parsed', 0)}"
                    if hit.get("criterion") == "real" else
                    f"飞轮自动修正：{hit.get('why') or ''}"),
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        dp = dmap.get(name)
        if dp is not None:
            # 只同步这两项：draft 的薪资/城市等属于用户，飞轮不碰。
            dp["keywords"] = list(new)
            dp["ai_word"] = dict(p["ai_word"])
        changed.append({"position": name, "before": old, "after": new,
                        "criterion": hit.get("criterion"),
                        "real_ok": hit.get("real_ok"),
                        "real_parsed": hit.get("real_parsed"),
                        "no_viable_word": bool(hit.get("no_viable_word"))})
    if not changed:
        return {"ok": True, "reason": "没有需要改的词（选出来的还是原来那个）",
                "changed": []}
    card["positions"] = ps
    card["roles"] = [p["name"] for p in ps]
    draft["positions"] = dps
    draft["roles"] = [p["name"] for p in dps]
    goal.save(confirmed=card, draft=draft)
    return {"ok": True, "reason": f"已修正 {len(changed)} 个方向的搜索词",
            "changed": changed}


# ------------------------------------------------------------------ 主流程
async def run(apply: bool = True, runner=None, force: bool = False,
              every: int = flywheel.TRIGGER_EVERY) -> dict:
    """跑一次完整闭环。

    `force=False` 时没到 20 条就什么都不做（返回 `skipped`），这是投递收工后
    调用的默认姿势——不能每次收工都搜 7 分钟。页面上的按钮传 `force=True`。
    """
    at = datetime.now().isoformat(timespec="seconds")
    st = flywheel.status(every=every)
    if not force and not st["due"]:
        return {"ok": True, "skipped": True, "at": at,
                "brief": f"还没到 {st['every']} 条（新增 {st['since']}），不跑",
                "status": st}

    total = st["total"]
    try:
        mined = flywheel.mine(min_hits=2, adaptive=True)
        groups = _groups()
        cand = _candidates(groups, mined)
        if not cand:
            res = {"ok": True, "at": at, "changed": [],
                   "brief": "飞轮没挖出可用候选词（投成记录不够，或都被职能闸拦掉了）"}
            flywheel.mark_run(total, res)
            return res

        act = [g for g in groups if g["position"] in cand]
        floors, cap = _floors_and_cap(act)
        rows = await collect(act, cand, floors, cap, runner=runner)
        failed = sum(int(r.get("failed") or 0) for r in rows)
        RAW.write_text(json.dumps({"ts": at, "rows": rows, "failed": failed},
                                  ensure_ascii=False),
                       encoding="utf-8")

        rf = config_loader.profile().get("role_filter") or {}
        picked = keywords.pick(rows, role_filter=rf)
        keywords.save(picked, rows, criterion="real")

        applied = apply_to_card(picked) if apply else {"ok": True, "changed": [],
                                                       "reason": "只算不写（apply=False）"}
        brief = keywords.brief(picked)
        if failed:
            # 有格子没搜成时必须说出来：结论只基于成功的那部分，
            # 一个方向全失败就不会进 picked，也就不会被写回（SPEC 54.3 ③）。
            brief += f"；{failed} 次搜索失败，结论只基于成功的那部分"
        res = {"ok": True, "at": at, "picked": picked,
               "changed": applied.get("changed") or [],
               "apply_reason": applied.get("reason") or "",
               "failed": failed,
               "brief": brief}
        flywheel.mark_run(total, res)
        logger.info("飞轮修正完成：%s", res["brief"])
        return res
    except Exception as e:  # noqa: BLE001
        # 失败也要记账，否则下一轮收工又触发一次同样的失败。
        res = {"ok": False, "at": at, "error": f"{type(e).__name__}: {e}",
               "brief": f"飞轮修正失败：{type(e).__name__}: {e}"}
        try:
            flywheel.mark_run(total, res)
        except Exception:  # noqa: BLE001
            pass
        logger.warning("飞轮修正失败：%s", res["error"])
        return res
