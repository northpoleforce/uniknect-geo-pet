#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CMD="${1:-verify}"
shift || true

case "$CMD" in
  verify)
    python3 "$ROOT_DIR/tools/verify_geo_pet.py" "$@"
    ;;
  flash)
    python3 "$ROOT_DIR/tools/deploy_geo_pet.py" "$@"
    ;;
  start)
    python3 -u "$ROOT_DIR/server/geo_pet_server.py" --host 127.0.0.1 --port 8096 --seed-demo "$@"
    ;;
  sim)
    python3 "$ROOT_DIR/server/simulate_geo_pet.py" "$@"
    ;;
  cloud)
    bash "$ROOT_DIR/scripts/deploy_geo_pet_cloud.sh" "$@"
    ;;
  *)
    echo "Usage: $0 {verify|flash|start|sim|cloud} [args...]" >&2
    exit 1
    ;;
esac
