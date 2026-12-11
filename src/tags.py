"""标签层：把简历和 JD 都拆成结构化能力标签。

为什么要拆：整篇简历 + 整段 JD 一起丢给模型做"判断"，等于让它一次完成
抽取、推理、决策三件事，小模型只能模糊匹配，所以会出现"理由说经验不足
却判要投"这种自相矛盾的输出。

拆开之后：
  简历 → 能力标签（只做一次，落盘，人工可审可改）
  JD   → 必备/加分标签（每条一次）
  判断 → 标签集合运算（纯代码，确定性，可解释）

结构刻意保持扁平（一个数组 + kind 字段）：14B 级的模型输出多层嵌套时
经常把整个对象塞进某个字段，扁平数组能避开这个坑。
"""

from __future__ import annotations

import difflib
import json
import unicodedata
import re
from pathlib import Path

from pydantic import BaseModel, Field

from src import llm_client, logger

PROJECT_ROOT = Path(__file__).parent.parent
TAG_DIR = PROJECT_ROOT / "knowledge" / "tags"
JD_CACHE = TAG_DIR / "jd"

# 抽取规则版本。规则一改必须升版本，否则旧缓存会继续用昨天的规则判今天的岗位。
# 真实踩过：改完分段/门禁规则，47 份缓存纹丝不动，怎么调准确率都不变——
# 看上去"改规则没用"，其实是根本没走新规则。
CACHE_VERSION = 8

# 岗位标题里的通用词。剩下的才是这个岗位真正的领域（如「具身智能应用产品经理」→ 具身智能）
TITLE_STOP = ("资深", "高级", "初级", "中级", "产品经理", "产品专家", "产品", "经理",
              "工程师", "专家", "总监", "负责人", "主管", "专员", "架构师", "助理",
              "实习生", "实习", "应用", "方向", "岗位", "leader", "Leader")
# 太泛的词不作为领域校验依据，否则「AI产品经理」会拿「AI」去卡人。
# 「软件/硬件/互联网/平台」同类：它们是技术形态，不是业务领域，
# 拿它当门槛只会把「软件产品经理」这类岗位判成"核心条件不满足"。
CORE_GENERIC = ("AI", "产品", "技术", "运营", "销售", "市场", "研发",
                "软件", "硬件", "互联网", "平台", "系统", "解决方案")

# 业务赛道（B2B 行业/业务域）。与"技能"不同：会做 AI 产品 ≠ 做过 SCRM 私域产品。
# 词表刻意收窄到高信号词：像「广告」「教育」这种既可能是行业也可能是项目修饰词的，
# 不收——否则一条顺带提到"广告"的 JD 会凭空多出一个门槛。
# 值 = 这个赛道在简历里的等价说法（用于判断候选人是否真的做过）。
DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "SCRM私域营销": ("scrm", "私域"),
    "智能外呼": ("外呼",),
    "销售SaaS": ("销售saas", "智能销售"),
    "ERP供应链": ("erp", "供应链"),
    "物流行业": ("物流", "仓储", "车队"),
    "智能客服": ("智能客服", "客服系统"),
    "医疗行业": ("医疗", "医院", "临床"),
    "金融行业": ("金融", "银行", "基金", "证券"),
    "政务行业": ("政务", "政府"),
}
# 只认这一种粒度：从整篇正文里找，命中后取所在句作 quote（供证据链展示）
_DOMAIN_SPLIT = re.compile(r"[。；;\n]")

KINDS = ["tech", "experience", "implicit", "tool", "domain", "not_have"]
OWNERSHIPS = ("led", "contributed", "listed")

# 证据强度看**动作**，不是看标签名称。简历里写「RAG 技术」说明不了做过，
# 写「主导 RAG 链路落地」才说明做过。这是四格实验里 14B 与 DS 那两处
# 分歧的根因：一个要直接证据，一个把「技能表里有」当成「做过」。
_LED_RX = re.compile(r"主导|独立|牵头|亲自|负责|从\s*0\s*到\s*1|"
                     r"从零到一|主持|一手")
_CONTRIB_RX = re.compile(r"参与|协助|配合|支持|作为成员|共同")
_ACTION_RX = re.compile(r"设计|搭建|开发|实现|负责|主导|推动|建立|优化|落地|"
                        r"推进|交付|完成|牵头|独立|参与|协助|主持")


def classify_ownership(tag: dict) -> str:
    """从证据原文判这条标签是「独立主导 / 参与过 / 只在技能表里」。

    已有字段优先——人工改过的 JSON 说了算。判不出来就留空：
    空表示"没有明确证据强度"，**不参与门槛判定**（老标签向后兼容）；
    只有明确标成 `listed` / `contributed` 才会被挡。
    """
    own = str(tag.get("ownership") or "").strip()
    if own in OWNERSHIPS:
        return own
    ev = " ".join(str(tag.get(k) or "") for k in ("evidence", "why"))
    if _LED_RX.search(ev):
        return "led"
    if _CONTRIB_RX.search(ev):
        return "contributed"
    if (tag.get("kind") in ("tech", "tool", "domain")
            and not _ACTION_RX.search(ev)):
        return "listed"
    return ""


_ANCHOR_WS_RX = re.compile(r"\s+")


def evidence_anchored(evidence: str, source: str, ratio: float = 0.9) -> bool:
    """这条证据能不能在简历原文里找到出处。

    这是「只许换说法、不许加能力」的唯一硬约束：模型抽标签时会顺手把 JD 的
    说法写进证据（实测把「熟练使用 Axure / Figma 进行产品原型设计」写进了一份
    没有这句话的简历），一条虚构证据会让整类岗位判成符合。
    只做长度比对，不做语义判断——语义判断救不了编造。
    """
    ev = _ANCHOR_WS_RX.sub("", evidence or "")
    src = _ANCHOR_WS_RX.sub("", source or "")
    if not ev or not src:
        return False
    if ev in src:
        return True
    # 允许标点/断行差异，但不允许整句替换：要求证据的主体能在原文里连起来
    m = difflib.SequenceMatcher(None, ev, src, autojunk=False)
    hit = m.find_longest_match(0, len(ev), 0, len(src)).size
    return hit >= len(ev) * ratio


def backfill_ownership() -> int:
    """给老标签补 ownership（只写空着的，不覆盖人工改过的）。"""
    out = TAG_DIR / "resume_tags.json"
    if not out.exists():
        return 0
    data = json.loads(out.read_text(encoding="utf-8"))
    n = 0
    for t in data.get("tags") or []:
        if not t.get("ownership"):
            t["ownership"] = classify_ownership(t)
            n += 1
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return n


class ResumeTag(BaseModel):
    name: str = Field(description="能力标签，2-8 字名词短语")
    kind: str = Field(description="tech / experience / implicit / tool / domain / not_have 之一")
    evidence: str = Field(default="", description="简历原文摘录；implicit 必填推导依据")
    why: str = Field(default="", description="仅 implicit 需要：为什么能推出这个能力")
    level: str = Field(default="", description="core / working / familiar，可留空")
    ownership: str = Field(default="", description="证据强度：led / contributed / listed，可留空")


class ResumeTags(BaseModel):
    headline: str = Field(default="", description="一句话定位")
    years: float = Field(default=0, description="工作年限")
    degree: str = Field(default="", description="最高学历：大专/本科/硕士/博士")
    major: str = Field(default="", description="专业")
    cities: list[str] = Field(default_factory=list, description="可接受城市")
    tags: list[ResumeTag] = Field(default_factory=list, description="全部能力标签")


class JDReq(BaseModel):
    tag: str = Field(description="要求对应的能力标签，2-8 字")
    kind: str = Field(description="must 或 nice")
    quote: str = Field(default="", description="JD 原文摘录")
    logic: str = Field(default="single", description="single 或 or")
    alts: list[str] = Field(default_factory=list, description="logic=or 时的并列选项")
    gate: bool = Field(default=False, description="是否核心门槛（岗位领域本身）")


class JDTags(BaseModel):
    role_family: str = Field(default="", description="岗位本质，一句话")
    seniority: str = Field(default="", description="级别，如 3-5年")
    reqs: list[JDReq] = Field(default_factory=list, description="必备与加分要求")


