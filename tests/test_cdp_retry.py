"""判据 30（SPEC 22）：输入事件超时恢复。

不连真浏览器：用假 send 模拟 CDP 的超时与成功，验证重试边界与幂等边界。
"""
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.cdp import Cdp, _is_input_timeout  # noqa: E402

ok = 0
def ck(name, cond):
    global ok
    assert cond, name
    ok += 1
    print("  ok", name)


class FakeCdp(Cdp):
    """只替换 send/eval/front 的假客户端，记录发出的输入事件序列。"""
    def __init__(self, script):
        # 不调用真 __init__ 的 websocket 部分，只保留计数与位置
        self.port = 9222
        self.ws = object()
        self._id = 0
        self._lock = asyncio.Lock()
        self._pos = (500.0, 400.0)
        self.script = list(script)      # 每项：'ok' / TimeoutError(...)
        self.events = []                # 记录 dispatchMouseEvent 的 type
        self.front_calls = 0

    async def send(self, method, params=None, timeout=20):
        if method == "Page.bringToFront":
            self.front_calls += 1
            return {}
        if method == "Input.dispatchMouseEvent":
            t = params.get("type", "")
            self.events.append(t)
            step = self.script.pop(0) if self.script else "ok"
            if isinstance(step, Exception):
                raise step
            return {}
        return {}

    async def human_move(self, x, y, steps=None):
        # 跳过真实轨迹，避免 20 次 mouseMoved 干扰事件序列
        self._pos = (float(x), float(y))


def inp_timeout():
    return TimeoutError("CDP Input.dispatchMouseEvent 超过 20s 未返回")


async def main():
    print("== _is_input_timeout 边界 ==")
    ck("输入超时可重试", _is_input_timeout(inp_timeout()))
    ck("eval 超时不可重试", not _is_input_timeout(TimeoutError("CDP Runtime.evaluate 超时")))
    ck("非超时不重试", not _is_input_timeout(RuntimeError("CDP Input.dispatchMouseEvent 失败")))

    print("== click 正常一次成功 ==")
    c = FakeCdp(["ok", "ok"])
    await c.click(100, 200)
    ck("一次点击 press+release 各一", c.events == ["mousePressed", "mouseReleased"])

    print("== press 超时 → 重试整个点击 ==")
    # 第1次 press 超时 → 重试；第2次 press+release 成功
    c = FakeCdp([inp_timeout(), "ok", "ok"])
    await c.click(100, 200)
    ck("press 超时后重新 press（未发出，幂等允许）",
       c.events == ["mousePressed", "mousePressed", "mouseReleased"])
    ck("重试前重新 bringToFront", c.front_calls == 2)

    print("== release 超时 → 只补 release，绝不重发 press ==")
    # press 成功，release 超时 → 补一次 release 成功
    c = FakeCdp(["ok", inp_timeout(), "ok"])
    await c.click(100, 200)
    ck("press 只出现一次", c.events.count("mousePressed") == 1)
    ck("release 补发共两次", c.events == ["mousePressed", "mouseReleased", "mouseReleased"])

    print("== release 反复超时 → 见好就收，抛出 ==")
    c = FakeCdp(["ok", inp_timeout(), inp_timeout(), inp_timeout()])
    raised = None
    try:
        await c.click(100, 200)
    except Exception as e:
        raised = e
    ck("最终抛出超时", raised is not None and _is_input_timeout(raised))
    ck("全程 press 仅一次", c.events.count("mousePressed") == 1)

    print("== move/wheel 走 _send_input 重试（幂等输入）==")
    c = FakeCdp([inp_timeout(), "ok"])
    await c.move(300, 400)
    ck("mouseMoved 超时后重试成功", c.events == ["mouseMoved", "mouseMoved"])
    c = FakeCdp([inp_timeout(), "ok"])
    await c.wheel(900)
    ck("mouseWheel 超时后重试成功", c.events == ["mouseWheel", "mouseWheel"])

    print("== front 失败不抛、返回 False ==")
    class FrontFail(FakeCdp):
        async def send(self, method, params=None, timeout=20):
            if method == "Page.bringToFront":
                self.front_calls += 1
                raise RuntimeError("bringToFront failed")
            return await super().send(method, params, timeout)
    c = FrontFail(["ok", "ok"])
    r = await c.front()
    ck("front 失败返回 False 而非抛异常", r is False)

    print(f"\n判据 30：{ok}/13 通过")


if __name__ == "__main__":
    asyncio.run(main())
