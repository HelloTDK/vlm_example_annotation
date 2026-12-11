#!/usr/bin/env bash
set -eu

# 使用与 start.sh 相同的工作目录，允许从任意位置执行。
cd "$(dirname "$0")/.."
project_dir="$(pwd -P)"

# 同时核对启动命令和工作目录，避免停止其他项目或模型服务。
for pid in $(pgrep -f '^([^ ]*/)?python[^ ]* -m uvicorn web_app[.]main:app( |$)' || true); do
    [ "$(readlink "/proc/$pid/cwd" 2>/dev/null || true)" = "$project_dir" ] || continue
    echo "正在停止服务，PID=$pid"
    kill -TERM "$pid" 2>/dev/null || { kill -0 "$pid" 2>/dev/null && exit 1; continue; }

    # 最多等待 30 秒正常退出；超时保留进程，避免强制中断正在处理的请求。
    for ((attempt = 0; attempt < 30; attempt++)); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "服务未能在 30 秒内退出，取消重启，请检查 web_app/logs/app.log。" >&2
        exit 1
    fi
done

# 复用原启动脚本及其日志配置，保持前台运行并正确接收 Ctrl+C。
echo "正在启动服务：http://localhost:5555"
exec bash web_app/start.sh