RESUME_SYSTEM = """你是简历解析器。只做信息抽取和合理推导，不做评价、不给求职建议。

把简历拆成一组能力标签，全部放进 tags 数组。每个标签的 kind 只能是：
- tech：技术栈、方法、模型能力
- experience：业务经验（做过什么事）
- implicit：隐含能力——简历没直接写"我会 X"，但从做的事能明确推出 X
- tool：具体软件工具
- domain：行业或业务领域
- not_have：简历里确实找不到任何依据的常见岗位要求

规则：
1. evidence 必须逐字摘录简历原文（可截断），不许编造。
2. implicit 必须写 why（为什么这句原文能推出这个能力），并提供 source 到 evidence。
   例：「设计三角色分工，一方挑冲突、一方核对出处」→ 冲突处理 / 交叉校验设计
   例：「设总预算和多道上限，接近预算自动降级」→ 预算建模 / 降级策略
   例：「做了可回放的工作台，结论能点回原文」→ 可解释性设计
3. not_have 保守填写：只有在简历里完全找不到依据时才列，拿不准就别写。
4. name 统一成 2-8 字名词短语，不要长句、不要以动词开头。
5. 标签总数 20-35 条，宁多勿漏，但不要重复同义。
6. 每条标签必须给 ownership（证据强度），只能填三档之一：
   - led：evidence 里有「主导 / 独立负责 / 牵头 / 亲自 / 从 0 到 1」这类自己扛下来的动作；
   - contributed：evidence 里有「参与 / 协助 / 配合 / 支持」这类跟随动作；
   - listed：只在技能表或能力清单里出现，evidence 里没有做过这件事的动作；
   判不出来就留空，**不要猜成 led**。把技能表里的词写成主导过，等于编经历。

顶部三个字段另行填写（不是标签）：
- degree：最高学历，只填 大专/本科/硕士/博士 之一
- major：专业名称
- cities：可接受的工作城市，从简历现居地和求职意向判断；拿不准就只填现居地

输出严格 JSON：{"headline":"...","years":8,"degree":"本科","major":"...","cities":["天津"],"tags":[{"name":"...","kind":"tech","evidence":"...","why":"","level":"core"}]}"""

JD_SYSTEM = """从这一条岗位要求里提取能力标签。只处理这一条，不要联想其他。
用户消息会给出「岗位」「段落」「要求」三行；段落是"加分项"时 kind 一律填 nice。

输出 1-3 个 2-8 字名词短语，覆盖这条要求里的**每一项实质条件**：
「3年以上经验，熟悉 Agent 编排」→ 年限 + Agent编排 两个。

kind：
- "must"：具备条件
- "nice"：加分项（含「优先」「加分」「更佳」「最好」）
- "fact"：学历 / 工作年限 / 语言 / 城市，name 固定填 degree / years / language / city

不要输出：沟通、协作、学习能力、逻辑、抗压、责任心、主动、热情、执行力、踏实、
团队精神——这些不构成门槛。

不要输出要求里没提到的东西。输出严格 JSON：{"tags":[{"name":"销售全链路","kind":"must"}]}"""

# 抽象软性要求，命中的一律不参与"缺失即不投"的判定
# 软信号：只展示，不进"必备项缺失"分母。
# 从用户 25 条打分里归纳：创业精神 / 快速学习 / Owner意识 / 行业热情这类
# 抽象特质，用户判「该投」时并不要求简历逐字证明。
SOFT_SIGNALS = ("创业精神", "创业", "owner", "Owner", "快速学习", "持续学习",
                "行业学习", "学习AI", "热情", "兴趣", "愿意", "敢于", "开放",
                "自驱", "主动性", "认同", "心态", "好奇心", "探索精神",
                "抗压", "踏实", "尽职", "追求")

GENERIC_SOFT = ("沟通", "协作", "表达", "学习能力", "责任心", "抗压", "抗压力",
                "执行力", "主动", "逻辑", "思维", "团队精神", "性格", "踏实",
                "稳定", "清晰", "拆解", "洞察", "热情", "兴趣", "判断力",
                "数据驱动", "结果导向", "多部门", "细致", "负责", "跟进",
                "多任务", "并行", "亲和", "皮实", "吃苦", "上进", "耐心", "细心",
                "意愿", "态度", "承压", "决策快", "反应快", "决断力",
                # 以下补自 Soul「Agent 产品经理」的误杀：一句软性描述被拆成
                # 3-6 条独立 must，把分母从 8 撑到 21，缺失率虚高直接判跳。
                "同理心", "闭环", "定位原因", "质量意识", "结果意识")

# 任职要求段的标题词。职责段的要求混进 must 是误判的主要来源，
# 所以按段切分后只允许从要求段抽 must。
# 强标题：几乎一定是"任职要求"段的开头
# 「基本条件」是用户 2026-12-09 点名的写法（「一般都有任职条件/基本条件/
# 任职要求这类词下出现」），原来漏了它——那种 JD 的整段要求会被当成职责段，
# 抽不出 must，硬条件就全丢了（SPEC §51.3 规矩二）。
REQ_HEADERS_STRONG = ("任职要求", "任职资格", "岗位要求", "职位要求",
                      "任职条件", "基本条件", "能力要求")
# 弱标题：「你需要」这类词在职责段里也会出现，把职责段误当要求段是致命错误
# （实测「AI架构师」那条就因此把整段职责当成了要求）
# 「我们在找这样的你」是小公司 JD 最常见的写法，漏了它整段"你将负责"会被
# 当成必备要求——实测一条 JD 因此抽出 40 条 must，把 6 条职责算成了候选人缺陷。
REQ_HEADERS_WEAK = ("我们希望", "岗位需求", "你需要", "我们在找", "我们期待",
                    "我们正在寻找", "你需要具备", "你需要有")
REQ_HEADERS = REQ_HEADERS_STRONG + REQ_HEADERS_WEAK

# 要求段之后常跟这些段落，都不是要求，必须截掉。
# 「关于公司」是实测漏掉的一个：一条 JD 的最后一条要求直接跨进了公司介绍，
# quote 长达 120 字，里面全是"成立于2025年7月…专注企业级AI数字员工"。
# 这种行按 quote 归并时会把整段公司介绍当成同一条要求，还会污染证据展示。
TAIL_MARKERS = ("岗位亮点", "职位亮点", "公司介绍", "公司简介", "关于公司", "我们提供",
                "福利待遇", "团队介绍", "关于我们", "工作地址", "上班地址", "投递方式")

# JD 几乎都用 1、2、3 编号。按编号切，保证每条要求都被处理，不靠模型自觉。
REQ_SPLIT = re.compile(
    r"(?:^|\n)\s*(?:\d{1,2}\s*[、.．)）]|[（(]\s*\d{1,2}\s*[)）]"
    r"|[•·\-－]\s+"
    r"|[一二三四五六七八九十]\s*[、.])"
    # 光换行也要切：很多 JD 一条要求占一行，但不带任何编号或符号
    # （「【必须】本科以上学历」这种）。不切就是一整段粘成一行，
    # 里面十几个 tag 共用同一段 quote[:120]，证据对不上任何一句话。
    r"|\n\s*\n?")

# 抓下来的正文经常被压成一行，没有换行可切，REQ_SPLIT 一刀都切不动。
# 实测后果很严重：整段要求变成"一行"，其中十几个 tag 共用同一段 quote[:120]，
# 按行归并时把 13 条独立要求并成 1 条，判成"必备条件全部具备"。
# 所以补一刀：行内编号（前面有空白/句号/分号）也算一条要求的开头。
REQ_SPLIT_INLINE = re.compile(
    r"(?<=[\s。；;：]) ?(?=\d{1,2}\s*[、.．)）]\s*(?=[\u4e00-\u9fa5A-Za-z]))")

# 一行要求如果长到这个程度，里面几乎一定塞了多件事（职责+要求混排），
# 按句子再切一次，quote 才对得上"一句话"这件事。
LONG_LINE = 120

# 加分项小节的标题。以前只按行切要求、把标题当普通文本丢掉，模型看到的是
# 「熟悉 LangGraph 优先」这一条本身，不知道它在"加分项"段里，于是判成 must——
# 一条该投的岗就这么被判跳了（实测 5 分好岗被压成 skip）。
#
# 2026-12-09 补：行首装饰要认三种实际写法（SPEC §56 / 判据 69）。
# 之前只允许 `[ \t]*`，于是 `## 加分项`（Markdown 标题）和 `【加分项】`
# （全角方括号）都认不出来，整段加分项被并进必备段 ——
# 中数睿智「AI售前解决方案专家（石油）」就因此把写在「## 加分项」下面的
# TensorFlow 当成核心技能缺失败掉。**只放宽行首装饰，不放宽词表**：
# 能算加分标题的词仍是原来那一组，「希望/最好/优先考虑长期稳定」不许进来。
_HEAD_DECO = (
    r"(?:#{1,6}[ \t]*)?"          # Markdown 标题：## / ### / ####
    r"(?:\*{1,3}[ \t]*)?"         # Markdown 加粗/斜体：**加分项**
    r"(?:\d{1,2}[ \t]*[、.．)）][ \t]*)?"   # 行首编号：1、 / 2. / 3）
    r"[【\[]?"                    # 全角或半角左括号
    r"[ \t]*"
)
_HEAD_TAIL = r"[ \t]*[】\]]?[ \t]*(?:\*{1,3})?[ \t]*[:：]?[ \t]*"

