#!/usr/bin/env bash
set -eu

# 固定工作目录，并监听所有网卡的 5555 端口，支持局域网访问。
cd "$(dirname "$0")/.."
exec python -m uvicorn web_app.main:app --host 0.0.0.0 --port 5555
