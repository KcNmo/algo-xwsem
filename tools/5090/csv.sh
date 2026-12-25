#!/usr/bin/env bash
# 首次建库或追加导入，复用正式特征库和缓存，不推进每日同步。
set -euo pipefail
runner="$(dirname "${BASH_SOURCE[0]}")/../run_phase1.sh"

usage() {
  cat <<'HELP'
用法  ./tools/5090/csv.sh [import] 输入方式 [选项]
  ./tools/5090/csv.sh --input /data/xwsem/imports/finished.csv --dry-run
  ./tools/5090/csv.sh --cos-key xwsem/manual/finished.csv --dry-run
  ./tools/5090/csv.sh --cos-prefix xwsem/manual/起始日_截止日/dt=YYYYMMDD/ --dry-run
  ./tools/5090/csv.sh status
输入方式三选一。COS 使用非 DMP 源桶，目录须有 _SUCCESS。
可直接首次建库，也可追加到已有成片库。首次正式导入会准备环境和模型。
追加导入可加 --with-report 评测并发布。去掉 --dry-run 后正式导入并发布，--local-only 仅本机提交。
HELP
}

case "${1:-}" in
  status) exec bash "$runner" "$@" ;;
  import) shift ;;
esac
case "${1:-}" in
  help|-h|--help) usage; exit 0 ;;
  -*) exec bash "$runner" import "$@" ;;
  *) usage >&2; exit 2 ;;
esac
