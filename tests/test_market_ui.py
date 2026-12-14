"""判据 26：市场行情接上页面（SPEC 18.6）。

纯接口测试：起一个临时 HTTP 服务，不连浏览器、不跑取数线程。
验的是「页面读得到、失败不装作算过、互斥守卫不让人抢浏览器」。

    python tests/test_market_ui.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import web.server as srv  # noqa: E402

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


def call(base: str, path: str, data=None):
    req = urllib.request.Request(base + path,
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="market_ui_"))
    old_file, old_status, old_runner = srv.MARKET_FILE, srv.MARKET_STATUS, srv.runner.status
    srv.MARKET_FILE = tmp / "market.json"
    srv.MARKET_STATUS = tmp / "market" / "status.json"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        print("判据 26-1｜没有数据时不许装作算过")
        chk("状态文件不存在 = idle", srv._market_status() == {"state": "idle"},
            str(srv._market_status()))
        m = srv._market()
        chk("data 是 None", m["data"] is None, str(m))
        chk("brief 是空串", m["brief"] == "", str(m["brief"]))
        chk("ranking 是 None（前端不能拿它画出假的行）", m["ranking"] is None, str(m["ranking"]))
        chk("有限制说明", "首页" in m["note"], m["note"])

        print("\n判据 26-2｜有数据就带三个榜和一句话")
        raw = {"ts": "2026-12-05T23:24:31", "cap": 45,
               "rows": [{"position": "甲", "city": "城市1", "n": 4, "parsed": 4,
                         "ok": 3, "ok_ratio": 0.75, "p50_high": 40,
                         "under_floor": 1, "over_cap": 0}],
               "positions": {"甲": {"n": 4, "ok": 3, "parsed": 4, "ok_ratio": 0.75,
                                    "p50_high": 40, "best_city": "城市1", "cities": []}}}
        srv.MARKET_FILE.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        m = srv._market()
        chk("一句话说得出", "甲" in m["brief"], m["brief"])
        chk("ranking 带三个视图", set(m["ranking"]) >= {"employable", "income", "recommended"},
            str(m["ranking"].keys()))
        chk("达标密度排第一的是甲", m["ranking"]["employable"][0]["position"] == "甲")

        print("\n判据 26-3｜GET /api/market 能读到同一份")
        code, body = call(base, "/api/market")
        chk("HTTP 200", code == 200, str(code))
        chk("带 market 字段", "market" in body, str(body.keys()))
        chk("带数据", body["market"]["data"]["ts"] == raw["ts"], str(body["market"]["data"]))

        print("\n判据 26-4｜取数线程在跑时给明确答复，不重复起")
        srv.MARKET_STATUS.parent.mkdir(parents=True, exist_ok=True)
        srv.MARKET_STATUS.write_text(json.dumps({"state": "running"}), encoding="utf-8")
        srv.runner.status = lambda: {"alive": False}  # type: ignore[assignment]
        code, body = call(base, "/api/market/refresh", {})
        chk("重复取数被拒", code == 400 and "正在取数" in body.get("error", ""),
            f"{code} {body}")

        print("\n判据 26-5｜状态是同步写的，POST 响应不会比它快")
        srv.MARKET_STATUS.unlink(missing_ok=True)
        begun = srv._market_begin()
        chk("_market_begin 立刻返回 running", begun["state"] == "running", str(begun))
        chk("文件里也立刻是 running", srv._market_status()["state"] == "running",
            str(srv._market_status()))
        chk("带开始时间", bool(begun.get("started_at")), str(begun))

        print("\n判据 26-6｜投递在跑时不能抢浏览器")
        srv.runner.status = lambda: {"alive": True, "pid": 123}  # type: ignore[assignment]
        code, body = call(base, "/api/market/refresh", {})
        chk("投递优先", code == 400 and "投递" in body.get("error", ""), f"{code} {body}")

        print("\n判据 26-7｜自动盯消息会让路给取数")
        chk("_auto_watch 里有 market running 判断",
            "_market_status().get(\"state\") == \"running\"" in
            Path(srv.__file__).read_text(encoding="utf-8"))
    finally:
        httpd.shutdown()
        srv.MARKET_FILE, srv.MARKET_STATUS, srv.runner.status = old_file, old_status, old_runner

    print(f"\n{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
