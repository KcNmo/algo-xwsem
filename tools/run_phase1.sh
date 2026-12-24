#!/usr/bin/env bash
# 单机八卡离线作业。断点由原始导出摘要、分片清单和素材库提交记录决定。
set -euo pipefail
set +x
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PYTHONUNBUFFERED=1
if [[ -z ${ZYB_CLUSTER_TYPE+x} ]]; then export ZYB_CLUSTER_TYPE=docker; fi

usage() {
  cat <<'HELP'
用法  bash tools/run_phase1.sh 命令 [选项]
  all / resume       首次建库或自动续跑，默认到首份报告，不执行每日同步
  setup models export check smoke full init report
                     以上为首次流程的顺序，任选一个名称可单独执行
  setup-export       仅安装内网导出机环境
  setup-storage      仅安装 COS、ZOS 验收依赖，无需 GPU、模型或 MySQL
  source-check       从历史清单读取一条真实原片，下载校验后清理临时文件
  storage-check      写入两个合成对象，分别经 COS 和 ZOS 下载并核对
  publish            将现有 work/base 归档至 DMP 私有桶并回读
  daily              同机导出、增量更新和生成日报，执行一次
  export-daily       内网机按 data/state/sync.json 导出增量
  sync --batch 名称  GPU 机接收 data/daily/<名称>.jsonl 和同名摘要
  status             查看本机已有文件和最近提交，不启动任务
选项
  --from 阶段 --to 阶段   指定 all / resume 的起止阶段，包含两端
  --preexported           仅使用已上传的 data/history.jsonl 和摘要，禁止访问数据库
  --offline-models        仅使用本地 weights/，仍执行 doctor
  --local-media 目录      使用按 COS Key 存放的原片镜像
  --public-media          尝试公开读取原片，免原片密钥，DMP 凭证规则不变
  --query-id ID           指定报告的成片 ID，默认取当前库第一条成片
  --install-system        setup 时通过 apt 安装 FFmpeg、tmux 和 python3-venv
  --publish               建库或每日同步时归档至 DMP，回读通过后提交
  --cos-only              仅用 COS 回读，不能作为 ZOS 边车通过的依据
详见 docs/phase1-tencent-cloud-5090.md，凭证通过环境变量或终端输入。
HELP
}

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
stages=(setup models export check smoke full init report)
command_name=${1:-help}
case "$command_name" in help|-h|--help) usage; exit 0 ;; esac
shift
first= last= preexported=0 offline=0 install_system=0 publish=0 public_media=0 query_id= batch= mirror=
while (( $# )); do
  case "$1" in
    --from|--to|--local-media|--query-id|--batch)
      [[ -n ${2:-} && $2 != --* ]] || die "$1 缺少参数"
      case "$1" in
        --from) first=$2 ;;
        --to) last=$2 ;;
        --local-media) mirror=$2 ;;
        --query-id) query_id=$2 ;;
        --batch) batch=$2 ;;
      esac
      shift 2 ;;
    --preexported) preexported=1; shift ;;
    --offline-models) offline=1; shift ;;
    --public-media) public_media=1; export XWSEM_COS_DOWNLOAD_MODE=public; shift ;;
    --install-system) install_system=1; shift ;;
    --publish) publish=1; shift ;;
    --cos-only) export XWSEM_READBACK=cos; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知选项 $1，请使用 --help" ;;
  esac
done
if (( public_media )) && [[ -n $mirror ]]; then
  die "--public-media 和 --local-media 只能选择一种原片读取方式"
fi

case "$command_name" in
  all|resume)
    if [[ $command_name == resume && -z $first && -z $last && -x .venv/bin/xwsem ]]; then
      if [[ -f work/full/snapshot/manifest.json ]]; then first=init
      elif [[ -f work/full/run.json ]]; then first=full
      elif [[ -f work/smoke/run.json ]]; then first=smoke
      fi
    fi
    first=${first:-setup}
    last=${last:-report}
    steps=()
    active=0
    for name in "${stages[@]}"; do
      if [[ $name == "$first" ]]; then active=1; fi
      if (( active )); then steps+=("$name"); fi
      if [[ $name == "$last" && $active == 1 ]]; then active=2; break; fi
    done
    [[ $active == 2 ]] || die "无效阶段范围 $first 到 $last" ;;
  setup|setup-export|setup-storage|source-check|storage-check|publish|models|export|check|smoke|full|init|report|daily|export-daily|sync|status)
    [[ -z $first && -z $last ]] || die "--from 和 --to 仅用于 all 或 resume"
    steps=("$command_name") ;;
  *) die "未知命令 $command_name，请使用 --help" ;;
