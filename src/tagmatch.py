"""标签匹配：把"该不该投"从模型自由发挥，变成集合运算。

三类要求分开处理，不能混在一起比：
  fact  学历 / 年限 / 城市 / 语言 → 结构化比较，不走向量
  must  具体技能、具体领域经验   → 向量相似度比对
  nice  加分项                   → 缺失不影响投递
  另有抽象软要求（沟通、抗压、学习能力）→ 直接忽略，这种要求不构成门槛

所有判定都能追溯到"哪条没具备、最接近的简历标签是什么、相似度多少"，
同一输入必然同一结果。
"""

from __future__ import annotations

import re

from src import config_loader, llm_client
from src.tags import (DOMAIN_HINTS, GENERIC_SOFT, SOFT_SIGNALS, STRONG_LEVEL,
                      _major_ok, _nfkc, classify_ownership, hit_ok, industry_foreign,
                      is_major_fact, resume_text, term_hit)

# 规则版本：写进判定结果和投递记录，回放时能分清是哪版规则做的决策
POLICY_VERSION = "term-v1"

DEGREE_RANK = {"大专": 1, "本科": 2, "硕士": 3, "博士": 4, "研究生": 3}

# 缺几条必备项还算"值得聊"。用绝对条数而不是比例：
# 分母是抽取粒度决定的（同一份 JD 拆出 26 条还是 15 条，缺失率能差一倍），
# 比例不稳，条数稳。实测 10 条复评上，比例口径 5/10，条数口径 8/10。
MISS_LIMIT = 3

# BOSS 的薪资写法：「20-30K·15薪」「50-80K」「25-50K·14薪」。
# 只认千元月薪口径；「20-30万」是年薪，不参与，宁可不管也不猜错。
_SALARY_RX = re.compile(r"(\d+(?:\.\d+)?)\s*[-~—至]\s*(\d+(?:\.\d+)?)\s*[Kk千]")
# 另两种口径：「180-220元/天」「20-30万/年」。判定层必须折成月薪才能比较
# （2026-12-09：8 条日薪岗被当成薪资达标投了出去，见 SPEC 53）。
# 注意：`salary_low/high` **不用**这两条——统计层靠它们把非月薪岗标 unknown。
_SALARY_DAY_RX = re.compile(
    r"(\d+(?:\.\d+)?)\s*[-~—至]\s*(\d+(?:\.\d+)?)\s*元\s*/?\s*[天日]")
_SALARY_DAY_ONE_RX = re.compile(r"(\d+(?:\.\d+)?)\s*元\s*/?\s*[天日]")
_SALARY_YEAR_RX = re.compile(
    r"(\d+(?:\.\d+)?)\s*[-~—至]\s*(\d+(?:\.\d+)?)\s*万\s*/?\s*年")
_SALARY_YEAR_ONE_RX = re.compile(r"(\d+(?:\.\d+)?)\s*万\s*/?\s*年")
# 法定月计薪天数（21.75 × 12 = 261 天）。写常量，别在公式里留魔数。
_DAYS_PER_MONTH = 21.75
# 负责人级岗位的定价逻辑不是产品经理口径，薪资带对它们不适用
_LEAD_TITLE_RX = re.compile(r"负责人|总监|Head|Leader|VP|总经理|首席|Director|Head of", re.I)
# 岗位明说「独立主导」时，「参与过」不算满足。四格实验里 14B 与 DS 分歧的
# 第二种情形正是这里——DS 把「方案规划 + 客户交付」当成售前经历，14B 不接受。
_OWNERSHIP_DEMAND_RX = re.compile(r"独立|主导|牵头|亲自|从\s*0\s*到\s*1|从零到一|负责过|一手")

# 年龄：只认「18-32岁」「35岁以下」这种显式写法，不把「18-32个月」当年龄
_AGE_RX = re.compile(r"(\d{1,3})\s*(?:[-~—至]\s*(\d{1,3}))?\s*岁")
# 年限带领域限定时，光有总年限不够——「5年以上AI架构经验」不能用 8 年产品经验糊过去
_YEAR_DOMAIN_HINTS = ("人工智能", "架构", "研发", "算法", "模型", "智能体", "产品", "开发")
# 点名技能/框架的缺失不许当「待沟通」放行。用具体短语，不用「框架」这种泛词。
_CORE_SKILL_RX = re.compile(
    r"开发语言|技术框架|编程|服务端|Harness|大模型调优|模型调优|"
    r"DPO|PPO|GRPO|PyTorch|TensorFlow|LangGraph|Agents?SDK|Claude", re.I)
# 只有"点名具体技术 + 强程度词"才算核心不符。
# 离线回归证明：拿任意英文词（Agent/vibe/coding/AIGC/POC）当硬门槛，会把
# 一批人工判 apply 的产品岗误杀——AI 产品经理写「能使用 Python」不等于
# 架构师写「熟练运用 Python」是同一道门槛。
_HARD_TECH_TOKENS = ("python", "pytorch", "tensorflow", "langgraph", "fastapi",
                     "node.js", "typescript", "javascript", "golang", "kubernetes",
                     "dpo", "ppo", "grpo", "claude", "agents sdk", "sdk")
# 点名具体工具的缺失：这是"我不会用这个东西"，不是"企业写得模糊"。
# 与 _HARD_TECH_TOKENS 的差别是**不需要强程度词**——「需要用过 Cursor」和
# 「熟练使用 Cursor」是同一道门槛，写不写"熟练"都得会。
# 来源：`ai产品工程师` 一单，JD 写「熟练使用 Cursor、Claude Code、Codex」，
# 短名分 0.675 差一点没命中，于是记一笔待沟通就投出去了。
_CONCRETE_TOOL_RX = re.compile(
    r"cursor|codex|claude\s*code|copilot|windsurf|trae|"
    r"figma|axure|sketch|xmind|jira|confluence|"
    r"tableau|power\s*bi|looker|superset|"
    # 2026-12-08：AI 生成类工具之前完全不在表里，于是「深度使用 Midjourney/
    # Stable Diffusion/ComfyUI，熟悉 ControlNet、LoRA」这种点名工具的要求
    # 被当成"聊一下就行"，`AI资产设计负责人`（15-25K）就这么投出去了。
    # 这不是产品岗的经验差异，是另一条职业路径（美术/设计）的吃饭工具。
    r"midjourney|stable\s*diffusion|\bsd\s*xl\b|comfyui|controlnet|lora|"
    r"dall[\s·\-]?e|sora|runway|pika|suno|"
    r"可灵|即梦|文心一格|通义万相", re.I)

# 与 hit_ok 共用同一张词表，避免两处判"算不算硬要求"时口径漂移
# （曾经 tags 侧漏了「熟练使用」、tagmatch 侧漏得更多，两边各判各的）
_STRONG_LEVEL_RX = re.compile("|".join(STRONG_LEVEL))

# 「纯元信息」标签：只由 角色名词 / 岗位后缀 / 年限修饰 三类词拼成，不含任何
# 领域、行业、技能、工具名。只给"同句事实已满足、这条 must 能不能免"用（见 _years_like）。
#
# 2026-12-10 之前词表是 `{0,2}` 的盲枚举，漏了「岗位后缀」和「N年」前缀，导致
# `产品经理经验` / `产品经理工作经验` / `5年产品经验` 判 False——全量 1273 行记录里
# 13 条假缺失由此而来（SPEC 36.3.1 / 判据 87/88）。改成"三类词任意 1-3 段拼接"。
#
# **不许**往 HEAD 里加 运营/设计/数据/平台/智能体/大模型：那会把 `运营经验`、
# `大模型经验` 变成 True，豁免范围就超出判据 87 的要求了（SPEC 36.3.1 已写死）。
_YEARS_HEAD = r"(?:AI|人工智能|产品|研发|项目|业务|管理|相关|工作|行业|从业|技术|解决方案)"
_YEARS_SUFFIX = r"(?:经理|负责人|总监|专家|主管|架构师|顾问)"
_YEARS_PREFIX = r"(?:\d+|[一二三四五六七八九十]+)?年?(?:以上|及以上)?"
_YEARS_TAG_RX = re.compile(
    r"^" + _YEARS_PREFIX + r"(?:" + _YEARS_HEAD + r"|" + _YEARS_SUFFIX + r"){1,3}经验$"
    r"|^(?:工作|从业|相关)?年限$|^years$", re.I)


