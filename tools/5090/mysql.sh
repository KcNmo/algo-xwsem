#!/usr/bin/env bash
# 同机直连或内网导出、5090 接收。已切换到 UDA 的库不能回切。
set -euo pipefail
runner="$(dirname "${BASH_SOURCE[0]}")/../run_phase1.sh"

case "${1:-}" in
  help|-h|--help)
    cat <<'HELP'
用法  ./tools/5090/mysql.sh [命令] [选项]
  ./tools/5090/mysql.sh                         同机直连，首次建库或更新
  ./tools/5090/mysql.sh update --reconcile      已建库后做完整对账
  ./tools/5090/mysql.sh daily --publish         同机更新、生成日报并发布
  ./tools/5090/mysql.sh update --preexported    5090 用内网机已导出的首次清单建库
  ./tools/5090/mysql.sh sync --batch 批次ID
  ./tools/5090/mysql.sh status                  查看共用库
内网导出机可用 setup-export、export 和 export-daily。分机时手动传输清单和同名摘要。
update、daily、sync 默认发布，增量评测加 --no-report 可跳过，--local-only 仅本机提交。已切换到 UDA 的库请用 uda.sh。
HELP
    exit 0 ;;
  status|setup-export|export-daily|sync) exec bash "$runner" "$@" ;;
  update|daily|all|resume|export) action=$1; shift ;;
  ''|-*) action=update ;;
  *) echo "不支持的 MySQL 命令，请查看 mysql.sh --help" >&2; exit 2 ;;
esac
exec bash "$runner" "$action" --mysql "$@"
