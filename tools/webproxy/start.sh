#!/bin/bash
# WebProxy - a browser the AI searches with.
# Keeps its profile in ~/.webproxy.

set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未找到 python3"
  exit 1
fi

if [ ! -f .installed ]; then
  echo "[1/2] 安装依赖..."
  python3 -m pip install -r requirements.txt -q
  echo "[2/2] 安装 Chromium..."
  python3 -m playwright install chromium
  touch .installed
fi

echo "启动 WebProxy..."
exec python3 server.py --port 8765 "$@"
