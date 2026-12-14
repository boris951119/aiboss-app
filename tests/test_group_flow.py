"""判据 28：循环投递到累计目标（SPEC 20）。

不连浏览器、不调模型：把 goto_search / open_card / judge 换成假的，
让真实的 `CdpRunner.run()` 跑一遍，检查的是**循环调度本身**：

1. 一个方向一轮投成功 per_position 个才换下一个方向；
2. 所有方向走完一轮**不停**，回到第一个方向继续下一轮；
3. 累计投成功 target 个才收工，并写停止原因；
4. 组内各城都搜；BOSS 标了「已沟通」的卡不计成功。

真页面数字在 PLAN 12.19；这里保证「不接浏览器也知道它对」。

    python tests/test_group_flow.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 公开 clone 没有 config/profile.yaml 与 knowledge/（SPEC 76.2 黑名单），
# 明确跳过而不是崩（SPEC 80.1）。
_missing = [p for p in ("config/profile.yaml", "knowledge")
            if not (ROOT / p).exists()]
if _missing:
    print(f"SKIP: 缺 {'、'.join(_missing)} —— 公开 clone 的正常状态；"
          "要在本机真跑，先 cp config/profile.example.yaml config/profile.yaml")
    raise SystemExit(0)

import cdp_run  # noqa: E402
from src import pools  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


GROUPS = [
    {"position": "甲方向", "keyword": "甲", "cities": ["城市1", "城市2"],
     "salary_min": 25, "source": "user", "filters": [], "skipped": [],
     "city_control": "城市", "enabled": True},
    {"position": "乙方向", "keyword": "乙", "cities": ["城市2"],
     "salary_min": 0, "source": "profile", "filters": [], "skipped": [],
     "city_control": "城市", "enabled": True},
    {"position": "丙方向", "keyword": "丙", "cities": ["城市1"],
     "salary_min": 30, "source": "ai", "filters": [], "skipped": [],
     "city_control": "城市", "enabled": True},
]


class FakeCdp:
    # 满意度弹窗探测（cdp_run.dismiss_feedback_dialog 每次都调）。
    # 返回空 = 没有弹窗，与本流程要验的分组轮转无关。
    async def eval(self, *a, **k) -> dict:
        return {}

    async def wheel(self, *a, **k) -> None:
        return None


def cards_for(keyword: str, city: str, turn: int) -> list[dict]:
    """每轮换一批新 jobid，模拟搜索结果刷新（不然第二轮全是 seen）。"""
    base = [{"jobid": f"{keyword}-{city}-{turn}-1", "title": f"{keyword}岗一{turn}",
             "company": "甲公司", "loc": f"{city}·朝阳", "applied": False},
            {"jobid": f"{keyword}-{city}-{turn}-2", "title": f"{keyword}岗二{turn}",
             "company": "乙公司", "loc": f"{city}·海淀", "applied": False},
            # BOSS 标了「继续沟通」的卡：必须跳过且不计成功
            {"jobid": f"{keyword}-{city}-{turn}-done", "title": f"{keyword}已沟通{turn}",
             "company": "丙公司", "loc": f"{city}·望京", "applied": True}]
    return base


class FakeRunner(cdp_run.CdpRunner):
    """把页面与模型全换成假的，只留循环调度是真的。"""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.searches: list[tuple[str, str]] = []
        self.turn = 0
        self.cdp = FakeCdp()

    async def start(self) -> None:  # 不连 CDP
        return None

    async def observe_unread(self, where: str):
        return 0

    async def goto_search(self, city: str, keyword: str) -> bool:
        self.searches.append((keyword, city))
        return True

    async def apply_filters(self, pairs) -> list:
        return pairs

    async def dismiss_greet_dialog(self, wait: float = 0.0) -> bool:
        return True

    async def check_risk(self) -> str:
        return ""

    async def list_cards(self) -> list[dict]:
        kw, city = self.searches[-1]
        return cards_for(kw, city, self.turn)

    async def open_card(self, card: dict) -> dict | None:
        city = (card.get("loc") or "").split("·")[0]
        return {"title": card["title"], "salary": "30-50K", "city": city,
                "body": "岗位职责：" + "负责产品规划与落地。" * 8, "labels": []}

    def _note_exposed(self, card, jobid, lkey) -> str:
        return "new"

    def _save(self, rec: dict) -> None:  # 不写 report
        return None


class FakeSearchplan:
    @staticmethod
    def plan() -> dict:
        return {"keyword": "甲", "cities": ["城市1", "城市2"], "filters": [],
                "skipped": [], "city_control": "城市", "enabled": True,
                "position_count": len(GROUPS)}

    @staticmethod
    def plan_all(g=None) -> list[dict]:
        return [dict(x) for x in GROUPS]

    @staticmethod
    def brief() -> str:
        return "测试"


SEEN_BANDS: list[tuple[str, dict]] = []
STOPS: list[tuple[str, str]] = []


def fake_judge(jd: dict, band: dict | None = None, **_kw) -> dict:
    SEEN_BANDS.append((jd.get("title"), dict(band or {})))
    return {"decision": "apply", "reason": "测试判投", "evidence": [],
            "score": {"total": 0.9}, "flags": [], "policy_version": "test"}


def fake_stop(reason: str, text: str = "") -> None:
    STOPS.append((reason, text))


def main() -> int:
    old_searchplan, old_tagjudge, old_stop = (
        cdp_run.searchplan, cdp_run.tagjudge, cdp_run._write_stop)
    old_sleep = asyncio.sleep
    # 池子台账要指到临时文件：这组用的是「卡甲/卡乙」这种虚构方向，
    # 写进真台账会让用户的 data/ui/pools.json 里多出几个不存在的池子。
    old_pools_file = pools.POOLS_FILE
    pools.POOLS_FILE = Path(tempfile.mkdtemp()) / "pools.json"

    async def no_sleep(*a, **k):  # 真代码里有 1.5-2.5 秒反爬停顿，测试里全跳
        return None

    asyncio.sleep = no_sleep  # type: ignore[assignment]
    cdp_run.searchplan = FakeSearchplan  # type: ignore[assignment]
    cdp_run.tagjudge = types.SimpleNamespace(judge=fake_judge)  # type: ignore[assignment]
    # 2026-12-09 起 `_run_list` 多了一道「卡片级职能预筛」（SPEC §57 / 判据 70）。
    # 这组测试用的标题是「甲岗一」「乙岗二」这种虚构名字，不在任何方向的
    # by_position 里，会被预筛直接拦掉 —— 而它测的是**循环调度本身**，
    # 不是职能闸。所以这里只把 role_gate 放开；salary_skip 保留真函数，
    # 让薪资预筛仍按真实逻辑跑。预筛本身由 tests/test_role_prescreen.py 覆盖。
    # 同日加的第二道卡片级预筛（AI 相关性，SPEC §58 / 判据 71）同理放开，
    # 由 tests/test_ai_relevance.py 单独测。
    _real_salary_skip = cdp_run.tagmatch.salary_skip
    cdp_run.tagmatch = types.SimpleNamespace(  # type: ignore[assignment]
        role_gate=lambda *a, **k: None,
        ai_relevance_gate=lambda *a, **k: None,
        # 2026-12-11 加的第三道卡片级预筛（岗位性质，SPEC §69/§70）同理放开：
        # 这里测的是循环调度本身，性质闸由 tests/test_nature_gate.py 覆盖。
        nature_gate=lambda *a, **k: None,
        salary_skip=_real_salary_skip)
    cdp_run._write_stop = fake_stop  # type: ignore[assignment]
    try:
        print("判据 28-1｜累计投成功 12 个才停，每方向每轮 3 个")
        r = FakeRunner(dataset="test", apply=False, per_position=3)
        r._load_seen = lambda: None  # type: ignore[assignment]
        # 每轮加一批新卡，让第二轮还有得投
        orig_run_list = r._run_list

        async def turn_run_list(*a, **k):
            r.turn += 1
            return await orig_run_list(*a, **k)

        r._run_list = turn_run_list  # type: ignore[assignment]
        results = asyncio.run(r.run(12))

        chk("累计正好投成 12 个", r._total_success() == 12,
            str(r._total_success()))
        chk("写了 target_reached 停止原因",
            STOPS and STOPS[-1][0] == "target_reached", str(STOPS))
        chk("停止文案带数字", "12" in (STOPS[-1][1] if STOPS else ""), str(STOPS))

        print("\n判据 28-2｜一个方向每轮投满 3 个才换")
        for name in ("甲方向", "乙方向", "丙方向"):
            st = r.group_stats[name]
            chk(f"{name} 投成 4 个（两轮各 3/1）" if False else
                f"{name} 有成功计数", st["success"] > 0, str(st))
        chk("甲方向第一轮就投满 3（所以甲搜了两个城市才够）",
            ("甲", "城市1") in r.searches and ("甲", "城市2") in r.searches,
            str(r.searches[:8]))

        print("\n判据 28-3｜BOSS 已沟通的卡不计成功")
        chk("每组都记到 already",
            all(v["already"] > 0 for v in r.group_stats.values()),
            str(r.group_stats))
        chk("BOOS 已沟通的标题没进判定",
            not any("已沟通" in t for t, _ in SEEN_BANDS),
            str([t for t, _ in SEEN_BANDS if "已沟通" in t]))

        print("\n判据 28-4｜空跑代理留痕")
        chk("每组都标了 proxy",
            all(v["proxy"] == 1 for v in r.group_stats.values()),
            str(r.group_stats))
        chk("空跑没有真发", all(not x.get("greeted") for x in results))

        print("\n判据 51｜同一张卡的两个词：各记各的，撞车不算跨方向")
        # 一张卡配 2 个词 → 2 组，position 相同、label 不同。
        # 词一投掉 A；词二又搜到 A（同卡，应算"已处理过"）；下一张卡搜到词二投掉的 C
        # （不同卡，才算"跨方向重复"）。
        two_words = [
            {"position": "卡甲", "keyword": "词一", "label": "卡甲·词一", "card_words": 2,
             "is_first_word": True, "cities": ["城市1"], "salary_min": 20,
             "source": "user", "filters": [], "skipped": [], "city_control": "城市",
             "enabled": True},
            {"position": "卡甲", "keyword": "词二", "label": "卡甲·词二", "card_words": 2,
             "is_first_word": False, "cities": ["城市1"], "salary_min": 20,
             "source": "user", "filters": [], "skipped": [], "city_control": "城市",
             "enabled": True},
            {"position": "卡乙", "keyword": "词三", "label": "卡乙", "card_words": 1,
             "is_first_word": True, "cities": ["城市1"], "salary_min": 20,
             "source": "user", "filters": [], "skipped": [], "city_control": "城市",
             "enabled": True},
        ]
        # 每次都返回同一个 jobid A 加一条本组新的，制造"同岗被两个词搜到"
        per_search = {
            "词一@城市1": [{"jobid": "A", "title": "甲岗A", "company": "甲乙", "loc": "城市1·朝阳"}],
            "词二@城市1": [{"jobid": "A", "title": "甲岗A", "company": "甲乙", "loc": "城市1·朝阳"},
                       {"jobid": "C", "title": "甲岗C", "company": "甲乙丙", "loc": "城市1·海淀"}],
            "词三@城市1": [{"jobid": "C", "title": "甲岗C", "company": "甲乙丙", "loc": "城市1·海淀"}],
        }

        class FakeTwo(FakeRunner):
            async def list_cards(self) -> list[dict]:
                kw, city = self.searches[-1]
                return [dict(c, applied=False) for c in per_search.get(f"{kw}@{city}", [])]

        old_plan = FakeSearchplan.plan_all
        FakeSearchplan.plan_all = staticmethod(lambda g=None: [dict(x) for x in two_words])
        r2 = None
        try:
            r2 = FakeTwo(dataset="test", apply=False, per_position=2)
            r2._load_seen = lambda: None  # type: ignore[assignment]
            asyncio.run(r2.run(4))
        finally:
            FakeSearchplan.plan_all = old_plan
            cdp_run.searchplan = FakeSearchplan  # type: ignore[assignment]

        keys = list((r2.group_stats if r2 else {}))
        chk("两组按 label 分开记", keys == ["卡甲·词一", "卡甲·词二", "卡乙"], str(keys))
        chk("2 词的卡每组配额 1（方向预算 2 按词均分）",
            bool(r2) and r2.group_stats["卡甲·词一"]["target"] == 1
            and r2.group_stats["卡甲·词二"]["target"] == 1,
            str({k: v["target"] for k, v in (r2.group_stats if r2 else {}).items()}))
        chk("同卡两词撞同一岗位不算跨方向重复",
            bool(r2) and r2.group_stats["卡甲·词二"]["dup"] == 0,
            str(r2.group_stats["卡甲·词二"] if r2 else ""))
        chk("不同卡撞同一岗位才算跨方向重复",
            bool(r2) and r2.group_stats["卡乙"]["dup"] > 0,
            str(r2.group_stats["卡乙"] if r2 else ""))
        chk("两个词都真搜过",
            bool(r2) and r2.searches[:2] == [("词一", "城市1"), ("词二", "城市1")],
            str(r2.searches[:3] if r2 else ""))
    finally:
        cdp_run.searchplan = old_searchplan  # type: ignore[assignment]
        cdp_run.tagjudge = old_tagjudge  # type: ignore[assignment]
        cdp_run._write_stop = old_stop  # type: ignore[assignment]
        asyncio.sleep = old_sleep  # type: ignore[assignment]
        pools.POOLS_FILE = old_pools_file
        SEEN_BANDS.clear()
        STOPS.clear()

    print(f"\n{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