def salary_low(salary: str) -> float | None:
    """取薪资区间下限（K/月）。解析不出来返回 None，调用方按"不拦"处理。"""
    m = _SALARY_RX.search((salary or "").replace(" ", ""))
    return float(m.group(1)) if m else None


def salary_high(salary: str) -> float | None:
    """取薪资区间上限（K/月）。城市底线看的是这个数，不是下限。"""
    m = _SALARY_RX.search((salary or "").replace(" ", ""))
    return float(m.group(2)) if m else None


def salary_month(salary: str) -> tuple[float | None, float | None, str]:
    """三种薪资口径统一折成 K/月，给**判定层**用。返回 `(low, high, basis)`。

    与 `salary_low/high` 的区别是有意的，两边不能合并：

    | 口径 | `salary_low/high` | `salary_month` |
    |---|---|---|
    | `20-35K` | 20 / 35 | 20 / 35（basis=""） |
    | `180-220元/天` | None（统计层标 unknown） | 3.92 / 4.79（日薪折月） |
    | `20-30万/年` | None（同上） | 16.67 / 25.0（年薪折月） |

    为什么判定层不能沿用 None 就放行（2026-12-09 实撞）：`salary_skip` 三道判断
    全带 `is not None` 守卫，解析不出等于**直接放行**——于是「FDE 实习生
    180-220元/天」带着 `reason: 必备条件全部具备` 真投了出去。197 条真投成记录里
    这种日薪岗有 8 条，折月只值 3.3-6.6K，连城市2 15K 地板都够不到。

    为什么统计层不跟着改：`market.py` 的口径是「元/天、年薪、面议参与不了月薪 K
    的比较，宁可标 unknown」，日薪岗会把城市中位数拉垮。两边口径不同是设计。
    """
    s = (salary or "").replace(" ", "")
    low, high = salary_low(s), salary_high(s)
    if low is not None and high is not None:
        return low, high, ""

    k = _DAYS_PER_MONTH / 1000          # 元/天 → K/月
    m = _SALARY_DAY_RX.search(s)
    if m:
        return (round(float(m.group(1)) * k, 2),
                round(float(m.group(2)) * k, 2), "日薪折月")
    m = _SALARY_DAY_ONE_RX.search(s)
    if m:
        v = round(float(m.group(1)) * k, 2)
        return v, v, "日薪折月"

    k = 10 / 12                         # 万/年 → K/月
    m = _SALARY_YEAR_RX.search(s)
    if m:
        return (round(float(m.group(1)) * k, 2),
                round(float(m.group(2)) * k, 2), "年薪折月")
    m = _SALARY_YEAR_ONE_RX.search(s)
    if m:
        v = round(float(m.group(1)) * k, 2)
        return v, v, "年薪折月"

    return None, None, ""


def city_of(jd: dict) -> str:
    """岗位所在城市。

    优先用详情页「城市」链接（BOSS 的城市编码那一条最准），退化用卡片上的
    「城市·区·商圈」。公司名不能用：注册地可能是外地而岗位在本市。
    """
    raw = str(jd.get("city") or jd.get("loc") or "").strip()
    return raw.split("·")[0].strip()


def _city_floor(city: str, band: dict) -> tuple[float | None, str]:
    """返回（该城市的薪资底线，底线所属城市名）。

    城市没提到（提取不到）就不设底线——不知道是哪就不猜，宁可放过也不误杀。
    提到的城市不在 by_city 里，退化用 band.min（用户表达的通用最低薪资）。
    by_city 为空 dict 时，**所有**城市都走 band.min——这就是"不分城市、
    统一 10K 起"的表达方式。
    """
    by_city = band.get("by_city") or {}
    if city:
        for name, floor in by_city.items():
            name = str(name)
            if name and (name in city or city in name):
                return float(floor), name
        if band.get("min") is not None:
            return float(band["min"]), city
    return None, ""


def _city_cap(city: str, band: dict) -> float | None:
    """这座城市的定位上限（SPEC §75.1）。

    先按城市匹配（规则同 `_city_floor`：`name in city or city in name`）取
    `cap_by_city[城]`；取不到再退 `band["max"]`——回归路径（不懂结构、只读
    profile.yaml）里只有全局一个上限，那条路不能断。
    城市提取不到时同样退全局：不知道是哪座城就不猜，宁可放过。
    """
    by_city = band.get("cap_by_city") or {}
    if city:
        for name, cap in by_city.items():
            name = str(name)
            if name and (name in city or city in name):
                return float(cap)
    cap = band.get("max")
    return float(cap) if cap is not None else None


def salary_skip(jd: dict, band: dict) -> dict | None:
    """薪资约束：城市底线 + 定位上限（只看下限）。返回 None 表示放行。

    两条判据（2026-12-10 起，SPEC §62.0 把原来的第三条天花板判据作废）：
      - 城市底线看上限：15-18K 的天花板够不到城市水位，谈不上去；
      - 定位上限看下限：起步价就超过我的上限，没得谈。

    **天花板那条为什么删了**（2026-12-10 实测）：
    `high > max × cap_ratio`（45 × 1.5 = 67.5K）会把 40-70K、45-70K·15薪、
    40-70K·14薪 这类**下限完全在我范围内**的岗位整条跳掉。14:38 那轮砍了 8 个，
    而当轮真正进 LLM 判定的岗位也只有 8 个——砍掉的和判定的数量相等。

    原设计（SPEC §34，2026-12-08）的理由是「45-75K 和 50-70K 只差 5K，
    一个投一个跳，测的是边界噪音」。但现在 45-75K 会放行、50-70K 因下限 50>45
    仍跳——差别来自下限是否越过上限，这正是要判的东西，不是噪音。

    `cap_ratio` 字段保留在配置里（`config_loader.REQUIRED_FIELDS` 有它），
    但本函数不再读它。

    band 从哪来：投递时是目标卡换算的（goal.salary_override），回归时是
    profile.yaml。所以用户在对话里说"城市1 20、城市2 15"，下一次判定就分开算了，
    不需要改配置文件。
    """
    if not band.get("enabled"):
        return None
    salary = str(jd.get("salary") or "")
    # 判定层用折算口径（SPEC 53）：日薪/年薪折成月薪再比，K 口径原样。
    # 解析不出（面议）仍是 None → 两道判断都不拦，这是有意保留的"不猜"。
    low, high, basis = salary_month(salary)
    note = f"（{basis}折 {low:g}-{high:g}K）" if basis and low is not None and high is not None else ""

    floor, floor_city = _city_floor(city_of(jd), band)
    if floor is not None and high is not None and high < floor:
        return {"reason": f"薪资 {salary}{note} 上限 {high:g}K 够不到{floor_city}底线 "
                          f"{floor:g}K",
                "rule": f"分城市薪资底线：上限 < by_city[{floor_city}]"}

    cap = _city_cap(city_of(jd), band)
    if cap is not None:
        # 2026-12-10 改口径（SPEC §62.0）：天花板这一条**作废**，只看下限。
        # 原实现 `high > cap*ratio → 跳` 会把 40-70K 这类下限完全在范围内的
        # 岗位整条砍掉；14:38 那轮实测砍了 8 个，与当轮真正进判定的岗位数相同。
        # `cap_ratio` 字段保留（老配置里还有），但不再参与判定。
        if low is not None and low > cap:
            return {"reason": f"薪资 {salary}{note} 下限高于定位上限 {cap:g}K，超出投递区间",
                    "rule": "薪资范围：下限高于该城市 max"}
    return None


def domain_hit(jd: dict, cfg: dict) -> tuple[str, int]:
    """JD 的主赛道：哪个业务方向被提到次数最多。

    为什么用"次数"而不是"出现在要求里"：JD 顺带写一句「服务营销行业客户」不算
    主赛道，反复出现才说明这岗位就是干这个的。阈值默认 2 次，单次命中一律放过。
    为什么放在判定最前面：这是纯词频，不调模型。先拦掉方向不对的，
    后面的抽取和桥接就白省了——一次判定省 30-60 秒。
    """
    text = f"{jd.get('title') or ''}\n{jd.get('body') or ''}".lower()
    # PDF 抽出来的 JD 会把「金」写成康熙部首「⾦」，「基金」永远对不上「基⾦」——
    # 2026-12-07「高级理财经理」就是这么被判进可投的：整段讲基金从业资格、
    # 财富管理、高净值客户，方向闸一个词都没命中。判定正文走的是同一套归一，
    # 词频闸漏掉这一步，等于让归一失效在最前面。
    text = _nfkc(text)
    best_name, best_n = "", 0
    for name, keys in (cfg.get("exclude") or {}).items():
        n = sum(text.count(str(k).lower()) for k in keys)
        if n > best_n:
            best_name, best_n = name, n
    if best_n >= int(cfg.get("min_hits", 2)):
        return best_name, best_n
    return "", 0


