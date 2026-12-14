"""判据 46：职能闸从「全局黑名单」改成「按方向的白名单」。

2026-12-08 用户改预设岗位后暴露的根本问题：他的方向横跨产品、解决方案架构、
高级管理（联合创始人/合伙人）、FDE（交付/解决方案工程）四种职能。
黑名单只能写"拦什么"，写不了"每个方向该出现什么"——「架构师」对产品方向是垃圾，
对架构方向是正解；「交付」对 FDE 是正解，对产品方向是垃圾。

四档逻辑：
  1. block_any          所有方向都拦（身份/领域不对）
  2. by_position[方向]   该方向的白名单，标题命中其一才放行
  3. default_must_words  卡上有这个方向但没配词表时用它
  4. 没传方向           走旧的两档规则（block_unless_product），保证回归基线不变

    python tests/test_role_by_position.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config_loader, goal, tagmatch  # noqa: E402

OK = 0
FAIL = 0

RF = config_loader.profile().get("role_filter") or {}


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def blocked(title: str, pos: str = "") -> str:
    g = tagmatch.role_gate(title, RF, pos)
    return g["reason"] if g else ""


def main() -> int:
    _run()
    print(f"\n通过 {OK} / 失败 {FAIL}")
    return 1 if FAIL else 0


def _run() -> None:
    # ---------------------------------------------------------------- 配置形状
    print("== 配置：白名单按方向配，旧字段保留 ==")
    check("有 block_any", bool(RF.get("block_any")), str(RF.get("block_any")))
    check("有 by_position", bool(RF.get("by_position")), str(list((RF.get("by_position") or {}))))
    check("有 default_must_words", bool(RF.get("default_must_words")))
    check("旧字段 block_unless_product 还在（回归基线要用）",
          bool(RF.get("block_unless_product")))
    check("产品方向的白名单含 AI负责人（人工判投过）",
          "AI负责人" in (RF["by_position"].get("AI产品经理") or []))
    check("产品方向的白名单含 Agent开发（3 条标注判投）",
          "Agent开发" in (RF["by_position"].get("AI产品经理") or []))

    # ------------------------------------------------------- 产品方向的白名单
    print("== 产品方向：该放的放、该拦的拦 ==")
    prod = "AI产品经理"
    for t in ("GEO 产品经理", "AI 智能体产品经理（医学引擎方向）", "智能体产品运营主管",
              "AI产品线-C端用户产品负责人", "ai产品经理", "产品经理",
              "AI负责人", "Agent开发工程师", "多模态大模型-项目经理"):
        check(f"{t} 放行", blocked(t, prod) == "", blocked(t, prod))
    for t in ("AI 技术负责人", "AI全栈工程师", "AI 应用工程师（智能化方向）",
              "AI资产设计负责人", "资深java架构师", "Java 后端开发"):
        check(f"{t} 拦", blocked(t, prod) != "", blocked(t, prod))

    # 「AI负责人」放过的同时不能把「AI技术负责人」一起放过
    check("AI负责人 与 AI技术负责人 分开判",
          blocked("AI负责人", prod) == "" and blocked("AI 技术负责人", prod) != "")

    # ---------------------------------------------------- block_any 优先于白名单
    print("== block_any 优先：标题带着方向词也要拦 ==")
    for t in ("人事产品经理", "财务产品经理", "法务产品经理", "猎头顾问（AI产品方向）",
              "资产评估高级项目经理（城市2）", "大区经理/大区总监/省区经理/城市群负责人"):
        check(f"{t} 被 block_any 拦", "不在投递范围" in blocked(t, prod), blocked(t, prod))

    # ---------------------------------------------------------- 高级管理岗方向
    print("== 高级管理岗：联合创始人/合伙人算，大区经理不算 ==")
    mg = "高级管理岗"
    for t in ("联合创始人", "AI 方向联合创始人 & CTO", "合伙人（AI 产品）",
              "副总裁", "技术总监", "总经理"):
        check(f"{t} 放行", blocked(t, mg) == "", blocked(t, mg))
    for t in ("大区经理", "省区经理", "Java 开发工程师", "前台"):
        check(f"{t} 拦", blocked(t, mg) != "", blocked(t, mg))

    # ---------------------------------------------------------------- FDE 方向
    print("== FDE：交付/解决方案/实施算，纯开发不算 ==")
    fde = "FDE"
    for t in ("FDE（AI 方向）", "AI 交付工程师", "解决方案工程师（大模型）",
              "实施工程师", "客户成功工程师"):
        check(f"{t} 放行", blocked(t, fde) == "", blocked(t, fde))
    for t in ("Java 开发工程师", "算法工程师", "运维工程师"):
        check(f"{t} 拦", blocked(t, fde) != "", blocked(t, fde))

    # ------------------------------------------------------------ 架构方向
    print("== 架构方向：词表已配好，但 block_any 里的「架构师」还在挡 ==")
    arch = "AI解决方案架构师"
    check("架构方向配了白名单", bool(RF["by_position"].get(arch)))
    check("「架构师」仍在 block_any —— 要真投架构方向必须显式删掉它",
          "架构师" in (RF.get("block_any") or []))
    check("所以现在「AI解决方案架构师」仍被拦（不会脏投）",
          blocked("AI解决方案架构师", arch) != "", blocked("AI解决方案架构师", arch))
    check("「AI解决方案" + "顾问」不含架构师，能过白名单",
          blocked("AI解决方案顾问", arch) == "", blocked("AI解决方案顾问", arch))

    # ------------------------------------------------------- 没配词表的方向
    print("== 没配词表的方向走 default，不能全放 ==")
    check("新方向「AI讲师」走 default 被拦",
          blocked("高中数学老师", "AI讲师") != "", blocked("高中数学老师", "AI讲师"))
    check("新方向里真是产品岗的照样放",
          blocked("AI讲师（产品方向）", "AI讲师") == "", blocked("AI讲师（产品方向）", "AI讲师"))

    # --------------------------------------------------- 不传方向 = 旧规则
    print("== 不传方向：走旧两档规则，79 条历史标注的基线不变 ==")
    check("不传方向时 综合管理部经理 仍拦",
          blocked("综合管理部经理") != "", blocked("综合管理部经理"))
    check("不传方向时 运营平台产品经理 仍放（12-07 误拦过）",
          blocked("运营平台产品经理") == "", blocked("运营平台产品经理"))
    check("不传方向时 架构师 仍拦", blocked("资深架构师") != "", blocked("资深架构师"))
    check("role_hit 旧接口仍返回命中的词（兼容 test_role_filter）",
          tagmatch.role_hit("综合管理部经理", RF) == "综合管理")

    # ---------------------------------------------------- 归一化与边界
    print("== 归一化：全角/大小写/空格 ==")
    check("全角 ＦＤＥ 也认", blocked("ＦＤＥ工程师", "FDE") == "", blocked("ＦＤＥ工程师", "FDE"))
    check("小写 fde 也认", blocked("fde-交付", "FDE") == "", blocked("fde-交付", "FDE"))
    check("空标题不炸", blocked("", prod) != "")
    check("None 标题不炸", tagmatch.role_gate(None, RF, prod) is not None)

    # ---------------------------------------------------- 12-08 真实记录复判
    print("== 12-08 当日 23 条已投出：7 条该拦、16 条不该动 ==")
    should_block = [
        ("AI 应用工程师（智能化方向）", "AI产品负责人"),
        ("AI 技术负责人", "AI产品负责人"),
        ("AI全栈工程师", "AI产品负责人"),
        ("居家办公,人/事经理,猎/头", "智能体系统产品经理"),
        ("大区经理/大区总监/省区经理/城市群负责人", "智能体系统产品经理"),
        ("资产评估高级项目经理（城市2）", "智能体系统产品经理"),
        ("AI资产设计负责人", "AI产品负责人"),
    ]
    miss = [t for t, p in should_block if blocked(t, p) == ""]
    check(f"7 条脏投全被拦（漏 {len(miss)}）", not miss, str(miss))
    should_keep = [
        "GEO 产品经理", "AI 智能体产品经理（医学引擎方向）", "智能体产品运营主管",
        "AI智能体产品经理", "智能体产品经理", "AI负责人",
        "AI产品线-C端用户产品负责人", "产品经理-AI安全", "AI产品负责人",
        "AI产品经理", "AI创新产品经理", "创业项目产品负责人– AI情感化方向",
        "AI产品经理（企业办公）", "ai产品经理", "产品经理",
        # 第 16 条是 45-75K，靠薪资闸拦，职能闸不该抢它的理由
    ]
    killed = [t for t in should_keep if blocked(t, "AI产品负责人") != ""]
    check(f"16 条好岗零误杀（误杀 {len(killed)}）", not killed, str(killed))

    # ------------------------------------------- 12-08 总监档从高级管理岗拆出来
    print("== 总监档独立方向：只认「总监」，不认「产品」==")
    # 这张卡的真实任务是捞总监岗。召回池里绝大多数是普通产品经理
    # （实测 41 进判里 37 条是「AI产品经理」），白名单若加「产品」，
    # 这张卡就退化成第二张产品卡，总监岗还是捞不到——而且每轮多烧 34 次判定。
    check("白名单只配了「总监」", RF["by_position"].get("AI产品总监") == ["总监"],
          str(RF["by_position"].get("AI产品总监")))
    for t in ("AI产品总监", "AI 产品技术总监（智能外呼方向）", "AI人工智能总监"):
        check(f"{t} 放行", blocked(t, "AI产品总监") == "", blocked(t, "AI产品总监"))
    for t in ("AI产品经理", "高级 AI 产品经理（C 端应用）", "AI负责人"):
        check(f"{t} 被拦（不是总监岗）", blocked(t, "AI产品总监") != "",
              blocked(t, "AI产品总监"))
    check("高级管理岗 方向已经停投（写进 dismissed）",
          "高级管理岗" in (goal.load()["confirmed"].get("dismissed") or []),
          str(goal.load()["confirmed"].get("dismissed")))


if __name__ == "__main__":
    sys.exit(main())
