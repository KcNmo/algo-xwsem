#!/usr/bin/env bash
# 仅使用正式库已提交的向量，无需下载原片或加载模型。
set -euo pipefail
runner="$(dirname "${BASH_SOURCE[0]}")/../run_phase1.sh"
case "${1:-}" in
  --help|-h|help)
    cat <<'HELP'
./tools/5090/evaluate.sh --query-id ID [--query-id ID ...] [--local-only] [--cos-only]
./tools/5090/evaluate.sh publish --report 报告目录 [--cos-only]
./tools/5090/evaluate.sh get [--batch-id 批次ID | --asset-id 素材ID [--scope-id 授权域] [--detail]]
按同一授权域查询历史库，整批排除互评。默认发布，get 无参数时读取最新日报。
HELP
    exit 0 ;;
  get)
    shift
    cd "$(dirname "${BASH_SOURCE[0]}")/../.."
    export XWSEM_READBACK=cos
    exec .venv/bin/xwsem report-get "$@" ;;
  publish) shift; exec bash "$runner" publish-report "$@" ;;
esac
for arg in "$@"; do
  if [[ $arg == --query-id ]]; then exec bash "$runner" report "$@"; fi
done
echo "请至少指定一个 --query-id，或查看 evaluate.sh --help" >&2
exit 2