def role_gate(title: str, cfg: dict, position: str = "") -> dict | None:
    """职能闸：这张卡的标题跟「这一组在投的方向」对不对得上。放行返回 None。

    **为什么不能再用一张全局黑名单**（2026-12-08 用户改预设岗位后暴露）：
    他的方向横跨产品、解决方案架构、高级管理（联合创始人/合伙人）、
    FDE（交付/解决方案工程）四种职能。黑名单只能写"拦什么"，写不了
    "每个方向该出现什么"——「架构师」对产品方向是垃圾，对架构方向是正解。

    三档，按顺序：
      1. `block_any` —— 跟方向无关的身份不对：销售、人事、财务、法务…
         无论投哪个方向都拦。
      2. `by_position[position]` —— 这一组方向的白名单，标题必须命中其一。
         命中不了说明搜出来的不是这个方向的活。
      3. 没配的方向走 `default_must_words`（默认「产品」）。

    白名单只做 NFKC + 小写 + 子串，不看正文：JD 正文里「与架构师协作」
    「配合销售团队」是协作关系，不能当岗位职能。
    """
    t = _nfkc((title or "").lower())

    # 第 0 档：业务域词。标题里写了产品岗名时，这些词说的是**业务域**，不是
    # 岗位本身——「销售中台产品经理」「运营平台产品经理」是产品岗。
    # 判据 40 已经把这个口径写死了（「职能词说的是业务域，不是岗位本身」），
    # 旧两档规则里 `block_unless_product` 就是这么实现的。
    #
    # 2026-12-08 补「销售」时踩到的坑：直接塞进 `block_any` 会把
    # 「销售中台产品经理」拦掉——那是产品岗。所以这类词单独一档，
    # 只在标题没写产品岗名时才算「岗位职能是它」。
    #
    # **「写了产品」不等于产品岗**（实测）：「AI产品销售」「AI产品运营」
    # 「AI产品推广月薪8k上不封顶」都含「产品」，但那是销售/运营岗在卖产品。
    # 判据是「产品」后面紧跟的是不是**岗位后缀**：
    #   产品经理 / 产品负责人 / 产品总监 / 产品专家  → 产品岗，放行
    #   产品销售 / 产品运营 / 产品推广              → 销售运营岗，拦
    domain_words = [str(x) for x in (cfg.get("domain_words") or [])]
    if domain_words:
        prod_words = [str(x).lower()
                      for x in (cfg.get("product_words") or ["产品"])]
        heads = [str(x).lower() for x in (cfg.get("product_head_words")
                                          or ["经理", "负责人", "总监", "专家",
                                              "主管", "架构师", "顾问"])]
        # 「产品」和岗位后缀之间允许夹着业务域词：「产品运营主管」「产品销售经理」
        # 是产品岗（判据 46 的好岗里有「智能体产品运营主管」，今天 00:04 真投过）。
        # 紧邻匹配会把它判成运营岗，所以放宽成「产品…后缀，中间不超过 4 个字」。
        #
        # 反过来，「AI产品运营」「AI产品销售」后面没有岗位后缀，仍判为销售运营岗。
        # 「运营」不能当后缀：它自己就是业务域词，当后缀会把「AI产品运营」放过去。
        is_prod = False
        for pw in prod_words:
            for h in heads:
                if re.search(rf"{re.escape(pw)}.{{0,4}}?{re.escape(h)}", t):
                    is_prod = True
                    break
            if is_prod:
                break
        if not is_prod:
            for w in domain_words:
                if str(w).lower() in t:
                    return {"blocked": str(w), "kind": "block",
                            "reason": f"岗位职能是「{w}」岗（标题已写明），不在投递范围"}

    # 第 1.5 档：按方向的豁免（2026-12-11，SPEC §73 / 判据 113）。
    #
    # `block_any` 里的 `全栈/应用工程师/技术负责人` 是 12-08 为**产品方向**补的
    # （当时连着投了 AI 应用工程师 / AI 技术负责人 / AI全栈工程师）。
    # 但这一档全局生效，而 FDE 卡 12-10 才建：「AI应用工程师（FDE 前线部署方向）」
    # 对产品方向是错岗，对 FDE 方向正是本岗，却被同一个词拦掉。
    # 12-11 13:40 那轮实测 27 次落在 4 个 FDE 标题上，且它们都过了薪资预筛。
    #
    # 只跳过**命中豁免表的那一个词**，继续判下一个：同标题里别的拦截词照旧生效
    # （「FDE 人事专员」仍被「人事」拦）。position 为空时豁免表不生效，
    # 回归/单条复评仍走旧两档口径。
    _allow = []
    if position:
        _av = (cfg.get("allow_by_position") or {}).get(position)
        if isinstance(_av, list):
            _allow = [str(x).lower() for x in _av]
    for w in (cfg.get("block") or []) + (cfg.get("block_any") or []):
        wl = str(w).lower()
        if wl in _allow:
            continue
        if wl in t:
            return {"blocked": str(w), "kind": "block",
                    "reason": f"岗位职能是「{w}」岗（标题已写明），不在投递范围"}

    bp = cfg.get("by_position") or {}
    spec = bp.get(position) if position else None
    if isinstance(spec, dict):
        must = [str(x) for x in (spec.get("must_words") or [])]
    elif isinstance(spec, list):
        must = [str(x) for x in spec]
    elif position:
        # 这个方向没单独配 → 用全局兜底词表（新方向加进卡里但还没配词表时）
        must = [str(x) for x in (cfg.get("default_must_words") or [])]
    else:
        # 没传方向（回归、单条复评）→ 不启用白名单，走旧的两档规则。
        # 这是有意的：79 条历史标注都是在旧规则下标的，换口径重判会让
        # "回归通过"变成假象。生产链路（cdp_run）一定带 position。
        must = []

    if not must:
        is_prod = any(str(w).lower() in t for w in (cfg.get("product_words") or ["产品"]))
        if not is_prod:
            for w in (cfg.get("block_unless_product") or []):
                if str(w).lower() in t:
                    return {"blocked": str(w), "kind": "block",
                            "reason": f"岗位职能是「{w}」岗（标题已写明），不在投递范围"}
        return None
    if any(w.lower() in t for w in must):
        return None
    # 理由里把词表**列全**：之前只列 `must[:3]`，而「高级管理岗」的表有 12 个词
    # （总监、负责人都在里面），截断后记录里写着「没有联合创始人/创始人/合伙人」，
    # 用户会以为这个方向只认创始人——那他看到「AI产品总监」被拦就觉得是 bug。
    # 长表用「等 N 个词」收尾，数字是真的，不制造误解（SPEC §38）。
    shown = "、".join(must[:4]) + (f"…等 {len(must)} 个词" if len(must) > 4 else "")
    return {"blocked": "", "kind": "whitelist",
            "reason": f"标题没有「{shown}」中的任何一个"
                      f"（这组在投「{position or '产品'}」），不是这个方向的岗"}


# 岗位性质词：兼职 / 实习 / 讲师。**只有这三个**——2026-12-11 城市1 FDE 全量
# 195 张实测，「远程」「日结」「小时工」各 0 条，不因为想象加规则（SPEC §69.4）。
NATURE_BLOCK_WORDS = ("兼职", "实习", "讲师", "应届", "校招", "校园招聘")

# 否定写法：标题写这些就是在**主动排除**应届/校招，属语义反向，必须先判（SPEC §70.1）。
# 反例：`B端AI产品经理（社招岗位，不是校招！）` 20-40K，360 集团——裸拦「校招」会误杀。
NATURE_NEGATIONS = ("不是校招", "非校招", "社招")


