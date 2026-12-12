"""判据 128/129：测试进程不写生产日志（SPEC 77）。

现场（2026-12-11）：一天 670 次「日志系统已初始化」，而真机起跑只有几十次——
其余全是 `python tests/xxx.py`。按测试替身词切窗口，单日可辨识污染 2216 行，
其中还夹着完整的「第 1 轮结束 / 累计 N」批次记录，核成绩时必须手工切掉。

这组测试量四件事：

  1. 本进程（tests/*.py）解析出的日志目录是 `data/logs/_tests/`
  2. 解析结果写回了 `AIBOSS_LOG_DIR`，子进程能继承（`test_browser_empty.py`
     起的 `python -m src.browser --selftest` 的 argv[0] 不在 tests/ 下）
  3. 非测试进程（argv[0] 是 cdp_run.py）仍解析到 `data/logs/`
  4. 真打一行日志，落到 `_tests/`，生产文件行数不变

运行：`.venv/bin/python tests/test_log_isolation.py`
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import logger  # noqa: E402

FAIL = 0
PROD_LOG = ROOT / "data" / "logs"


def chk(name: str, ok: bool, detail: str = "") -> None:
    global FAIL
    if ok:
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  {detail}")


def prod_lines() -> int:
    """生产日志目录下所有文件的总行数（不含 _tests 子目录）。"""
    n = 0
    if not PROD_LOG.exists():
        return 0
    for f in PROD_LOG.glob("*.log"):
        try:
            n += sum(1 for _ in f.open("r", encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return n


def main() -> int:
    print("== 测试进程的日志目录 ==")
    chk("LOG_DIR 落在 data/logs/_tests/",
        logger.LOG_DIR == ROOT / "data" / "logs" / "_tests", str(logger.LOG_DIR))
    chk("_is_test_process() 为真", logger._is_test_process() is True)
    chk("解析结果写回了 AIBOSS_LOG_DIR（子进程要继承这个）",
        os.environ.get("AIBOSS_LOG_DIR") == str(logger.LOG_DIR),
        os.environ.get("AIBOSS_LOG_DIR") or "(空)")

    print("\n== 非测试进程仍写生产目录 ==")
    real_argv0, real_env = sys.argv[0], os.environ.pop("AIBOSS_LOG_DIR", None)
    try:
        sys.argv[0] = str(ROOT / "cdp_run.py")
        chk("_is_test_process() 为假", logger._is_test_process() is False)
        chk("回落到 data/logs/", logger._resolve_log_dir() == PROD_LOG,
            str(logger._resolve_log_dir()))
        # 环境变量优先于判定：显式指定就必须用它（排查时要用）
        os.environ["AIBOSS_LOG_DIR"] = str(ROOT / "data" / "logs" / "_custom")
        chk("AIBOSS_LOG_DIR 优先于一切",
            logger._resolve_log_dir() == ROOT / "data" / "logs" / "_custom",
            str(logger._resolve_log_dir()))
    finally:
        os.environ.pop("AIBOSS_LOG_DIR", None)
        if real_env is not None:
            os.environ["AIBOSS_LOG_DIR"] = real_env
        sys.argv[0] = real_argv0

    print("\n== 子进程继承（SPEC 77.3） ==")
    code = ("import sys;sys.path.insert(0, %r);"
            "from src import logger;print(logger.LOG_DIR)") % str(ROOT)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=60, env=dict(os.environ))
    got = (out.stdout or "").strip().splitlines()[-1] if out.stdout.strip() else ""
    chk("子进程解析到同一个 _tests/ 目录",
        got == str(ROOT / "data" / "logs" / "_tests"), f"got={got!r} err={out.stderr[:80]}")

    print("\n== 真打一行日志：不落到生产文件 ==")
    before = prod_lines()
    logger.info("判据 128 探针：这一行只应出现在 _tests/")
    after = prod_lines()
    chk(f"生产日志行数不变（{before} → {after}）", before == after, f"{before}→{after}")
    tf = logger.LOG_FILE
    hit = 0
    if tf.exists():
        hit = sum(1 for line in tf.open("r", encoding="utf-8", errors="replace")
                  if "判据 128 探针" in line)
    chk("_tests/ 文件里能找到这一行", hit >= 1, f"{tf} 命中 {hit} 次")

    print(f"\n失败 {FAIL} 条")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
