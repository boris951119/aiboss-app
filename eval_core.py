"""标题词门禁的离线实验：标题里的词算不算硬门槛。

背景：`微信生态`「小智」「企业办公AI」三个岗位，人判该投，规则以「核心条件
不满足：<标题词>」判跳。这三个词是业务线 / 公司内部产品名，不是能力。
反例：「功率件」「车队」「具身智能」人判该跳，也确实该跳。

这里不猜语义，只比较几种口径的净账：
  A 现状（标题词一律硬闸）
  B 只有技术方向词才硬闸，其余降级为普通必备（进待沟通）
  C 标题词一律降级

用法：.venv/bin/python eval_core.py
"""
import json
import sys
from pathlib import Path

# 由本文件位置推导仓库根，不写死作者机器的绝对路径（SPEC 76.5）。
# 别人 clone 到任何目录都能跑；写死路径在别人机器上必定 ImportError。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from calib import decide  # noqa: E402
from src.tags import STACK_TOKENS  # noqa: E402

DUMP = "/tmp/calib_dump.json"

# 技术方向：这是「会不会」的问题，缺了就是真缺。
# 行业/业务线（微信生态、企业办公AI、金融、教育）不在此列——它们是「做过哪一行」，
# 对产品岗可迁移，不该当硬门槛。
TECH_DIRECTIONS = (
    "具身智能", "机器人", "自动驾驶", "大模型", "多模态", "语音", "视觉", "推荐",
    "搜索", "算法", "芯片", "半导体", "功率器件", "电池", "光伏", "储能",
    "量化", "风控", "Agent", "RAG", "前端", "后端", "客户端", "嵌入式",
)


def is_tech(core: str) -> bool:
    c = (core or "").lower()
    if not c:
        return False
    if any(t in core for t in TECH_DIRECTIONS):
        return True
    return any(t in c for t in STACK_TOKENS)


def _is_title_gate(x: dict, title: str) -> bool:
    return bool(x.get("gate")) and (x.get("quote") or "").strip() == (title or "").strip()


def demote(items: list[dict], title: str, mode: str) -> list[dict]:
    out = []
    for x in items:
        y = dict(x)
        if _is_title_gate(y, title):
            if mode == "C":
                y["gate"] = False
            elif mode == "B" and not is_tech(y.get("tag", "")):
                y["gate"] = False
        out.append(y)
    return out


def run(data: list[dict], mode: str) -> tuple[int, int, list[str]]:
    ok = tot = 0
    wrong: list[str] = []
    for c in data:
        if c["exp"] not in ("apply", "skip") or c.get("err"):
            continue
        tot += 1
        d = decide(demote(c["items"], c.get("title", ""), mode))
        if d["decision"] == c["exp"]:
            ok += 1
        else:
            kind = "漏" if c["exp"] == "apply" else "误"
            wrong.append(f"{kind}:{(c.get('title') or '')[:13]}")
    return ok, tot, wrong


def main() -> int:
    data = json.load(open(DUMP, encoding="utf-8"))
    print(f"{'口径':26s} 对/总   准确率   错例")
    for mode, name in [("A", "A 现状（标题词一律硬闸）"),
                       ("B", "B 仅技术方向词硬闸"),
                       ("C", "C 标题词一律降级")]:
        ok, tot, wrong = run(data, mode)
        print(f"{name:26s} {ok}/{tot}  {ok / tot * 100:5.1f}%   {'、'.join(wrong[:6])}")

    gates = []
    for c in data:
        if c.get("err"):
            continue
        for x in c["items"]:
            if _is_title_gate(x, c.get("title", "")):
                gates.append((c.get("title", "")[:22], x["tag"], c["exp"], x["hit"]))
    print(f"\n标题词门禁共 {len(gates)} 处：")
    for t, tag, exp, hit in gates:
        print(f"  {'✓命中' if hit else '✗阻挡'}  人={exp:5s}  {tag[:12]:14s} {t}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