def nature_gate(title: str) -> dict | None:
    """岗位性质闸：兼职 / 实习 / 讲师 / 应届 / 校招 / 校园招聘类岗，无论投哪个方向都不投。

    只按**标题**判、不读正文：JD 正文里「配合兼职团队」「管理实习生」说的是
    协作关系，不是岗位性质本身——与 `role_gate` 白名单同一个口径。

    与 `role_gate` 的区别是它**不按方向变**：这些词在任何方向都是「不投」，
    所以不需要 position 参数，也不读 cfg（词表是代码常量，改了要过测试）。

    判定顺序（SPEC §70.1）：**先判否定（NATURE_NEGATIONS），再判拦截词**。
    `社招岗位，不是校招！` 这类写法语义相反，放到后面会被「校招」先吃掉。

    实测代价：195 张 FDE 全量命中 2 条讲师岗（§69.3）；1272 条唯一岗位命中 9 条
    应届/校招类，扣掉 1 条否定写法后实际拦 8 条，其中只有亚信 1 条改变决策（§70）。
    """
    t = _nfkc((title or "").lower())
    if not t:
        return None
    for n in NATURE_NEGATIONS:
        if n in t:
            return None
    for w in NATURE_BLOCK_WORDS:
        if w.lower() in t:
            return {"blocked": w, "kind": "nature",
                    "reason": f"岗位性质是「{w}」岗（标题已写明），不在投递范围"}
    return None


def _ai_hit_rx(word: str) -> re.Pattern:
    """把一个 AI 词表条目编成匹配式。

    纯英文/数字条目必须加字母边界：不加会让 `Detail`、`Email`、`maintenance`、
    `Baidu` 全部命中 `AI`（`AI` 是这三者的子串）。中文条目没有词边界概念，
    直接子串匹配。
    """
    w = str(word or "")
    if not w:
        return re.compile(r"(?!x)x")  # 永不匹配
    if re.fullmatch(r"[A-Za-z0-9]+", w):
        return re.compile(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])", re.I)
    return re.compile(re.escape(w), re.I)


def ai_words_hit(text: str, cfg: dict) -> int:
    """这段文字里 AI 类词命中多少次（SPEC §58 / 判据 71/72）。

    词表来自 `profile.yaml` 的 `ai_relevance.words`。**表为空就返回 0**，
    由调用方按「没有配置就不拦」处理——不许因为读不到配置把卡全拦光。
    """
    words = (cfg or {}).get("words") or []
    if not words or not text:
        return 0
    # 与 domain_hit 同一套归一：PDF 抽出来的 JD 会用康熙部首写「⼈」「⾦」，
    # 「人工智能」永远对不上「⼈工智能」。
    t = _nfkc(str(text))
    return sum(len(_ai_hit_rx(w).findall(t)) for w in words)


def ai_relevance_gate(title: str, body: str, cfg: dict,
                      position: str = "") -> dict | None:
    """AI 相关性闸：这个岗位到底是不是 AI 岗。放行返回 None（SPEC §58）。

    2026-12-09 23:46/23:49 两条误投的由来：`AI产品经理` 的白名单含「产品」，
    公司6物产「产品经理（疆内/疆外）」和公司7「产品企划（用户体验）」都过了职能闸；
    农业、两轮车又不在 `domain_filter.exclude` 里，方向闸也不响。整条判定链
    没有任何一道闸问过「这是不是 AI 岗」，于是两份全文没提 AI 的 JD 被真投出去。

    两层用法：
      - 卡片级：只传 `title`，`body=""`。此时正文恒 0 命中，等价于
        「只有 `title_required_by_position` 里的方向才要求标题命中」。
        省下一次白点开。
      - 判定层：传 `title` + 卡片自带的原始正文。标题没命中时看正文命中次数，
        够 `body_min_hits` 就放行 —— FDE 这类方向标题本来不写 AI，
        但正文里 AI 出现十几次，靠这一条才不会被误杀。
    """
    cfg = cfg or {}
    words = cfg.get("words") or []
    if not words:
        return None  # 没配置不拦
    if ai_words_hit(title, cfg) > 0:
        return None
    need = int(cfg.get("body_min_hits", 1))
    if position and position in (cfg.get("title_required_by_position") or []):
        return {"kind": "ai-title",
                "reason": f"与 AI 无关：标题里没有 AI 相关内容"
                          f"（这组在投「{position}」，标题必须指明 AI）"}
    # 没有正文可判就放行：卡片级只拿到标题，JD 抓不到正文时也是空串。
    # 这两种情况都由下游闸兜（卡片级 → 判定层；空正文 → 「JD 提取不完整，保守跳过」）。
    # 不能在这里按「正文命中 0」拦 —— 那会把不在 title_required_by_position 里的方向
    # （FDE、AI解决方案专家）在卡片级全杀光，14 条 FDE 投成一夜之间归零。
    if not body:
        return None
    n = ai_words_hit(body, cfg)
    if n >= need:
        return None
    return {"kind": "ai-body",
            "reason": f"与 AI 无关：标题和 JD 正文都没有 AI 相关内容"
                      f"（正文命中 {n}/{need}）"}


def role_hit(title: str, cfg: dict, position: str = "") -> str:
    """标题写的职能是不是产品岗。命中返回那个词，否则空串。

    保留下来的旧接口：`test_role_filter.py` 44 条都在测它，删了要重写一遍。
    新代码请用 `role_gate()`——它能把"身份不对"和"这组方向不对"分开，
    理由也写得更准。这里只做兼容：拦了就返回词，白名单没过返回 `(方向不符)`。
    """
    g = role_gate(title, cfg, position)
    if not g:
        return ""
    return g.get("blocked") or "(方向不符)"



def _cos(a: list[float], b: list[float]) -> float:
    s = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return s / (na * nb) if na and nb else 0.0


def _degree_rank(s: str) -> int:
    for k, v in DEGREE_RANK.items():
        if k in (s or ""):
            return v
    return 0


def _is_soft(tag: str, quote: str = "") -> bool:
    """软信号：抽象特质和态度，不构成能力门槛。"""
    text = f"{tag or ''} {quote or ''}"
    return any(k in text for k in SOFT_SIGNALS)


# 以「能力 / 意识 / 素质 / 精神 / 态度」结尾的 tag 都是抽象特质，没有可核对的具体
# 做法，不该单独占一条门槛。这条规则来自 Soul「Agent 产品经理」的误杀：
# 原句「具备质量意识与数据分析能力，能够设计评测用例、验收标准和效果指标」被拆成
# 6 条独立 must，三句这样的软性描述共 13 条，把分母从 8 撑到 21，缺失 11/21 直接判跳。
# 但候选人两次都打「该投」——缺的不是能力，是这句要求的可核对性。
# 只按后缀判，不按"句子软不软"判：同一句里的「评测用例设计」是具体做法，必须留下。
_SOFT_TAIL_RX = re.compile(r"(能力|意识|素质|精神|习惯|态度|素养)$")


def _is_generic(tag: str, quote: str = "") -> bool:
    """软要求不构成门槛。

    只看 tag，不看 quote——quote 是整条要求原文，「有AI native的产品思维」
    因为带"思维"两个字就把整条（含真正的产品能力）判成软要求，会误杀。
    """
    t = (tag or "").strip()
    if _SOFT_TAIL_RX.search(t):
        return True
    return any(k in t for k in GENERIC_SOFT)


