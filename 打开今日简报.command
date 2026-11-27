#!/bin/bash
# 桌面快捷方式调用的入口。
# 三种情况：
#   1) 今天已有简报，且没要求重跑 → 直接浏览器打开 HTML（纯本地文件，断网、关代理都能看）
#   2) 今天还没有 → 先探测代理，通了才生成，不通就立刻提示，不让人白等 1-2 分钟
#   3) 带 --new → 强制重新生成（同样先探测代理）
# 注意：必须写 python3.12，不能写 python 或 python3 ——
# 本机的 python / python3 会被环境拦截到另一个解释器，只有 python3.12 指向真正的 3.12.8。

PROJECT_DIR="/Users/guogong/Doubao/chats/2026-11-27/new-chat-1"
cd "$PROJECT_DIR" || { echo "找不到项目目录：$PROJECT_DIR"; read -n 1 -s -r -p "按任意键关闭"; exit 1; }

TODAY=$(date +%Y-%m-%d)
MD="briefings/${TODAY}-科技简报.md"
HTML="briefings/${TODAY}-科技简报.html"
FORCE=0
[ "${1:-}" = "--new" ] && FORCE=1

# 只探端口，不耗流量，3 秒超时
proxy_alive() {
    nc -z -G 3 127.0.0.1 1087 >/dev/null 2>&1
}

render_html_if_missing() {
    if [ ! -f "$HTML" ] && [ -f "$MD" ]; then
        ./.venv/bin/python3.12 -c "import sys; sys.path.insert(0,'.'); import tech_brief as tb; from pathlib import Path; tb.write_html(Path('$MD'))" 2>/dev/null
    fi
}

open_brief() {
    if [ -f "$HTML" ]; then
        open "$HTML"; echo "已打开阅读版：$HTML"
    elif [ -f "$MD" ]; then
        open "$MD";  echo "已打开原文件：$MD"
    else
        echo "今天还没有简报文件。"
        return 1
    fi
}

# ---------- 情况 1：今天已有简报 → 纯本地打开，完全不碰网络 ----------
if [ -f "$MD" ] && [ "$FORCE" = "0" ]; then
    render_html_if_missing
    open_brief
    echo
    echo "（想重新生成今天的：./打开今日简报.command --new）"
    sleep 2
    exit 0
fi

# ---------- 情况 2 / 3：要生成 → 先确认代理在线 ----------
if ! proxy_alive; then
    echo "v2ray 没在运行（127.0.0.1:1087 连不上），现在无法调用 Gemini 生成新简报。"
    echo
    echo "请先启动 V2rayU 并连上节点，再双击本图标。"
    echo "注意：已经生成过的旧简报不受影响，双击照样能看，只是不能出今天这份。"
    echo
    LATEST=$(ls -t briefings/*.html 2>/dev/null | head -1)
    [ -n "$LATEST" ] && echo "最近一份已生成的是：$LATEST"
    osascript -e 'display notification "v2ray 未运行，无法生成新的简报" with title "科技简报"' >/dev/null 2>&1
    read -n 1 -s -r -p "按任意键关闭窗口"
    exit 3
fi

echo "正在生成 ${TODAY} 的科技简报，大约 1-2 分钟（抓取 16 个源 + 调模型）……"
echo
./.venv/bin/python3.12 tech_brief.py
STATUS=$?
if [ $STATUS -ne 0 ]; then
    echo
    echo "生成失败（退出码 $STATUS）。日志在：logs/tech_brief-${TODAY}.log"
    echo "常见原因：① 代理节点连不上 ② GEMINI_API_KEY 失效"
    osascript -e 'display notification "简报生成失败，请查看 logs 目录" with title "科技简报"' >/dev/null 2>&1
    read -n 1 -s -r -p "按任意键关闭窗口"
    exit $STATUS
fi

render_html_if_missing
open_brief
sleep 2