BONUS_HEADER_RX = re.compile(
    r"(?m)^[ \t]*" + _HEAD_DECO +
    r"(?:加分项|加分点|加分条件|优先条件|优先项|以下条件优先|"
    r"具备以下条件(?:者)?优先|满足以下(?:条件|任一条件)?(?:者)?优先|bonus(?:\s*points?)?)" +
    _HEAD_TAIL + r"(.*)$", re.I)

# 必备段的小标题：加分项之后又出现这些，说明又回到硬要求（有 JD 这么写）。
# 同样要认 `## 任职要求` / `【任职要求】`，否则「加分段之后切回来」这条路走不通。
MUST_HEADER_RX = re.compile(
    r"(?m)^[ \t]*" + _HEAD_DECO +
    r"(?:任职要求|任职资格|岗位要求|职位要求|基本要求|能力要求|硬性要求)" +
    _HEAD_TAIL + r"$")

# 必分段里只有出现这些字样才算真加分；否则模型判的 nice 一律纠正回 must。
# 用户的底线是"硬要求必须我符合"，不能因为模型误判 nice 把硬门槛放行。
BONUS_WORD_RX = re.compile(r"优先|加分|更佳|最好|更优|尤佳|plus", re.I)

# 正文被压成一行、没有换行可切时，按行内的「加分项：」硬切一刀。
BONUS_INLINE_RX = re.compile(
    r"(?:^|[。；;]\s*)(?:加分项|加分点|加分条件|优先条件|优先项)\s*[:：]\s*")


def _split_req_blocks(req_text: str) -> list[tuple[str, str]]:
    """把要求段按「必备 / 加分」切成块，返回 [(kind, 文本)]。

    JD 写作惯例是加分项放最后，所以第一处加分标题之后整体归加分；
    若后面又出现明确的必备标题，再切回必备。找不到加分标题时整段按必备，
    行为与改动前完全一致（不会因为加了这个函数把所有岗位变宽）。
    """
    text = req_text or ""
    if not text.strip():
        return []
    # 压成一行的 JD：没有换行可切，按行内加分标题切
    if "\n" not in text:
        m = BONUS_INLINE_RX.search(text)
        if m:
            return [("must", text[:m.start()]), ("nice", text[m.end():])]
        return [("must", text)]

    blocks: list[tuple[str, str]] = []
    kind = "must"
    buf: list[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            blocks.append((kind, body))

    for line in text.splitlines():
        m = BONUS_HEADER_RX.match(line)
        if m:
            flush()
            buf = []
            kind = "nice"
            rest = (m.group(1) or "").strip()
            if rest:                 # 「加分项：熟悉 LangGraph」这种行内带内容的
                buf.append(rest)
            continue
        if MUST_HEADER_RX.match(line) and kind == "nice":
            flush()
            buf = []
            kind = "must"
            continue
        buf.append(line)
    flush()
    return blocks or [("must", text)]


def _jd_ctx(title: str, block_kind: str, line: str) -> str:
    """送模型的上下文：岗位 + 段落归属 + 本条要求。

    改动前只送 require 那一行，模型不知道这是"必须"还是"加分"，也看不到岗位，
    只能靠字样猜。段落归属是确定性信息，应该由规则告诉它，而不是让它猜。
    """
    seg = ("加分项（不构成硬门槛，候选人不具备也可以投）" if block_kind == "nice"
           else "任职要求（硬门槛，必须逐项满足）")
    head = f"岗位：{title.strip()}\n" if (title or "").strip() else ""
    return f"{head}段落：{seg}\n要求：{line[:300]}"


def _split_sections(body: str) -> tuple[str, str]:
    """切成(职责段, 要求段)。找不到要求段标题时返回 ("", 全文)。

    先找强标题，找不到才退到弱标题——「你需要」在职责段里太常见了。
    """
    pos = -1
    for headers in (REQ_HEADERS_STRONG, REQ_HEADERS_WEAK):
        for h in headers:
            i = body.find(h)
            if i >= 0 and (pos < 0 or i < pos):
                pos = i
        if pos >= 0:
            break
    # 「要求」两个字单独占一行时，几乎一定是分节标题；但它太泛，不能直接塞进
    # REQ_HEADERS（"按要求交付"会误命中）。只在整行就是这两个字时认。
    m = re.search(r"(?m)^\s*(?:岗?位?要求|任职要求|我们希望|你需要)\s*$", body)
    if m and (pos < 0 or m.start() < pos):
        pos = m.start()
    head, req = (body[:pos], body[pos:]) if pos > 0 else ("", body)
    cut = len(req)
    for m in TAIL_MARKERS:
        j = req.find(m)
        if 0 < j < cut:
            cut = j
    return head, req[:cut]


def _split_reqs(req_text: str) -> list[str]:
    """要求段按编号切成单条要求。"""
    parts: list[str] = []
    for chunk in REQ_SPLIT.split(req_text):
        if not (chunk or "").strip():
            continue
        # 行内编号再切一刀：抓下来的正文常是"前半段换行、后半段粘成一行"，
        # 只按换行切会留下一条 200 字的长行，里面的 tag 共用同一段 quote。
        parts.extend(REQ_SPLIT_INLINE.split(chunk))
    # 太长的行里通常塞了多件事，按句子再切，否则 quote 对不上"一句话"
    expanded: list[str] = []
    for p in parts:
        if len(p or "") > LONG_LINE:
            expanded.extend(re.split(r"[。！!；;]", p))
        else:
            expanded.append(p)
    out: list[str] = []
    for p in expanded:
        p = re.sub(r"\s+", " ", p or "").strip(" ；;，,·")
        if len(p) < 8:
            continue
        for h in REQ_HEADERS:
            if p.startswith(h):
                p = p[len(h):].strip(" ；;，,:：")
                break
        if len(p) >= 8:
            out.append(p)
    return out


# 分批抽：一次要 20-35 条带 evidence 的标签，输出 4000-7000 token，而
# num_ctx=4096、LLM_TIMEOUT=240s @ 13.7 t/s 最多写 3288 token——物理上写不完。
# 2026-12-08 实测：整份抽连撞三次 240 秒超时（ollama 日志 n_gen=3238、
# truncated=1），resume_tags.json 一次都没生成，于是每条 JD 判定都先白等
# 4 分钟再放弃，一条都投不出去。改成按章节分段，每段 4-8 条，单批 40-90 秒。
RESUME_SEG_HINT = (
    "\n\n【分批模式】用户消息只给简历的一段（会标明第几段/共几段）。"
    "只从给到的这一段里抽标签，不要联想没给的内容；这一段抽 4-8 条；"
    "evidence 必须逐字出现在这一段里。"
)

RESUME_HEAD_SYSTEM = """从简历里抽取顶部字段，不抽能力标签。
只输出严格 JSON：{"headline":"一句话定位，20 字内","years":8,"degree":"本科","major":"专业","cities":["城市"]}
- degree 只能填 大专 / 本科 / 硕士 / 博士 之一，判断不出填空字符串
- years 用数字（8 或 8.5），不要带单位
- cities 从现居地和求职意向判断，拿不准只填现居地"""

# 抽一次失败后本进程内不再重试：一段最多 240 秒，五段全试一遍是 20 分钟，
# 而失败的根因（输出写不完 / 上下文不够）不会因为重试而改变。
_RESUME_FAILED = False


def _resume_chunks(text: str, limit: int = 520, min_size: int = 120) -> list[str]:
    """把简历切成不超过 limit 字的若干段，优先在章节标题 / 条目首行前断开。

    只用规则、不调模型：章节标题（单独成行、不超过 10 字、不带数字标点）和
    条目首行（`Veritas（…）｜2026 年｜产品负责人`，带全角竖线且不超 45 字）
    都是确定性信息，按它们切比按字数硬切更不容易把一段经历劈成两半——
    劈开之后 evidence 逐字锚定还在，但「主导 / 参与」这类动作词会跟能力词
    分家，ownership 就判不准了。

    min_size 是"别切太碎"的下限：姓名、联系方式、只有一行标题的段落单独
    成段没有意义，还会多花一次调用（每段 40-90 秒）。攒够 min_size 字才允许
    按标题断开，超 limit 则无条件断。
    """
    out: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        # 单行本身就超限（简历里极少见，但简历格式不受控）：先落盘再硬切，
        # 否则这一行会整块进段，切分的上限就形同虚设。
        if len(s) > limit:
            if buf:
                out.append("\n".join(buf))
                buf, size = [], 0
            out.extend(s[k:k + limit] for k in range(0, len(s), limit))
            continue
        head = (len(s) <= 10
                and not re.search(r"[0-9A-Za-z|｜·•\-—:：,，。、（(]", s))
        item = ("｜" in s and len(s) <= 45)
        too_long = size + len(s) > limit
        if buf and (too_long or (size >= min_size and (head or item))):
            out.append("\n".join(buf))
            buf, size = [], 0
        buf.append(s)
        size += len(s) + 1
    if buf:
        out.append("\n".join(buf))

    merged: list[str] = []
    for seg in out:
        if merged and len(seg) < min_size and len(merged[-1]) + len(seg) <= limit:
            merged[-1] = merged[-1] + "\n" + seg
        else:
            merged.append(seg)
    return merged or [text]


def extract_resume(force: bool = False) -> dict:
    """提取简历标签，落盘后复用。人工可改 JSON，force=False 时直接读改后的版本。

    分批抽（理由见 RESUME_SEG_HINT 上面那段）：单批输出可控，任何一段失败
    都不会把整份简历拖成 4 分钟超时、再把每条 JD 判定一起拖死。
    """
    global _RESUME_FAILED
    out = TAG_DIR / "resume_tags.json"
    if out.exists() and not force:
        return json.loads(out.read_text(encoding="utf-8"))
    if _RESUME_FAILED and not force:
        raise llm_client.LLMError(
            "简历标签上一次抽取失败，本次运行不再重试（改完模型/提示词请重启进程）")

    text = (PROJECT_ROOT / "knowledge" / "facts" / "resume.md").read_text(encoding="utf-8")
    segs = _resume_chunks(text)

    raw: list[dict] = []
    failed: list[int] = []
    last_err = ""
    for i, seg in enumerate(segs, 1):
        try:
            data = llm_client.chat(
                [{"role": "system", "content": RESUME_SYSTEM + RESUME_SEG_HINT},
                 {"role": "user", "content": f"【简历 第 {i}/{len(segs)} 段】\n{seg}"}],
                response_format="json", temperature=0.1)
            got = data.get("tags") or []
            raw.extend(x for x in got
                       if isinstance(x, dict) and (x.get("name") or "").strip())
            logger.info("简历第 %d/%d 段（%d 字）：抽到 %d 条",
                        i, len(segs), len(seg), len(got))
        except Exception as e:  # noqa: BLE001
            failed.append(i)
            last_err = f"{type(e).__name__}: {e}"
            logger.warning("简历第 %d/%d 段抽取失败（%s），继续下一段",
                           i, len(segs), type(e).__name__)

    if not raw:
        _RESUME_FAILED = True
        raise llm_client.LLMError(
            f"简历标签抽取失败：{len(segs)} 段全部失败（{last_err}）")

    # 顶部字段单抽一次：只要五个字段（输出 <100 token），输入 1800 字预填充
    # 十几秒就够，不会像标签那样写不完。
    head: dict = {}
    try:
        head = llm_client.chat(
            [{"role": "system", "content": RESUME_HEAD_SYSTEM},
             {"role": "user", "content": text}],
            response_format="json", temperature=0.0)
    except Exception as e:  # noqa: BLE001
        logger.warning("简历顶部字段抽取失败（%s），按默认值走", type(e).__name__)

    # 同名标签去重，留证据强度更高的那条：分段之后同一条能力会在「项目经历」
    # 和「专业技能」各出现一次，不去重会让判定理由里同一项出现两遍。
    rank = {"led": 3, "contributed": 2, "listed": 1, "": 0}
    by_name: dict[str, ResumeTag] = {}
    for x in raw:
        try:
            tag = ResumeTag(**x)
        except Exception:  # noqa: BLE001
            continue
        if not tag.name:
            continue
        old = by_name.get(tag.name)
        if old is None or rank.get(tag.ownership, 0) > rank.get(old.ownership, 0):
            by_name[tag.name] = tag
    final = list(by_name.values())
    for x in final:
        if x.kind not in KINDS:
            x.kind = "experience"      # 模型偶尔写错枚举，兜到最宽的一类

    # 证据必须锚得住原文。锚不住的标签直接丢掉——留着它等于给简历加了一项
    # 并不存在的能力，判定层再准也白搭（实测 Axure/Figma 就是这么混进来的）。
    kept, ghost = [], []
    for x in final:
        (kept if evidence_anchored(x.evidence, text) else ghost).append(x)
    if ghost:
        logger.warning("简历标签有 %d 条证据在原文里找不到出处，已丢弃：%s",
                       len(ghost), "、".join(x.name for x in ghost))
    if failed:
        logger.warning("简历有 %d/%d 段没抽成（第 %s 段），标签可能不全，共 %d 条",
                       len(failed), len(segs),
                       "、".join(map(str, failed)), len(kept))

    degree = str(head.get("degree") or "").strip()
    if degree not in ("大专", "本科", "硕士", "博士"):
        degree = ""
    try:
        years = float(head.get("years") or 0)
    except (TypeError, ValueError):
        years = 0.0
    cities = [c for c in (head.get("cities") or [])
              if isinstance(c, str) and c.strip()]

    obj = ResumeTags(
        headline=str(head.get("headline") or "").strip(),
        years=years, degree=degree,
        major=str(head.get("major") or "").strip(),
        cities=cities, tags=kept)

    TAG_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(obj.model_dump(), ensure_ascii=False, indent=2),
                   encoding="utf-8")
    logger.info("简历标签已生成：%d 条（分 %d 段抽取）→ %s",
                len(obj.tags), len(segs), out)
    return obj.model_dump()