def _fact_ok(req: dict, resume: dict) -> tuple[bool, str]:
    """硬事实门槛：按 **tag** 分支，学历/年龄/年限各判各的。

    旧版把 quote 拼成 blob 后用「学历」当总开关，实测后果：
    - 「高中以上学历，18-32岁」→ 年龄要求被判成学历满足；
    - 「本科以上，5年以上AI架构经验」→ 年限要求也被学历分支吞掉。
    现在先看 tag 是什么，再去本条 quote 里取对应的值。
    """
    tag = (req.get("tag") or "").lower()
    quote = req.get("quote") or ""
    alts = [a for a in (req.get("alts") or []) if a]
    text = " ".join(alts + [quote])

    # 年龄：结构化简历没有这个字段时按"不设限"处理，不拿未知信息卡人。
    # 离线回归证明「未知就跳过」会把一批人工判 apply 的岗位误杀；
    # 销售中介那单靠方向词表拦住，不需要年龄闸兜底。
    if "age" in tag or "年龄" in tag or "岁" in tag:
        m = _AGE_RX.search(text)
        if not m:
            return True, "未识别年龄要求，按不设限处理"
        low, high = int(m.group(1)), int(m.group(2) or m.group(1))
        age = resume.get("age")
        if age in (None, "", 0):
            return True, "年龄未提供，按不设限处理"
        age = float(age)
        return low <= age <= high, f"年龄 {age:g} / 要求 {low}-{high} 岁"

    if "degree" in tag or "学历" in tag:
        need = max([_degree_rank(x) for x in alts] + [_degree_rank(quote)] or [0])
        have = _degree_rank(resume.get("degree", ""))
        return have >= need, f"学历 {resume.get('degree') or '未知'} / 要求 {need}"

    if "years" in tag or "年限" in tag:
        # 只认**紧挨着「年」**的数字，避免「年龄：30-40之间」被算成 40 年经验。
        nums = [int(n) for n in re.findall(r"(\d+)\s*年", text)]
        cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        for ch, v in cn.items():
            if re.search(ch + r"\s*年", text):
                nums.append(v)
        # 区间「1-3年」按下限算，取上限会把区间当硬门槛、系统性偏严。
        need = min(nums) if nums else 0
        have = float(resume.get("years") or 0)
        if have < need:
            return False, f"年限 {have:.0f} 年 / 要求 {need} 年"
        # 领域限定：总年限够，还得有这个领域的经验证据。
        dom = [d for d in _YEAR_DOMAIN_HINTS if d.lower() in text.lower()]
        if dom:
            parts = [str(resume.get("headline") or "")]
            for t in resume.get("tags") or []:
                if t.get("kind") == "not_have":
                    continue
                parts.append(" ".join(str(t.get(k) or "")
                                      for k in ("name", "evidence", "why")))
            # 必须带上简历全文：39 条标签的 evidence 加起来不含「研发」「模型」
            # 「算法」，只看标签会把 8 年经验判成「没有研发领域经验」。
            blob = (" ".join(parts) + " " + resume_text()).lower()
            hit = [d for d in dom if d.lower() in blob]
            if not hit:
                return False, f"年限达标但缺少「{dom[0]}」领域经验证据"
            return True, f"年限 {have:.0f} 年且有「{hit[0]}」证据 / 要求 {need} 年"
        return True, f"年限 {have:.0f} 年 / 要求 {need} 年"

    if "city" in tag or "城市" in tag:
        return True, f"城市 {resume.get('cities') or '未限定'}"

    if "language" in tag or "英文" in tag or "英语" in tag:
        return False, "简历未体现英文工作能力"

    # 专业：以前落到"未识别的事实要求，按满足处理"——JD 写「计算机相关专业」，
    # 简历专业是物流工程，也照样判满足，理由里连提都不提。这是"我是否符合
    # 任职要求"上最直接的漏：不是判错，是根本没判。
    if is_major_fact(tag, text):
        return _major_ok(tag, text, resume)

    return True, "未识别的事实要求，按满足处理"


def _covers_domain(resume: dict, domain: str) -> bool:
    """简历里有没有这个业务赛道的经历。

    只查正向标签的原文证据，不查 not_have。等价词来自 DOMAIN_HINTS：
    做过「私募基金」算有金融赛道，但做过「AI 产品」不算有 SCRM 赛道。
    """
    keys = DOMAIN_HINTS.get(domain) or (domain,)
    parts = [str(resume.get("headline") or "")]
    for t in resume.get("tags") or []:
        if t.get("kind") == "not_have":
            continue
        parts.append(" ".join(str(t.get(k) or "") for k in ("name", "evidence", "why")))
    blob = " ".join(parts).lower()
    return any(k.lower() in blob for k in keys)


def build_index(resume: dict) -> dict:
    """简历能力标签 → 向量索引。排除 not_have（负向标签不参与命中）。"""
    names = [t["name"] for t in (resume.get("tags") or [])
             if t.get("kind") not in ("not_have",) and t.get("name")]
    if not names:
        return {"names": [], "vecs": []}
    return {"names": names, "vecs": llm_client.embed(names)}


# 明确的「或」列举信号。只有原文写了这些，同句多条才真是「满足任一」。
# 「年龄30-40，有四大咨询公司经验」这种逗号并列是「且」——两条都得满足。
# 当初的合并没有区分两者，把「且」也按「或」算，四大咨询这条就被吞进 alts、
# 既不单独判也不出现在证据里（2026-12-09 SPEC §51 探针实测，464 条错并）。
_OR_ENUM_RX = re.compile(r"或|或者|任一|任选|之一|至少一种|[、/]")

# 硬资格特征（SPEC §51.3 规矩三 + §51.5 用户拍板）。
# 用户口径：硬条件靠 JD 的任职要求段标题识别；但要求段下既有「四大咨询公司经验」
# 这种资格，也有「移动互联网产品实现过程」这种一般能力。后者缺 1-3 条仍按
# MISS_LIMIT 放行（判据 45 锁着），不能一刀切全拒。
# 所以这里认的是**明确的资格/资质/行业硬背景**词，其余留给原有 core_miss/MISS_LIMIT。
_HARD_QUAL_RX = re.compile(
    # 编程语言不在这里：它由 `_is_core_miss` 的「点名工具 + 强程度词」拒，
    # 理由写「核心技能缺失」比「核心条件不满足」更准（判据 31 锁着这条文案）。
    # 用户说的「架构师一定要卡语言」靠那条既有规则已经生效，不重复抢闸。
    r"四大|咨询公司|证券|CPA|CFA|律师|司法考试|专利代理|执业|资格证|证书"
    r"|国籍|永居|编制|公务员|党员"
    r"|主机厂|经销商网络|车队资源|商用车资源")


def _merge_same_quote(reqs: list[dict]) -> list[dict]:
    """同一句拆出的多条 must，**只有明确「或」列举时**合成一条（任一命中即满足）。

    模型会把「有 A、B、C 或 D 经验」拆成 4 条独立门槛，也会把「能够设计评测用例、
    验收标准和效果指标」拆成 3 条。逐条卡的结果是分母虚高：
    Soul 那条 6 句要求被拆成 26 条 must，缺 11 条直接判跳，但候选人两次都打「该投」。

    招聘方写「或」列举时要的是"占一个就行"，这时合并是对的；但写「年龄30-40，
    有四大咨询公司经验」时是两条并列的硬门槛，合并成 or 会让其中一条被吸收进
    alts、不再单独判定和呈现。所以用 `_OR_ENUM_RX` 区分两种写法。

    只合并 must，不动 fact（学历/年限是并列还是单选都是硬门槛）。
    gate 取组内 any：只要有一条属于核心门禁，合并后仍是门禁，不会因为合并放宽。
    """
    groups: dict[str, list[dict]] = {}
    out: list[dict] = []
    for r in reqs:
        q = (r.get("quote") or "").strip()
        if r.get("kind") == "must" and len(q) >= 8:
            groups.setdefault(q, []).append(r)
        else:
            out.append(r)
    for q, items in groups.items():
        if len(items) == 1:
            out.extend(items)
            continue
        # 无「或」信号 = 并列条件，一条一条独立判（SPEC §51.3 规矩一）
        if not _OR_ENUM_RX.search(q):
            out.extend(items)
            continue
        out.append({
            **items[0],
            "alts": [i.get("tag", "") for i in items if i.get("tag")],
            "logic": "or",
            "gate": any(i.get("gate") for i in items),
            "via": "same_quote",
            "merged": len(items),
        })
    return out


def _years_like(tag: str) -> bool:
    """这个标签是不是"纯年限/经验"——只有它能被同句的年限事实覆盖。

    窄得有点刻意：`产品经验`、`AI产品经验`、`相关经验`、`years` 算；
    `智慧交管、安防视频监控或AI视觉类产品从0到1的落地经验` 不算。
    放宽一档就会放出「年限够 = 领域也够」的误判（实测那单交通岗整条被免）。
    """
    t = (tag or "").strip()
    if not t or len(t) > 10:
        return False
    return bool(_YEARS_TAG_RX.match(t))


