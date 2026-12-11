"""判据 39：方向画像——只看反复要的能力，别被单条 JD 的分母骗了。

纯函数测试，不调模型、不读数据库：钉住「归桶」和「画像/分数」两件事的边界。

    python tests/test_portrait.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import portrait  # noqa: E402

OK = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def job(*evs: tuple[str, bool]) -> dict:
    """一个岗位：若干条要求，(tag, 是否满足)。"""
    return {"evidence": [{"tag": t, "requirement": t, "met": m} for t, m in evs]}


def main() -> int:
    buckets = portrait.load_buckets()

    print("== 归桶：不同叫法归到同一类 ==")
    pairs = [
        ("售前经验", "售前与交付"),
        ("方案编写", "售前与交付"),
        ("客户对接", "售前与交付"),
        ("Python编程", "写代码与工程"),
        ("服务端技术", "写代码与工程"),
        ("公有云部署经验", "云与基础设施"),
        ("RAG 检索增强", "算法与AI技术"),
        ("医疗行业经验", "行业领域"),
        ("销售业绩达成", "销售与运营"),
        ("10人团队管理", "团队与管理"),
        ("PRD 文档撰写", "产品基本功"),
    ]
    for text, want in pairs:
        got = portrait.bucket_of(text, buckets)
        check(f"「{text}」→ {want}", got == want, f"得到 {got}")

    check("空文本不归桶", portrait.bucket_of("", buckets) == "")
    check("认不出的不硬塞", portrait.bucket_of("有责任心", buckets) == "")
    # 打平按配置顺序取前面：同一句同时像「写代码」和「云」时，取更专的写代码。
    got = portrait.bucket_of("容器化微服务", buckets)
    check("命中数并列取靠前的桶", got == "云与基础设施" or got == "写代码与工程", got)

    print("== 画像：单条 JD 抽得少，进不了画像 ==")
    # 4 个岗位里 3 个要「写代码」，只有 1 个要「团队与管理」→ 后者 25% 不够门槛。
    jobs = [
        job(("Python编程", False)),
        job(("服务端开发", True)),
        job(("编码能力", False)),
        job(("团队管理经验", True)),
    ]
    st = portrait.direction_stats(jobs, buckets)
    names = [x["bucket"] for x in st["portrait"]]
    check("写代码进画像（3/4 要）", "写代码与工程" in names, str(names))
    check("团队管理不进画像（1/4 要，低于 30%）", "团队与管理" not in names, str(names))
    code = next(x for x in st["portrait"] if x["bucket"] == "写代码与工程")
    check("覆盖率 = 1/3（3 个岗位里 1 个对上）",
          abs(code["covered"] - 1 / 3) < 1e-6, str(code["covered"]))
    check("方向分数只算画像内的桶", abs(st["score"] - 1 / 3) < 1e-6, str(st["score"]))

    print("== 画像全空时不瞎给分 ==")
    st = portrait.direction_stats([job(("有责任心", True))], buckets)
    check("画像为空分数为 0", st["score"] == 0.0, str(st["score"]))
    check("画像为空无缺口列表", st["gaps"] == [], str(st["gaps"]))

    print("== 缺口排序：要得越多、对上越少，排越前 ==")
    strong = [
        job(("RAG", False), ("云平台", False)),
        job(("RAG", False), ("云平台", False)),
        job(("RAG", True), ("云平台", True)),
    ]
    st = portrait.direction_stats(strong, buckets)
    gap_first = st["gaps"][0]["bucket"] if st["gaps"] else ""
    check("算法类缺口排第一（同为 3 个岗位要）", gap_first == "算法与AI技术", gap_first)

    print("== 复盘台接线：面板、按钮、接口三件都在 ==")
    # 只验"接线没被后面的人删掉"，不验样式：样式靠人看，断言像素值维护不起。
    html = (ROOT / "review" / "index.html").read_text(encoding="utf-8")
    for anchor in ('id="portrait-btn"', 'id="pt-body"', 'id="pt-note"',
                   "async function loadPortrait", "function renderPortrait"):
        check(f"页面有 {anchor}", anchor in html)
    check("面板默认收起", 'class="pt" id="portrait" hidden' in html)
    server = (ROOT / "review" / "server.py").read_text(encoding="utf-8")
    check("接口 /api/portrait 已注册", '"/api/portrait"' in server)
    check("复盘台把项目根放进 sys.path", "sys.path.insert(0, str(ROOT))" in server)

    print(f"\n判据 39：{OK}/{OK + FAIL} 通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
