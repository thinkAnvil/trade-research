#!/bin/bash
set -euo pipefail

profile="$1"
market="$2"
slug="$3"
label="$4"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/.." && pwd)"
python_bin="$project_root/.venv/bin/python"
pid_file="$project_root/.pid-$slug"
ready_file="$project_root/.ready-$slug.json"
wrapper_lock="$project_root/.start-stop-$slug.lock"
log_file="$project_root/logs/runtime_${market//-/_}.log"

. "$script_dir/runtime-process-lib.sh"
cd "$project_root"

load_env() {
  case "${TRADE_RESEARCH_SKIP_DOTENV:-false}" in
    true)
      return 0
      ;;
    false)
      ;;
    *)
      echo "ERROR: TRADE_RESEARCH_SKIP_DOTENV은 true 또는 false여야 합니다."
      return 1
      ;;
  esac
  if [ -f "$project_root/.env" ]; then
    set -a
    . "$project_root/.env"
    set +a
  fi
}

load_env

start_timeout="${TRADE_RESEARCH_START_TIMEOUT_SECONDS:-30}"
runtime_require_positive_integer \
  "$start_timeout" "TRADE_RESEARCH_START_TIMEOUT_SECONDS"

if [ ! -x "$python_bin" ]; then
  echo "ERROR: $python_bin 가상환경 Python이 없습니다."
  exit 1
fi
if [ "${TRADECORE_EXECUTION_MODE:-DRY_RUN}" != "DRY_RUN" ]; then
  echo "ERROR: 축소 G3는 Core Live를 허용하지 않습니다."
  exit 1
fi
if [ -z "${TRADE_RESEARCH_RUNTIME_CONFIG:-}" ]; then
  echo "ERROR: TRADE_RESEARCH_RUNTIME_CONFIG 활성 설정 경로가 필요합니다."
  exit 1
fi
if [ -L "$TRADE_RESEARCH_RUNTIME_CONFIG" ]; then
  echo "ERROR: 활성 runtime config symlink는 허용하지 않습니다."
  exit 1
fi
if [ ! -f "$TRADE_RESEARCH_RUNTIME_CONFIG" ]; then
  echo "ERROR: 활성 runtime config 파일이 없습니다."
  exit 1
fi
active_config="$TRADE_RESEARCH_RUNTIME_CONFIG"

exec 9> "$wrapper_lock"
if ! flock -n 9; then
  echo "ERROR: 다른 $label start/stop 작업이 진행 중입니다."
  exit 1
fi

if [ "$slug" = "btc" ] && [ -e "$project_root/.pid-btc-scalping" ]; then
  echo "ERROR: legacy .pid-btc-scalping 파일이 남아 있습니다. 수동 확인 전 시작하지 않습니다."
  exit 1
fi
runtime_ensure_startable \
  "$pid_file" "$ready_file" "$market" "$project_root"
runtime_assert_no_legacy_sender