def _names_specific(m: dict) -> bool:
    """这条要求是否点名了具体技术/工具（不看有没有强程度词）。

    只用于决定"同句事实已满足时能不能免掉一条 must"。免的应该是语义重复的
    软性要求（「3年以上产品经验」被同句的年限事实覆盖），不是点名技术的要求——
    「5年以上 Python 开发经验」里年限满足了，不等于会 Python。
    `_is_core_miss` 要求「点名 + 强程度词」两个条件同时成立，这里故意更宽：
    豁免的路上宁可多留一条缺失，也不要因为它漏掉一道真门槛。
    """
    text = f"{m.get('tag') or ''} {m.get('quote') or ''}".lower()
    return bool(_CONCRETE_TOOL_RX.search(text)) or any(
        t in text for t in _HARD_TECH_TOKENS)


def _is_core_miss(m: dict) -> bool:
    """这条缺失的必备项是不是"核心不符"，不能拿去当待沟通。

    实测三单误投里，Python编程 / 服务端开发语言 / Agent技术框架 都是
    「点名技术 + 强程度词」的缺失，却因为 MISS_LIMIT=3 被放行。
    离线回归证明只按 listed 或任意英文词拦会大量误杀产品岗，所以硬闸
    同时要求：① 点名具体技术或明确技能短语；② 要求里写了熟悉/掌握级强度。
    """
    tag = str(m.get("tag") or "")
    quote = str(m.get("quote") or "")
    text = f"{tag} {quote}".lower()
    # 点名具体工具：不看程度词，直接算核心不符
    if _CONCRETE_TOOL_RX.search(text):
        return True
    named = any(t in text for t in _HARD_TECH_TOKENS)
    phrased = bool(_CORE_SKILL_RX.search(text))
    if not (named or phrased):
        return False
    if not _STRONG_LEVEL_RX.search(quote):
        return False
    return True


