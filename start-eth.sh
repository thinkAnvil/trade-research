#!/bin/bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export TRADE_RESEARCH_RUNTIME_CONFIG="${TRADE_RESEARCH_RUNTIME_CONFIG:-$script_dir/config/runtime.eth.active.yaml}"
exec "$script_dir/scripts/start-managed.sh" eth KRW-ETH eth "ETH runner"
