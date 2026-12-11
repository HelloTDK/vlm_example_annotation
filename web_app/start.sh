#!/usr/bin/env bash
set -eu

# 固定工作目录，并监听所有网卡的 5555 端口，支持局域网访问。
cd "$(dirname "$0")/.."
# 访问、运行和模型错误统一写入项目日志目录，轮转规则由 logging.json 管理。
mkdir -p web_app/logs
exec python -m uvicorn web_app.main:app --host 0.0.0.0 --port 5555 --log-config web_app/logging.json
