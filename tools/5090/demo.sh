#!/usr/bin/env bash
# 本地 CSV 只读筛选 → 独立特征库 → 聚类与逐日复核。默认使用已有模型和 COS SDK。
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export PYTHONUNBUFFERED=1
export PYTHONPATH="$PWD/src"
export PATH="$HOME/.venvs/xwsem-uv/bin:$PATH"
exec python3 -m tools.album_demo "$@"
