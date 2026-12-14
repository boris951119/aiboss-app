"""AI 精配 3 个岗位方向（SPEC 15.3）。

为什么单独一层、不塞进对话
--------------------------
对话是流式的，模型每轮都可能顺手"多给一个方向"，而目标卡是要用来投递的：
一次投递不可撤销，卡上多一个来路不明的方向，就等于多投几十家不该投的公司。
所以精配单独调一次、只出 3 个、每个必须写清「凭什么」——用户看得见理由，
才谈得上删。

三条边界（都在 `goal.check_ai_position` 里落地）：
- 不许重名、不许碰 `exclude_directions`；
- 不许加用户没说的城市；
- `why` 必须是简历里的具体证据，不是「前景好」这种话。

模型挂了就明说 `ok=False`，只留预设的 2 个。**绝不补位**——凑满 5 个
比只给 2 个糟得多。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from . import goal as goalmod

ROOT_N = 3                # 精配几个
MAX_RESUME_CHARS = 1600   # 简历只喂前面这些，够看出能力，又不至于把上下文撑爆


class _Pos(BaseModel):
    name: str
    keywords: list[str] = Field(default_factory=list)
    cities: list[str] = Field(default_factory=list)
    why: str = ""


class _Out(BaseModel):
    positions: list[_Pos] = Field(default_factory=list)


SYSTEM = """你在帮一个求职者补齐"还想投哪些方向"。他已经在简历里写清了自己干过什么。

规则：
1. 只推 3 个，宁少不凑。推不出来就少给——凑数等于让他去投不该投的岗位。
2. 每个方向都要写 `why`，引用简历里的**具体**证据（项目、指标、职责），
   20-60 字。禁止「前景好」「很适合你」「发展空间大」这类话。
3. 方向名用 BOSS 直聘上真实存在的岗位叫法（如「AI解决方案架构师」），
   不要自造词，不要写成公司内部职级。
4. 不许与已有方向重复（含近似：已有「AI产品经理」就不要给「AI产品」）。
5. `cities` 只能从给定城市里选，一个都不许新增。
6. **不要给薪资**：薪资范围由用户在目标卡里按城市填（SPEC §75）。你只给方向、
   城市和搜索词。凭空给一个数就是替用户做决定。
7. `keywords` 给 1-3 个搜索词，第一个要能在 BOSS 上直接搜出结果。
8. **按他干过的角色推，不要按技能栈推。** 会写代码不等于要去做工程师：
   简历里写着「产品负责人 / 主导 / 独立研发」的，就推产品、方案、负责人这类；
   只有写「参与 / 配合」的，才考虑执行岗。推错方向比推不出来更糟——
   他会照着卡去投几十家不该投的公司。

