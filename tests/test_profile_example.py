"""判据 76/77：`cp profile.example.yaml` 之后，闸要真的生效（SPEC §60）。

修复前的实测（2026-12-10 08:44，把 example 直接喂给各闸）：

    domain_hit 崩了: AttributeError 'list' object has no attribute 'items'
    salary_skip -> None            （8-12K 在 20K 地板下本该被拦）
    role_gate    -> None × 6       （销售经理、Java开发 全放行）
    ai_relevance -> None × 3       （农产品产品经理 全放行）

本脚本把 example 当配置喂给四个闸，卡两件事：

  甲、结构对：不崩、不静默失效——该拦的拦、该放的放；
  乙、schema 对：example 与真实 profile 同构，且缺关键节在 `load()` 就报错。

运行：`.venv/bin/python tests/test_profile_example.py`
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import yaml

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


EX = yaml.safe_load((ROOT / "config/profile.example.yaml").read_text(encoding="utf-8"))
REAL = yaml.safe_load((ROOT / "config/profile.yaml").read_text(encoding="utf-8"))


def main() -> int:
    print("== 甲-1 赛道闸：不崩，且能判出主赛道 ==")
    jd_game = {"title": "数据分析师", "city": "上海", "salary": "20-30K",
               "body": "负责游戏业务的数据分析，游戏留存与付费分析，手游端游都要看"}
    try:
        name, n = tagmatch.domain_hit(jd_game, EX["domain_filter"])
        chk("domain_hit 不抛异常", True)
        chk("游戏赛道的 JD 被判成「游戏」", name == "游戏" and n >= 2, f"实际 {name}/{n}")
    except Exception as e:  # noqa: BLE001
        chk("domain_hit 不抛异常", False, f"{type(e).__name__}: {e}")
        chk("游戏赛道的 JD 被判成「游戏」", False, "上一条已崩")

    jd_data = {"title": "数据分析师", "city": "上海", "salary": "20-30K",
               "body": "搭建指标体系，做 AB 实验与归因分析"}
    name2, _ = tagmatch.domain_hit(jd_data, EX["domain_filter"])
    chk("干净的 JD 不命中任何排除方向", name2 == "", f"实际 {name2}")

    print("\n== 甲-2 薪资闸：enabled 生效，地板按城市 ==")
    low = tagmatch.salary_skip({"salary": "8-12K", "city": "上海",
                                "loc": "上海·浦东"}, EX["salary_band"])
    chk("8-12K 在上海 18K 地板下被拦", low is not None, "实际放行（说明 enabled 没读到）")
    ok_band = tagmatch.salary_skip({"salary": "20-30K", "city": "上海",
                                    "loc": "上海·浦东"}, EX["salary_band"])
    chk("20-30K 放行", ok_band is None, f"实际拦了：{ok_band}")
    high = tagmatch.salary_skip({"salary": "60-80K", "city": "上海",
                                 "loc": "上海·浦东"}, EX["salary_band"])
    chk("60-80K 天花板超出 cap_ratio 被拦", high is not None, "实际放行")

    print("\n== 甲-3 职能闸：白名单按方向，键名与 target_roles 对齐 ==")
    r = tagmatch.role_gate("销售经理", EX["role_filter"], position="数据分析师")
    chk("「销售经理」被拦", r is not None, "实际放行（domain_words 或 block_any 没生效）")
    r2 = tagmatch.role_gate("Java开发工程师", EX["role_filter"], position="数据分析师")
    chk("「Java开发工程师」被拦（本方向白名单不含它）", r2 is not None, "实际放行")
    r3 = tagmatch.role_gate("数据分析师（用户增长）", EX["role_filter"],
                            position="数据分析师")
    chk("「数据分析师（用户增长）」放行", r3 is None, f"实际拦了：{r3}")

    names = [str(x.get("name") or "") for x in (EX.get("target_roles") or [])]
    bp = (EX.get("role_filter") or {}).get("by_position") or {}
    chk("by_position 的键全部能在 target_roles 里找到",
        set(bp) <= set(names), f"对不上：{sorted(set(bp) - set(names))}")

    print("\n== 甲-4 赛道闸：同职能不同赛道要拦得住 ==")
    g = tagmatch.ai_relevance_gate(
        "产品经理（农产品）", "负责农产品品牌与市场调研、供应商对接、包装设计",
        EX["ai_relevance"], position="数据分析师")
    chk("「产品经理（农产品）」被拦", g is not None, "实际放行")
    g2 = tagmatch.ai_relevance_gate(
        "数据分析师", "搭建指标体系，做 AB 实验与归因分析",
        EX["ai_relevance"], position="数据分析师")
    chk("真数据分析岗放行", g2 is None, f"实际拦了：{g2}")

    print("\n== 乙-1 example 与真实配置同构 ==")
    ex_keys, real_keys = set(EX), set(REAL)
    # calibration 是运行时状态（profile_builder 写回时保留），不该出现在样例里
    diff = real_keys - ex_keys - {"calibration"}
    chk("真实配置的每一节 example 都有", not diff, f"缺：{sorted(diff)}")
    extra = ex_keys - real_keys - {"calibration"}
    chk("example 没有真实配置之外的节", not extra, f"多：{sorted(extra)}")

    print("\n== 乙-2 关键节是必填，闸开关不是 ==")
    req = config_loader.REQUIRED_FIELDS["profile.yaml"]
    for k in ("locations", "salary_band", "domain_filter"):
        chk(f"{k} 已列为必填", k in req)
    for k in ("role_filter", "ai_relevance"):
        chk(f"{k} 不被强制（不配 = 闸不启用）", k not in req)

    print("\n== 乙-3 缺关键节时启动就报错，而不是跑到一半崩 ==")
    td = Path(tempfile.mkdtemp(prefix="aiboss_profileex_"))
    old_dir = config_loader.CONFIG_DIR
    try:
        config_loader.CONFIG_DIR = td
        bad = {k: v for k, v in EX.items() if k != "locations"}
        (td / "profile.yaml").write_text(
            yaml.safe_dump(bad, allow_unicode=True), encoding="utf-8")
        try:
            config_loader.load("profile.yaml")
            chk("缺 locations 时抛 ConfigError", False, "没有抛")
        except config_loader.ConfigError as e:
            chk("缺 locations 时抛 ConfigError", "locations" in str(e), f"信息：{e}")

        (td / "profile.yaml").write_text(
            yaml.safe_dump(EX, allow_unicode=True), encoding="utf-8")
        try:
            config_loader.load("profile.yaml")
            chk("example 本身能通过 load() 校验", True)
        except config_loader.ConfigError as e:
            chk("example 本身能通过 load() 校验", False, f"{e}")
    finally:
        config_loader.CONFIG_DIR = old_dir

    print("\n== 乙-4 真实配置仍能通过新增的必填校验 ==")
    try:
        config_loader.profile()
        chk("真实 profile.yaml 读得动", True)
    except config_loader.ConfigError as e:
        chk("真实 profile.yaml 读得动", False, f"{e}")

    print("\n== 乙-5 写回画像不许把用户手配的节冲掉 ==")
    from src import profile_builder  # noqa: PLC0415

    td2 = Path(tempfile.mkdtemp(prefix="aiboss_pb_"))
    old_dir2 = config_loader.CONFIG_DIR
    keep = ("locations", "salary_band", "domain_filter",
            "role_filter", "ai_relevance", "pool_cooling")
    try:
        config_loader.CONFIG_DIR = td2
        (td2 / "profile.yaml").write_text(
            yaml.safe_dump(EX, allow_unicode=True), encoding="utf-8")
        before = {k: EX.get(k) for k in keep}
        new = profile_builder.apply({
            "target_roles": [{"name": "新方向", "weight": 0.9, "keywords": ["x"]}],
            "skill_tags": ["a"], "strengths": ["b"], "weaknesses": ["c"],
        })
        lost = [k for k in keep if new.get(k) != before[k]]
        chk("apply 后六个配置节原样保留", not lost, f"被冲掉：{lost}")
        chk("target_roles 换成了新的",
            (new.get("target_roles") or [{}])[0].get("name") == "新方向")
        on_disk = yaml.safe_load((td2 / "profile.yaml").read_text(encoding="utf-8"))
        chk("落盘文件里 role_filter 与写之前相等",
            on_disk.get("role_filter") == EX.get("role_filter"))
    except config_loader.ConfigError as e:
        chk("apply 不抛 ConfigError", False, f"{e}")
    finally:
        config_loader.CONFIG_DIR = old_dir2

    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
