#!/bin/bash
# 定时任务入口：给 launchd / cron 调用，负责进入目录、确认代理在线、用虚拟环境的 Python 跑脚本、留一份运行日志。
# 之所以单独抽出来，是因为 launchd/cron 环境没有你的 shell 配置（PATH、代理变量都可能缺失），
# 把环境和路径都写死在这里，定时任务才不会因为“找不到 python”而静默失败。
#
# 使用场景说明：这台机器常在夜里开着（用户晚上工作），所以凌晨 1 点这个时间点
# 机器和 v2ray 通常都在线，不需要等待重连逻辑。代理万一不通就直接记日志退出，不占着进程干等。

set -u  # 变量未定义就报错；故意不用 -e，因为脚本失败也要留下日志

PROJECT_DIR="/Users/guogong/Doubao/chats/2026-11-27/new-chat-1"
cd "$PROJECT_DIR" || exit 1

mkdir -p logs
STAMP=$(date +%Y-%m-%d)
LOG_FILE="logs/run-${STAMP}.log"
PROXY_PORT=1087

echo "===== $(date '+%Y-%m-%d %H:%M:%S') 开始运行 =====" >> "$LOG_FILE"

# 只探端口，3 秒超时，不通就别白跑一趟
if ! nc -z -G 3 127.0.0.1 "$PROXY_PORT" >/dev/null 2>&1; then
    echo "===== $(date '+%Y-%m-%d %H:%M:%S') 代理未就绪（127.0.0.1:${PROXY_PORT} 连不上），本次跳过 =====" >> "$LOG_FILE"
    echo "Gemini 必须走代理，无法调用。手动双击桌面图标可随时补跑。" >> "$LOG_FILE"
    exit 4
fi

{
  # 必须写 python3.12：本机的 python / python3 会被环境拦到别的解释器，只有 python3.12 指向 3.12.8
  "$PROJECT_DIR/.venv/bin/python3.12" "$PROJECT_DIR/tech_brief.py" "$@"
  echo "===== 退出码 $? ====="
} >> "$LOG_FILE" 2>&1
