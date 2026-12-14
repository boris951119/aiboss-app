"""把「投什么」翻译成「在 BOSS 上怎么搜」。

这一层存在的理由：岗位不是靠推荐流喂过来的，得自己搜。推荐流是按用户
画像猜的，混着外地、外包、完全不对口的岗位；搜索页才是按关键词的确定
结果。但搜索页有一排筛选器，每一项都会改变结果集，所以「选哪些、不选
哪些」必须有明确依据，不能凭手感。

判断依据来自实测（2026-12-04，城市1「AI产品经理」15 条样本）：

  - 求职类型=全职   → 结果集不变（15 → 15）。兼职岗位本来就不是目标，
                     设了只删噪音，是纯收益。
  - 学历要求=本科   → 结果集不变，但语义是「岗位要求本科」，
                     会把「要求大专」的也筛掉——而那些岗位是能投的。
  - 工作经验=5-10年 → 15 张卡的要求全变「5-10年」，也就是**精确匹配
                     岗位要求**。用户 10 年经验能投「3-5年」的岗位，
                     设了这一项等于把这类全砍掉。
  - 薪资待遇档位只有 6 档（3K以下 / 3-5K / 5-10K / 10-20K / 20-50K /
                     50K以上），而判定层的口径是「上限够不够得着城市
                     底线」：城市1 15-25K 可投，设 20-50K 会漏掉它。

结论：**搜索只负责缩到"对的方向 + 对的城市"，"配不配"交给判定层。**
筛选项设得越细，漏投越多，而判定层已经能逐条看 JD 判断。所以默认只
设城市（切城市，不是筛选项）和求职类型；其余项在配置里留了位置，
要开就改 config/filters.yaml，但得知道代价。
"""
from __future__ import annotations

from . import config_loader, goal

# 这些筛选项即使配了也要在页面上提示代价，因为它们会减少可选岗位
COSTLY = {
    "薪水待遇": "档位粗，会漏掉边界岗位（判定层已按城市底线精确算）",
    "薪资待遇": "档位粗，会漏掉边界岗位（判定层已按城市底线精确算）",
    "工作经验": "精确匹配岗位要求，会漏掉「要求年限更低」但你能投的岗位",
    "学历要求": "精确匹配岗位要求，会漏掉「要求学历更低」但你能投的岗位",
    "公司规模": "缩小范围，多数岗位规模不限",
    "公司行业": "行业词表粗，AI 岗位分散在多个行业下",
}


def _goal_for_search() -> dict:
    """优先用已确认的目标卡：投递只认用户确认过的口径。

    没确认过就退回草稿——第一次跑之前用户通常只在对话框里聊了目标，
    还没点确认；这时候全空白等于没得搜。
    """
    st = goal.load()
    return st.get("confirmed") or st.get("draft") or {}


def keyword() -> str:
    """搜索关键词。目标卡里明确给了搜索词就用它，否则用第一个岗位方向。"""
    g = _goal_for_search()
    kws = [k for k in (g.get("search_keywords") or []) if k and k.strip()]
    if kws:
        return kws[0].strip()
    roles = [r for r in (g.get("roles") or []) if r and r.strip()]
    if roles:
        return roles[0].strip()
    prof = config_loader.profile() or {}
    tr = prof.get("target_roles") or []
    if tr and isinstance(tr[0], dict):
        return str(tr[0].get("name") or "").strip()
    return ""


def cities() -> list[str]:
    """按目标卡的城市顺序搜。空则退回 profile 的城市表。"""
    g = _goal_for_search()
    out = [c for c in (g.get("cities") or []) if c and c.strip()]
    if out:
        return out
    return list((config_loader.profile().get("locations") or {}).get("cities") or [])


def filters() -> list[dict]:
    """要点的筛选项：[{group: 界面上的按钮名, item: 要点的选项}]。

    组名走 config/sites/boss.yaml 的 filter_map，不在代码里写死中文——
    站点改名时只改配置。
    """
    cfg = config_loader.filters() or {}
    try:
        fmap = (config_loader.site() or {}).get("filter_map") or {}
    except Exception:  # noqa: BLE001
        fmap = {}

    out: list[dict] = []

    # 求职类型：配置是列表（["全职"]），页面上单选，取第一个
    jt = cfg.get("job_type") or []
    if isinstance(jt, str):
        jt = [jt]
    jt = [x for x in jt if x and x != "不限"]
    if jt and fmap.get("job_type"):
        out.append({"group": fmap["job_type"], "item": str(jt[0])})

    # 薪资待遇：默认不设。配了才用，且必须是页面上的档位原文（如 "20-50K"）
    sal = (cfg.get("salary") or cfg.get("salary_min") or "").strip()
    if sal and sal.lower() not in ("", "不限", "any") and fmap.get("salary_min"):
        if any(ch in sal for ch in "-～~") or sal.endswith("以上") or sal.endswith("以下"):
            out.append({"group": fmap["salary_min"], "item": sal})

    # 以下四项：配置为空数组就完全不点，保持页面默认「不限」
    for key, conf_key in (("experience", "experience"),
                          ("education", "education"),
                          ("industry", "industry"),
                          ("company_size", "company_size")):
        vals = cfg.get(conf_key) or []
        if isinstance(vals, str):
            vals = [vals]
        vals = [v for v in vals if v and v != "不限"]
        if vals and fmap.get(key):
            out.append({"group": fmap[key], "item": str(vals[0])})

    return out


