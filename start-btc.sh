#!/bin/bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$script_dir/scripts/start-managed.sh" btc KRW-BTC btc "BTC runner"
