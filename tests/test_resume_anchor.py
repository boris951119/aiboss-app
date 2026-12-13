"""简历数据完整性：不许比原文多出任何一项能力（判据 36 前置）。

2026-12-07 发现：`knowledge/facts/resume.md` 的「产品工具」一条多了一句话——

    熟练使用 Axure / Figma 进行产品原型设计，掌握 PRD 文档撰写。

用户桌面上的真简历写的是「产品工具：掌握 PRD 文档撰写。」，Axure / Figma 是
**凭空多出来的**。后果不是"判错一条"，是整类岗位判成符合：
简历里多一个 Axure，所有要求「熟悉主流产品设计工具」的岗位都会判投。
而且它导致我在复盘时反过来判定用户"标错了"，把用户的正确标注说成错的。

这两条测试守的就是这件事：
  ① resume.md 与源文本（resume.source.txt，从 .docx 导出）逐字一致；
  ② 每个简历标签的 evidence 都能在 resume.md 里找到出处。

用 `python3 tests/test_resume_anchor.py` 跑。
"""
import json
import re
import sys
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

from src.tags import evidence_anchored  # noqa: E402

RESUME = ROOT / "knowledge" / "facts" / "resume.md"
SOURCE = ROOT / "knowledge" / "facts" / "resume.source.txt"
TAGS = ROOT / "knowledge" / "tags" / "resume_tags.json"

FAILED = []


def check(name: str, got, want=True) -> None:
    ok = got == want
    if not ok:
        FAILED.append(name)
    print(f"{'PASS' if ok else 'FAIL'}  {name}"
          + ("" if ok else f"   got={got!r} want={want!r}"))


def norm(text: str) -> str:
    return re.sub(r"[\s\u3000\uf06c]+", "", text or "")


print("--- ① resume.md 必须与源文本一致 ---")
if not SOURCE.exists():
    print("SKIP  源文本 resume.source.txt 不存在（只校验 ②）")
else:
    cur = norm(RESUME.read_text(encoding="utf-8"))
    src = norm(SOURCE.read_text(encoding="utf-8"))
    check("字符数一致", len(cur) == len(src), True)
    check("逐字一致（多余的一句话会被抓出来）", cur == src, True)
    if cur != src:
        # 指出多出来的片段，方便一眼看到"多了哪句能力"
        import difflib
        extra = [cur[i1:i2] for tag, i1, i2, _, _ in
                 difflib.SequenceMatcher(None, cur, src).get_opcodes()
                 if tag == "delete"]
        print("      resume.md 比源文本多出：" + " / ".join(repr(x) for x in extra[:5]))

print("\n--- ② 每条标签证据都要有出处 ---")
tags = json.loads(TAGS.read_text(encoding="utf-8"))["tags"]
text = RESUME.read_text(encoding="utf-8")
ghost = [t["name"] for t in tags if not evidence_anchored(t.get("evidence") or "", text)]
check(f"{len(tags)} 条标签证据全部锚得住原文", ghost, [])
if ghost:
    print("      锚不住（等于给简历加了不存在的能力）：" + "、".join(ghost))

print("\n--- ③ 反例：虚构证据必须被拒 ---")
check("Axure / Figma 那句虚构证据",
      evidence_anchored("熟练使用 Axure / Figma 进行产品原型设计，掌握 PRD 文档撰写。", text),
      False)
check("真实证据「掌握 PRD 文档撰写」",
      evidence_anchored("掌握 PRD 文档撰写。", text), True)
check("空证据", evidence_anchored("", text), False)
check("把两条不相干的原文拼起来",
      evidence_anchored("物流工程专业，获怀柔科学城优秀奖，累计募集 2100 万元", text), False)

print()
if FAILED:
    print(f"{len(FAILED)} 条未通过：" + "、".join(FAILED))
    sys.exit(1)
print("全部通过")