def named_tokens(text: str) -> list[str]:
    """抽出具名技术词：Node.js / TypeScript / DPO / GRPO / SDK 这种。

    旧版只收 5 位以上英文词，导致 `DPO、PPO、GRPO` 返回空，bridge 拿
    「模型微调」就把大模型调优等效过去。现在补短大写缩写；AI/PM 这类
    泛词仍排除，免得拿来做门槛误杀正常岗位。
    """
    out = [t.lower().strip("./") for t in
           re.findall(r"[A-Za-z][A-Za-z0-9.+#/-]{5,}", text or "")]
    generic = {"AI", "PM", "JD", "HR", "OK", "CEO", "CTO", "VP", "SaaS"}
    out += [a.lower() for a in re.findall(r"\b[A-Z]{2,8}\b", text or "")
            if a not in generic]
    return list(dict.fromkeys(out))


# 产品名 → 厂商名。模型产品和对厂商的写法指的是同一件事：
# JD 写「熟悉 ChatGPT、Claude、Gemini、DeepSeek 等主流模型产品」，
# 简历写「接入 OpenAI / Anthropic / DeepSeek / Gemini」——DeepSeek 和 Gemini
# 字面就在，ChatGPT 与 Claude 只是换了厂商名。
# 不做这层归一，两边永远对不上，而那不是能力差异，只是叫法差异。
ALIASES = {
    "chatgpt": "openai", "gpt": "openai", "gpt4": "openai", "gpt-4": "openai",
    "claude": "anthropic",
    "文心一言": "baidu", "文心": "baidu",
    "通义千问": "aliyun", "通义": "aliyun", "qwen": "aliyun",
    "kimi": "moonshot", "豆包": "字节", "智谱清言": "智谱",
    "llama": "meta",
}
# 中文别名不走 named_tokens 的英文正则，单独扫一遍
_CN_ALIASES = {k: v for k, v in ALIASES.items() if not k.isascii()}

# 工具复合名：不能按厂商归一。「熟练使用 Claude Code」是会不会用这个工具，
# 「接入 Anthropic API」是用过这家厂商的模型——实测把前者归一成 anthropic 后，
# 一条从未用过 Claude Code 的简历会被判成满足。工具名整体保留、单独核对。
_TOOL_COMPOUNDS = {"claude code": "claudecode"}


