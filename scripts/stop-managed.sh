#!/bin/bash
set -euo pipefail

profile="$1"
market="$2"
slug="$3"
label="$4"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/.." && pwd)"
pid_file="$project_root/.pid-$slug"
python_bin="$project_root/.venv/bin/python"
ready_file="$project_root/.ready-$slug.json"
wrapper_lock="$project_root/.start-stop-$slug.lock"

. "$script_dir/runtime-process-lib.sh"
cd "$project_root"

timeout_seconds="${TRADE_RESEARCH_STOP_TIMEOUT_SECONDS:-30}"
if [ ! -x "$python_bin" ]; then
  echo "ERROR: $python_bin 가상환경 Python이 없어 안전한 pidfd 종료를 수행할 수 없습니다."
  exit 1
fi
runtime_require_positive_integer \
  "$timeout_seconds" "TRADE_RESEARCH_STOP_TIMEOUT_SECONDS"

exec 9> "$wrapper_lock"
if ! flock -n 9; then
  echo "ERROR: 다른 $label start/stop 작업이 진행 중입니다."
  exit 1
fi

if [ ! -e "$pid_file" ]; then
  if [ -e "$ready_file" ]; then
    echo "ERROR: PID 파일 없이 ready 파일만 남았습니다. 자동 삭제하지 않습니다."
    exit 1
  fi
  echo "  $label: 실행 기록 없음"
  exit 0
fi

read_result=0
runtime_read_pid_record "$pid_file" "$market" "$ready_file" || read_result=$?
if [ "$read_result" -ne 0 ]; then
  echo "ERROR: $pid_file 내용이 손상되었거나 이전 형식입니다. 파일을 보존합니다."
  exit 1
fi

pid="$RUNTIME_RECORD_PID"
ticks="$RUNTIME_RECORD_TICKS"
match_result=0
runtime_command_matches "$pid" "$ticks" "$project_root" "$ready_file" || \
  match_result=$?
if [ "$match_result" -eq 1 ]; then
  echo "  $label: 기록된 프로세스는 이미 종료됨 (PID=$pid)"
  rm -f "$pid_file" "$ready_file"
  exit 0
fi
if [ "$match_result" -ne 0 ]; then
  echo "ERROR: PID=$pid 가 해당 managed runner임을 증명하지 못했습니다."
  echo "       PID 파일을 보존하며 어떤 signal도 보내지 않습니다."
  exit 1
fi

echo "▶ [$label] 검증된 PID=$pid 에 SIGTERM 후 실제 종료 대기..."
runtime_send_term_exact "$python_bin" "$pid" "$ticks"
deadline=$((SECONDS + timeout_seconds))
while [ "$SECONDS" -lt "$deadline" ]; do
  current_ticks="$(runtime_proc_start_ticks "$pid" 2>/dev/null || true)"
  if [ -z "$current_ticks" ] || [ "$current_ticks" != "$ticks" ]; then
    rm -f "$pid_file" "$ready_file"
    echo "  종료 확인 완료 (PID=$pid)"
    if [ "$slug" = "btc" ] && [ -e "$project_root/.pid-btc-scalping" ]; then
      echo "ERROR: legacy .pid-btc-scalping 파일은 자동 신호 전송하지 않고 보존했습니다."
      echo "       해당 PID의 명령과 종료를 별도로 확인해야 다음 시작이 허용됩니다."
      exit 1
    fi
    exit 0
  fi
  sleep 1
done

echo "ERROR: $label 종료 timeout. PID 파일을 보존하고 다음 시작을 차단합니다."
exit 1
