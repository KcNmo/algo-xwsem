#!/usr/bin/env bash
# 单机八卡离线作业。断点由原始导出摘要、分片清单和素材库提交记录决定。
set -euo pipefail
set +x
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PYTHONUNBUFFERED=1
export XWSEM_DATA_ROOT="${XWSEM_DATA_ROOT:-/data/xwsem}"
[[ $XWSEM_DATA_ROOT == /* ]] || { echo "XWSEM_DATA_ROOT 须为绝对路径" >&2; exit 1; }
root=$XWSEM_DATA_ROOT
library="$root/library"
state="$root/state/sync.json"
logs="$root/logs/dt=$(TZ=Asia/Shanghai date +%Y%m%d)"
bootstrap="$root/tmp/bootstrap"
weights="$root/weights"
if [[ -z ${ZYB_CLUSTER_TYPE+x} ]]; then export ZYB_CLUSTER_TYPE=docker; fi

usage() {
  cat <<'HELP'
用法  bash tools/run_phase1.sh 命令 [选项]
按来源执行  ./tools/5090/uda.sh、./tools/5090/mysql.sh、./tools/5090/csv.sh（各支持 --help）
  update             5090 从 UDA 全量分区首次建库或每日更新，默认发布至 COS
  backfill           回补历史到同一正式库，默认发布，保留每日进度
  import             用本地或 COS 源桶 CSV 首次建库或追加导入，默认发布，保留每日进度
  all / resume       首次建库或自动续跑，默认到建库，不执行每日同步
  setup models export check smoke full init report
                     以上为首次流程的顺序，任选一个名称可单独执行
  setup-export       仅安装内网导出机环境
  setup-storage      仅安装 COS、ZOS 验收依赖，无需 GPU、模型或 MySQL
  source-check       从历史清单读取一条真实原片，下载校验后清理临时文件
  storage-check      写入两个合成对象，分别经 COS 和 ZOS 下载并核对
  publish            将现有素材库及当前附带的报告归档至 DMP 私有桶并回读
  publish-report     用 --report 目录 单独补发已有报告
  daily              UDA 每日更新并生成日报，执行一次
  export-daily       内网机按 state/sync.json 导出增量
  sync --batch 名称  GPU 机接收 exports/dt=YYYYMMDD/<名称>.jsonl 和同名摘要
  status             查看本机已有文件和最近提交，不启动任务
选项
  --dt YYYYMMDD            UDA 完整业务日，默认北京时间昨天，续跑使用原日
  --days N                 在连续覆盖起点之前回补 N 天
  --start-date YYYY-MM-DD --end-date YYYY-MM-DD  回补指定日期，含两端
  --all-history            按月回补剩余历史
  --input 文件.csv         import 读取本地 CSV
  --cos-key 对象键         import 读取非 DMP 桶的单个 CSV
  --cos-prefix 目录        import 读取源桶含 _SUCCESS 的 CSV 分片目录
  --dry-run                仅预估回补或导入，不下载原视频或发布
  --allow-shrink           核实异常缩量后与 --dt 一起使用
  --uda                    只用 UDA 全量分区，不接续 MySQL 批次
  --mysql                  旧 MySQL 导出、建库或每日同步，已切换 UDA 的库不可回切
  --from 阶段 --to 阶段   指定 all / resume 的起止阶段，包含两端
  --preexported           仅使用已上传的首次批次清单和摘要，禁止访问数据库
  --offline-models        仅使用本地 weights/，仍执行 doctor
  --local-media 目录      使用按 COS Key 存放的原片镜像
  --public-media          尝试公开读取原片，免原片密钥，DMP 凭证规则不变
  --query-id ID           指定报告的成片 ID，可重复指定，整批排除互评
  --install-system        setup 时通过 apt 安装 FFmpeg、tmux 和 python3-venv
  --publish               显式发布，update、daily、sync、report、import、backfill 默认发布
  --local-only            只写本机，不上传特征和报告
  --with-report           追加导入、回补时同时生成报告
  --no-report             跳过重复度评测
  --reconcile             同机增量或分机导出时执行完整对账
  --cos-only              仅用 COS 回读，不能作为 ZOS 边车通过的依据
详见 docs/phase1-tencent-cloud-5090.md，凭证通过环境变量或终端输入。
HELP
}

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
stages=(setup models export check smoke full init report)
command_name=${1:-help}
case "$command_name" in help|-h|--help) usage; exit 0 ;; esac
shift
uda=0 source_mode= dry_run=0 shrink=0 dt=
query_ids=()
with_report=0 report_dir=
history_args=()
csv_args=()
uda_args=()
first= last= preexported=0 offline=0 install_system=0 publish=0 local_only=0 no_report=0 reconcile=0 public_media=0 query_id= batch= mirror=
while (( $# )); do
  case "$1" in
    --input|--cos-key|--cos-prefix)
      [[ -n ${2:-} && $2 != --* ]] || die "$1 缺少参数"
      (( ! ${#csv_args[@]} )) || die "CSV 输入方式只能选一种"
      csv_args=("$1" "$2")
      shift 2 ;;
    --dt|--days|--start-date|--end-date)
      [[ -n ${2:-} && $2 != --* ]] || die "$1 缺少参数"
      if [[ $1 == --dt ]]; then dt=$2; else history_args+=("$1" "$2"); fi
      shift 2 ;;
    --all-history) history_args+=("$1"); shift ;;
    --dry-run) dry_run=1; shift ;;
    --allow-shrink) shrink=1; shift ;;
    --uda|--mysql)
      [[ -z $source_mode || $source_mode == "${1#--}" ]] || die "--uda 与 --mysql 互斥"
      source_mode=${1#--}
      shift ;;
    --from|--to|--local-media|--query-id|--batch|--report)
      [[ -n ${2:-} && $2 != --* ]] || die "$1 缺少参数"
      case "$1" in
        --from) first=$2 ;;
        --to) last=$2 ;;
        --local-media) mirror=$2 ;;
        --query-id) query_id=$2; query_ids+=("$2") ;;
        --report) report_dir=$2 ;;
        --batch) batch=$2 ;;
      esac
      shift 2 ;;
    --preexported) preexported=1; shift ;;
    --offline-models) offline=1; shift ;;
    --public-media) public_media=1; export XWSEM_COS_DOWNLOAD_MODE=public; shift ;;
    --install-system) install_system=1; shift ;;
    --publish) publish=1; shift ;;
    --local-only) local_only=1; shift ;;
    --no-report) no_report=1; shift ;;
    --with-report) with_report=1; shift ;;
    --reconcile) reconcile=1; shift ;;
    --cos-only) export XWSEM_READBACK=cos; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知选项 $1，请使用 --help" ;;
  esac
done
if (( public_media )) && [[ -n $mirror ]]; then
  die "--public-media 和 --local-media 只能选择一种原片读取方式"
fi

if (( with_report && no_report )); then die "--with-report 和 --no-report 互斥"; fi
if (( with_report )) && [[ $command_name != import && $command_name != backfill ]]; then
  die "--with-report 仅用于 import 和 backfill"
fi
if [[ $command_name == publish-report ]]; then
  [[ -n $report_dir && $local_only == 0 ]] || die "publish-report 需要 --report 目录，不接受 --local-only"
elif [[ -n $report_dir ]]; then die "--report 仅用于 publish-report"; fi
if (( local_only && publish )); then die "--local-only 与 --publish 互斥"; fi
if [[ $source_mode == uda ]] && (( preexported )); then die "--uda 与 --preexported 互斥"; fi
case "$command_name" in
  update|daily|all|resume)
    if [[ $source_mode != mysql ]] && (( ! preexported )); then uda=1; fi ;;
  backfill|import)
    [[ $source_mode != mysql ]] && (( ! preexported && ! reconcile )) || die "$command_name 不接受 MySQL 批次或全量对账"
    [[ $command_name != import || -z $source_mode ]] || die "import 仅接受 CSV 清单"
    uda=1 ;;
  export) [[ $source_mode != uda ]] || die "UDA 首次导出请用 tools/5090/uda.sh all --from export --to check" ;;
  *) [[ -z $source_mode ]] || die "$command_name 不接受 --$source_mode" ;;
esac
if [[ $command_name != import ]] && (( ${#csv_args[@]} )); then
  die "CSV 输入仅用于 import"
fi
if [[ $command_name != backfill ]] && (( ${#history_args[@]} )); then die "日期范围仅用于 backfill"; fi
if [[ $command_name == backfill || $command_name == import ]]; then
  if [[ $command_name == import ]]; then
    (( ${#csv_args[@]} )) || die "请指定 --input、--cos-key 或 --cos-prefix"
    [[ -z $dt ]] && (( ! shrink )) || die "import 不接受 --dt 或 --allow-shrink"
  else
    [[ -f $state ]] || die "请先创建正式库再回补"
    (( ${#history_args[@]} )) || die "请指定 --days、--all-history 或起止日期"
  fi
  (( ! dry_run || ! publish )) || die "--dry-run 不发布"
  if (( ! local_only && ! dry_run )); then publish=1; fi
  if (( ! with_report )); then no_report=1; fi
elif (( dry_run )); then
  die "--dry-run 仅用于 backfill 或 import"
fi
if [[ -n $dt ]] || (( shrink )); then
  (( uda )) || die "--dt 和 --allow-shrink 仅用于 UDA 任务"
  [[ $dt =~ ^[0-9]{8}$ ]] || die "请指定 --dt YYYYMMDD"
  uda_args+=(--dt "$dt")
  if (( shrink )); then uda_args+=(--allow-shrink); fi
fi
case "$command_name" in
  update|daily|sync|report)
    if (( ! local_only )); then publish=1; fi ;;
esac
if [[ $command_name == update ]]; then
  if [[ -f $state ]]; then
    command_name=daily
  elif [[ -f $library/latest.json ]]; then
    die "已存在正式库，请先执行 xwsem restore-state --library $library"
  else
    no_report=1
    command_name=resume
  fi
fi
if (( reconcile )) && [[ $command_name != daily && $command_name != export-daily ]]; then
  die "--reconcile 需要已建库的 daily、update 或 export-daily"
fi

case "$command_name" in
  all|resume)
    if [[ $command_name == resume && -z $first && ( -z $last || $last == report || $last == init ) && -x .venv/bin/xwsem ]]; then
      if [[ -f "$bootstrap"/snapshot/manifest.json ]]; then first=init
      elif [[ -f "$bootstrap"/run.json ]]; then first=full
      elif [[ -f "$root"/tmp/smoke/run.json ]]; then first=smoke
      fi
    fi
    first=${first:-setup}
    last=${last:-init}
    if (( no_report )) && [[ $last == report ]]; then last=init; fi
    steps=()
    active=0
    for name in "${stages[@]}"; do
      if [[ $name == "$first" ]]; then active=1; fi
      if (( active )); then steps+=("$name"); fi
      if [[ $name == "$last" && $active == 1 ]]; then active=2; break; fi
    done
    [[ $active == 2 ]] || die "无效阶段范围 $first 到 $last" ;;
  setup|setup-export|setup-storage|source-check|storage-check|publish|publish-report|models|export|check|smoke|full|init|report|daily|export-daily|sync|status|backfill|import)
    [[ -z $first && -z $last ]] || die "--from 和 --to 仅用于 all 或 resume"
    steps=("$command_name") ;;
  *) die "未知命令 $command_name，请使用 --help" ;;
esac
if (( publish )) && [[ " ${steps[*]} " != *" init "* && $command_name != daily && $command_name != sync && $command_name != report && $command_name != backfill && $command_name != import ]]; then
  die "--publish 用于包含 init 的流程、daily、sync 或 report。已建库请单独运行 publish"
fi
if [[ $command_name == sync ]]; then
  [[ $batch =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || die "请用 --batch 指定不含目录和扩展名的批次名"
elif [[ -n $batch ]]; then
  die "--batch 仅用于 sync"
fi
if (( preexported )) && [[ $command_name == daily || $command_name == export-daily ]]; then
  die "--preexported 禁止访问数据库，分机增量请使用 sync --batch"
fi

py=.venv/bin/python
cli=.venv/bin/xwsem
if [[ $command_name == import && ! -f $state ]]; then
  [[ ! -f $library/latest.json ]] || die "已存在正式库，请先执行 xwsem restore-state --library $library"
  if (( ! dry_run )); then
    steps=(setup models import)
  elif [[ ! -x $py || ! -x $cli ]]; then
    steps=(setup-storage import)
  fi
fi
if [[ $command_name == status ]]; then
  printf '项目目录 %s\n数据目录 %s\n' "$PWD" "$root"
  for file in "$cli" "$weights/revisions.json" "$bootstrap/run.json" "$bootstrap/snapshot/manifest.json" \
              "$library/latest.json" "$state"; do
    if [[ -f $file ]]; then echo "已存在  $file"; else echo "未发现  $file"; fi
  done
  if [[ -f $state ]]; then
    python3 -m json.tool "$state"
    if [[ -x $py ]]; then "$py" -m tools.uda status; fi
  elif [[ -f $root/state/uda-pending.json ]]; then
    echo "首次建库待续跑，请使用原命令"
    python3 -m json.tool "$root/state/uda-pending.json"
  fi
  if [[ -f $logs/phase1.log ]]; then tail -n 5 "$logs/phase1.log"; fi
  exit 0
fi

mkdir -p "$root/exports" "$root/state" "$root/tmp" "$logs"
export TMPDIR="$root/tmp"
# 子进程对继承的打开文件加锁，主 Shell 一直持有同一描述符，进程退出自动释放。
exec 9>>"$root/state/.phase1.lock"
python3 -c 'import fcntl
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit("已有一期任务在执行，请稍后重试")'
if [[ ! -f $state && -f $root/state/uda-pending.json && $command_name != import ]]; then
  case " ${steps[*]} " in
    *" export "*|*" full "*|*" init "*) die "有待续跑的首次 CSV 批次，请用 tools/5090/csv.sh 重试原命令" ;;
  esac
fi
log() {
  printf '[%s] %s\n' "$(date '+%F %T')" "$*" | tee -a "$logs"/phase1.log
}
on_exit() {
  local rc=$?
  if (( rc )); then log "阶段 ${stage:-准备} 失败 (退出码 $rc)，处理后重试原命令。"; fi
}
trap on_exit EXIT

install_env() {
  local extras=export
  if [[ $stage == setup-storage ]]; then extras=cos; fi
  if (( install_system )); then
    if (( EUID == 0 )); then
      apt-get update
      apt-get install -y ffmpeg tmux python3-venv
    else
      sudo apt-get update
      sudo apt-get install -y ffmpeg tmux python3-venv
    fi
  fi
  if [[ $stage == setup ]]; then
    extras=gpu,cos,export
    nvidia-smi --query-gpu=index,name,memory.free,driver_version --format=csv
    df -h "$root"
    df -i "$root"
    command -v ffmpeg && command -v ffprobe || die "缺少 FFmpeg 或 ffprobe，可给 setup 加 --install-system"
  fi
  export PATH="$HOME/.venvs/xwsem-uv/bin:$PATH"
  if ! command -v uv >/dev/null; then
    python3 -m venv "$HOME/.venvs/xwsem-uv"
    "$HOME/.venvs/xwsem-uv/bin/python" -m pip install uv
  fi
  if [[ ! -x $py ]]; then uv venv --python 3.12; fi
  "$py" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3,12) else "已有 .venv 需要 Python 3.12")'
  if [[ $stage == setup ]]; then
    uv pip install --python "$py" torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 \
      --index-url https://download.pytorch.org/whl/cu128
  fi
  uv pip install --python "$py" -e ".[$extras]"
  uv pip check --python "$py"
  cp pyproject.toml ".venv/.$stage.toml"
}

credentials() {
  local key
  for key in "$@"; do
    if [[ -z ${!key:-} ]]; then
      [[ -t 0 ]] || die "缺少环境变量 $key"
      read -rsp "请输入 $key " "$key"
      echo
      [[ -n ${!key} ]] || die "$key 不能为空"
      export "$key"
    fi
  done
}

database() {
  # 上一次已导出的批次可以脱离 MySQL 重试。
  local pending
  if [[ $stage == daily || $stage == export-daily ]]; then
    pending=$("$py" -m tools.phase1_artifacts pending mysql)
    if [[ -n $pending ]]; then return; fi
  fi
  if [[ -z ${XWSEM_DB_PASSWORD:-} ]] && ! "$py" -c 'from tools.export_snapshot import CONFIG,load_config
raise SystemExit(0 if load_config(CONFIG).get("db",{}).get("password") else 1)'; then
    credentials XWSEM_DB_PASSWORD
  fi
}

media_args=()
media_ready=0
media() {
  local auth
  if (( media_ready )); then return; fi
  if [[ -n $mirror ]]; then
    [[ -d $mirror ]] || die "原片镜像目录不存在 $mirror"
    media_args=(--local-media "$mirror")
  else
    auth=$("$py" -m tools.storage_check source-credentials)
    if [[ $auth != missing ]]; then media_ready=1; return; fi
    credentials XWSEM_COS_SECRET_ID XWSEM_COS_SECRET_KEY
    if [[ -t 0 && -z ${XWSEM_COS_TOKEN:-} ]]; then
      read -rsp "临时凭证请输入 XWSEM_COS_TOKEN，长期凭证直接回车 " XWSEM_COS_TOKEN
      echo
      if [[ -n $XWSEM_COS_TOKEN ]]; then export XWSEM_COS_TOKEN; else unset XWSEM_COS_TOKEN; fi
    fi
  fi
  media_ready=1
}

output_credentials() {
  local auth
  auth=$("$py" -m tools.storage_check output-credentials)
  if [[ $auth == missing ]]; then
    credentials XWSEM_OUTPUT_SECRET_ID XWSEM_OUTPUT_SECRET_KEY
    if [[ -t 0 && -z ${XWSEM_OUTPUT_TOKEN:-} ]]; then
      read -rsp "DMP 临时凭证请输入 XWSEM_OUTPUT_TOKEN，长期凭证直接回车 " XWSEM_OUTPUT_TOKEN
      echo
      export XWSEM_OUTPUT_TOKEN
    fi
  fi
}

checked=0
check_history() {
  if (( ! checked )); then
    "$py" -m tools.phase1_artifacts check "$dt" "$source_mode"
    checked=1
  fi
}

for stage in "${steps[@]}"; do
  log "开始 $stage"
  case "$stage" in
    setup|setup-export|setup-storage)
      if [[ $command_name != "$stage" && -x $cli && -x $py ]] &&
          cmp -s pyproject.toml ".venv/.$stage.toml" && (( ! install_system )); then
        echo "复用已安装环境 .venv"
      else
        install_env
      fi
      log "完成 $stage"
      continue ;;
  esac
  [[ -x $py && -x $cli ]] || die "缺少项目虚拟环境，请先运行 setup，内网导出机运行 setup-export"
  case "$stage" in
    source-check)
      media
      "$py" -m tools.storage_check source --query-id "$query_id" ${media_args[@]+"${media_args[@]}"} \
        2>&1 | tee -a "$logs"/source-check.log ;;
    storage-check)
      output_credentials
      "$py" -m tools.storage_check 2>&1 | tee -a "$logs"/storage-check.log ;;
    publish-report)
      output_credentials
      "$cli" publish-report --report "$report_dir" 2>&1 | tee -a "$logs"/publish.log ;;
    publish)
      [[ -f $state ]] || die "请先初始化素材库"
      output_credentials
      "$py" -m tools.phase1_artifacts publish 2>&1 | tee -a "$logs"/publish.log ;;
    models)
      if (( ! offline )) && { [[ $command_name == models ]] || ! cmp -s "$weights/revisions.json" "$weights/.downloaded.json"; }; then
        "$py" tools/stage_models.py
        cp "$weights/revisions.json" "$weights/.downloaded.json"
      fi
      "$cli" doctor ;;
    export)
      input=$("$py" -m tools.phase1_artifacts locate)
      if [[ -z $input ]]; then
        (( ! preexported )) || die "请先上传首次批次清单和同名摘要到 $root/exports/dt=YYYYMMDD/"
        [[ ! -f $bootstrap/run.json && ! -f $bootstrap/export_digest.json && ! -f $state ]] ||
          die "已有全量任务，请恢复原清单和摘要"
        if (( uda )); then
          "$py" -m tools.uda bootstrap ${uda_args[@]+"${uda_args[@]}"}
        else
          database
          "$py" -m tools.phase1_artifacts export
        fi
      fi
      check_history ;;
    check) check_history ;;
    smoke|full)
      check_history
      input=$("$py" -m tools.phase1_artifacts locate)
      work="$bootstrap"
      if [[ $stage == smoke ]]; then
        work="$root/tmp/smoke"
        mkdir -p "$work"
        head -n 16 "$input" > "$work/input.tmp"
        input="$work/input.jsonl"
        mv "$work/input.tmp" "$input"
      else
        "$py" -m tools.phase1_artifacts bind
      fi
      if [[ ! -f $work/snapshot/manifest.json ]]; then media; fi
      "$cli" run --input "$input" --work "$work" --cache "$root/cache" \
        ${media_args[@]+"${media_args[@]}"} 2>&1 | tee -a "$logs/$stage.log"
      "$cli" verify --work "$work" ;;
    init)
      check_history
      if (( publish )); then
        output_credentials
        prefix=$("$py" -m tools.phase1_artifacts prefix)
        "$py" -m tools.phase1_artifacts init "$prefix" 2>&1 | tee -a "$logs"/publish.log
      else
        "$py" -m tools.phase1_artifacts init
      fi ;;
    report)
      if (( publish )); then output_credentials; fi
      if (( ! ${#query_ids[@]} )); then query_ids=(""); fi
      "$py" -m tools.phase1_artifacts report "${query_ids[0]}" "$publish" "${query_ids[@]:1}" \
        2>&1 | tee -a "$logs/phase1.log" ;;
    daily|sync|backfill|import)
      [[ $stage == import || -f $state ]] || die "请先初始化素材库"
      if [[ $stage == daily ]] && (( uda )); then
        pending=$("$py" -m tools.phase1_artifacts pending)
        if [[ -n $pending ]]; then
          [[ -z $source_mode && -z $dt ]] || die "存在待提交的 MySQL 批次，请先用 tools/5090/mysql.sh 续跑原批次"
          log "优先续跑已冻结的 MySQL 批次"
          uda=0
        fi
      fi
      if (( uda )); then
        action=update
        if [[ $stage == backfill || $stage == import ]]; then action=$stage; fi
        runner=("$py" -m tools.uda "$action" ${uda_args[@]+"${uda_args[@]}"} ${history_args[@]+"${history_args[@]}"})
        if [[ $stage == import ]]; then runner+=("${csv_args[@]}"); fi
        if (( dry_run )); then runner+=(--dry-run); fi
      elif [[ $stage == daily ]]; then
        database "$state"
        runner=("$py" tools/daily_sync.py)
      else
        input=$("$py" -m tools.phase1_artifacts locate "$batch")
        [[ -n $input ]] || die "缺少分区内的指定批次清单和摘要"
        runner=("$cli" sync --input "$input")
      fi
      if (( ! uda )); then runner+=(--library "$library" --cache "$root/cache"); fi
      if (( ! dry_run )); then media; fi
      if (( publish )); then
        output_credentials
        prefix=$("$py" -m tools.phase1_artifacts prefix)
        runner+=(--publish-prefix "$prefix")
      fi
      if (( reconcile )); then runner+=(--reconcile); fi
      if (( no_report )); then runner+=(--no-report); elif (( with_report )); then runner+=(--with-report); fi
      "${runner[@]}" ${media_args[@]+"${media_args[@]}"} \
        2>&1 | tee -a "$logs/$stage.log" ;;
    export-daily)
      [[ -f $state ]] || die "请先从 GPU 机回传 state/sync.json"
      database "$state"
      "$py" -m tools.phase1_artifacts export-daily "$reconcile" ;;
  esac
  log "完成 $stage"
done
echo "执行完成，日志位于 $logs/phase1.log"
