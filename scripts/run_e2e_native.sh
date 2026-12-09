#!/usr/bin/env bash
# 本机（非 Docker）端到端实测入口：自动准备 Flask 后运行 scripts/e2e_native.py。
# Docker Compose 的交付运行方式见 README.md。
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"

if ! "$PY" -c "import flask" >/dev/null 2>&1; then
  echo "[run_e2e] 系统 Python 缺少 Flask，尝试安装 requirements.txt …"
  if "$PY" -m pip --version >/dev/null 2>&1; then
    "$PY" -m pip install -r requirements.txt
  elif command -v pip3 >/dev/null 2>&1; then
    pip3 install -r requirements.txt
  else
    echo "[run_e2e] 未找到 pip；请先创建虚拟环境并 pip install -r requirements.txt" >&2
    exit 1
  fi
fi

exec "$PY" scripts/e2e_native.py "$@"
