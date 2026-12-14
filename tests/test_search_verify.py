"""判据 67：搜索生效 = URL query 精确相等，飞轮不许基于假成功写回（SPEC 54）。

这一刀的现场（2026-12-09 15:12）值得记住：

    15:11:09 搜索就绪：关键词=产品经理 | 134 张卡 | ...?query=AI产品经理
    15:12:09 搜索就绪：关键词=产品经理 | 134 张卡 | ...?query=AI产品经理

日志自己把矛盾写出来了。旧代码用 `keyword not in url` 核对，
而「产品经理」正好是「AI产品经理」的子串 → 假成功 → 拿上一批卡给新词打分
→ 两个方向写出完全相同的 101/130 → 写回 confirmed。

测试分四层：
1. `_query_of` / `_search_ok`：参数解析与全等语义；
2. 指纹闸：换了词但列表没刷新要判失败，同一个词重复搜不算错；
3. 回放现场：把 15:11:09 那次的真实输入喂进去，必须返回 False；
4. 连锁：一个方向全失败 → 不进 picked → confirmed 不动。

运行：`.venv/bin/python tests/test_search_verify.py`
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402
from src import autotune, goal, keywords  # noqa: E402

FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


# ---------------------------------------------------------------- 假 CDP
def card(i: int, jobid: bool = True) -> dict:
    return {"i": i, "jobid": f"j{i}" if jobid else "",
            "title": f"AI产品经理{i}", "salary": "20-30K",
            "company": f"公司{i}", "loc": "城市1", "applied": False,
            "x": 700, "y": 400}


class fake_page:
    """把 goto_search 要读的四样东西都答上：城市控件、搜索框、搜索按钮、URL。

    匹配特征串必须用 JS 常量里真实的选择器（`.city-label` / `.search-input-box` /
    `a.search-btn`），不能用中文关键词——JS 里到处是中文注释，会误命中。
    """

    def __init__(self, url: str, cards: list[dict], city: str = "城市1"):
        self._url = url
        self.cards = cards
        self.city = city
        self.value = ""
        self.scripts: list[str] = []

    async def eval(self, js: str):
        self.scripts.append(js)
        if "city-label" in js:
            return {"x": 300, "y": 60, "cur": self.city}
        if "search-input-box" in js:
            if "placeholder" in js:          # JS_SEARCH_INPUT 要坐标
                return {"x": 400, "y": 60, "val": self.value, "ph": ""}
            return self.value                 # 读 i.value（输入后核对）
        if "search-btn" in js:
            return {"x": 520, "y": 60, "text": "搜索"}
        if "location.href" in js:
            return self._url
        if "city-select-dialog" in js:
            return {"x": 310, "y": 200}
        return {}

    async def click(self, *a, **k):
        return None

    async def human_move(self, *a, **k):
        return None

    async def send(self, method, params):
        if method == "Input.insertText":
            self.value = params.get("text", "")


def run_goto(keyword: str, url: str, cards: list[dict], last: dict | None = None,
             city: str = "城市1"):
    """同步跑一次 goto_search，返回 (ok, runner)。

    注意：下面用 `cdp_run.asyncio.sleep = nosleep` 把等待抹成 0，那是**全局**改动
    （`cdp_run.asyncio` 就是 asyncio 模块本身）。所以假实现不能用
    `asyncio.sleep(0, result=...)` 来造返回值——它会被一起换掉、返回 None。
    """
    r = cdp_run.CdpRunner(dataset="test")
    r.cdp = fake_page(url, cards, city)

    async def _cards():
        return cards

    async def _no_dialog():
        return False

    async def _no_popup():
        return None

    r.list_cards = _cards
    r.dismiss_feedback_dialog = _no_dialog
    r._close_popup = _no_popup
    r._last_search = dict(last or {})

    async def go():
        return await r.goto_search(city, keyword)

    real_sleep = asyncio.sleep
    orig = cdp_run.asyncio.sleep

    async def nosleep(_t=0, *a, **k):
        await real_sleep(0)

    cdp_run.asyncio.sleep = nosleep
    try:
        return asyncio.run(go()), r
    finally:
        cdp_run.asyncio.sleep = orig


def _eval_with_cur(orig, city):
    async def ev(js: str):
        if "JS_CITY" in js or "city" in js.lower() and "cur" in js:
            return {"cur": city, "x": 300, "y": 60}
        return await orig(js)
    return ev


# ---------------------------------------------------------------- 1. URL 解析
def t_query_of() -> None:
    print("\n判据 67-1｜`_query_of` 从 URL 里取 query，且已解码")
    q = cdp_run._query_of
    check("明文中文", q("https://www.zhipin.com/web/geek/jobs?city=101010100&query=AI产品经理")
          == "AI产品经理", q("https://x?query=AI产品经理"))
    check("百分号编码", q("https://www.zhipin.com/web/geek/jobs?query=%E4%BA%A7%E5%93%81%E7%BB%8F%E7%90%86")
          == "产品经理", q("https://x?query=%E4%BA%A7"))
    check("没有 query 参数 → 空串", q("https://www.zhipin.com/web/geek/jobs?city=101010100") == "")
    check("空 URL → 空串", q("") == "")
    check("其它参数不影响",
          q("https://x/a?jobType=1901&query=FDE&degree=203") == "FDE")


def t_search_ok() -> None:
    print("\n判据 67-2｜`_search_ok`：全等才通过，子串一律不许")
    ok = cdp_run._search_ok
    # 现场那条
    check("「产品经理」在 query=AI产品经理 里 → False（旧代码这里是 True）",
          ok("产品经理", "https://www.zhipin.com/web/geek/jobs?city=101010100&query=AI产品经理") is False)
    check("同一个词 → True",
          ok("AI产品经理", "https://www.zhipin.com/web/geek/jobs?city=101010100&query=AI产品经理") is True)
    check("带别的参数 → 仍 True",
          ok("AI产品经理", "https://x?city=101010100&query=AI产品经理&jobType=1901") is True)
    check("「AI产品经理」在 query=产品经理 里 → False",
          ok("AI产品经理", "https://x?query=产品经理") is False)
    check("「AI解决方案专家」没搜成 → False",
          ok("AI解决方案专家", "https://x?query=AI产品经理") is False)
    check("空关键词 → True（不搜就不必核对）", ok("", "https://x?query=任何") is True)
    check("URL 里没 query → False", ok("产品经理", "https://x?city=101010100") is False)
    check("编码形式也能对上",
          ok("产品经理", "https://x?query=%E4%BA%A7%E5%93%81%E7%BB%8F%E7%90%86") is True)


def t_card_key() -> None:
    print("\n判据 67-3｜去重键与判据 66 同一把尺")
    ck = cdp_run._card_key
    check("有 jobid 用 jobid", ck({"jobid": "abc", "title": "x", "company": "y"}) == "abc")
    a = ck({"jobid": "", "title": "AI产品经理", "company": "某公司"})
    b = ck({"jobid": "", "title": "AI 产品经理", "company": "某公司"})
    check("无 jobid 用「公司+岗位」且归一化", a == b and a.startswith("L:"), f"{a} vs {b}")


# ---------------------------------------------------------------- 2. 指纹闸
def t_fingerprint(applied: list) -> None:
    print("\n判据 67-4｜换了词但列表没刷新 → 判失败")
    cards = [card(i) for i in range(20)]
    prev = {"keyword": "AI产品经理", "ids": {cdp_run._card_key(c) for c in cards}}
    same = json.loads(json.dumps(cards))

    ok, r = run_goto("产品经理", "https://x?city=101010100&query=产品经理", same,
                     last=prev)
    check("URL 对了但卡片完全相同 → False", ok is False, str(ok))
    applied.append(("指纹闸拦住同一批卡", ok is False))

    other = [card(i) for i in range(20, 40)]
    ok2, _ = run_goto("产品经理", "https://x?city=101010100&query=产品经理", other,
                      last=prev)
    check("换了词且卡片不同 → True", ok2 is True, str(ok2))

    ok3, _ = run_goto("AI产品经理", "https://x?city=101010100&query=AI产品经理", same,
                      last=prev)
    check("同一个词重复搜、结果一样 → True（不算错）", ok3 is True, str(ok3))

    ok4, r4 = run_goto("产品经理", "https://x?city=101010100&query=产品经理", other,
                       last={})
    check("没有上一次记录 → True", ok4 is True, str(ok4))
    check("成功后会记下指纹", (r4._last_search or {}).get("keyword") == "产品经理",
          str(r4._last_search.get("keyword")))


# ---------------------------------------------------------------- 3. 回放现场
def t_replay() -> None:
    print("\n判据 67-5｜回放 15:11:09 那次的真实输入")
    # 真实：日志说 keyword=产品经理，URL 是 query=AI产品经理，134 张卡
    ok, _ = run_goto("产品经理", "https://www.zhipin.com/web/geek/jobs?city=101010100&query=AI产品经理",
                     [card(i) for i in range(134)])
    check("URL 校验当场拦住（不再等到打分）", ok is False, str(ok))

    # 真实失败的那两次也要仍然失败
    ok2, _ = run_goto("产品经理", "https://www.zhipin.com/web/geek/jobs?city=101030100&query=AI产品经理",
                      [card(i) for i in range(134)])
    check("城市2那条同样失败", ok2 is False, str(ok2))

    ok3, _ = run_goto("AI产品经理",
                      "https://www.zhipin.com/web/geek/jobs?city=101010100&query=AI产品经理",
                      [card(i) for i in range(134)])
    check("真搜成的那条仍然通过", ok3 is True, str(ok3))


# ---------------------------------------------------------------- 4. 连锁
def t_chain() -> None:
    print("\n判据 67-6｜一个方向全失败 → 不进 picked → confirmed 不动")
    rows = [
        {"position": "AI产品经理", "word": "AI产品经理", "why": "对照组",
         "cities": [{"city": "城市1", "ok": True,
                     "stats": {"n": 20, "ok": 12, "parsed": 18, "p50_high": 30.0},
                     "cards": [card(i) for i in range(18)]}], "failed": 0},
        # 这个词两个城市都没搜成 —— stats 全 None，正是修好之后的样子
        {"position": "AI解决方案专家", "word": "产品经理", "why": "飞轮候选",
         "cities": [{"city": "城市1", "ok": False, "stats": None},
                    {"city": "城市2", "ok": False, "stats": None}], "failed": 2},
    ]
    picked = keywords.pick(rows, role_filter=None)
    check("失败的方向不在 picked 里", "AI解决方案专家" not in picked, str(list(picked)))
    check("成功的方向仍在 picked 里", "AI产品经理" in picked, str(list(picked)))
    check("failed 计数能汇总出来",
          sum(int(r.get("failed") or 0) for r in rows) == 2)

    # apply_to_card 拿到空 picked（模拟全失败）不许动 confirmed
    before = json.dumps(goal.load().get("confirmed") or {}, ensure_ascii=False)
    res = autotune.apply_to_card({})
    after = json.dumps(goal.load().get("confirmed") or {}, ensure_ascii=False)
    check("空 picked → changed 为空", (res.get("changed") or []) == [], str(res)[:80])
    check("confirmed 一个字节都没动", before == after)


def main() -> int:
    logging.disable(logging.CRITICAL)
    applied: list = []
    print("判据 67｜搜索生效 = URL query 精确相等（SPEC 54）")
    t_query_of()
    t_search_ok()
    t_card_key()
    t_fingerprint(applied)
    t_replay()
    t_chain()
    print(f"\n{'全部通过' if not FAIL else f'失败 {FAIL} 条'}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