def match(resume: dict, jd: dict, index: dict | None = None,
          threshold: float = 0.68, use_bridge: bool = True,
          band: dict | None = None, position: str = "") -> dict:
    """按标签判断 JD 是否值得投。

    use_bridge：字面没命中时，再做一次"能力是否等效"的判定。
    求职者常把做过的事写成项目描述而非岗位术语，纯字面比对会把自己的能力判丢。

    band：薪资约束。传 None 时读 profile.yaml——回归和复盘要的是"配置口径"，
    结果才能跨版本比较。投递进程传的是**目标卡换算出来的那套**，因为
    用户在对话里说的话必须能立刻改变判定，而不是停在界面上。
    """
    index = index or build_index(resume)
    # 简历标签 → 证据强度。老标签判不出来就是空串，空串**不参与门槛**，
    # 只有明确写了 listed / contributed 才挡——不能拿新规则去否掉旧判定。
    own_by_name = {str(t.get("name") or ""): classify_ownership(t)
                   for t in (resume.get("tags") or [])
                   if t.get("kind") != "not_have" and t.get("name")}

    # 简历原文证据。术语核对必须落在原文上：短标签名是模型起的名字，
    # 拿它核对等于隔着两层转述（实测 `多模型调度` 这个名字里一个模型名都没有，
    # 而它的原文写着 OpenAI / Anthropic / DeepSeek / Gemini）。
    ev_rows = [{"name": str(t.get("name") or ""),
                "text": " ".join(str(t.get(k) or "") for k in ("evidence", "why")).strip()}
               for t in (resume.get("tags") or [])
               if t.get("kind") != "not_have" and t.get("name")]
    ev_rows = [x for x in ev_rows if x["text"]]
    ev_by_name = {x["name"]: x["text"] for x in ev_rows}

    # 外包/驻场：标题已经写明用工形式，属于用户设置里的硬开关，先于匹配直接否决。
    # 以前这条信息是混在"核心领域"里被拦下的（core=「某大厂外包」），看着能拦，
    # 但只要有人改 core 规则，外包岗就会被当成正常岗投出去——两件事必须分开。
    if jd.get("outsourcing") and not config_loader.filters().get("accept_outsourcing", False):
        return {"decision": "skip", "reason": "外包/驻场岗位（标题已标注），按设置不投",
                "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                "threshold": threshold, "policy_version": POLICY_VERSION,
                "rule": "外包硬开关：accept_outsourcing=false"}

    # 薪资带：和外包开关同一性质——不是"JD 与简历是否匹配"，是用户的定位约束。
    # 加这条的原因写在标签上：复评 10 条里同一个候选人 25-50K 打 4 分、50-80K 也打 4 分，
    # 说明"我这个段位配不配这个价"没有刻度。既然没有刻度，就不该让它靠感觉决定，
    # 交给一条明确写下来的区间兜住。城市底线看上限、定位上限看下限，理由见 salary_skip。
    # 不给"负责人/总监"开例外。原本想的是这类岗定价逻辑不同，但实测
    # 50-80K 的「产品负责人」用户打的是跳——定位就是定位，例外只会漏拦。
    band = band if band is not None else (config_loader.profile().get("salary_band") or {})
    skip = salary_skip(jd, band)
    if skip:
        return {"decision": "skip", "reason": skip["reason"],
                "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                "threshold": threshold, "policy_version": POLICY_VERSION,
                "rule": skip["rule"]}

    # 业务方向：和薪资带同属"用户定位约束"，不是 JD 与简历的匹配问题。
    # 加这条是因为"缺失比例"被证伪了：56 条标注上，人=跳的缺失率中位 50%、
    # 人=投 52%，完全重叠；而"业务方向命中≥2 次"在人=跳里占 59%、人=投里只占 9%。
    # 求职者真正在筛的是"这活是不是我要干的"，不是"我还差几条技能"。
    df = config_loader.profile().get("domain_filter") or {}
    if df.get("exclude"):
        dom, n = domain_hit(jd, df)
        if dom:
            return {"decision": "skip",
                    "reason": f"业务方向是「{dom}」（JD 提到 {n} 次），不在投递范围",
                    "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                    "threshold": threshold, "policy_version": POLICY_VERSION,
                    "rule": "方向过滤：业务方向词命中数 ≥ domain_filter.min_hits"}

    # 岗位职能：和薪资带/业务方向同属"用户定位约束"。搜「智能体产品经理」会混进
    # 架构师、销售、运营、综合管理岗，逐条判定判不出来——它只能回答"这 5 条要求
    # 满足了几条"，回答不了"这活是不是产品岗"。12-07 真投 57 个里 17 个是这类，
    # 占比 30%，其中 4 个是搜「智能体产品架构师」带出来的纯技术架构岗。
    rf = config_loader.profile().get("role_filter") or {}
    gate = role_gate(jd.get("title") or "", rf, position)
    if gate:
        return {"decision": "skip",
                "reason": gate["reason"],
                "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                "threshold": threshold, "policy_version": POLICY_VERSION,
                "rule": ("职能过滤：标题命中 role_filter.block_any"
                         if gate["kind"] == "block"
                         else "职能过滤：标题未命中该方向的 must_words")}

    reqs = [r for r in (jd.get("reqs") or []) if r.get("kind") in ("must", "fact")]
    reqs = _merge_same_quote(reqs)
    must_tag = [r for r in reqs
                if r.get("kind") == "must" and not _is_generic(r.get("tag", ""), r.get("quote", ""))
                and not _is_soft(r.get("tag", ""), r.get("quote", ""))]

    # 业务赛道只在"要求段全是通用软技能、must 为空"时补一条，用来堵住
    # "标题叫 AI 产品经理、实为 SCRM 销售产品"这类 JD 掉进兜底跳过的问题。
    # 不作为常规门槛叠加：公司13那条「做过 ERP、进销存、供应链系统」是
    # 经验要求而非岗位赛道，叠加进去会把一条 5 分好岗误判为跳过。
    domain = (jd.get("business_domain") or "").strip()
    if not must_tag and domain and not _covers_domain(resume, domain):
        reqs = list(reqs) + [{
            "tag": domain, "kind": "must", "quote": jd.get("business_domain_quote", ""),
            "gate": False, "logic": "single", "alts": [], "via": "business_domain",
        }]
        must_tag = [r for r in reqs if r.get("kind") == "must"
                    and not _is_generic(r.get("tag", ""), r.get("quote", ""))]

    # 一次性向量化所有候选，避免逐条 HTTP 往返
    flat: list[str] = []
    for r in must_tag:
        alts = [a for a in (r.get("alts") or []) if a]
        flat.extend(alts if (r.get("logic") == "or" and alts) else [r.get("tag", "")])
    flat = [x for x in flat if x]
    try:
        vecs = dict(zip(flat, llm_client.embed(flat))) if flat else {}
    except Exception as e:  # noqa: BLE001
        # 别让它变成一句"Connection error"甩给上层。向量不通时判定根本没法做，
        # 上层会保守跳过；理由里写清楚是哪一环坏了，用户才知道去修什么。
        raise RuntimeError(f"向量模型不可用（{type(e).__name__}），标签无法比对") from e

    missing: list[dict] = []
    matched: list[dict] = []
    soft: list[dict] = []
    soft_ignored: list[str] = []

    for r in reqs:
        if r.get("kind") == "fact":
            ok, note = _fact_ok(r, resume)
            # 专业不符不算硬闸：JD 常写「或相关专业」，一刀切会把好岗全否掉。
            # 记一条待沟通（进缺失计数），让"我是否符合"这件事有据可查。
            is_major = is_major_fact(r.get("tag", ""), r.get("quote", ""))
            entry = {"tag": r.get("tag", ""), "kind": "fact", "quote": r.get("quote", ""),
                     "score": 1.0 if ok else 0.0, "closest": note,
                     "gate": not is_major, "major": is_major, "hit": bool(ok)}
            (matched if ok else missing).append(entry)
            continue

        if _is_generic(r.get("tag", ""), r.get("quote", "")):
            soft_ignored.append(r.get("tag", ""))
            continue

        if _is_soft(r.get("tag", ""), r.get("quote", "")):
            soft.append({"tag": r.get("tag", ""), "kind": "soft",
                         "quote": r.get("quote", ""), "gate": False})
            continue

        alts = [a for a in (r.get("alts") or []) if a]
        cands = [c for c in (alts if (r.get("logic") == "or" and alts) else [r.get("tag", "")]) if c]
        best_s, best_jd, best_res = 0.0, "", ""
        for c in cands:
            cv = vecs.get(c)
            if not cv:
                continue
            for rv, rn in zip(index["vecs"], index["names"]):
                s = _cos(cv, rv)
                if s > best_s:
                    best_s, best_jd, best_res = s, c, rn

        q = r.get("quote") or ""
        entry = {"tag": r.get("tag", ""), "kind": "must", "quote": q,
                 "logic": r.get("logic", "single"), "score": round(best_s, 3),
                 "closest": best_res, "hit_on": best_jd, "gate": bool(r.get("gate")),
                 "via": r.get("via", ""), "hit": False}
        # 证据核对落在简历原文上，不落在短标签名上
        hit = best_s >= threshold and hit_ok(
            r.get("tag", ""), q, best_res, ev_by_name.get(best_res, ""))

        # 术语通道：短标签名漂移把向量分压到阈值以下，但要求点名的术语在简历
        # 原文里确实出现过——这不是能力差异，是两套叫法没对上。
        # 只在非门禁 + 带强程度词的必备项上生效：门禁的 quote 是标题，查不出东西；
        # 没有程度词的句子多是举例（「如 RAG、MCP 之类」），按举例放行等于放水。
        if not hit and not r.get("gate") and _STRONG_LEVEL_RX.search(q):
            for row in ev_rows:
                if term_hit(q, row["text"]):
                    hit = True
                    entry.update({"closest": row["name"], "via": "term"})
                    break

        # 证据三档：字面/语义对上了，还要看简历是「做过」还是「写过」。
        own = own_by_name.get(entry["closest"], "")
        entry["ownership"] = own
        if hit and own:
            if own == "listed":
                hit = False
                entry["ownership_note"] = "简历只在技能表里写过，没有做过这件事的证据"
            elif (own == "contributed" and _OWNERSHIP_DEMAND_RX.search(
                    f"{r.get('tag', '')} {q}")):
                hit = False
                entry["ownership_note"] = "简历只写参与过，岗位要求独立主导"
        entry["hit"] = bool(hit)
        (matched if hit else missing).append(entry)

    # 能力桥接：字面没对上 ≠ 能力不具备。逐条再做一次等效判定，
    # 证据必须能在简历原文里核对得上，否则驳回（防模型放水）。
    if missing and use_bridge:
        # 证据强度判掉的项不送进桥接：本来就是「技能表里有、没做过」，
        # 再让模型做一次能力等效只会把它圆回来，还白花一次调用。
        must_missing = [m for m in missing
                        if m.get("kind") == "must" and not m.get("ownership_note")]
        if must_missing:
            from src.bridge import bridge
            bridges = bridge(must_missing, resume, jd)
            # bridge 的返回与 must_missing 严格同序，按位置对齐即可。
            # 按 (tag, quote) 做键会因模型改写 tag 而失配，导致明明通过却仍判缺失。
            bmap = {id(must_missing[i]): b for i, b in enumerate(bridges)
                    if i < len(bridges)}
            kept: list[dict] = []
            for m in missing:
                # 证据强度被判掉的项不许再靠「能力等效」救回来——否则等于
                # 绕开刚加的那道门（技能表里的词照样能被桥接成"做过"）。
                if m.get("ownership_note"):
                    kept.append(m)
                    continue
                b = bmap.get(id(m))
                if b and b.get("bridged"):
                    matched.append({**m, "via": "bridge", "score": m.get("score"),
                                    "needed": b.get("needed", ""),
                                    "basis": b.get("basis", "")})
                else:
                    kept.append({**m, "bridge_note": (b or {}).get("basis", "")})
            missing = kept

    # 判定分两级，避免"一条要求没对上就整岗否决"：
    #   gate  岗位核心领域 + 硬事实 → 必须全过
    #   其余必备项 → 允许少量缺失。抽取本身有噪音（同一 JD 抽出的条数会浮动），
    #               5 条要求缺 1 条仍然值得投，缺三分之一以上则风险过高。
    # 注：曾试过按 JD 原文行归并（一行 = 一条要求，行内任一命中即算满足），
    # 38 条标注上从 73.7% 掉到 65.8%，已回档。原因是分母缩到 1-3 条后，
    # 桥接几乎条条通过，"缺一条"就直接过半，判定不再有区分度。
    # 同一条原文里的专业要求是「或」关系：「计算机科学、工学或相关领域」会被抽成
    # 两条 fact，一条过、一条不过，不该算专业课缺失。实测 `AI产品经理` 一单因此
    # 判成「1 项待沟通：计算机科学」，而简历专业（物流工程）本来就属工学。
    if any(m.get("major") for m in missing):
        ok_quotes = {x.get("quote") for x in matched if x.get("major")}
        keep = []
        for m in missing:
            if m.get("major") and m.get("quote") in ok_quotes:
                matched.append(dict(m, hit=True, via="major_or",
                                    closest="同一条原文里的另一条专业要求已满足："
                                            + str(m.get("closest") or "")))
            else:
                keep.append(m)
        missing = keep

    # 标题词门禁：只有「跨行业」才配当硬闸（用户 2026-12-07 口径：
    # 同行业经验可迁移，跨行业不可）。`微信生态`/`企业办公AI` 与简历同属 AI 软件，
    # `小智` 是对方内部产品名、根本认不出行业——这两类都不该拿来卡人。
    # 反例仍在拦：功率件/二三极管（电子元器件）、车队（物流）、具身智能（硬件）。
    # 离线实测这项净 +2，且不放进任何一条真不符。
    _title = (jd.get("title") or "").strip()
    for x in missing + matched:
        if x.get("gate") and (x.get("quote") or "").strip() == _title \
                and not industry_foreign(x.get("tag", ""), resume):
            x["gate"] = False
            x["industry_note"] = "标题词与简历同行业（或无法归类），不按硬门槛处理"
            # 2026-12-08：这条"要求"就是岗位标题本身（`_apply_core_gate` 插的
            # core 门禁）。降级的意思是"不拿它硬拦"，不是"拿它凑一个待沟通名额"。
            # 不计这一笔之前，`AI产品线-C端用户产品负责人` 的缺失被算成 3 项
            # （第 1 项 tag 就是"AI线-C端用户"，简历当然写不出这个措辞），
            # 一条本该投的好岗被卡在 MISS_LIMIT 边界上。
            x["title_word"] = True

    # 同一句原文里，事实已经满足了，就别再把这句话里的 must 算成一条缺失。
    # 实测 `AI产品线-C端用户产品负责人`：`产品经验`（must，判缺）与 `years`
    # （fact，满足：8 年且有产品证据 ≥ 要求 3 年）抽自同一句
    # 「3年及以上的产品经验，统招本科及以上学历」——同一句话一边判过、一边判缺，
    # 是抽取粒度造成的分裂，不是能力差距，却占掉一个「待沟通」名额。
    #
    # 但同句不等于同义。第一版只按「同 quote + 事实满足」就免，跑批时放出
    # `产品经理（AI交通智能体方向）`：它的 tag 是
    # 「智慧交管、安防视频监控或AI视觉类产品从0到1的落地经验」，与 `years`
    # 同句（那句写的是「3年以上…经验」），于是被"8 年 ≥ 3 年"整条免掉——
    # 年限够了不等于做过智慧交管。所以免的范围只留"纯年限/经验"这一类标签，
    # 领域、技能、工具名词一概不免。
    _fact_ok_quotes = {str(m.get("quote") or "").strip() for m in matched
                       if m.get("kind") == "fact" and m.get("hit")}
    if _fact_ok_quotes:
        _keep: list[dict] = []
        for m in missing:
            q = str(m.get("quote") or "").strip()
            if (m.get("kind") == "must" and not m.get("gate") and q in _fact_ok_quotes
                    and not _is_core_miss(m) and not _names_specific(m)
                    and _years_like(m.get("tag", ""))):
                matched.append(dict(
                    m, hit=True, via="fact_same_quote",
                    closest="同句事实已满足：" + str(m.get("closest") or "")))
            else:
                _keep.append(m)
        missing = _keep

    # ---- 硬条件闸（SPEC §51.3 规矩三）--------------------------------
    # 用户口径：任职要求段下的条件就是硬条件，不满足就拒。识别方法来自 JD 自己
    # 的段落标题，不另建词表去猜。两道豁免也是用户拍板的：
    #   国籍/境外永居 → 默认满足（中国人都符合）
    #   外派/出差/调动 → 算工作内容，不是硬指标
    # bridge 判具备的项这里不重判——已在 matched 里，不会进 missing。
    _DEFAULT_OK_RX = re.compile(r"国籍|境外永居|永居|外派|出差|地区调动|接受调动")
    default_ok: list[dict] = []
    kept: list[dict] = []
    for m in missing:
        text = f"{m.get('tag') or ''} {m.get('quote') or ''}"
        if m.get("kind") == "must" and _DEFAULT_OK_RX.search(text):
            # 默认满足：移出 missing、记进 matched 留痕，不进任何缺失计数
            default_ok.append(dict(m, hit=True, via="default_ok",
                                   closest="用户口径：默认满足（SPEC §51.5）"))
        else:
            kept.append(m)
    if default_ok:
        missing = kept
        matched.extend(default_ok)

    # 硬条件闸：只有明确资格类 + 架构师编程语言缺失直接拒（SPEC §51.3）。
    # 要求段下的一般能力（如「移动互联网产品实现过程」）仍走 core_miss/MISS_LIMIT，
    # 缺 1-3 条照投——判据 45 锁着这条口径，一刀切全拒会误杀（实测 5 个测试挂）。
    # 两道豁免（国籍/外派）已在上面移进 matched；bridge 判具备的不在 missing。
    gate_miss = [m for m in missing
                 if ((m.get("gate") or m.get("kind") == "fact"
                      or (m.get("kind") == "must"
                          and _HARD_QUAL_RX.search(
                              f"{m.get('tag') or ''} {m.get('quote') or ''}")))
                     and not m.get("major") and not m.get("title_word"))]
    normal = [x for x in (matched + missing)
              if ((x.get("kind") == "must" and not x.get("gate"))
                  or x.get("major")) and not x.get("title_word")]
    normal_miss = [m for m in missing
                   if ((m.get("kind") == "must" and not m.get("gate"))
                       or m.get("major")) and not m.get("title_word")]

    all_must = [x for x in (matched + missing) if x.get("kind") == "must"]
    if not all_must:
        # 只有硬事实（「1年以上AI产品经理」这种小 JD 的全部要求）：
        # 该按事实判，不能落到"未抽到任何要求"里一律跳过——
        # 实测一条 JD 只写「1年以上AI产品经理」，8 年经验被判跳过。
        fact_miss = [m for m in missing
                     if m.get("kind") == "fact" and not m.get("major")]
        fact_ok = [m for m in matched if m.get("kind") == "fact"]
        major_miss = [m for m in missing if m.get("major")]
        if major_miss and not fact_miss:
            # 只有专业不符时按"待沟通"处理，不单独否决——企业多写「或相关专业」
            return {"decision": "apply",
                    "reason": "专业待沟通：" + "、".join(
                        dict.fromkeys(m.get("tag", "") for m in major_miss)),
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "专业不符不算硬闸", "policy_version": POLICY_VERSION}
        if fact_miss:
            return {"decision": "skip",
                    "reason": "核心条件不满足：" + "、".join(
                        list(dict.fromkeys(m.get("tag", "") for m in fact_miss))[:3]),
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "只有硬事实时按事实判", "policy_version": POLICY_VERSION}
        if fact_ok:
            return {"decision": "apply", "reason": "只有硬性条件（学历/年限），均已满足",
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "只有硬事实时按事实判", "policy_version": POLICY_VERSION}
        # 全是软信号 / 通用软技能 → 按用户的打分口径，这类岗位判可投
        # （美菜那条 JD 只有"项目管理能力"，用户给了 5 分应投）。
        if soft or soft_ignored:
            return {"decision": "apply", "reason": "只有软性要求，按可投处理",
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "软信号不构成门槛", "policy_version": POLICY_VERSION}
        # 连软信号都没有 → 不是"全部具备"，是抽取失败，不能瞎投
        return {"decision": "skip", "reason": "未抽到任何要求，保守跳过",
                "missing": missing, "matched": matched, "soft": soft,
                "soft_ignored": soft_ignored, "threshold": threshold,
                "rule": "无要求视为抽取失败", "policy_version": POLICY_VERSION}

    core_miss = [m for m in normal_miss if _is_core_miss(m)]
    if gate_miss:
        decision = "skip"
        reason = "核心条件不满足：" + "、".join(list(dict.fromkeys(
            m["tag"] for m in gate_miss))[:3])
    elif core_miss:
        # 点名技能/框架/listed 证据的缺失不是"聊一下就行"的差距。
        decision = "skip"
        reason = "核心技能缺失：" + "、".join(list(dict.fromkeys(
            m["tag"] for m in core_miss))[:3])
    elif len(normal_miss) > MISS_LIMIT:
        # 用绝对条数，不用比例。分母大小取决于抽取粒度：同一份 JD 被拆成 26 条
        # 还是 15 条，缺失率能差一倍，而"还差几条"是稳定的事实。
        # 实测：改成绝对条数之前，"缺 2/5 = 40%" 和 "缺 4/10 = 40%" 被判成同一件事，
        # 但前者该投、后者该跳。
        decision = "skip"
        reason = (f"必备项缺失 {len(normal_miss)}/{len(normal)}："
                  + "、".join(m["tag"] for m in normal_miss[:3]))
    else:
        decision = "apply"
        reason = ("必备条件全部具备" if not normal_miss
                  else f"核心条件满足，{len(normal_miss)} 项待沟通："
                       + "、".join(m["tag"] for m in normal_miss[:2]))

    return {"decision": decision, "reason": reason, "missing": missing,
            "matched": matched, "soft": soft, "soft_ignored": soft_ignored,
            # 真正计入「缺几条」的那些 tag。`missing` 是全部未命中项，含标题自抽
            # 和同句重复——不把这两个列表分开，复盘时看到的"缺 3 项"会永远
            # 对不上 reason 里那句话，也看不出豁免到底生效了没有。
            "counted": [m.get("tag", "") for m in normal_miss],
            "exempted": [m.get("tag", "") for m in (missing + matched)
                         if m.get("title_word")
                         or m.get("via") == "fact_same_quote"],
            "threshold": threshold, "policy_version": POLICY_VERSION,
            "rule": "gate(核心领域+硬事实)必须全过；点名技能/框架/listed 缺失直接跳；"
                    "其余必备项缺失 ≤3 可投；软信号/抽象特质不进分母"}
