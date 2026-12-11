#!/bin/bash
# 一键启动：一个浏览器，两个标签
#   双击本文件即可。起一个专用 Chrome（BOSS + 求职台两个标签），求职台切在前台。
#   **不再另起系统默认浏览器**（本机是夸克）——那也是"多开一个浏览器"的来源。
#   关掉这个终端窗口，求职台就停了。
#
# 2026-12-08 三轮口径（同一天，前两轮都是我理解偏了）
#   1. 「工作台和 boss 同时打开」——错不在"开不开"，在焦点；
#   2. 「还是只启动了 8081，boss 没启动」——要两个都起；
#   3. 「你通过谷歌浏览器启动了，为什么还额外打开一个夸克」——要一个浏览器。
#   定稿：Chrome 里开两个标签（BOSS + 求职台），求职台切前台；不用 `open`。
#
# 顺序不能改：
#   1. 先起带调试端口的 Chrome —— 投递引擎要连它（只补「职位」列表页）
#   2. 再起 Web 服务 —— 页面要读它的接口
#   3. 最后开求职台标签 —— 服务没起来就打开会显示"无法连接"
#
# 2026-12-09 用户拍板：「只开职位页和求职台」。
#   以前第 1 步带 --chat，一启动就多一个「消息」页；点「开始投递」时
#   /api/run 也会再补一次。用户看到的既是"标签越开越多"，也是"点开始投递
#   自动弹出消息窗口"。消息页现在只由用户自己点 BOSS 右上角「消息」打开，
#   缺页时盯消息会显示"消息页没开"，不再算故障（SPEC 44.8 / 52）。

cd "$(dirname "$0")" || exit 1
clear

PORT=8081
CDP=9222
URL="http://127.0.0.1:$PORT"
PY="./.venv/bin/python"

echo "=============================================="
echo "   ai-boss · 求职台"
echo "=============================================="
echo

if [ ! -x "$PY" ]; then
  echo "✗ 找不到 $PY"
  echo "  请在项目目录里先建虚拟环境：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  echo
  read -n 1 -s -r -p "按任意键关闭..."
  exit 1
fi

# ---------------------------------------------------------------- 0. 模型自检
# 不阻断启动：页面本身能打开，用户在「设置」里补。但必须在窗口里说出来，
# 否则"聊天不回、开始投递报错"会被当成软件坏了。
MODEL_MSG=$($PY -c "import sys;sys.path.insert(0,'.');from src import apicfg;p=apicfg.probe(deep=False);print('；'.join(p['problems']))" 2>/dev/null)
if [ -n "$MODEL_MSG" ]; then
  echo "⚠ 模型 API 还没配好：$MODEL_MSG"
  echo "  打开页面后点右上角「设置」，填完点「保存并测试」。"
  echo
elif ! $PY -c "import sys;sys.path.insert(0,'.');from src import apicfg;p=apicfg.status();sys.exit(0 if p['checked'] else 1)" >/dev/null 2>&1; then
  echo "· 模型 API 填好了，但还没有实测通过"
  echo "  打开页面点右上角「设置」→「保存并测试」跑一次，确认两项都通。"
  echo
fi

# ---------------------------------------------------------------- 1. 浏览器
# 端口活着 ≠ BOSS 还在。用户把 BOSS 标签关掉、只留求职台那一个页时，端口照样通，
# 旧逻辑就打印"✓ 已连接"却没开任何 BOSS 页——表现就是"重启了求职台，BOSS 没跟着开"
# （2026-12-05 15:22 实撞）。统一交给 src.browser：
#   端口不在 → 拉起；端口在但没有职位**列表**页 → 补一个。
# 2026-12-09：不再带 --chat（只开职位页和求职台，SPEC 44.8）。
echo "▶ 检查 BOSS 浏览器（调试端口 ${CDP}）..."
if ! $PY -m src.browser "$CDP"; then
  echo
  echo "  浏览器没起来，或者端口在但 BOSS 页补不上。"
  echo "  页面还是能打开，但「开始投递」用不了。"
  echo "  日志：data/chrome-start.log"
fi
echo

# ---------------------------------------------------------------- 2. 服务
WAS_RUNNING=0
if curl -s --max-time 2 "$URL/api/ping" >/dev/null 2>&1; then
  WAS_RUNNING=1
  echo "✓ 求职台服务已在运行"
else
  echo "▶ 启动求职台服务..."
  "$PY" web/server.py --port "$PORT" &
  SPID=$!
  OK=0
  for _ in $(seq 1 40); do
    sleep 0.3
    if curl -s --max-time 1 "$URL/api/ping" >/dev/null 2>&1; then OK=1; break; fi
  done
  if [ "$OK" != "1" ]; then
    echo "✗ 服务 12 秒内没起来，看上面的报错"
    echo
    read -n 1 -s -r -p "按任意键关闭..."
    exit 1
  fi
  echo "✓ 服务已就绪"
fi
echo

# ---------------------------------------------------------------- 3. 求职台（同一个 Chrome）
# 以前这里是 `open "$URL"`：那走的是**系统默认浏览器**（本机是夸克），而投递用的
# Chrome 是另一个带独立 profile 的实例——于是弹两个 App、两个 Dock 图标，用户直接
# 问「你通过谷歌浏览器启动了，为什么还会额外打开一个夸克」。
# 现在把求职台开成那个 Chrome 里的一个标签并切到前台：一个浏览器，两个标签。
# 退回条件是 CDP 开不出来（比如别人占着端口）：这时宁可多开一个浏览器，也不能让
# 用户对着终端窗口找网址。
PANEL="$URL/"
if ! $PY -m src.browser "$CDP" --panel "$PANEL"; then
  echo
  echo "· 没能在专用 Chrome 里开求职台，退回系统默认浏览器"
  open "$PANEL"
fi
echo "=============================================="
echo "  求职台：$URL"
echo "  关闭本窗口即停止服务"
echo "=============================================="
echo

if [ "$WAS_RUNNING" = "1" ]; then
  read -n 1 -s -r -p "服务本来就在跑，按任意键关闭本窗口（服务不受影响）..."
  exit 0
fi

# 前台等待，日志直接打在窗口里；Ctrl-C 或关窗口都会停
wait "$SPID"
