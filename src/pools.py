"""池子台账：「城市 × 关键词」这个组合，什么时候捞过、捞到什么、还能不能再捞。

为什么要有它（2026-12-08 用户拍板）：

> 岗位是不断会刷新的，所以不能用之前的数据判定未来的事情。如果一个池子干了，
> 那未来三天以内我们就不要再捞了，所以我们要打上时间标签。

这句话纠正了一个错的用法：**「这一轮没捞到新的」只说明此刻池子干了，不能推断未来。**
反过来，「刚捞干的池子立刻再捞」一定白翻——dry2 那轮实测：曝光 167 张里 135 张
是本地记录投过的，重复率 80.8%，每找到 1 个新岗位要翻 5.22 张卡。

所以这里只做三件事，全部带时间戳：
  1. 每跑完一个「城市 × 关键词」，记下本轮曝光了几张、其中几张是新岗位；
  2. 连续 `dry_streak_to_cool` 轮新增率低于 `new_ratio_floor` → 记一条冷却，
     到期前不再捞这个池子；
  3. 冷却到期后照常捞，捞到新岗位就把 dry_streak 清零、冷却作废。

三个数都可配（`config/profile.yaml` 的 `pool_cooling`），代码里不写死——
「三天」是用户的判断，不是常量。

**一个刻意的保守**：默认要连续 2 轮才冷却（`dry_streak_to_cool: 2`）。
只跑过一轮的池子样本太少，一轮没捞到就判死，会把「正好今天没刷新」
当成「这个池子空了」。这个保守是写在默认值里的，不是代码里的硬条件。
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .logger import get_logger

log = get_logger(__name__)

ROOT = Path(__file__).resolve().parent.parent
POOLS_FILE = ROOT / "data" / "ui" / "pools.json"
REPORT_DIR = ROOT / "data" / "visual" / "report"

# 默认值与 profile.yaml 的 pool_cooling 同义，配置取不到时才用。
DEFAULTS = {
    "new_ratio_floor": 0.05,    # 新增率低于 5% 算「这轮没捞到新的」
    "dry_streak_to_cool": 2,    # 连续 2 轮算捞干
    "cooldown_hours": 24,       # 冷却 24 小时（2026-12-09 用户改口径，原 72）
}

# 2026-12-09 之前的冷却时长。老台账条目没记 `cooled_hours`，迁移时按这个推定
# 它当时是用几小时写出来的——不推定就只能猜，猜错会把池子多关或少关一天。
LEGACY_HOURS = 72


def _cfg() -> dict:
    out = dict(DEFAULTS)
    try:
        from . import config_loader
        prof = config_loader.profile() or {}
        pc = prof.get("pool_cooling") or {}
        for k in DEFAULTS:
            if pc.get(k) is not None:
                out[k] = type(DEFAULTS[k])(pc[k])
    except Exception:  # noqa: BLE001
        pass                      # 配置坏了也要能开页面/能跑，用默认值
    return out


# ------------------------------------------------------------------ 读写
def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def key(city: str, keyword: str) -> str:
    """池子的唯一键。城市或词为空时用「全部」占位，不要拼出 `|AI产品经理` 这种看不出来的键。"""
    return f"{(city or '全部').strip()}|{(keyword or '全部').strip()}"


def _migrate_hours(db: dict, cfg: dict, now: datetime | None = None) -> bool:
    """把已落盘的冷却到期时间按**当前** `cooldown_hours` 重算，返回是否有改动。

    为什么必须迁：`cooldown_until` 是绝对时间点，写下时是按当时的小时数算的。
    用户 2026-12-09 把 72 改成 24 之后，若不迁移，台账里那 6 条仍写着 12-11/12-12，
    配置改了却要等两天才看到效果——等于没改。

    算法：`新到期 = 原到期 - (原小时数 - 现小时数)`。
    原小时数取条目里的 `cooled_hours`；老条目没这个字段就按 `LEGACY_HOURS`（72）推定。

    **幂等**：迁完会把 `cooled_hours` 写成当前值，下次读时 `old == cur` 直接跳过，
    不会每读一次往前挪 48 小时。
    """
    now = now or _now()
    cur = int(cfg["cooldown_hours"])
    changed = False
    for e in (db.get("pools") or {}).values():
        if not isinstance(e, dict):
            continue
        until = _parse(e.get("cooldown_until"))
        if until is None:
            # 没在冷却的条目也补上标记，免得下次还要按 72 推一遍。
            if e.get("cooled_hours") != cur and e.get("cooldown_until"):
                e["cooled_hours"] = cur
                changed = True
            continue
        old = int(e.get("cooled_hours") or LEGACY_HOURS)
        if old == cur:
            continue
        nu = until - timedelta(hours=old - cur)
        e["cooldown_until"] = None if nu <= now else _iso(nu)
        e["cooled_hours"] = cur
        changed = True
    return changed


def load() -> dict:
    """纯读。**不做迁移、不看真实时钟**——见 SPEC 42.3 的最后一条。

    迁移放在写路径（`record()`）和开跑前的 `migrate()`。曾经把迁移塞进这里，
    结果 `is_cooling(now=历史时间)` 这种带模拟时钟的只读判断被 wall clock 污染：
    迁移发现"原到期早于此刻"就把冷却置空，测试里「23 小时内仍拦住」全错。
    """
    try:
        raw = json.loads(POOLS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("pools"), dict):
            return raw
    except (OSError, ValueError):
        pass
    return {"version": 1, "pools": {}}


def migrate(cfg: dict | None = None, now: datetime | None = None) -> int:
    """把台账里的冷却到期时间按当前配置重算，返回迁了几条。

    调度层（开跑前）调一次，让 `is_cooling()` 立刻看到新时间；
    `record()` 内部也会调，保证每次写盘前台账已经是新口径。
    """
    db = load()
    if not _migrate_hours(db, cfg or _cfg(), now):
        return 0
    n = sum(1 for e in (db.get("pools") or {}).values()
            if isinstance(e, dict) and e.get("cooldown_until"))
    _save(db)
    return n


def _save(obj: dict) -> None:
    POOLS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(POOLS_FILE.parent),
                               prefix=".pools.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, POOLS_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ------------------------------------------------------------------ 记账
def record(city: str, keyword: str, exposed: int, new: int,
           at: datetime | None = None, cfg: dict | None = None) -> dict:
    """跑完一个池子记一笔，返回它的台账条目（含是否刚进入冷却）。

    `exposed` / `new` 是**本轮**的增量，不是累计——累计由这里自己加。
    """
    cfg = cfg or _cfg()
    now = at or _now()
    db = load()
    # 写盘前先按当前配置把旧冷却重算一遍（用户可能中途把 72 改成了 24）。
    _migrate_hours(db, cfg, now)
    k = key(city, keyword)
    e = db["pools"].get(k) or {
        "city": (city or ""), "keyword": (keyword or ""),
        "first_run": _iso(now), "runs": 0, "exposed": 0, "new": 0,
        "last_new_at": None, "dry_streak": 0, "cooldown_until": None,
        "history": [],
    }
    exposed, new = max(0, int(exposed or 0)), max(0, int(new or 0))
    e["runs"] = int(e.get("runs") or 0) + 1
    e["last_run"] = _iso(now)
    e["exposed"] = int(e.get("exposed") or 0) + exposed
    e["new"] = int(e.get("new") or 0) + new
    ratio = (new / exposed) if exposed else None
    e["last_new_ratio"] = round(ratio, 4) if ratio is not None else None

    if new > 0:
        e["last_new_at"] = _iso(now)

    # 捞干的判定：本轮确实翻了卡，且新增率低于地板。
    # 没翻到卡（exposed=0）不算干——那可能是搜索失败/风控，不是池子空。
    if exposed > 0 and ratio is not None and ratio < cfg["new_ratio_floor"]:
        e["dry_streak"] = int(e.get("dry_streak") or 0) + 1
    elif exposed > 0:
        e["dry_streak"] = 0
        e["cooldown_until"] = None      # 捞到新的了，冷却作废

    e["cooled"] = False
    # 「只跑过一轮不判死」不写成 `runs >= 2` 的硬条件，而是靠默认值
    # `dry_streak_to_cool: 2` 实现——用户若显式配成 1，就是想跑一轮就冷却。
    if int(e.get("dry_streak") or 0) >= cfg["dry_streak_to_cool"]:
        until = now + timedelta(hours=cfg["cooldown_hours"])
        e["cooldown_until"] = _iso(until)
        # 记下这次是按几小时写的：以后用户改配置时，才知道该往回挪多少。
        e["cooled_hours"] = int(cfg["cooldown_hours"])
        e["cooled"] = True
        e["cooldown_reason"] = (
            f"连续 {e['dry_streak']} 轮新增率低于 "
            f"{cfg['new_ratio_floor'] * 100:.0f}%（本轮 {new}/{exposed}）")

    e["history"] = (e.get("history") or [])[-19:] + [{
        "at": _iso(now), "exposed": exposed, "new": new,
        "ratio": e["last_new_ratio"], "dry_streak": e["dry_streak"]}]
    db["pools"][k] = e
    db["updated"] = _iso(now)
    _save(db)
    return e


# ------------------------------------------------------------------ 查询
def is_cooling(city: str, keyword: str, now: datetime | None = None) -> tuple[bool, str]:
    """这个池子现在能不能捞。返回 (是否冷却中, 说明)。"""
    now = now or _now()
    e = load()["pools"].get(key(city, keyword))
    if not e:
        return False, ""
    until = _parse(e.get("cooldown_until"))
    if not until or until <= now:
        return False, ""
    left = until - now
    hrs = left.total_seconds() / 3600
    return True, f"冷却至 {until.strftime('%m-%d %H:%M')}（还有 {hrs:.1f} 小时）"


def remaining_cities(cities: list[str], keyword: str,
                     now: datetime | None = None) -> tuple[list[str], list[tuple[str, str]]]:
    """把要搜的城市过一遍冷却，返回 (能搜的, [(跳过的城市, 原因)])。

    词相同、城市不同就是不同池子：城市1干了不代表城市2干了。
    """
    ok, skipped = [], []
    for c in cities or [""]:
        cool, why = is_cooling(c, keyword, now)
        if cool:
            skipped.append((c, why))
        else:
            ok.append(c)
    return ok, skipped


def report(now: datetime | None = None) -> list[dict]:
    """台账，按「最近一次捞到新岗位」倒序——越久没出新的越该歇。"""
    now = now or _now()
    rows: list[dict] = []
    for k, e in (load()["pools"] or {}).items():
        cool, why = is_cooling(e.get("city"), e.get("keyword"), now)
        rows.append({**e, "pool": k, "cooling": cool, "cooling_note": why,
                     "last_run_ago_h": _hours_since(e.get("last_run"), now),
                     "last_new_ago_h": _hours_since(e.get("last_new_at"), now)})
    rows.sort(key=lambda r: (r["last_new_ago_h"] is None,
                             -(r["last_new_ago_h"] or 0)))
    return rows


def all_cooling(pairs: list[tuple[str, str]], now: datetime | None = None) -> tuple[bool, str]:
    """整轮要搜的 (城市, 词) 是不是全在冷却。

    全在冷却时这一轮必然空转，调度层应该直接说清楚并停下，而不是翻 0 张卡
    再报「整轮没投成」——那看起来像坏了，其实是在等岗位刷新。
    返回 (是否全冷却, 最早解冻的时间串)。
    """
    now = now or _now()
    if not pairs:
        return False, ""
    db = load()["pools"]
    soonest = ""
    for c, k in pairs:
        cool, _ = is_cooling(c, k, now)
        if not cool:
            return False, ""
        until = str((db.get(key(c, k)) or {}).get("cooldown_until") or "")
        if until and (not soonest or until < soonest):
            soonest = until
    return True, soonest[5:16].replace("T", " ") if soonest else "未知"


def _hours_since(ts, now: datetime) -> float | None:
    dt = _parse(ts)
    return round((now - dt).total_seconds() / 3600, 1) if dt else None


def fresh_jobs(days: float = 3, limit: int = 60) -> list[dict]:
    """近 N 天**首次出现在我们记录里**的岗位，新的在前。

    口径必须说清：这是「我们第一次看到它」的时间，不是 BOSS 的发布时间——
    实测搜索页筛选栏只有 9 项（城市/区域/职位类型/求职类型/薪资/经验/学历/行业/
    规模/融资），**没有「发布时间」这一项**；卡片上也没有时间戳。
    所以「市场上最新的岗位」只能用这个代理，别把它说成平台发布时间。
    """
    if not REPORT_DIR.exists():
        return []
    first: dict[str, dict] = {}
    for f in sorted(REPORT_DIR.glob("visual_*.jsonl")):
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            jid = str(r.get("jobid") or "")
            t = _parse(r.get("time"))
            if not jid or not t:
                continue
            old = first.get(jid)
            if old is None or t < old["_t"]:
                first[jid] = {**r, "_t": t}
    cutoff = _now() - timedelta(days=days)
    rows = [{k: v for k, v in r.items() if k != "_t"} | {"first_seen": _iso(r["_t"])}
            for r in first.values() if r["_t"] >= cutoff]
    rows.sort(key=lambda r: r["first_seen"], reverse=True)
    return rows[:limit]
