#!/usr/bin/env python3
"""方向画像：从一堆真实 JD 里总结「这类岗位要什么样的人」，再给简历打分。

为什么需要
----------
逐条判定只能回答「这一个岗位投不投」。用户真正想知道的是另一层：
**这个方向整体适不适合我**。自己的判断是「架构师不太匹配」，但日志里
架构师的满足率是 75%、产品经理 80%，只差 5 个点——满足率证明不了这件事。

原因是分母不稳：JD 只抽出 3 条通用要求时，全过就是 100%，
和「能不能做架构师」没有关系（「AI技术架构师」就是这样被判成 3/3 必备全具备的）。

所以换一个刻度：**先看这个方向反复要什么，再看简历在这些反复要求上能对上多少**。
只看出现率 ≥30% 的能力桶（画像），单条 JD 抽得少就进不了画像，刷不出假高分。

用法
----
    .venv/bin/python portrait.py               # 全部真投记录
    .venv/bin/python portrait.py --min-jobs 5  # 少于 5 个岗位的方向标低置信

纯离线：只读已经落盘的 evidence，不调模型。
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import yaml

from src import tagmatch

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "data" / "visual" / "report"
CFG = ROOT / "config" / "abilities.yaml"
OUT = ROOT / "data" / "visual" / "portrait.json"
DOMAIN_CFG = tagmatch.config_loader.profile().get("domain_filter") or {}
domain_hit = tagmatch.domain_hit

# 画像门槛：某类能力在被判过的岗位里出现率 ≥ 这个值，才算这个方向的「必备能力」。
PORTRAIT_RATE = 0.3


def load_buckets() -> dict[str, list[str]]:
    data = yaml.safe_load(CFG.read_text(encoding="utf-8")) or {}
    return {k: [str(w).lower() for w in v] for k, v in (data.get("buckets") or {}).items()}


def bucket_of(text: str, buckets: dict[str, list[str]]) -> str:
    """一条要求归哪个桶：命中词数最多的；打平取配置里靠前的（dict 有序）。"""
    t = (text or "").lower()
    if not t:
        return ""
    best, best_n = "", 0
    for name, words in buckets.items():
        n = sum(1 for w in words if w in t)
        if n > best_n:
            best, best_n = name, n
    return best


def load_jobs() -> list[dict]:
    """真投记录，按 jobid 去重（同一岗位会写多条：空跑一次 + 真投一次）。

    只收「正常判过」的岗位：被薪资带、业务方向闸、抽取失败拦掉的不算——
    它们不是这个方向要什么人，是搜索词带出来的噪音（政府事务、园区招商、
    5-8K 的产品助理）。拿噪音算画像，等于用别人的岗位要求给自己的方向打分。
    """
    noise = ("薪资", "业务方向是", "未抽到任何要求", "JD 提取不完整")
    by: dict[str, dict] = {}
    for p in sorted(REPORT.glob("visual_*.jsonl")):
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("dry") or r.get("set") != "live":
                continue
            if not (r.get("evidence") or []):
                continue
            if str(r.get("reason") or "").startswith(noise):
                continue
            # 旧记录里还留着方向闸上线前投出去的跨行业岗（园区招商、政府事务）。
            # 它们挂在「AI产品经理」这个搜索词下面，但不是这类岗位要什么人，
            # 留在池子里会把画像拉歪。用同一套词表现场再判一次。
            if domain_hit({"title": r.get("title"), "body": r.get("body")}, DOMAIN_CFG)[0]:
                continue
            key = r.get("jobid") or f'{r.get("title")}|{r.get("company")}'
            old = by.get(key)
            if old is None or str(r.get("time", "")) >= str(old.get("time", "")):
                by[key] = r
    return list(by.values())


def direction_stats(jobs: list[dict], buckets: dict[str, list[str]]) -> dict:
    """一个方向的能力画像与覆盖率。"""
    n = len(jobs)
    appear: dict[str, int] = defaultdict(int)   # 有该类要求的岗位数
    met: dict[str, float] = defaultdict(float)  # 该类要求被满足的加权数
    for r in jobs:
        per_bucket: dict[str, list[bool]] = defaultdict(list)
        for e in r["evidence"]:
            b = bucket_of(f'{e.get("tag", "")} {e.get("requirement", "")}', buckets)
            if b:
                per_bucket[b].append(bool(e.get("met")))
        for b, flags in per_bucket.items():
            appear[b] += 1
            met[b] += sum(flags) / len(flags)

    portrait = []
    for b, c in appear.items():
        if c / n < PORTRAIT_RATE:
            continue
        portrait.append({"bucket": b, "jobs": c, "rate": c / n,
                         "covered": met[b] / c})

    # 方向分数：按「有多少岗位要它」加权。要得越普遍的桶，权重越大——
    # 这是它和「满足率」的区别：分母是画像里的要求，不是某条 JD 抽出来几条。
    wsum = sum(x["jobs"] for x in portrait)
    score = (sum(x["jobs"] * x["covered"] for x in portrait) / wsum) if wsum else 0.0
    gaps = sorted((x for x in portrait if x["covered"] < 0.6),
                  key=lambda x: x["jobs"] * (1 - x["covered"]), reverse=True)
    return {"jobs": n, "score": score, "portrait": portrait, "gaps": gaps}


def build(min_jobs: int = 10, line: float = 70.0) -> dict:
    """算一遍全部方向，返回 {方向: 统计}。命令行和复盘台都走这一个入口。

    复盘台每次打开页面调它一次：数据源是已落盘的判定明细，纯离线，
    所以页面上的分数永远是最新一轮投递的结果，不需要额外定时任务。
    """
    buckets = load_buckets()
    jobs = load_jobs()
    if not jobs:
        return {}
    by_dir: dict[str, list[dict]] = defaultdict(list)
    for r in jobs:
        by_dir[r.get("position") or "未标注"].append(r)

    out = {}
    for name, rs in sorted(by_dir.items(), key=lambda kv: -len(kv[1])):
        st = direction_stats(rs, buckets)
        st["low_conf"] = st["jobs"] < min_jobs
        st["score_pct"] = round(st["score"] * 100)
        # 样本不足的方向不给结论：6 个岗位算出来的 64% 和 53 个岗位算出来的 68%
        # 不是一回事，拿同一个分数线一刀切，等于用噪音停掉一个方向。
        if st["low_conf"]:
            st["verdict"] = "样本不足，只看分数"
        elif st["score_pct"] < line:
            st["verdict"] = "建议停投"
        else:
            st["verdict"] = "继续投"
        out[name] = st

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="方向画像与简历覆盖率")
    ap.add_argument("--min-jobs", type=int, default=10,
                    help="少于这个数的方向只报分数、不给停投结论")
    ap.add_argument("--line", type=float, default=70.0,
                    help="方向匹配度分数线（%%），低于它建议停投这个方向")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    out = build(min_jobs=args.min_jobs, line=args.line)
    if not out:
        print("没有可用的真投记录（需要带 evidence 的 live 记录）")
        return 1

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    jobs_n = sum(st["jobs"] for st in out.values())
    print(f"样本：{jobs_n} 个真投岗位，{len(out)} 个方向"
          f"（画像门槛：能力出现率 ≥{PORTRAIT_RATE:.0%}，分数线 {args.line:.0f}%）\n")
    for name, st in out.items():
        flag = "（样本少，参考）" if st["low_conf"] else ""
        print(f"### {name}  {st['jobs']} 个岗位  方向匹配度 {st['score']*100:.0f}%"
              f"  → {st['verdict']}{flag}")
        for x in st["portrait"]:
            bar = "█" * round(x["covered"] * 10) + "·" * (10 - round(x["covered"] * 10))
            print(f"    {x['bucket']:12s} 要的人 {x['rate']*100:3.0f}%  "
                  f"简历对上 {bar} {x['covered']*100:3.0f}%")
        if st["gaps"]:
            print("    缺口最大：" + "、".join(
                f"{g['bucket']}(对上{g['covered']*100:.0f}%)" for g in st["gaps"][:3]))
        print()
    print(f"明细已写 {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