def positions_of(g: dict | None = None) -> list[dict]:
    """目标卡上的岗位卡（SPEC 15）。老卡没有 positions 时合成一张。"""
    g = g if g is not None else _goal_for_search()
    pos = [p for p in (g.get("positions") or []) if isinstance(p, dict) and p.get("name")]
    if pos:
        return pos
    kw = keyword()
    if not kw:
        return []
    return [{"name": kw, "keywords": [kw],
             # 合成卡没有用户填的范围：城市照给，范围留空（SPEC §75.1）。
             "city_bands": {c: {} for c in cities()}, "source": "user"}]


def plan_all(g: dict | None = None) -> list[dict]:
    """一张卡一组：{position, keyword, label, cities, salary_min, filters, ...}。

    各搜各的城市，**不合并**：把「AI产品经理」和「AI讲师」的城市揉成
    「城市1→城市2→…」一串，等于替用户决定了「谁先谁后」，也让日志再也对不上
    「哪个方向搜到了什么」。

    一张卡可以配最多 3 个词（`goal._clean_position`），**每个词各成一组**。
    2026-12-08 之前只取 `keywords[0]`，于是「AI产品经理」卡上的
    「智能体产品经理」从来没被搜过——卡上写着两个词，实际只跑了一个，
    页面上还照实显示两个，属于配置和行为不一致。改成一词一组后，
    `label` 带上词名（`高级管理岗·AI产品总监`），`_gs` 的计数、日志、
    页面的「先搜/再搜」都按 label 分开，不再互相清零。

    `g` 传草稿时用来预览「确认后会怎么搜」，不传就按生效的那份。
    """
    g = g if g is not None else _goal_for_search()
    base = plan()
    out: list[dict] = []
    for p in positions_of(g)[:goal.MAX_POSITIONS]:
        kws = [str(k).strip() for k in (p.get("keywords") or []) if str(k).strip()]
        kws = kws[:3] or [str(p.get("name") or "").strip()]
        kws = [k for k in kws if k]
        if not kws:
            continue
        bands = dict(p.get("city_bands") or {})
        city_list = [c for c in bands if c]
        name = str(p.get("name") or kws[0])
        if not city_list:
            # 没有城市 = 这张卡本轮不搜（SPEC §75.1）。不退回全局城市：
            # 那等于替用户决定投哪儿，而城市列表现在就是 range 的键。
            logger.info("「%s」没有配城市，本轮不搜", name)
            continue
        for kw in kws:
            out.append({
                "position": name,
                "keyword": kw,
                # 单词的卡不加后缀：日志和页面上的「AI产品经理」还是原来那行。
                "label": name if len(kws) == 1 or kw == name else f"{name}·{kw}",
                # 这张卡一共几个词。执行层用它把「每个方向每轮 20 个」按词均分，
                # 否则一张 3 词的卡会变成每轮 60 个，把别的方向的配额挤掉。
                "card_words": len(kws),
                # 均分的余数给这张卡的第一个词（`quota += per_round % words`）。
                "is_first_word": kw == kws[0],
                "cities": city_list,
                # 薪资范围原样带给执行层（SPEC §75.1）：{城市: {min, max}}。
                # 不在这一层折算成数字——折算就丢了「哪座城市是哪个数」。
                "city_bands": bands,
                "source": p.get("source") or "user",
                "filters": base["filters"],
                "skipped": base["skipped"],
                "city_control": base["city_control"],
                "enabled": base["enabled"],
            })
    return out


def plan() -> dict:
    """给页面和日志看的一整份计划，含「哪些没设、为什么」。

    这是**第一组**的样子（兼容旧页面/旧日志）。5 组的总览走 `plan_all()`；
    执行层 2026-12-05 起按 `plan_all()` 逐组跑（SPEC 17）。
    """
    cfg = config_loader.filters() or {}
    chosen = filters()
    chosen_groups = {c["group"] for c in chosen}

    try:
        fmap = (config_loader.site() or {}).get("filter_map") or {}
    except Exception:  # noqa: BLE001
        fmap = {}

    skipped = []
    for key, group in fmap.items():
        if key == "location" or group in chosen_groups:
            continue
        why = COSTLY.get(group)
        if why:
            skipped.append({"group": group, "why": why})

    try:
        fmap_loc = fmap.get("location") or "城市"
    except Exception:  # noqa: BLE001
        fmap_loc = "城市"

    return {
        "keyword": keyword(),
        "cities": cities(),
        "filters": chosen,
        "skipped": skipped,
        "city_control": fmap_loc,
        "note": "搜索只缩到「对的方向 + 对的城市」，配不配交给判定层",
        "enabled": bool(cfg.get("search_enabled", True)),
        "position_count": len(positions_of()),
    }


def brief() -> str:
    """一行摘要，写进运行日志，事后能对上「这轮到底搜了什么」。

    2026-12-05 起执行层跑**全部组**（SPEC 17），所以这里不再写「其余未执行」，
    改成交给 `schedule.brief()` 按组列出来。只跑一组的兼容路径由 `plan()` 兜。
    """
    p = plan()
    groups = plan_all()
    if len(groups) > 1:
        from . import schedule
        return schedule.brief(groups)
    parts = []
    if p["keyword"]:
        parts.append(f"关键词「{p['keyword']}」")
    if p["cities"]:
        parts.append("城市 " + "→".join(p["cities"]))
    if p["filters"]:
        parts.append("筛选 " + "、".join(f"{f['group']}={f['item']}" for f in p["filters"]))
    else:
        parts.append("筛选 只设城市")
    return "；".join(parts) or "（没有可用的搜索条件）"
