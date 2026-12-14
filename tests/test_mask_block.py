"""判据 81/82/83：未知全屏遮罩不许让点击静默失效（SPEC 61）。

这一刀的现场（2026-12-10 11:30）值得记住：

    11:32:24  第 1/2 组「AI产品经理」…（翻 240 张卡、判 0 条）
    11:32:35  点了搜索但 URL 里的关键词对不上（要搜「AI解决方案专家」，
              URL 是 query='AI产品经理'）
    11:32:37  城市弹窗里没有「城市1」（可见：[]）
    11:32:37  整轮一个都没投成（4 个方向都搜过了）

只读探针抓到的真相：`.upload-resume-dialog` 全屏 1425×853、z=1001，
`.dialog-layer` z=1002，屏幕正中命中的是弹窗里的 `<P class="tip-size">`。
字写进了搜索框（input.value 已是新词），但点搜索打在遮罩上，URL 不动。

四层都按白名单写：认文案（两个 JS）、没有「点到了吗」的自检、搜索失败只归因
「没搜成」、停因只看 gained。于是一次弹窗 → 判 0 → 翻 0 → no_progress →
页面让用户「换个词再来」，而词根本没问题。

测试分三层：
1. `JS_MASK` 的形状判据（不认文案、排除纯遮罩层、按可见性过滤）；
2. `dismiss_mask` 的四条路：关得掉 / 干净页 / 城市弹窗不许动 / 关不掉要留名；
3. 停因与搜索归因：blocked 分支、重试成功、重试仍失败。

运行：`.venv/bin/python tests/test_mask_block.py`
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cdp_run  # noqa: E402

FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


# ---------------------------------------------------------------- 假 CDP
def mask(cls: str, close=(700, 300), text="拖拽文件到这里") -> dict:
    """一个「形状合格」的遮罩，几何照 11:30 事故原样（全屏 1425×853）。"""
    return {"cls": cls, "z": "1001", "w": 1425, "h": 853,
            "close": {"x": close[0], "y": close[1]} if close else None,
            "text": text}


class FakeCdp:
    """只答 dismiss_mask / goto_search 要读的那几样。

    `masks` 是「每次 eval(JS_MASK) 依次弹出一个」的队列——关掉一层后复测
    本来就应该返回空，用队列比用「返回固定值」更接近真实。
    """

    def __init__(self, masks=None, url="https://x/web/geek/jobs?city=1&query=旧词"):
        self.masks = list(masks or [])
        self._url = url
        self.input = ""
        self.clicked: list[tuple[int, int]] = []
        self.escapes = 0
        self.mask_probes = 0
        self.cards: list[dict] = []
        self.search_clicks = 0
        self.new_url_after = 2      # 第几次点搜索按钮才真的生效（模拟「被挡住的第一次」）

    async def eval(self, js: str):
        if "innerWidth * 0.6" in js:            # JS_MASK 的特征串
            self.mask_probes += 1
            return self.masks.pop(0) if self.masks else []
        if "search-input-box" in js:
            if "placeholder" in js:             # JS_SEARCH_INPUT 要坐标
                return {"x": 400, "y": 60, "val": self.input, "ph": ""}
            return self.input                   # 读 i.value
        if "search-btn" in js:
            return {"x": 520, "y": 60, "text": "搜索"}
        if "city-label" in js:
            return {"x": 300, "y": 60, "cur": "城市1"}
        if "li.job-card-box" in js:             # JS_CARDS
            return self.cards
        if "location.href" in js:
            return self._url
        return None

    async def click(self, x, y):
        self.clicked.append((x, y))
        # 点搜索按钮（520,60）：前 N-1 次算「打在遮罩上」，URL 不动
        if (x, y) == (520, 60):
            self.search_clicks += 1
            if self.search_clicks >= self.new_url_after:
                self._url = ("https://x/web/geek/jobs?city=1&query="
                             + self.input)

    async def human_move(self, x, y):
        pass

    async def send(self, method, params=None):
        if method == "Input.insertText":
            self.input = (params or {}).get("text", "")
        elif method == "Input.dispatchKeyEvent":
            self.escapes += 1
        return {}


class Runner:
    """只带 dismiss_mask 需要的那几个属性，方法直接复用真实的。

    不构造真 CdpRunner：那会带上一堆文件路径（报告目录、seen、pools），
    测试就容易again 写脏生产数据（SPEC §59.5 的教训）。
    """

    _close_popup = cdp_run.CdpRunner._close_popup
    dismiss_mask = cdp_run.CdpRunner.dismiss_mask
    goto_search = cdp_run.CdpRunner.goto_search
    _type_and_submit = cdp_run.CdpRunner._type_and_submit
    list_cards = cdp_run.CdpRunner.list_cards

    async def dismiss_feedback_dialog(self) -> bool:
        return False

    def __init__(self, cdp):
        self.cdp = cdp
        self.mask_closed = 0
        self.mask_blocked = ""
        self._mask_warned: set[str] = set()
        self._last_search: dict = {}


class CatchLog(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def text(self) -> str:
        return "\n".join(self.lines)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------- 主流程
def main() -> int:
    src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    plan = (ROOT / "PLAN.md").read_text(encoding="utf-8")

    print("== JS_MASK：按形状认，不按文案认 ==")
    mask_js = src[src.index("JS_MASK = "):src.index("def _mask_kind")]
    check("按形状（z-index / 视口占比），不按文案",
          "z < 100" in mask_js and "innerWidth * 0.6" in mask_js
          and "innerHeight * 0.5" in mask_js)
    check("只认可见元素（隐藏壳子不算）",
          "display === 'none'" in mask_js and "getBoundingClientRect" in mask_js)
    # 真机踩到的坑（2026-12-10 14:27）：position:fixed 的元素 offsetParent 恒为
    # null，而全屏遮罩都是 fixed。写成 `if (!e.offsetParent) return false` 会把
    # 所有遮罩判成不可见——假 DOM 单测永远发现不了，只有真机能抓。
    # 只查**代码行**：注释里写着「不能用 offsetParent」是在留教训，不能算违规。
    # （项目里踩过一次：字面量匹配把注释也算进去，断言自己把自己搞挂。）
    mask_code = [ln for ln in mask_js.splitlines()
                 if not ln.lstrip().startswith("//")]
    check("可见性**不**用 offsetParent（fixed 元素恒为 null，会漏掉全部遮罩）",
          all("offsetParent" not in ln for ln in mask_code),
          next((ln for ln in mask_code if "offsetParent" in ln), ""))
    check("纯遮罩层排掉（身份在 dialog-wrap 上，两层都收会算两次）",
          "dialog-layer" in mask_js)
    check("关闭键只在本层找，按面积升序（外层容器也带 close）",
          "minArea" in mask_js and "querySelectorAll('[class*=\"close\"]" in mask_js)
    check("返回里带 cls / close / text（日志要能说清是哪个弹窗）",
          all(k in mask_js for k in ("cls:", "close:", "text:")))

    print("\n== _mask_kind：台账要短名，不能整串 className ==")
    check("upload-resume 能认出来",
          cdp_run._mask_kind("dialog-wrap upload-resume-dialog v-transfer-dom")
          == "upload-resume")
    check("city-select 能认出来",
          cdp_run._mask_kind("dialog-wrap city-select-dialog") == "city-select")
    check("不认识的给 mask，不许崩",
          cdp_run._mask_kind("dialog-wrap something-weird") == "mask")
    check("别的 *-dialog 也能拿到短名",
          cdp_run._mask_kind("dialog-wrap login-dialog") == "login")
    check("完全没有 -dialog 后缀也不崩", cdp_run._mask_kind("mask") == "mask")

    # 台账落盘隔离到 tmp：绝不许往 data/ui/popup.json 里写测试数据
    real_popup = cdp_run.POPUP_FILE
    tmp = Path(tempfile.mkdtemp()) / "popup.json"
    cdp_run.POPUP_FILE = tmp

    print("\n== 判据 81：关得掉，且台账里留名 ==")
    cdp = FakeCdp([  # 第 1 次探到，关掉后第 2 次复测为空
        [mask("dialog-wrap upload-resume-dialog v-transfer-dom", close=(994, 259))],
        [],
    ])
    r = Runner(cdp)
    n = run(r.dismiss_mask())
    check("返回 1（关掉一个）", n == 1, f"got {n}")
    check("点的是 close 的坐标（994,259），不是屏幕中心",
          cdp.clicked == [(994, 259)], f"{cdp.clicked}")
    check("复测过（没有假定点过就没了）", cdp.mask_probes >= 2, f"{cdp.mask_probes}")
    book = json.loads(tmp.read_text(encoding="utf-8")) if tmp.exists() else {}
    check("popup.json 里出现 upload-resume（台账不再只有 greet）",
          (book.get("by") or {}).get("upload-resume", 0) >= 1, f"{book}")
    check("mask_closed 累加", r.mask_closed == 1, f"{r.mask_closed}")

    print("\n== 干净页面（当前真实状态：3 个 display:none 壳子）==")
    cdp2 = FakeCdp([])
    r2 = Runner(cdp2)
    check("没有遮罩时返回 0", run(r2.dismiss_mask()) == 0)
    check("一次点击都不发", cdp2.clicked == [], f"{cdp2.clicked}")

    print("\n== 判据 83：切城市的弹窗不许被误关 ==")
    cdp3 = FakeCdp([[mask("dialog-wrap city-select-dialog", text="请选择城市")], []])
    r3 = Runner(cdp3)
    n3 = run(r3.dismiss_mask())
    check("返回 0（不动它）", n3 == 0, f"got {n3}")
    check("click 次数 0（关掉等于自残）", cdp3.clicked == [], f"{cdp3.clicked}")
    check("Escape 也不发", cdp3.escapes == 0, f"{cdp3.escapes}")

    cdp4 = FakeCdp([[mask("dialog-wrap city-select-dialog")], []])
    r4 = Runner(cdp4)
    n4 = run(r4.dismiss_mask(allow=("city",)))
    check("显式 allow=('city',) 时才关", n4 == 1, f"got {n4}")

    print("\n== 判据 82：关不掉必须留名，不许静默 ==")
    stuck = mask("dialog-wrap upload-resume-dialog")
    cdp5 = FakeCdp([[stuck], [stuck], [stuck], [stuck]])
    r5 = Runner(cdp5)
    log = CatchLog()
    logging.getLogger("aiboss").addHandler(log)
    logging.getLogger("aiboss").setLevel(logging.INFO)
    n5 = run(r5.dismiss_mask())
    logging.getLogger("aiboss").removeHandler(log)
    check("返回 0（没关掉不算关掉）", n5 == 0, f"got {n5}")
    check("mask_blocked 记下是谁", r5.mask_blocked == "upload-resume", r5.mask_blocked)
    check("日志里有「关不掉」的告警", "关不掉" in log.text(), log.text()[-200:])
    check("退过 Escape 兜底", cdp5.escapes >= 1, f"{cdp5.escapes}")

    print("\n== 判据 81/82：四个检测点都接上了 ==")
    check("检测点 1：列表就绪后（清完两个已知弹窗再兜一次）",
          "await self.dismiss_mask()\n                return" in src)
    check("检测点 2：搜索核对失败处先探遮罩",
          "if await self.dismiss_mask() > 0 and await self._type_and_submit(keyword)"
          in src)
    check("检测点 3：每张卡 open_card 之前",
          src.index("await self.dismiss_mask()\n                try:")
          < src.index("detail = await self.open_card(card)"))
    check("检测点 4：gained<=0 收尾前", "await self.dismiss_mask()\n                if self.mask_blocked:"
          in src)

    print("\n== 判据 82：停因分三种写法 ==")
    check("关不掉 → blocked", '_write_stop("blocked"' in src)
    check("刚关掉 → 再跑一轮（只给一次）",
          "_mask_retried" in src and "continue" in src)
    check("没遮罩 → no_progress 原文案一字不改",
          'f"整轮没投成，累计 {self._total_success()}/{target}{extra}"' in src)
    check("遮罩关过但没投成 → 追加次数（能分开读「翻过了」和「被挡过」）",
          'extra = f"（本轮关闭遮罩 {self.mask_closed} 次）" if self.mask_closed else ""'
          in src)
    check("前端有 blocked 分支且指向 × 而不是换词",
          'stop.reason === "blocked"' in js and "点页面上的 × 关掉再跑" in js)
    check("命令行也认 blocked（否则跑完不打印停因）",
          '"blocked"' in src)

    print("\n== 判据 82：搜索失败要分清「没提交」和「被挡了」==")
    check("有「被遮罩挡住，关掉后搜索已生效」这一句",
          "关掉后搜索已生效" in src)
    check("重试仍失败要说清 URL 是什么",
          "关掉重试仍未生效" in src)
    check("没遮罩时保留原文案（不许改成笼统的失败）",
          "点了搜索但 URL 里的关键词对不上" in src)

    print("\n== 判据 82：被遮罩挡住 → 关掉 → 搜索自动重试（真跑一次 goto_search）==")
    card = {"i": 0, "jobid": "j0", "title": "AI产品经理", "salary": "20-30K",
            "company": "公司0", "loc": "城市1", "applied": False, "x": 700, "y": 400}
    cdp6 = FakeCdp([[mask("dialog-wrap upload-resume-dialog")], []])
    cdp6.cards = [card]
    r6 = Runner(cdp6)
    ok6 = run(r6.goto_search(None, "新词"))
    check("关掉遮罩后重试成功 → True", ok6 is True, f"{ok6}")
    check("搜索按钮点了两次（第一次打在遮罩上）",
          cdp6.search_clicks == 2, f"{cdp6.search_clicks}")
    check("URL 真的变成新词了", "query=新词" in cdp6._url, cdp6._url)

    cdp7 = FakeCdp([[mask("dialog-wrap upload-resume-dialog")], []])
    cdp7.new_url_after = 99          # 重试也不生效
    r7 = Runner(cdp7)
    ok7 = run(r7.goto_search(None, "新词"))
    check("重试仍不生效 → False（不许当成功）", ok7 is False, f"{ok7}")

    print("\n== 文档：SPEC 61 / 判据 81-83 ==")
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    check("SPEC 有 §61", "## 61. 遮罩必须按「形状」认" in spec)
    check("PLAN 有判据 81/82/83",
          all(f"## 判据 {n}：" in plan for n in (81, 82, 83)))

    cdp_run.POPUP_FILE = real_popup
    print(f"\n判据 81/82/83：{OK_PASS()}/{OK_PASS() + FAIL} 通过")
    return 1 if FAIL else 0


def OK_PASS() -> int:
    """已经跑过的 check 里 ok 的数量（FAIL 之外的那些）。"""
    return TOTAL - FAIL


TOTAL = 0


def _wrap_check() -> None:
    """给 check 装个计数器，省得手写总数。"""
    global TOTAL
    original = check

    def counted(name: str, ok: bool, detail: str = "") -> None:
        global TOTAL
        TOTAL += 1
        original(name, ok, detail)

    globals()["check"] = counted


_wrap_check()


if __name__ == "__main__":
    sys.exit(main())
