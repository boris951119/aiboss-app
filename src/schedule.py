"""5 组怎么排队：额度怎么分、余量怎么顺延、每组判定按谁的地板。

这一层只有两件事，都是纯函数，不碰浏览器、不读文件：

**一、额度**

`--limit N` 是整轮的总数，不是每组的数。5 个方向 × 2 个城市 = 10 次搜索，
如果每组都给 N，实际会投出 5N 条，把账号一天的额度一次性烧光。
所以每组先分 `ceil(N / 组数)` 条，**多出来的额度顺着往后带，不回头**：

- 第 1 组搜不出东西（方向没岗位），它的额度给第 2 组；
- 第 1 组投满了配额，就不带余量，第 2 组还是自己那份额度；
- 顺序是卡上的顺序（`user > profile > ai`），不是随机。

**不回头**是有意的：回头意味着同一组要重新搜一遍（每组 5-8 秒，
外加一次页面切换），而那一组刚才已经证明「列表里没有可投的了」。
宁可这一轮少投两条，也不要在同一个词上反复动页面。

**二、地板**

每张卡自己带 `salary_min`（SPEC 15.4）。判定层必须按**这张卡**的地板算，
不能拿目标卡全局那套 `city_floors` 一把尺子量五个方向——
「AI产品负责人 20K、AI产品经理 15K」正是 5 张卡存在的理由。

但卡上的数**只能抬高，不能压低**城市地板：卡上写 15K、城市是城市1（地板 20K），
按 20K 算。否则一张按城市2填的卡会在城市1把 15K 的岗位放进来，
而用户以为自己在城市1的底线是 20K。
"""
from __future__ import annotations


def quota_of(limit: int, n: int, per_group: int | None = None) -> int:
    """每组先拿多少条。`per_group` 是手动覆盖（调试/特殊轮次用）。"""
    limit = max(0, int(limit or 0))
    n = max(0, int(n or 0))
    if per_group and int(per_group) > 0:
        return min(limit, int(per_group)) if limit else int(per_group)
    if n <= 0:
        return limit
    return max(1, -(-limit // n))  # ceil


class Budget:
    """一组一份额度，没用完的顺延给下一组。

    用法固定成三步，避免调用方自己算：

        b = Budget(limit, groups)
        for g in groups:
            share = b.share()        # 本组最多投几条
            used  = await run_group(g, share)
            b.settle(used)
    """

    def __init__(self, total: int, n: int, per_group: int | None = None):
        self.total = max(0, int(total or 0))
        self.n = max(0, int(n or 0))
        self.quota = quota_of(self.total, self.n, per_group)
        self.per_group = per_group
        self.carry = 0        # 上一组没花完、带过来的
        self.used = 0         # 整轮已投
        self.idx = 0
        self._given = 0

    def share(self) -> int:
        """本组能用多少：本组配额 + 顺延来的，且不超过整轮剩余。"""
        left = self.total - self.used
        self._given = max(0, min(left, self.quota + self.carry))
        return self._given

    def settle(self, used: int) -> int:
        """收账。返回本组真正的余额（顺延给下一组）。

        截到「本组分到的」而不是「传进来多少」：调用方多算了几条时，宁可少记，
        也不能让整轮超上限——真投出去的条数以调用方为准，这里只负责账不崩。
        """
        used = max(0, min(int(used or 0), self._given))
        self.used += used
        self.carry = max(0, self._given - used)
        self.idx += 1
        return self.carry

    def remaining(self) -> int:
        return max(0, self.total - self.used)

    @property
    def given(self) -> int:
        return self._given


# 2026-12-11（SPEC §75）：`resolve_floors` 已删除。
# 它的四层优先级（卡 city_salary_min > 卡 salary_min > 目标卡城市表 > profile）
# 是「同一个数能在两个地方设、高的赢、赢了还不说」的根。现在薪资范围只存在于
# 岗位卡的 `city_bands`（{城市: {min, max}}），由 `goal.bands_of()` 直接产出
# 判定层要的形状；回归路径读 profile.yaml 的 salary_band，不经这里。




def brief(groups: list[dict], budget: Budget | None = None) -> str:
    """一行摘要：这轮跑几组、每组几次搜索、每组先分多少条。

    薪资范围写成「城市2 13-45K」（SPEC §75）；未设时写「城市2 未设」，
    不写一个假的「0K 起」——那会让人以为 0K 是个设定值。
    """
    if not groups:
        return "（没有可用的搜索方向）"
    parts = [f"本轮执行 {len(groups)} 组"]
    for i, g in enumerate(groups, 1):
        cities = "→".join(g.get("cities") or []) or "当前"
        bands = g.get("city_bands") or {}
        bits = []
        for c in (g.get("cities") or []):
            b = bands.get(c) or {}
            lo, hi = b.get("min"), b.get("max")
            if lo and hi:
                bits.append(f"{c} {lo:g}-{hi:g}K")
            elif lo:
                bits.append(f"{c} {lo:g}K 起")
            elif hi:
                bits.append(f"{c} ≤{hi:g}K")
            else:
                bits.append(f"{c} 未设")
        tail = " " + "、".join(bits) if bits else ""
        parts.append(f"{i}.{g.get('keyword') or g.get('position')}（{cities}{tail}）")
    if budget is not None:
        parts.append(f"每组先分 {budget.quota} 条，上限 {budget.total} 条")
    return "；".join(parts)