def norm_terms(text: str) -> set[str]:
    """把一段文字里的具名术语归一成可比较的集合。

    只做三件事：工具复合名先固定下来、抽具名词、按 ALIASES 换成厂商名。
    不做同义扩展、不猜语义——这一层必须是确定性的，判定结果才能被追问"凭哪一句"。
    """
    low = (text or "").lower()
    for k, v in _TOOL_COMPOUNDS.items():
        low = low.replace(k, v + " ")
    out = set()
    for t in named_tokens(low):
        out.add(ALIASES.get(t, t))
    for k, v in _CN_ALIASES.items():
        if k in low:
            out.add(v)
    return out


def term_hit(req: str, evidence: str) -> bool:
    """要求点名的术语，在简历原文里是否真的出现过（含厂商名归一）。

    这就是"quote 级"该有的样子：比的是**原文里有没有这个词**，
    不是两个模型各自起的短标签名像不像。短标签名一漂移（`ChatGPT产品`
    ↔ `多模型调度`）相似度只有 0.60，而两边的原文里明明写着 DeepSeek/Gemini。
    """
    a, b = norm_terms(req), norm_terms(evidence)
    return bool(a & b)


# 真正的技术栈词。只有这些才配得上「要求点名了技术，证据里必须出现」这道闸。
# 为什么要白名单：named_tokens 会把任意 6 字母英文词都抓进来，实测
# 「有 AI 应用、Agent 或 AI Coding 项目的实际经验」抽出 `coding`，
# 简历侧没有 "coding" 这个词，于是一条 0.813 的高分命中被判成缺失。
# 求职者做过 AI 应用就是满足，不需要简历里出现 "coding" 这个英文单词。
STACK_TOKENS = {
    "python", "pytorch", "tensorflow", "langgraph", "fastapi", "django", "flask",
    "node.js", "typescript", "javascript", "java", "golang", "go", "rust", "c++",
    "kubernetes", "k8s", "docker", "redis", "mysql", "postgresql", "mongodb",
    "spark", "hadoop", "flink", "kafka", "elasticsearch", "sql",
    "dpo", "ppo", "grpo", "sft", "lora", "rag", "sdk", "agents sdk",
    "langchain", "llamaindex", "transformer", "diffusion", "ollama", "vllm",
    # 具体工具也点名核对：JD 写「熟练使用 Cursor / Claude Code / Codex」时，
    # 简历里没有这些工具，不能因为向量分 0.675 差一点就当满足。
    "cursor", "codex", "copilot", "windsurf", "perplexity", "notebooklm",
    "claudecode",
}


def stack_tokens(text: str) -> set[str]:
    """抽出的术语里，哪些是真正的技术栈词。"""
    return {t for t in norm_terms(text) if t in STACK_TOKENS}


# 强程度词：要求写到这个程度就是硬门槛，不是"了解一下"。
# 曾经漏了「熟练使用」——实测「熟练使用 Cursor、Claude Code、Codex」这条
# 因此既不进核心缺失闸，也绕开了技术栈核对。
STRONG_LEVEL = ("精通", "熟练掌握", "熟练运用", "熟练把握", "熟练使用",
                "熟练", "熟悉", "掌握")


def hit_ok(tag: str, quote: str, closest: str, evidence: str = "") -> bool:
    """向量命中后的语义兜底校验，挡住"字面像、其实不是一回事"的命中。

    - 要求点名了具体技术栈，证据里连这个词都没有 → 不算命中
    - 「独立推进」这类执行能力，证据里没有主导/负责/牵头的动作 → 不算命中

    两处修正（2026-12-07）：
    1. 核对范围从「简历短标签名」扩到「标签名 + 简历原文证据」——命中本来就该
       落在原文上，短标签名只是模型起的名字，拿它去核对等于隔着两层转述。
    2. 只核对 STACK_TOKENS 里的技术栈词。以前任何 6 字母英文词都当技术，
       `AI Coding` 抽出 `coding` 就把 0.813 的高分命中判死。
    """
    req = f"{tag} {quote}"
    # 只对「精通/熟练掌握」这种硬门槛较真。「熟悉 ChatGPT/Claude」这类
    # 行业认知要求点名工具只是为了举例，不该拿具体产品名去卡人。
    in_evidence = norm_terms(f"{closest} {evidence}")
    hard = stack_tokens(req)
    if (any(k in req for k in STRONG_LEVEL)
            and hard and not (hard & in_evidence)):
        return False
    if "推进" in (tag or "") and not any(
            w in (closest or "") for w in ("主导", "独立", "负责", "牵头", "亲自")):
        return False
    return True


def _norm_ws(s: str) -> str:
    return "".join((s or "").split())


def _quote_exists(quote: str, body: str) -> bool:
    """校验摘录是否真在 JD 原文里。抽不出原文依据的要求多半是模型幻觉。"""
    q, b = _norm_ws(quote), _norm_ws(body)
    if not q:
        return False
    probe = q[:18]
    return probe in b


# 学科/专业词表。用来做两件事：认出「这条事实其实是专业要求」，以及判断
# 简历专业属哪一门类。不收「工程」这种到处都是的修饰词——「工程项目管理」
# 里的工程不是专业，拿它当门类会让所有 JD 都变成"专业符合"。
_MAJOR_FIELDS: dict[str, tuple[str, ...]] = {
    "计算机": ("计算机", "软件工程", "软件", "人工智能", "数据科学", "大数据",
               "信息安全", "网络工程", "通信工程", "信息管理", "信息与计算科学"),
    "工学": ("机械", "电气", "自动化", "材料", "土木", "化工", "能源", "航空航天",
             "船舶", "冶金", "纺织", "食品", "环境工程", "生物医学工程", "工业工程",
             "物流工程", "车辆", "测控", "光电", "兵器", "核工程"),
    "理学": ("数学", "物理", "化学", "生物科学", "统计学", "地理", "地质", "大气",
             "海洋", "天文", "力学", "心理学"),
    "管理学": ("管理学", "工商管理", "市场营销", "会计", "财务管理", "人力资源",
               "物流管理", "电子商务", "旅游管理", "工程管理", "信息系统管理"),
    "经济学": ("经济学", "金融", "国际贸易", "财政", "税务", "保险", "投资"),
    "医学": ("医学", "临床", "护理", "药学", "口腔", "公共卫生", "中医", "检验医学"),
    "法学": ("法学", "法律", "政治学", "社会学", "公安"),
    "文学": ("文学", "新闻", "传播", "外语", "英语", "汉语言", "翻译"),
    "艺术学": ("艺术", "设计学", "美术", "音乐", "戏剧", "影视"),
}
# 门类词：JD 写「工学或相关领域」时，比的是门类，不是具体专业
_MAJOR_GROUPS = tuple(_MAJOR_FIELDS)


# 行业簇。用来回答一个只有人能回答的问题：「没做过这个行业」算不算硬伤。
#
# 口径（用户 2026-12-07 拍板）：**同一个行业内的经验可迁移，跨行业不可**。
#   - 企业办公AI、微信生态 ← 与简历同属 AI/软件，产品能力可迁移，不算硬伤；
#   - 功率件、车队、具身智能 ← 跨到电子元器件/物流/硬件，真缺，该拦。
# 这条替代了「标题里出现什么词就当门槛」——后者会把公司内部产品名（小智）
# 也变成门槛，实测净亏 2 条（放开 3 条漏投的同时放进 3 条真不符）。
INDUSTRY_CLUSTERS: dict[str, tuple[str, ...]] = {
    "AI软件": ("人工智能", "大模型", "智能体", "agent", "知识库", "rag", "saas",
               "软件", "互联网", "企业服务", "办公", "效率工具", "微信", "小程序",
               "解决方案", "中台", "开发者", "插件"),
    "硬件电子": ("电子元器件", "元器件", "功率件", "二三极管", "mos管", "芯片", "半导体",
                 "晶圆", "硬件", "嵌入式", "传感器", "机器人", "具身智能", "车载",
                 "消费电子", "pcb", "电源"),
    "物流供应链": ("物流", "车队", "运输", "仓储", "供应链", "配送", "快递", "货运"),
    "金融": ("金融", "银行", "保险", "证券", "支付", "风控", "信贷", "基金", "理财"),
    "教育": ("教育培训", "课程", "教研", "学校", "在线教育"),
    "医疗": ("医疗", "医院", "临床", "医药", "诊断", "健康管理"),
    "电商零售": ("电商", "零售", "店铺", "商城", "跨境", "交易平台"),
    "游戏": ("游戏", "玩法", "发行"),
    "制造": ("制造", "工厂", "产线", "工业", "生产管理", "mes系统"),
}


