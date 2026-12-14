"""判据 24：执行层按 5 组排队（SPEC 17）。

纯函数测试：不连浏览器、不调模型。真页面干跑的数字在 PLAN 12.15。

必须成立的契约：
1. `--limit N` 是整轮总数，不是每组数：每组先分 ceil(N/组数)；
2. 这一组没用完的额度**顺延给下一组**，不回头重搜；
3. 无论怎么顺延，整轮投递数不超过 N；
4. 判定地板按**这张卡**算，卡上是多少就是多少（2026-12-10 起可低于城市地板，
   见 SPEC §62.1）；
5. 卡上没写薪资时按城市地板；没有城市表时退化成一个 min。

    python tests/test_schedule.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import schedule  # noqa: E402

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


def run_groups(total: int, n: int, used_list: list[int],
               per_group: int | None = None) -> tuple[int, list[int], list[int]]:
    """模拟一轮：返回（整轮实际投了多少、每组分到多少、每组的余额）。"""
    b = schedule.Budget(total, n, per_group)
    shares, carries = [], []
    for u in used_list:
        shares.append(b.share())
        carries.append(b.settle(u))
    return b.used, shares, carries


def main() -> int:
    print("判据 24-1｜额度先平均分，不是每组都给 N")
    chk("10 条分 5 组 = 每组 2", schedule.quota_of(10, 5) == 2)
    chk("10 条分 3 组 = 每组 4（向上取整）", schedule.quota_of(10, 3) == 4)
    chk("3 条分 5 组 = 每组 1，不许出 0", schedule.quota_of(3, 5) == 1)
    chk("没有组时把额度都留着", schedule.quota_of(10, 0) == 10)
    chk("手动指定优先", schedule.quota_of(10, 5, 3) == 3)
    chk("手动指定不许超过整轮上限", schedule.quota_of(2, 5, 3) == 2)

    print("\n判据 24-2｜没用完的顺延，且不回头")
    used, shares, carries = run_groups(10, 5, [2, 2, 2, 2, 2])
    chk("五组各投满", used == 10, f"used={used}")
    chk("第一组拿到配额 2", shares[0] == 2, str(shares))
    chk("投满就没有余量", carries == [0, 0, 0, 0, 0], str(carries))

    used, shares, carries = run_groups(10, 5, [0, 0, 0, 0, 0])
    chk("全组都没投出去时额度一直在顺延", shares == [2, 4, 6, 8, 10], str(shares))
    chk("顺延也不会超上限", used == 0 and all(c == s for c, s in zip(carries, shares)),
        f"shares={shares} carries={carries}")

    used, shares, carries = run_groups(10, 5, [2, 0, 3, 1, 4])
    chk("前一组没投出去的给下一组（第 2 组 2+2=4）", shares[:4] == [2, 2, 4, 3], str(shares))
    chk("后一组只补自己没投完的那部分", carries[:3] == [0, 2, 1], str(carries))
    chk("整轮不超过 10 条", used == 10, f"used={used}")

    used, shares, _ = run_groups(10, 5, [5, 5, 5, 5, 5])
    chk("每组超额也会被截到配额", used == 10, f"used={used}")
    chk("所以每组最多拿 2，不会第一组吃掉全部", shares == [2] * 5, str(shares))

    b = schedule.Budget(4, 2)
    b.share()
    b.settle(1)
    chk("剩余额度按实际用量算", b.remaining() == 3, str(b.remaining()))
    b.share()
    chk("余额顺延进下一组", b.given == 3, str(b.given))
    chk("settle 传入超额只记到分到的量", b.settle(99) == 0 and b.used == 4, f"used={b.used}")
    chk("没额度时 share 给 0", b.share() == 0, str(b.share()))

    # 判据 24-3「地板按这张卡算」随 SPEC §75 作废：四层优先级已删除，
    # 现在薪资范围只存在于岗位卡的 city_bands，解析见 tests/test_city_bands.py。
    print("\n判据 24-4｜一行的摘要够对账")
    groups = [{"position": "AI产品经理", "keyword": "AI产品经理",
               "cities": ["城市1", "城市2"],
               "city_bands": {"城市1": {"min": 20, "max": 45},
                              "城市2": {"min": 13, "max": 45}}},
              {"position": "AI讲师", "keyword": "AI讲师",
               "cities": ["城市2"], "city_bands": {"城市2": {}}}]
    s = schedule.brief(groups, schedule.Budget(10, 2))
    chk("写出组数", "2 组" in s, s)
    chk("每组都列出来", "AI产品经理" in s and "AI讲师" in s, s)
    chk("写了每组先分多少", "每组先分" in s, s)
    chk("空的给兜底话", schedule.brief([]) != "", schedule.brief([]))
    chk("范围写进摘要（城市2 13-45K）", "城市2 13-45K" in s, s)
    chk("未设写成「未设」而不是 0K", "城市2 未设" in s, s)

    print(f"\n{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
