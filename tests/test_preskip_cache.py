"""判据 130：同一张卡在同一份设置下只判一次，之后静默（SPEC 78）。

为什么要有这条：卡片循环的六道跳过全排在「写 seen」之前（`cdp_run.py:2319`），
被预筛挡下的卡不写 seen，于是**每滚一屏、整屏重走一遍全链、重打一遍日志**。
2026-12-11 那轮实测：8050 行跳过日志只对应 355 + 166 个不同岗位，
薪资 20.0x、职能 14.7x、存量 13.7x —— 占该轮 8245 行的 97.6%。

这组测试量三件事：

  1. 同卡重复 → 预筛计数只加一次，重复记进 `skip_repeat`，遍历照旧记进 `scan`
  2. 设置一变（薪资档位改了）→ 缓存整体作废，被判死的卡重新过闸
  3. 被预筛跳过的卡**不进 seen** —— 否则用户调高薪资后那些卡会被永久当成
     「投过」，再也捞不回来（SPEC 78.4 最后一条）

运行：`.venv/bin/python tests/test_preskip_cache.py`
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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

FAIL = 0


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def card(i: int) -> dict:
    """低于「城市甲」20K 底线的卡：一定被卡片级薪资预筛拦掉，不进判定。"""
    return {"i": 0, "jobid": f"j{i}", "title": f"AI产品经理{i}",
            "salary": "5-8K", "company": f"公司{i}",
            "loc": "城市甲·某区", "applied": False, "x": 700, "y": 400}


class fake_cdp:
    """一直返回同一屏卡；滚动时可选回调，用来模拟「跑一半改了设置」。"""

    def __init__(self, screen: list[dict], on_wheel=None):
        self.screen = screen
        self.on_wheel = on_wheel
        self.reads = 0
        self.wheels = 0

    @property
    def url(self):
        async def _u():
            return "https://www.zhipin.com/web/geek/jobs?query=test"
        return _u()

    async def eval(self, js: str):
        if "job-card-box" in js:
            self.reads += 1
            return self.screen
        return {}

    async def wheel(self, dy: int, x: float = 800, y: float = 420) -> None:
        self.wheels += 1
        if self.on_wheel:
            self.on_wheel(self.wheels)

    async def human_move(self, x: float, y: float) -> None:
        return None


GROUP = {"position": "AI产品经理", "cities": ["城市甲"], "label": "AI产品经理",
         "city_bands": {"城市甲": {"min": 20}}}


async def run(fake: fake_cdp, group: dict | None = None,
              target: int = 10, seed_seen: set[str] | None = None,
              ) -> tuple[dict, "cdp_run.CdpRunner"]:
    real_sleep = asyncio.sleep

    async def nosleep(_t=0, *a, **k):
        await real_sleep(0)

    cdp_run.asyncio.sleep = nosleep
    try:
        r = cdp_run.CdpRunner(apply=False)
        r.cdp = fake
        # 报告目录必须隔离（SPEC §59.5）：否则假记录会写进 data/visual/report/
        r.report_dir = Path(tempfile.mkdtemp(prefix="aiboss_preskip_"))
        r._note_exposed = lambda *a, **k: None
        if seed_seen:
            r.seen.update(seed_seen)
        await r._run_list(target=target, total=50, group=dict(group or GROUP),
                          proxy=True)
        return dict(r._gs("AI产品经理")), r
    finally:
        cdp_run.asyncio.sleep = real_sleep


def main() -> int:
    logging.disable(logging.CRITICAL)

    def go(*a, **k):
        return asyncio.run(run(*a, **k))

    # 断言用「实际读了几次列表」而不是写死 25：滚动上限是 24，首读加滚动
    # 一共几次由实现决定，写死数字会让这条测试变成脆断言。
    N_CARDS = 10

    print("== 同卡重复：判一次、静默其余，遍历数照旧 ==")
    fake1 = fake_cdp([card(i) for i in range(N_CARDS)])
    st, r = go(fake1)
    reads = fake1.reads
    chk(f"list_cards 读了 {reads} 次（首读 + 滚动）", reads >= 2, str(reads))
    chk(f"scan == 卡数 × 读取次数 = {N_CARDS * reads}（遍历次数，含重复）",
        st.get("scan") == N_CARDS * reads, str(st.get("scan")))
    chk(f"salary_prescreen == {N_CARDS}（只数不同岗位）",
        st.get("salary_prescreen") == N_CARDS, str(st.get("salary_prescreen")))
    chk(f"skip_repeat == {N_CARDS * (reads - 1)}（其余全静默）",
        st.get("skip_repeat") == N_CARDS * (reads - 1), str(st.get("skip_repeat")))
    chk("一张都没进判定", st.get("judged", 0) == 0, str(st.get("judged")))
    chk("预筛跳过的卡不写 seen（调高薪资后还能捞回来）",
        all(f"j{i}" not in r.seen for i in range(N_CARDS)),
        f"seen={sorted(r.seen)[:3]}")
    chk("缓存里记的类别是「薪资」",
        r._skip_cache.get("j0", ("", ""))[1] == "薪资", str(r._skip_cache.get("j0")))

    print("\n== 设置变了：缓存作废，判死的卡重新过闸 ==")
    # `_run_list` 拿的是 `dict(group)` 浅拷贝 —— 内层 `city_bands` 仍是同一个
    # 对象，所以在滚动回调里改它，runner 手里那份也跟着变（真实场景是页面上
    # 点了保存，下一屏读到的就是新档位）。
    g2 = {"position": "AI产品经理", "cities": ["城市甲"], "label": "AI产品经理",
          "city_bands": {"城市甲": {"min": 20}}}

    def tighten(n: int) -> None:
        if n == 1:
            g2["city_bands"]["城市甲"]["min"] = 30

    fake2 = fake_cdp([card(i) for i in range(N_CARDS)], on_wheel=tighten)
    st2, r2 = go(fake2, group=g2)
    chk("签名变化后重判一次：salary_prescreen == 2 × 卡数",
        st2.get("salary_prescreen") == 2 * N_CARDS, str(st2.get("salary_prescreen")))
    chk("遍历总数不变", st2.get("scan") == N_CARDS * fake2.reads, str(st2.get("scan")))
    chk("静默数相应少了一轮（重判那一轮的卡没被静默）",
        st2.get("skip_repeat") == N_CARDS * (fake2.reads - 2),
        f"静默 {st2.get('skip_repeat')}，读取 {fake2.reads} 次")
    chk("缓存条目用的是新签名",
        r2._skip_cache.get("j0", ("", ""))[0] == r2._skip_sig,
        f"{r2._skip_cache.get('j0')} vs {r2._skip_sig}")

    print("\n== 存量卡也进缓存（seen 只增不减，判死不会复活） ==")
    real = (cdp_run.tagmatch.salary_skip, cdp_run.tagmatch.role_gate,
            cdp_run.tagmatch.ai_relevance_gate, cdp_run.tagmatch.nature_gate)
    cdp_run.tagmatch.salary_skip = lambda *a, **k: None       # type: ignore[assignment]
    cdp_run.tagmatch.role_gate = lambda *a, **k: None         # type: ignore[assignment]
    cdp_run.tagmatch.ai_relevance_gate = lambda *a, **k: None  # type: ignore[assignment]
    cdp_run.tagmatch.nature_gate = lambda *a, **k: None       # type: ignore[assignment]
    try:
        fake3 = fake_cdp([card(i) for i in range(N_CARDS)])
        st3, r3 = go(fake3, target=10, group=dict(GROUP),
                     seed_seen={f"j{i}" for i in range(N_CARDS)})
        chk("gates 全放行但卡在 seen 里 → 判为存量",
            r3._skip_cache.get("j0", ("", ""))[1] == "存量",
            str(r3._skip_cache.get("j0")))
        chk("存量也只记一次，其余静默",
            st3.get("skip_repeat") == N_CARDS * (fake3.reads - 1),
            f"静默 {st3.get('skip_repeat')}，读取 {fake3.reads} 次")
    finally:
        (cdp_run.tagmatch.salary_skip, cdp_run.tagmatch.role_gate,
         cdp_run.tagmatch.ai_relevance_gate,
         cdp_run.tagmatch.nature_gate) = real

    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