def industry_of(text: str) -> str:
    """这段文字属于哪个行业簇；认不出返回空串（不参与判断）。"""
    t = _nfkc(text or "").lower()
    if not t:
        return ""
    best, best_n = "", 0
    for name, words in INDUSTRY_CLUSTERS.items():
        n = sum(1 for w in words if w in t)
        if n > best_n:
            best, best_n = name, n
    return best


def resume_industry(resume: dict | None = None) -> str:
    """简历所属行业簇。读全文而不是标签：标签 evidence 都只有一句话，
    39 条加起来也不含「研发」「模型」「算法」，拿它判行业必然判空。"""
    r = resume or {}
    blob = " ".join([str(r.get("headline") or ""), resume_text()])
    return industry_of(blob)


def industry_foreign(text: str, resume: dict | None = None) -> bool:
    """这段要求是不是「跨行业」。

    只有**明确属于另一个行业簇**才算跨行业。认不出来的一律不当硬伤——
    这是「判不了就放行」的同一口径：`小智`（对方内部产品名）我们根本不认识，
    拿它当门槛就是拿未知信息卡人。
    """
    here = industry_of(text)
    if not here:
        return False
    mine = resume_industry(resume)
    if not mine:
        return False
    return here != mine


def resume_text() -> str:
    """简历原文，只读一次。"""
    global _RESUME_TEXT
    if _RESUME_TEXT is None:
        _RESUME_TEXT = (PROJECT_ROOT / "knowledge" / "facts" / "resume.md").read_text(
            encoding="utf-8")
    return _RESUME_TEXT


_RESUME_TEXT: str | None = None


def _nfkc(text: str) -> str:
    """兼容字归一：JD 从 PDF 抽出来常带着 ⼯/⽣/⽤ 这类康熙部首字形，
    和「工/生/用」不是同一个码点。「工学或相关领域」里的 ⼯ 不做归一就匹配不上，
    实测 `AI产品经理` 一单因此把门类要求当成"未识别的事实"直接放行。
    """
    return unicodedata.normalize("NFKC", text or "")


def _major_group(major: str) -> str:
    """简历专业 → 门类。判不出来返回空串（不参与判断）。"""
    m = _nfkc(str(major or "")).strip()
    if not m:
        return ""
    for group, words in _MAJOR_FIELDS.items():
        if any(w in m for w in words):
            return group
    return ""


def _major_words(text: str) -> list[str]:
    """文本里出现的学科词（具体专业名 + 门类名）。

    门类名（工学/理学/管理学…）也算：JD 写「工学或相关领域」时，tag 里没有具体
    专业词，只有门类。不认門类的话这条会被当成"未识别的事实"直接放行，而不是
    按门类比——`AI产品经理` 一单就是这样既没判错也没判对，纯属漏判。
    """
    t = _nfkc(text or "")
    out: list[str] = [g for g in _MAJOR_GROUPS if g in t]
    for words in _MAJOR_FIELDS.values():
        out.extend(w for w in words if w in t)
    return out


def is_major_fact(tag: str, quote: str) -> bool:
    """这条 fact 是不是「专业要求」。

    两个条件都要满足：① tag 本身是个学科词；② 同一句里出现了专业/学历/学位。
    只看 tag 会把「熟悉计算机基础」也当专业要求——那是技能，不是学历门槛。
    """
    t = _nfkc(tag or "").strip()
    if not t or t in ("degree", "years", "city", "language", "major"):
        return False
    if not any(t in w or w in t for w in _major_words(t)):
        return False
    return bool(re.search(r"专业|学科|科系|学位|学历", f"{t} {_nfkc(quote or '')}"))


def _major_ok(tag: str, quote: str, resume: dict) -> tuple[bool, str]:
    """专业要求是否满足。

    判不了就放行：这条只用来抓"明确不符"，不用来猜。
    - JD 写「优先/加分」→ 加分项，不是门槛；
    - 简历没写专业、或专业归不到门类 → 不拿未知信息卡人（与年龄同一口径）；
    - 要求里能识别出门类（计算机/工学/经济学…）→ 按门类比：物流工程属工学，
      「工学或相关领域」满足，「经济、金融相关专业」不满足。
    「相关」不当作万能放行词：写了「相关」也不等于任何专业都算相关。
    """
    text = _nfkc(f"{tag} {quote or ''}")
    major = str(resume.get("major") or "").strip()
    if re.search(r"优先|加分|更佳|最好|更优", text):
        return True, "专业只是加分项"
    if not major:
        return True, "简历未写专业，按不设限处理"
    mine = _major_group(major)
    if not mine:
        return True, f"简历专业 {major} 归不到门类，按不设限处理"
    # 要求侧的门类既可能写门类名（工学），也可能写具体专业（金融→经济学）
    need = sorted({g for g, ws in _MAJOR_FIELDS.items()
                   if g in text or any(w in text for w in ws)})
    if not need:
        return True, f"要求未点名可识别的专业（简历专业 {major}）"
    if mine in need:
        return True, f"专业 {major} 属{mine}，要求含该门类"
    return False, f"专业 {major} 属{mine} / 要求为 {'、'.join(need)}"


def _force_fact(tag: str, quote: str) -> str | None:
    """学历/年限/城市/语言必须走 fact 通道，不能拿去做语义相似度。

    只看 tag，不能把 quote 拼进来：一行里同时写「本科以上」和「精通 Node.js」
    时，整行含"本科"会让这条要求抽出的**所有**标签都被改写成 degree，再被
    去重丢掉——语言门槛就这样凭空消失，岗位被误判为"全部具备"。
    整行里的事实项由 _facts_in(line) 单独补，不靠这里。
    """
    blob = tag or ""
    low = blob.strip().lower()
    # 模型偶尔直接吐英文事实名（years / degree），不认就会当成技能标签
    # 去做向量匹配——实测 "years" 被匹配到简历里的 "Python"，判成缺失。
    if low in ("years", "year", "experience", "work experience", "工作时长"):
        return "years"
    if low in ("degree", "education", "学历要求"):
        return "degree"
    if any(k in blob for k in ("学历", "本科", "硕士", "博士", "大专", "degree")):
        return "degree"
    if re.search(r"\d+\s*[-~至]\s*\d+\s*年", blob):
        return "years"        # 「1-3年产品经理经验」也算年限
    if any(k in blob for k in ("工作年限", "年经验", "年以上经验", "年及以上", "年以上")):
        return "years"
    if any(k in blob for k in ("英文", "英语", "口语", "language")):
        return "language"
    if "城市" in blob or "base" in blob.lower():
        return "city"
    return None


def _facts_in(text: str) -> list[str]:
    """一行文字里可能同时有学历和年限，全部识别出来。"""
    out: list[str] = []
    if any(k in text for k in ("学历", "本科", "硕士", "博士", "大专")):
        out.append("degree")
    if re.search(r"\d+\s*[-~至]\s*\d+\s*年", text) or \
            any(k in text for k in ("年经验", "年以上", "年及以上")):
        out.append("years")
    if any(k in text for k in ("英文", "英语", "口语")):
        out.append("language")
    if "城市" in text or "base" in text.lower():
        out.append("city")
    return out


def _tag_from_title(tag: str, title: str) -> bool:
    """标签能否从岗位标题推出。核心领域常只出现在标题里（如「具身智能」），
    JD 正文未必重复写，不能因此判成幻觉。"""
    t = _norm_ws(title)
    g = _norm_ws(tag)
    if not g or not t:
        return False
    return g[:3] in t or g[:2] in t


def _merge_examples(kept: list["JDReq"]) -> list["JDReq"]:
    """同 quote 被拆成多条 must 时合并为「或」。

    「熟练掌握 AI 工具及概念，如 RAG，MCP，Lora 之类」——模型会拆成三条必备，
    于是三条各自判定，缺一条就整岗跳过。原意是举例，满足其一即可。
    """
    groups: dict[str, list[JDReq]] = {}
    for r in kept:
        if r.kind == "must":
            groups.setdefault(_norm_ws(r.quote), []).append(r)

    merged: list[JDReq] = []
    done: set[str] = set()
    for r in kept:
        key = _norm_ws(r.quote)
        grp = groups.get(key) or []
        # 只有明确的举例词才合并成「或」。"、" "/" 只是并列分隔，
        # 把「本科以上」和「精通 Node.js」合并成二选一，等于自动放水。
        example = any(k in (r.quote or "") for k in ("如", "之类", "比如", "例如", "等"))
        if r.kind == "must" and len(grp) > 1 and example:
            if key in done:
                continue
            done.add(key)
            first = grp[0]
            first.logic, first.alts = "or", [x.tag for x in grp]
            merged.append(first)
        else:
            merged.append(r)
    return merged


