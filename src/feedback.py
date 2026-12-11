"""feedback 模块 —— 真投记录的回流打分（SPEC §63）。

只做一件事：把用户在页面上给投递记录打的分，追加写进
`data/visual/report/feedback/live.jsonl`，并能按 `key` 读回最新一条。

**不写 applications.db**（该库从未存在，见 SPEC §2.5 的声明）。
**不动 79 条历史标注集**（round1..5 / recheck / ungrouped 是离线抽样，
与 live 分开，见 SPEC §63.6）。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FB_DIR = ROOT / "data" / "visual" / "report" / "feedback"
LIVE = FB_DIR / "live.jsonl"

SET_NAME = "live"


def item_id(rec: dict) -> str:
    """与 review/server.py:169、regression.py:25 同口径。

    `time` 用的是**投递记录**的 time，不是打分时间——否则历史 79 条对不上。
    """
    raw = f"{rec.get('time', '')}|{rec.get('title', '')}|{rec.get('company', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def record_key(rec: dict) -> str:
    """与 web/server.py:_records() 的去重键一致。"""
    return str(rec.get("jobid") or f"{rec.get('title') or ''}|{rec.get('company') or ''}")


def verdict_of(score: int) -> str:
    """与 SPEC §63.2 的映射一致：4-5 fit / 3 border / 1-2 unfit。"""
    if score >= 4:
        return "fit"
    if score == 3:
        return "border"
    return "unfit"


class RateError(ValueError):
    """打分不合规（给接口层转 400 用）。"""


def build(rec: dict, score: int, note: str = "") -> dict:
    """把一条投递记录 + 分数拼成要落盘的一行。校验失败抛 RateError。"""
    try:
        score = int(score)
    except (TypeError, ValueError):
        raise RateError("score 必须是 1-5 的整数") from None
    if score < 1 or score > 5:
        raise RateError("score 必须是 1-5 的整数")
    note = str(note or "").strip()
    if score <= 2 and not note:
        # SPEC §3.7b / §63.2：1-2 分必须说清为什么不好
        raise RateError("1-2 分必须填写原因")

    return {
        "id": item_id(rec),
        "jobid": rec.get("jobid") or "",
        "key": record_key(rec),
        "set": SET_NAME,
        "score": score,
        "verdict": verdict_of(score),
        "note": note,
        "title": rec.get("title") or "",
        "company": rec.get("company") or "",
        "decision": rec.get("decision") or "",
        "position": rec.get("position") or "",
        "policy_version": rec.get("policy_version") or "",
        "ts": datetime.now().isoformat(timespec="seconds"),
    }


def add(rec: dict, score: int, note: str = "") -> dict:
    """追加写一行。返回写入的记录本身。"""
    row = build(rec, score, note)
    FB_DIR.mkdir(parents=True, exist_ok=True)
    with open(LIVE, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def load() -> list[dict]:
    """读全部 live 记录，坏行跳过。"""
    if not LIVE.exists():
        return []
    out: list[dict] = []
    for line in LIVE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def latest() -> dict[str, dict]:
    """key -> 最新一条（按 ts）。同一张卡重复打分时以最后一次为准。"""
    best: dict[str, dict] = {}
    for r in load():
        k = r.get("key") or r.get("id") or ""
        if not k:
            continue
        old = best.get(k)
        if old is None or str(r.get("ts") or "") >= str(old.get("ts") or ""):
            best[k] = r
    return best
