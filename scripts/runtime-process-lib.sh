#!/bin/bash

# Shared fail-closed PID/readiness checks for the reduced-G3 wrappers.

runtime_require_positive_integer() {
  local value="$1"
  local name="$2"
  if ! [[ "$value" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: $name 값은 양의 정수여야 합니다."
    return 1
  fi
}

runtime_proc_start_ticks() {
  local pid="$1"
  local line rest
  [ -r "/proc/$pid/stat" ] || return 1
  IFS= read -r line < "/proc/$pid/stat" || return 1
  rest="${line##*) }"
  set -- $rest
  [ "$#" -ge 20 ] || return 1
  printf '%s\n' "${20}"
}

runtime_read_pid_record() {
  local pid_file="$1"
  local expected_market="$2"
  local expected_ready="$3"
  local key value schema_count=0 pid_count=0 ticks_count=0 market_count=0 ready_count=0

  RUNTIME_RECORD_PID=""
  RUNTIME_RECORD_TICKS=""
  [ -f "$pid_file" ] || return 1
  while IFS='=' read -r key value; do
    case "$key" in
      schema_version)
        schema_count=$((schema_count + 1))
        [ "$value" = "1" ] || return 2
        ;;
      pid)
        pid_count=$((pid_count + 1))
        RUNTIME_RECORD_PID="$value"
        ;;
      start_ticks)
        ticks_count=$((ticks_count + 1))
        RUNTIME_RECORD_TICKS="$value"
        ;;
      market)
        market_count=$((market_count + 1))
        [ "$value" = "$expected_market" ] || return 2
        ;;
      ready_file)
        ready_count=$((ready_count + 1))
        [ "$value" = "$expected_ready" ] || return 2
        ;;
      *) return 2 ;;
    esac
  done < "$pid_file"

  [ "$schema_count" -eq 1 ] && [ "$pid_count" -eq 1 ] && \
    [ "$ticks_count" -eq 1 ] && [ "$market_count" -eq 1 ] && \
    [ "$ready_count" -eq 1 ] || return 2
  [[ "$RUNTIME_RECORD_PID" =~ ^[1-9][0-9]*$ ]] || return 2
  [[ "$RUNTIME_RECORD_TICKS" =~ ^[1-9][0-9]*$ ]] || return 2
}