# 括号里出现这些词，说明是福利/地点/用工形式/汇报关系，不是业务领域
BRACKET_NOISE = ("双休", "五险", "一金", "薪", "包吃", "包住", "年假", "急招", "直招",
                 "远程", "实习", "校招", "社招", "双休", "北京", "上海", "天津",
                 "广州", "深圳", "杭州", "成都", "武汉", "南京", "西安", "苏州",
                 # 括号里最常见的其实是这些——它们全不是"业务领域"：
                 # 「（汇报给CEO）」「（字节外包）」「（MJ000160）」「（急聘）」
                 "汇报", "外包", "驻场", "派遣", "兼职", "全职", "项目", "编号",
                 "急聘", "高薪", "期权", "奖金", "补贴", "base", "Base")

# core 里出现这些词，说明它不是一个可核对的业务领域名词，不能当硬门槛
CORE_NOISE = ("汇报", "外包", "驻场", "派遣", "兼职", "全职", "实习", "校招", "社招",
              "方向", "项目", "岗位", "编号", "急招", "急聘", "高薪", "期权",
              "奖金", "补贴", "双休", "五险", "一金", "年假", "薪",
              "优先", "均可", "以上")   # 「B端/政务行业优先」是加分项，不是门槛
# 这些尾巴是修饰语，剥掉之后才看得出真正的领域词（「房产获客方向」→「房产获客」）
CORE_TAIL = ("方向", "项目", "岗位", "优先")
# 括号里出现这些分隔符，说明列的是"优先项清单"，取其中任意一个当门槛都是错的
_CORE_LIST_SEP = re.compile(r"[/／|｜、，,]")


def _core_usable(cand: str) -> bool:
    """这个词能不能当"核心领域"去卡人。

    core 会被当成一条 must 插到最前面，匹配不上就是整岗否决，所以它必须是
    一个**能在简历里找到对应说法**的领域名词。实测踩过的坑：

        AI / Ai / ai      → 纯字母（大小写混着来），泛词表按大小写比对就漏了
        AIAgent           → 标题里的空格被去掉后拼成的新词，简历永远不会这么写
        字节外包 / 汇报给CEO / MJ000160 → 括号里的用工形式、汇报关系、岗位编号
        AI方向 / AI项目    → 「方向/项目」是修饰语，剥掉只剩泛词
        AI-Agent中台/搜索策略 → 一长串拼接，字面永远匹配不上

    这些一旦当门槛，结果就是"核心条件不满足：Ai"，理由荒谬且必然误杀。
    """
    c = (cand or "").strip("·-/、")
    if len(c) < 2 or len(c) > 8:
        return False
    if not re.search(r"[\u4e00-\u9fa5]", c):      # 纯字母/数字：AI、Ai、AIAgent
        return False
    if c.upper() in {g.upper() for g in CORE_GENERIC}:
        return False
    if any(k in c for k in CORE_NOISE):
        return False
    if re.search(r"\d", c):                        # MJ000160、P7、3D
        return False
    return True


def _core_of(title: str) -> str:
    """从岗位标题提取核心领域词；提不出干净的就返回空串（= 不做核心门禁）。

    括号里常藏着真正的领域：「pm产品经理（功率件.二三极管.mos）」——
    去掉"产品经理"只剩"pm"，不看括号就会把电子元器件岗位当成通用 PM 岗。
    但括号也可能是"（双休/五险一金）""（汇报给CEO）"这种噪音，得排除。

    宁可返回空串，也不要返回一个垃圾词：空串只是少一道门禁（其余必备项
    照常判），垃圾词却会让一条好岗以"核心条件不满足：Ai"被否掉。
    """
    t0 = title or ""
    t = re.sub(r"[（(【\[].*?[）)】\]]", "", t0)
    for w in sorted(TITLE_STOP, key=len, reverse=True):
        t = t.replace(w, " ")
    t = re.sub(r"\s+", "", t).strip("·-/、")

    # 主路：去完职级/职能词后剩下的词（「车队经理」→「车队」）
    if _core_usable(t):
        return t

    # 副路：括号里藏着领域（「（功率件.二三极管.mos）」「（房产获客方向）」）
    for inner in re.findall(r"[（(]([^）)]+)[)）]", t0):
        if _CORE_LIST_SEP.search(inner):
            continue          # 「B端/政务行业优先」是清单，不是单一领域
        # 先看整段，再按"点"拆开单看：括号里常是「功率件.二三极管.mos」这种
        # 并列，整段拼起来超长，拆开后第一个词才是这个岗位真正的领域。
        for piece in [inner] + re.split(r"[.。]", inner):
            cand = re.sub(r"[\s·•\-—/、,，.。]", "", piece)
            for tail in CORE_TAIL:
                if cand.endswith(tail) and len(cand) > len(tail):
                    cand = cand[: -len(tail)]
            for w in sorted(TITLE_STOP, key=len, reverse=True):
                cand = cand.replace(w, "")     # 「（初级）」是职级，不是领域
            if any(k in cand for k in BRACKET_NOISE):
                continue          # 福利/城市/用工形式
            if _core_usable(cand):
                return cand[:8]
    return ""


def _business_domain(body: str) -> tuple[str, str]:
    """从 JD 正文找业务赛道。这是确定性的，不额外调模型。

    为什么必须有这一维：标题叫「AI产品经理」的岗位，实际可能是卖 SCRM 的
    2B 销售产品。core 从标题提取只会得到被判为泛词的「AI」，于是这类岗位
    在要求段全是软技能时，连一条可校验的 must 都没有，只能走兜底跳过——
    结果对、理由错，换个写法就会误投。
    """
    text = body or ""
    low = text.lower()
    for name, keys in DOMAIN_HINTS.items():
        for k in keys:
            pos = low.find(k.lower())
            if pos < 0:
                continue
            left = max(text.rfind("。", 0, pos), text.rfind("；", 0, pos),
                       text.rfind("\n", 0, pos)) + 1
            ends = [p for p in (text.find("。", pos), text.find("；", pos),
                                text.find("\n", pos)) if p >= 0]
            right = min(ends) if ends else len(text)
            return name, text[left:right].strip()[:120]
    return "", ""


def _jd_key(jd: dict) -> str:
    """同一岗位的抽取结果必须可复用，否则同一 JD 每次判都不一样。"""
    jid = (jd.get("jobid") or "").strip()
    if jid:
        return jid
    import hashlib
    raw = f"{jd.get('title','')}|{jd.get('body','')}"
    return "h" + hashlib.md5(raw.encode()).hexdigest()[:16]


# 外包是「用工形式」，不是「业务领域」。标题里出现这四个词就是外包/驻场岗；
# 正文里则只认下面这些「用工形式声明」短语（SPEC §66.1）。
#
# 为什么不扫正文裸词（§66.2，1150 个唯一岗位实测）：正文含「外包」的 72 条里
# 只有 6 条是「岗位本身是外包」，其余是「管理外包、众包人员」「自研/外包选型」
# 「人力、外包等成本管理体系」——甲方视角，拦了就是误杀。
# 为什么「驻场」不进正文表：FDE 组天生驻场（声网「FDE 驻场在客户业务里」、
# 环球青藤「能接受一定频次驻场或出差」），拦了等于把整个 FDE 方向灭掉。
OUTSOURCE_TITLE_WORDS = ("外包", "驻场", "劳务派遣", "派遣")
OUTSOURCE_BODY_PHRASES = (
    "外包岗位", "外包性质", "项目外包", "以外包", "外包/兼职",
    "外包形式", "外包驻场", "驻场外包", "劳务派遣", "第三方外包", "BPO外包",
)


def _is_outsourcing(jd: dict) -> bool:
    """两级判定：标题四词，或正文用工形式短语。命中任一即为外包岗。"""
    if any(k in (jd.get("title") or "") for k in OUTSOURCE_TITLE_WORDS):
        return True
    body = jd.get("body") or ""
    return any(p in body for p in OUTSOURCE_BODY_PHRASES)