inspect=(
  "$python_bin" -m trade_research.cli inspect-runtime-config
  --runtime-config "$active_config"
  --expected-profile "$profile"
  --expected-market "$market"
  --expected-mode DRY_RUN
  --expected-intent core-dryrun
)
inspect_output="$("${inspect[@]}")"
printf '%s\n' "$inspect_output"
runtime_digest="$(printf '%s\n' "$inspect_output" | sed -n 's/^runtimeConfigDigest: //p')"
effective_digest="$(printf '%s\n' "$inspect_output" | sed -n 's/^effectiveConfigDigest: //p')"
if ! [[ "$runtime_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || \
  ! [[ "$effective_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "ERROR: inspect-runtime-config 해시 출력을 신뢰할 수 없습니다."
  exit 1
fi

command=(
  "$python_bin" -m trade_research.cli run
  --runtime-config "$active_config"
  --ready-file "$ready_file"
  --expected-runtime-config-digest "$runtime_digest"
  --expected-effective-config-digest "$effective_digest"
)

if [ -n "${TRADE_RESEARCH_CANDIDATE_CONFIG:-}" ]; then
  if [ -L "$TRADE_RESEARCH_CANDIDATE_CONFIG" ]; then
    echo "ERROR: 후보 runtime config symlink는 허용하지 않습니다."
    exit 1
  fi
  if [ ! -f "$TRADE_RESEARCH_CANDIDATE_CONFIG" ]; then
    echo "ERROR: 후보 runtime config 파일이 없습니다."
    exit 1
  fi
  candidate_config="$TRADE_RESEARCH_CANDIDATE_CONFIG"
  candidate_output="$(
    "$python_bin" -m trade_research.cli inspect-runtime-config \
      --runtime-config "$candidate_config" \
      --expected-profile "$profile" \
      --expected-market "$market" \
      --expected-mode DRY_RUN \
      --expected-intent core-dryrun
  )"
  printf '%s\n' "$candidate_output"
  candidate_runtime_digest="$(printf '%s\n' "$candidate_output" | sed -n 's/^runtimeConfigDigest: //p')"
  candidate_effective_digest="$(printf '%s\n' "$candidate_output" | sed -n 's/^effectiveConfigDigest: //p')"
  if ! [[ "$candidate_runtime_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || \
    ! [[ "$candidate_effective_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "ERROR: candidate inspect 해시 출력을 신뢰할 수 없습니다."
    exit 1
  fi
  command=(
    "$python_bin" -m trade_research.cli activate-and-run
    --active-runtime-config "$active_config"
    --candidate-runtime-config "$candidate_config"
    --ready-file "$ready_file"
    --expected-active-config-digest "$runtime_digest"
    --expected-candidate-config-digest "$candidate_runtime_digest"
    --expected-candidate-effective-config-digest "$candidate_effective_digest"
  )
  runtime_digest="$candidate_runtime_digest"
  effective_digest="$candidate_effective_digest"
fi

mkdir -p "$project_root/logs"
rm -f "$ready_file"
echo "▶ [$label managed runner] 락·사전검증·ready 확인 후 시작..."
nohup "${command[@]}" 9>&- >> "$log_file" 2>&1 &
pid=$!

ticks=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  ticks="$(runtime_proc_start_ticks "$pid" 2>/dev/null || true)"
  [ -n "$ticks" ] && break
  if ! kill -0 "$pid" 2>/dev/null; then
    break
  fi
  sleep 0.1
done
if [ -z "$ticks" ]; then
  wait "$pid" || true
  echo "ERROR: runner가 PID identity를 만들기 전에 종료했습니다. 로그=$log_file"
  exit 1
fi

runtime_write_pid_record "$pid_file" "$pid" "$ticks" "$market" "$ready_file"
if runtime_wait_ready \
  "$python_bin" "$pid" "$ticks" "$ready_file" \
  "$profile" "$market" "$project_root" "$start_timeout" \
  "$runtime_digest" "$effective_digest"; then
  disown "$pid" 2>/dev/null || true
  echo "  시작 확인 완료 PID=$pid ready=$ready_file"
  exit 0
fi

echo "ERROR: runner가 제한 시간 안에 안전한 ready 상태가 되지 못했습니다."
match_result=0
runtime_command_matches "$pid" "$ticks" "$project_root" "$ready_file" || \
  match_result=$?
if [ "$match_result" -eq 0 ]; then
  runtime_send_term_exact "$python_bin" "$pid" "$ticks" || true
  deadline=$((SECONDS + 10))
  while [ "$SECONDS" -lt "$deadline" ]; do
    current_ticks="$(runtime_proc_start_ticks "$pid" 2>/dev/null || true)"
    if [ -z "$current_ticks" ] || [ "$current_ticks" != "$ticks" ]; then
      break
    fi
    sleep 1
  done
fi

current_ticks="$(runtime_proc_start_ticks "$pid" 2>/dev/null || true)"
if [ -z "$current_ticks" ] || [ "$current_ticks" != "$ticks" ]; then
  wait "$pid" || true
  rm -f "$pid_file" "$ready_file"
else
  echo "ERROR: 생성한 runner 종료를 증명하지 못했습니다. PID 파일을 보존합니다."
fi
echo "       로그=$log_file"
exit 1
