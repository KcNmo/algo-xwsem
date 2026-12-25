#!/usr/bin/env bash
# UDA 每日全量分区。手动 SQL 导出的 CSV 交给 csv.sh。
set -euo pipefail
runner="$(dirname "${BASH_SOURCE[0]}")/../run_phase1.sh"

case "${1:-}" in
  help|-h|--help)
    cat <<'HELP'
用法  ./tools/5090/uda.sh [update|daily|backfill|all|resume|status] [选项]
  ./tools/5090/uda.sh                              首次建库或更新，默认取北京时间昨天
  ./tools/5090/uda.sh update --dt YYYYMMDD          指定已完成的业务日分区
  ./tools/5090/uda.sh daily --publish               更新、生成日报并发布
  ./tools/5090/uda.sh backfill --days 15 --dry-run  预估向前回补 15 天
  ./tools/5090/uda.sh backfill --start-date YYYY-MM-DD --end-date YYYY-MM-DD --dry-run
  ./tools/5090/uda.sh status                        查看共用库和待续跑任务
update、daily 和 backfill 默认发布。增量默认评测，--no-report 跳过，回补按需使用 --with-report。--local-only 仅本机提交。回补预估后去掉 --dry-run 执行。
HELP
    exit 0 ;;
  status) exec bash "$runner" "$@" ;;
  update|daily|backfill|all|resume) action=$1; shift ;;
  ''|-*) action=update ;;
  *) echo "不支持的 UDA 命令，请查看 uda.sh --help" >&2; exit 2 ;;
esac
exec bash "$runner" "$action" --uda "$@"