输出严格 JSON：{"positions": [{"name": "...", "keywords": ["..."],
"cities": ["..."], "why": "..."}]}"""


def _resume_text() -> str:
    try:
        from . import resume_io
        cur = resume_io.current() or {}
        text = cur.get("text_preview") or ""
        if not text and resume_io.FACTS_RESUME.exists():
            text = resume_io.FACTS_RESUME.read_text(encoding="utf-8")
        return (text or "")[:MAX_RESUME_CHARS]
    except Exception:  # noqa: BLE001
        return ""


def _facts() -> str:
    """简历画像里的能力/优势。有就用，比原文更好读。"""
    try:
        from . import resume_io
        cur = resume_io.current() or {}
        bits = []
        if cur.get("skills"):
            bits.append("技能：" + "、".join(map(str, cur["skills"][:14])))
        if cur.get("strengths"):
            bits.append("优势：" + "；".join(map(str, cur["strengths"][:6])))
        return "\n".join(bits)
    except Exception:  # noqa: BLE001
        return ""


def suggest(n: int = ROOT_N, g: dict | None = None) -> dict:
    """调一次模型，出 n 个候选。返回 {ok, positions, note, dropped}。"""
    from . import llm_client

    if g is None:
        st = goalmod.load()
        g = st["confirmed"] or st["draft"]
        # dismissed 跨草稿与生效两份合并：用户在哪一份删过都算删过。
        # 只在 confirmed 里记了一笔、草稿没同步时，AI 精配会把已经否掉的方向
        # 再推一遍——用户看到的是"我删了它又回来了"，会以为操作没生效。
        dis = set(str(x).strip() for x in (g.get("dismissed") or []) if str(x).strip())
        for k in ("draft", "confirmed"):
            dis |= {str(x).strip() for x in ((st.get(k) or {}).get("dismissed") or [])
                    if str(x).strip()}
        g = dict(g, dismissed=sorted(dis))
    have = list(g.get("positions") or [])
    room = max(0, goalmod.MAX_POSITIONS - len(have))
    want = min(n, room)
    if want <= 0:
        return {"ok": True, "positions": [], "dropped": [],
                "note": f"已经有 {len(have)} 个方向，满了"}

    cities = list(g.get("cities") or [])
    if not cities:
        return {"ok": False, "positions": [], "dropped": [], "reason": "no_cities",
                "note": "目标卡还没城市，先定城市再配方向",
                "hint": "在「编辑」里填一个城市（城市1/城市2），保存后再点一次。"}

    lines = [f"已有方向：{'、'.join(p['name'] for p in have) or '（无）'}",
             f"可投城市：{'、'.join(cities)}",
             f"排除方向：{'、'.join(g.get('exclude_directions') or []) or '（无）'}"]
    # 已删过的方向必须写进提示词，不能只在事后挡。实测（2026-12-08）：黑名单
    # 里有 6 个名字，模型每次照样推荐其中两个，两道拦截把它们全挡掉，
    # 结果就是「AI 配满」永远返回 0 个——用户看到的是按钮点了没反应。
    # 挡是兜底（防止模型无视提示词），告知才是让它换一批的办法。
    dis = [str(x).strip() for x in (g.get("dismissed") or []) if str(x).strip()]
    if dis:
        lines.append(f"已否决的方向（用户删过，**不要再提**）：{'、'.join(dis)}")
    # 已有卡的范围写进去，让模型知道哪些城市已经在投（薪资它不填，只为避免重复方向）。
    band_bits = [f"{p['name']}（{goalmod.band_text(p)}）" for p in have[:5]]
    if band_bits:
        lines.append("已有方向的城市与薪资范围：" + "、".join(band_bits))
    facts = _facts()
    if facts:
        lines.append(facts)
    text = _resume_text()
    if text:
        lines.append("简历正文（节选）：\n" + text)
    lines.append(f"请给 {want} 个新方向。")

    try:
        out = llm_client.chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": "\n\n".join(lines)}],
            response_format="json", temperature=0.5, model=_Out)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "positions": [], "dropped": [],
                "note": f"模型没接上：{type(e).__name__}: {e}",
                "error": str(e)[:200]}

    raw = (out or {}).get("positions") or []
    keep: list[dict] = []
    dropped: list[dict] = []
    for p in raw[:want + 2]:
        if not isinstance(p, dict):
            continue
        cand = dict(p, source="ai")
        ok, why = goalmod.check_ai_position(cand, have + keep, g)
        if ok:
            cleaned = goalmod._clean_position(cand, g)
            if cleaned:
                cleaned["source"] = "ai"
                cleaned["locked"] = False
                keep.append(cleaned)
        else:
            dropped.append({"name": str(p.get("name") or ""), "why": why})
        if len(keep) >= want:
            break

    note = f"给出 {len(keep)} 个方向"
    if dropped:
        note += f"（拒了 {len(dropped)} 个：" + "；".join(
            f"{d['name'] or '无名'}-{d['why']}" for d in dropped[:3]) + "）"
    out = {"ok": bool(keep), "positions": keep, "dropped": dropped, "note": note}
    if not keep and dropped:
        # 一个都没留下，得让界面知道"是模块挂了"还是"推的都被挡了"。
        # 前端据此说人话（去「已删」里恢复 / 改排除词），而不是弹一句 HTTP 200。
        out["reason"] = "all_dropped"
        out["hint"] = ("模型给的都被挡了。到目标卡「已删」那一行点名字可以恢复，"
                       "或者在「排除」里放宽一个词，再点一次。")
    return out


def apply(positions: list[dict]) -> dict:
    """把精配结果写进草稿卡。同名/已锁的不动。"""
    if not positions:
        return goalmod.load()
    st = goalmod.load()
    cur = list(st["draft"].get("positions") or [])
    names = {p["name"] for p in cur}
    for p in positions:
        if p["name"] not in names:
            cur.append(p)
            names.add(p["name"])
    cur = goalmod._clean_positions(cur, st["draft"])[:goalmod.MAX_POSITIONS]
    return goalmod.save_draft({"positions": cur})


if __name__ == "__main__":  # 手工排查：python -m src.positions
    import json
    r = suggest()
    print(json.dumps(r, ensure_ascii=False, indent=1))
