#!/bin/bash
set -euo pipefail

profile="$1"
market="$2"
slug="$3"
source_config="$4"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "$script_dir/.." && pwd)"
python_bin="$project_root/.venv/bin/python"
active_dir="$project_root/config"
active_config="$active_dir/runtime.$slug.active.yaml"
pid_file="$project_root/.pid-$slug"
ready_file="$project_root/.ready-$slug.json"
wrapper_lock="$project_root/.start-stop-$slug.lock"

cd "$project_root"
[ -x "$python_bin" ] || { echo "ERROR: 가상환경 Python이 없습니다: $python_bin"; exit 1; }
[ -f "$source_config" ] || { echo "ERROR: 원본 runtime config가 없습니다: $source_config"; exit 1; }
[ ! -L "$source_config" ] || { echo "ERROR: symlink 원본은 허용하지 않습니다."; exit 1; }
[ "$(stat -c '%h' "$source_config")" -eq 1 ] || {
  echo "ERROR: hardlink 원본은 허용하지 않습니다."
  exit 1
}
source_config="$(readlink -f "$source_config")"

exec 9> "$wrapper_lock"
if ! flock -n 9; then
  echo "ERROR: 다른 $slug start/stop/config 작업이 진행 중입니다."
  exit 1
fi
if [ -e "$pid_file" ] || [ -e "$ready_file" ]; then
  echo "ERROR: PID/ready 기록이 남아 있어 active config를 설치하지 않습니다."
  exit 1
fi
if [ -e "$active_config" ]; then
  echo "ERROR: active config가 이미 존재합니다. 자동 덮어쓰지 않습니다: $active_config"
  exit 1
fi

inspect_output="$("$python_bin" -m trade_research.cli inspect-runtime-config \
  --runtime-config "$source_config" \
  --expected-profile "$profile" \
  --expected-market "$market" \
  --expected-mode DRY_RUN \
  --expected-intent core-dryrun)"
printf '%s\n' "$inspect_output"
runtime_digest="$(printf '%s\n' "$inspect_output" | sed -n 's/^runtimeConfigDigest: //p')"
[[ "$runtime_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || {
  echo "ERROR: runtime config digest를 신뢰할 수 없습니다."
  exit 1
}

mkdir -p "$active_dir"
temporary="$active_config.tmp.$$"
umask 077
cp --reflink=never "$source_config" "$temporary"
source_sha="$(sha256sum "$source_config" | awk '{print $1}')"
temporary_sha="$(sha256sum "$temporary" | awk '{print $1}')"
if [ "$source_sha" != "$temporary_sha" ]; then
  rm -f "$temporary"
  echo "ERROR: active config 복사 checksum이 일치하지 않습니다."
  exit 1
fi
target_output="$("$python_bin" -m trade_research.cli inspect-runtime-config \
  --runtime-config "$temporary" \
  --expected-profile "$profile" \
  --expected-market "$market" \
  --expected-mode DRY_RUN \
  --expected-intent core-dryrun)" || {
  rm -f "$temporary"
  echo "ERROR: active target 위치에서 runtime config 검증에 실패했습니다."
  exit 1
}
target_digest="$(printf '%s\n' "$target_output" | sed -n 's/^runtimeConfigDigest: //p')"
if [ "$target_digest" != "$runtime_digest" ]; then
  rm -f "$temporary"
  echo "ERROR: active target 위치 검증 digest가 원본과 다릅니다."
  exit 1
fi
printf '%s\n' "$target_output"

mv "$temporary" "$active_config"
echo "INSTALLED activeRuntimeConfig=$active_config runtimeConfigDigest=$runtime_digest"