esac
if (( publish )) && [[ " ${steps[*]} " != *" init "* && $command_name != daily && $command_name != sync ]]; then
  die "--publish 用于包含 init 的流程、daily 或 sync。已建库请单独运行 publish"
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
state=work/base/state/sync.json
if [[ $command_name == status ]]; then
  for file in "$cli" weights/revisions.json data/history.jsonl data/history.summary.json \
              work/{smoke,full}/{run.json,snapshot/manifest.json} "$state"; do
    if [[ -f $file ]]; then echo "已存在  $file"; else echo "未发现  $file"; fi
  done
  if [[ -f $state ]]; then python3 -m json.tool "$state"; fi
  if [[ -f work/logs/phase1.log ]]; then tail -n 5 work/logs/phase1.log; fi
  exit 0
fi

mkdir -p data/daily data/state work/logs
# 子进程对继承的打开文件加锁，主 Shell 一直持有同一描述符，进程退出自动释放。
exec 9>>work/.phase1.lock
python3 -c 'import fcntl
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit("已有一期任务在执行，请稍后重试")'
log() {
  printf '[%s] %s\n' "$(date '+%F %T')" "$*" | tee -a work/logs/phase1.log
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
    df -h .
    df -i .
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
    pending=$("$py" -c 'from pathlib import Path
from xwsem.features.identity import valid_sha
from xwsem.snapshot import read
import sys
batch = read(Path(sys.argv[1]))["batch_id"]
if not valid_sha(batch):
    raise SystemExit("无效的同步状态")
print(batch)' "$1")
    if [[ $stage == daily && -d work/base/inbox/$pending ]] ||
       [[ $stage == export-daily && -f data/daily/$pending.jsonl ]]; then return; fi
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
    "$py" -m tools.phase1_artifacts check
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
      [[ -f data/history.jsonl ]] || die "请先导出或上传 data/history.jsonl"
      media
      "$py" -m tools.storage_check source --query-id "$query_id" ${media_args[@]+"${media_args[@]}"} \
        2>&1 | tee -a work/logs/source-check.log ;;
    storage-check)
      output_credentials
      "$py" -m tools.storage_check 2>&1 | tee -a work/logs/storage-check.log ;;
    publish)
      [[ -f $state ]] || die "请先初始化 work/base"
      output_credentials
      "$py" -m tools.phase1_artifacts publish 2>&1 | tee -a work/logs/publish.log ;;
    models)
      if (( ! offline )) && { [[ $command_name == models ]] || ! cmp -s weights/revisions.json weights/.downloaded.json; }; then
        "$py" tools/stage_models.py
        cp weights/revisions.json weights/.downloaded.json
      fi
      "$cli" doctor ;;
    export)
      if [[ ! -e data/history.jsonl && ! -e data/history.summary.json ]]; then
        (( ! preexported )) || die "请先上传 data/history.jsonl 和 data/history.summary.json"
        [[ ! -f work/full/run.json && ! -f work/full/export_digest.json && ! -f $state ]] ||
          die "已有全量任务，请恢复原清单和摘要"
        database
        "$py" -m tools.phase1_artifacts export
      fi
      check_history ;;
    check) check_history ;;
    smoke|full)
      check_history
      input=data/history.jsonl
      if [[ $stage == smoke ]]; then
        input=data/smoke.jsonl
        head -n 16 data/history.jsonl > "$input.tmp"
        mv "$input.tmp" "$input"
      else
        "$py" -m tools.phase1_artifacts bind
      fi
      if [[ ! -f work/$stage/snapshot/manifest.json ]]; then media; fi
      "$cli" run --input "$input" --work "work/$stage" --cache work/cache \
        ${media_args[@]+"${media_args[@]}"} 2>&1 | tee -a "work/logs/$stage.log"
      "$cli" verify --work "work/$stage" ;;
    init)
      check_history
      if (( publish )); then
        output_credentials
        prefix=$("$py" -m tools.phase1_artifacts prefix)
        "$py" -m tools.phase1_artifacts init "$prefix" 2>&1 | tee -a work/logs/publish.log
      else
        "$py" -m tools.phase1_artifacts init
      fi ;;
    report) "$py" -m tools.phase1_artifacts report "$query_id" | tee -a work/logs/phase1.log ;;
    daily|sync)
      [[ -f $state ]] || die "请先初始化 work/base"
      if [[ $stage == daily ]]; then
        database "$state"
        runner=("$py" tools/daily_sync.py)
      else
        runner=("$cli" sync --input "data/daily/$batch.jsonl")
      fi
      media
      if (( publish )); then
        output_credentials
        prefix=$("$py" -m tools.phase1_artifacts prefix)
        runner+=(--publish-prefix "$prefix")
      fi
      "${runner[@]}" --library work/base --cache work/cache --compare-daily ${media_args[@]+"${media_args[@]}"} \
        2>&1 | tee -a work/logs/sync.log ;;
    export-daily)
      [[ -f data/state/sync.json ]] || die "请先从 GPU 机回传 data/state/sync.json"
      database data/state/sync.json
      "$py" -m tools.phase1_artifacts export-daily ;;
  esac
  log "完成 $stage"
done
echo "执行完成，日志位于 work/logs/phase1.log"