runtime_command_matches() {
  local pid="$1"
  local expected_ticks="$2"
  local project_root="$3"
  local expected_ready="$4"
  local actual_ticks cwd index
  local -a args

  [ -d "/proc/$pid" ] || return 1
  actual_ticks="$(runtime_proc_start_ticks "$pid")" || return 2
  [ "$actual_ticks" = "$expected_ticks" ] || return 2
  [ "$(stat -c '%u' "/proc/$pid")" = "$(id -u)" ] || return 2
  cwd="$(readlink -f "/proc/$pid/cwd")" || return 2
  [ "$cwd" = "$(readlink -f "$project_root")" ] || return 2
  mapfile -d '' -t args < "/proc/$pid/cmdline" || return 2
  [ "${#args[@]}" -ge 6 ] || return 2
  [ "${args[1]:-}" = "-m" ] || return 2
  [ "${args[2]:-}" = "trade_research.cli" ] || return 2
  case "${args[3]:-}" in
    run|activate-and-run) ;;
    *) return 2 ;;
  esac
  for ((index = 4; index < ${#args[@]} - 1; index++)); do
    if [ "${args[$index]}" = "--ready-file" ] && \
      [ "${args[$((index + 1))]}" = "$expected_ready" ]; then
      return 0
    fi
  done
  return 2
}

runtime_send_term_exact() {
  local python_bin="$1"
  local pid="$2"
  local expected_ticks="$3"
  "$python_bin" -c '
import os, signal, sys
pid = int(sys.argv[1])
expected = sys.argv[2]
fd = os.pidfd_open(pid, 0)
try:
    line = open(f"/proc/{pid}/stat", encoding="ascii").read()
    rest = line.rsplit(") ", 1)[1].split()
    if len(rest) < 20 or rest[19] != expected:
        raise SystemExit(2)
    signal.pidfd_send_signal(fd, signal.SIGTERM)
finally:
    os.close(fd)
' "$pid" "$expected_ticks"
}

runtime_write_pid_record() {
  local pid_file="$1"
  local pid="$2"
  local ticks="$3"
  local market="$4"
  local ready_file="$5"
  local temporary="${pid_file}.tmp.$$"
  umask 077
  {
    printf 'schema_version=1\n'
    printf 'pid=%s\n' "$pid"
    printf 'start_ticks=%s\n' "$ticks"
    printf 'market=%s\n' "$market"
    printf 'ready_file=%s\n' "$ready_file"
  } > "$temporary"
  mv -f "$temporary" "$pid_file"
}

runtime_verify_ready() {
  local python_bin="$1"
  local ready_file="$2"
  local pid="$3"
  local profile="$4"
  local market="$5"
  local runtime_digest="$6"
  local effective_digest="$7"
  "$python_bin" -c '
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
value = json.loads(path.read_text(encoding="utf-8"))
expected = {
    "schema_version": 1,
    "pid": int(sys.argv[2]),
    "profile": sys.argv[3],
    "market": sys.argv[4],
    "execution_mode": "DRY_RUN",
    "runtime_config_digest": sys.argv[5],
    "config_digest": sys.argv[6],
}
if any(value.get(key) != child for key, child in expected.items()):
    raise SystemExit(2)
if set(value) != {
    "schema_version", "pid", "profile", "market", "execution_mode",
    "strategy", "config_digest", "runtime_config_digest",
}:
    raise SystemExit(2)
' "$ready_file" "$pid" "$profile" "$market" "$runtime_digest" "$effective_digest"
}

runtime_assert_no_legacy_sender() {
  local proc pid uid argument has_send is_legacy
  local -a args
  uid="$(id -u)"
  for proc in /proc/[0-9]*; do
    pid="${proc##*/}"
    [ -r "$proc/cmdline" ] || continue
    [ "$(stat -c '%u' "$proc" 2>/dev/null || true)" = "$uid" ] || continue
    args=()
    mapfile -d '' -t args < "$proc/cmdline" 2>/dev/null || continue
    has_send=0
    is_legacy=0
    for argument in "${args[@]}"; do
      [ "$argument" = "--send" ] && has_send=1
      case "$argument" in
        strategy.live_strategy|strategy.scalping.live|strategy.avg_rsi|\
        strategy.avg_rsi.core|\
        */strategy/live_strategy.py|*/strategy/scalping/live.py|\
        */strategy/avg_rsi.py|*/strategy/avg_rsi/core.py)
          is_legacy=1
          ;;
      esac
    done
    if [ "$has_send" -eq 1 ] && [ "$is_legacy" -eq 1 ]; then
      echo "ERROR: legacy --send 프로세스가 아직 실행 중입니다. PID=$pid"
      return 1
    fi
  done
}

runtime_ensure_startable() {
  local pid_file="$1"
  local ready_file="$2"
  local market="$3"
  local project_root="$4"
  local read_result=0 match_result=0
  if [ ! -e "$pid_file" ]; then
    if [ -e "$ready_file" ]; then
      echo "ERROR: PID 파일 없이 ready 파일만 남았습니다. 자동 삭제하지 않습니다."
      return 1
    fi
    return 0
  fi
  runtime_read_pid_record "$pid_file" "$market" "$ready_file" || read_result=$?
  if [ "$read_result" -ne 0 ]; then
    echo "ERROR: $pid_file 내용이 손상되었거나 이전 형식입니다. 파일을 보존합니다."
    return 1
  fi
  runtime_command_matches \
    "$RUNTIME_RECORD_PID" "$RUNTIME_RECORD_TICKS" \
    "$project_root" "$ready_file" || match_result=$?
  if [ "$match_result" -eq 0 ]; then
    echo "ERROR: 기존 managed runner가 아직 실행 중입니다. PID=$RUNTIME_RECORD_PID"
    return 1
  fi
  if [ "$match_result" -eq 2 ]; then
    echo "ERROR: PID가 다른 프로세스를 가리킵니다. $pid_file 파일을 보존합니다."
    return 1
  fi
  rm -f "$pid_file" "$ready_file"
}

runtime_wait_ready() {
  local python_bin="$1"
  local pid="$2"
  local ticks="$3"
  local ready_file="$4"
  local profile="$5"
  local market="$6"
  local project_root="$7"
  local timeout_seconds="$8"
  local runtime_digest="$9"
  local effective_digest="${10}"
  local deadline=$((SECONDS + timeout_seconds))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if [ -e "$ready_file" ]; then
      runtime_command_matches "$pid" "$ticks" "$project_root" "$ready_file" && \
        runtime_verify_ready \
          "$python_bin" "$ready_file" "$pid" "$profile" "$market" \
          "$runtime_digest" "$effective_digest"
      return $?
    fi
    if ! kill -0 "$pid" 2>/dev/null; then
      return 1
    fi
    sleep 1
  done
  return 1
}