def _apply_core_gate(out: dict, jd: dict) -> dict:
    """核心领域门禁由标题算出，不依赖模型，所以每次都要重算。

    放进缓存会导致：规则改进了，旧岗位仍按老结果判——缓存不该冻结规则。
    """
    reqs = out.get("reqs") or []
    title = (jd.get("title") or "").strip()
    # 老缓存把"上一次算出的 core 门禁"一起存了下来（quote 就是标题）。
    # 不清掉的话，规则改成 core="" 也拦不住那条旧门禁——缓存会把旧规则冻死。
    reqs = [r for r in reqs
            if not (r.get("gate") and (r.get("quote") or "").strip() == title)]
    core = _core_of(jd.get("title", ""))
    out["core"] = core
    # 外包是「用工形式」，不是「业务领域」：标题写了就必须单独判，
    # 不能靠 core 顺带拦住——core 一改，外包岗就会被当正常岗投出去。
    # 2026-12-10 起扩到正文短语（SPEC §66）：微创软件「ai产品经理」正文首句
    # 就是「外包岗位」，只扫标题会漏，那条真投出去了（21:32）。
    out["outsourcing"] = _is_outsourcing(jd)
    # 业务赛道每次都算，不写进缓存——规则改进后旧岗位也要跟着变
    domain, dquote = _business_domain(jd.get("body", ""))
    out["business_domain"] = domain
    out["business_domain_quote"] = dquote
    # 两字也算：「车队经理」的核心是「车队」，漏了它这个岗位就没有门槛了。
    # 但 AI/产品/技术 这类泛词必须排除，否则「AI产品经理」会被「AI」卡住。
    generic = {g.upper() for g in CORE_GENERIC}
    if core and len(core) >= 2 and core.upper() not in generic:
        # 只认"tag 就是核心词"。软要求里出现「对具身智能的热情」字面含核心词，
        # 但它不构成门槛，不能因此免掉这条校验。
        if not any((r.get("tag") or "").strip() == core and r.get("kind") == "must"
                   for r in reqs):
            reqs.insert(0, {"tag": core, "kind": "must", "quote": jd.get("title", ""),
                            "logic": "single", "alts": [], "gate": True})
    out["reqs"] = reqs
    return out


def extract_jd(jd: dict, use_cache: bool = True, save_cache: bool = True) -> dict:
    """把单个 JD 拆成必备/加分标签，并做两项后处理：

    1. 幻觉过滤：quote 在 JD 原文里找不到 → 这条要求不可信，丢弃
    2. 硬事实归位：学历/年限/语言/城市 强制走 fact 通道

    分段是关键：职责段的要求混进 must 会让"岗位要做什么"变成本人不具备，
    这是之前同一岗位两次判断反转的主因。must 只从任职要求段抽。
    """
    body = jd.get("body", "")
    key = _jd_key(jd)
    cache = JD_CACHE / f"{key}.json"
    if use_cache and cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            # 版本不符就当没有缓存：宁可多花一次抽取时间，也不能拿旧规则的结果
            # 冒充新规则的判定（回归会因此得出"改规则没用"的错误结论）。
            if cached.get("v") == CACHE_VERSION:
                return _apply_core_gate(cached, jd)
        except json.JSONDecodeError:
            pass
    duty, req = _split_sections(body)
    title = (jd.get("title") or "").strip()
    # 按「必备 / 加分」分段抽：段落归属是确定性信息，必须由规则传给模型。
    # 以前整段混在一起逐条送，模型只能靠「优先」字样猜，猜错就误杀或误放。
    pairs: list[tuple[str, str]] = []
    for block_kind, block_text in _split_req_blocks(req):
        got = _split_reqs(block_text) or ([block_text.strip()] if block_text.strip() else [])
        pairs.extend((block_kind, x) for x in got)
    pairs = [(k, x) for k, x in pairs if len(x) >= 8]
    if not pairs:
        pairs = [("must", re.sub(r"\s+", " ", body).strip()[:300])]

    kept: list[JDReq] = []
    dropped: list[str] = []
    for block_kind, line in pairs:
        # 【必须】/【加分】：JD 作者已经标好了哪条是硬要求、哪条是加分项，
        # 这是确定性信息，不该让模型再猜一遍（实测一条 JD 的【加分】全被判成 must）。
        # 必须放在调用之前：放在后面会让第一行报 UnboundLocalError，
        # 之后每一行都沿用上一行的 clean，标签和原文错位。
        hint = ""
        if "【加分】" in line or "【优先】" in line:
            hint = "nice"
        elif "【必须】" in line or "【硬性】" in line:
            hint = "must"
        clean = re.sub(r"【[^】]{1,6}】", "", line).strip()

        # 逐条调用：批量让模型一次处理 6 条要求时，它只回 3 条，漏掉的直接丢，
        # 表现为"证据链空着却判能投"。单条调用每次 1 秒，换取一条不漏。
        try:
            data = llm_client.chat(
                [{"role": "system", "content": JD_SYSTEM},
                 {"role": "user", "content": _jd_ctx(title, block_kind, clean or line)}],
                response_format="json", temperature=0.0)
            items = data.get("tags") or []
        except Exception as e:  # noqa: BLE001
            logger.warning("要求打标签失败：%s（%s）", line[:24], type(e).__name__)
            items = []

        row: list[JDReq] = []
        seen: set[str] = set()
        for t in items:
            name = (t.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            kind = t.get("kind") if t.get("kind") in ("must", "nice", "fact") else "must"
            if hint:
                if kind != "fact":
                    kind = hint          # JD 作者的【必须】/【加分】标注优先
            elif block_kind == "nice":
                kind = "nice"            # 加分段一律不给 must（含 fact 降级）
            elif kind == "nice" and not BONUS_WORD_RX.search(clean or line):
                kind = "must"            # 必分段里没有"优先"字样，不许放成加分
            forced = _force_fact(name, clean or line)
            if forced:
                kind, name = "fact", forced
                if block_kind == "nice" and not hint:
                    kind = "nice"        # 加分段里的学历/年限仍是加分，不走硬闸
            if any(x.tag == name for x in row):
                continue
            row.append(JDReq(tag=name, kind=kind, quote=(clean or line)[:120],
                             logic="single", alts=[]))

        # 硬门槛由规则兜底，不靠模型自觉。加分段不补事实闸：那里的学历/年限是加分，
        # 补成 fact 就会走学历/年限比较，把加分条件当硬门槛卡人。
        if block_kind != "nice":
            have = {x.tag for x in row if x.kind == "fact"}
            for f in _facts_in(clean or line):
                if f not in have:
                    row.append(JDReq(tag=f, kind="fact", quote=(clean or line)[:120]))
                    have.add(f)

        if not row:
            dropped.append(line[:18])
        kept.extend(row)

    kept = _merge_examples(kept)

    # 同一硬门槛会在多条要求里重复出现（「本科以上」写了两遍 → 两个 degree），
    # 不去重会让判定理由变成"学历、学历、学历"。
    seen_fact: set[str] = set()
    dedup: list["JDReq"] = []
    for r in kept:
        if r.kind == "fact":
            if r.tag in seen_fact:
                continue
            seen_fact.add(r.tag)
        dedup.append(r)
    kept = dedup

    # 同名 tag 不能既是硬事实又是必备技能：模型把「1年以上」拆出 must「years」，
    # 就会拿 years 去和简历做向量匹配（实测匹配到 Python，判成缺失），
    # 而真正的年限判定早就按 fact 走过了。
    fact_names = {r.tag for r in kept if r.kind == "fact"}
    kept = [r for r in kept if r.kind == "fact" or r.tag not in fact_names]

    if dropped:
        logger.warning("模型漏抽 %d 条要求（未生成标签）：%s", len(dropped), "、".join(dropped[:4]))
    out = {"role_family": "", "seniority": "",
           "reqs": [k.model_dump() for k in kept],
           "dropped": dropped, "core": ""}
    out = _apply_core_gate(out, jd)
    if save_cache:
        # 缓存只存"模型抽出来的要求"，不存 core 门禁：门禁由规则算，
        # 存进去就等于把当天的规则冻进文件，以后改了规则旧岗位也不会变。
        raw = {k: v for k, v in out.items() if k not in ("core", "business_domain", "business_domain_quote")}
        raw["v"] = CACHE_VERSION
        raw["reqs"] = [r for r in out.get("reqs") or []
                       if not (r.get("gate") and (r.get("quote") or "").strip() == jd.get("title", "").strip())]
        try:
            JD_CACHE.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
    return out


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="标签抽取与维护")
    ap.add_argument("--backfill-ownership", action="store_true",
                    help="给老标签补证据强度（led / contributed / listed），不覆盖人工改过的")
    a = ap.parse_args()
    if a.backfill_ownership:
        n = backfill_ownership()
        print(f"已为 {n} 条标签补上 ownership（证据强度）")
    else:
        print("用 --backfill-ownership 给老标签补证据强度")
