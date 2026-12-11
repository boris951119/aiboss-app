"""飞轮必须拿「正在跑」的 cdp_run，不许二次 import（SPEC §68 / 判据 101）。

2026-12-10 23:22 实撞：`python cdp_run.py` 时模块名是 `__main__`，
`src/autotune.py` 函数体内 `import cdp_run` 会从磁盘再执行一遍 cdp_run.py，
而 `src.*` 是启动时缓存的旧版 → 新调用方配旧函数：

    resolve_floors() takes from 2 to 4 positional arguments but 5 were given

本测试盯三件事：① 有 `__main__` 且属性齐 → 用它且不产生第二次 import；
② 属性不齐 → 回退 import；③ 源码里只允许一处 `import cdp_run`（都在
`_cdp_module` 内），防止以后又被人写回函数体里。

用 `python3 tests/test_cdp_module.py` 跑，全部断言为真时退出码 0。
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import autotune  # noqa: E402

FAILED = []


def check(name: str, got, want=True) -> None:
    ok = got == want
    if not ok:
        FAILED.append(name)
    print(f"{'PASS' if ok else 'FAIL'}  {name}"
          + ("" if ok else f"   got={got!r} want={want!r}"))


def fake_main(**attrs) -> types.ModuleType:
    m = types.ModuleType("__main__")
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _judge_band(group=None):  # 占位，内容无所谓
    return {"by_city": {}, "min": 0}


class CdpRunner:  # 占位
    pass


real_main = sys.modules.get("__main__")
real_cdp = sys.modules.pop("cdp_run", None)

try:
    # ------------------------------------------------------------ 情形 1
    print("--- ① __main__ 属性齐：直接用它，且不发生第二次 import ---")
    m = fake_main(_judge_band=_judge_band, CdpRunner=CdpRunner)
    sys.modules["__main__"] = m
    got = autotune._cdp_module()
    check("返回的对象就是运行中的那个模块", got is m)
    check("没有把 cdp_run 再 import 进来", "cdp_run" in sys.modules, False)

    # ------------------------------------------------------------ 情形 2
    print("--- ② __main__ 只带 _judge_band（缺 CdpRunner）：回退 import ---")
    sys.modules["__main__"] = fake_main(_judge_band=_judge_band)
    got = autotune._cdp_module()
    check("回退到 import 的 cdp_run", got is sys.modules.get("cdp_run"))

    # ------------------------------------------------------------ 情形 3
    print("--- ③ __main__ 两个属性都没有（pytest / -m 包装层）：回退 import ---")
    sys.modules.pop("cdp_run", None)
    sys.modules["__main__"] = fake_main()
    got = autotune._cdp_module()
    check("回退到 import 的 cdp_run", got is sys.modules.get("cdp_run"))

    # ------------------------------------------------------------ 情形 4
    print("--- ④ 源码里只允许一处 import cdp_run ---")
    src = (Path(autotune.__file__)).read_text(encoding="utf-8")
    # 只数真正的语句行：文档字符串里提到 `import cdp_run` 不算
    stmts = [ln.strip() for ln in src.splitlines() if ln.strip() == "import cdp_run"]
    check("`import cdp_run` 语句条数", len(stmts), 1)
finally:
    if real_main is not None:
        sys.modules["__main__"] = real_main
    if real_cdp is not None:
        sys.modules["cdp_run"] = real_cdp

print()
if FAILED:
    print(f"FAILED {len(FAILED)}: {FAILED}")
    sys.exit(1)
print("ALL PASS")
