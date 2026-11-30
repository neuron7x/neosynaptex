#!/usr/bin/env bash
# Launch N independent agents on one shared environment; no IPC besides the env dir.
# Exit 0 iff every agent halts with halt_done; prints the folded final state.
set -euo pipefail
N="${1:-3}"; GRAPH="${2:-stigmergy.gates.yaml}"; ENV_DIR="${3:-artifacts/stigmergy/env}"
rm -rf "$ENV_DIR"
pids=()
for i in $(seq 1 "$N"); do
  python -m tools.stigmergy --graph "$GRAPH" --env "$ENV_DIR" run --agent "agent-$i" &
  pids+=("$!")
done
rc=0
for p in "${pids[@]}"; do wait "$p" || rc=1; done
python -m tools.stigmergy --graph "$GRAPH" --env "$ENV_DIR" state
exit "$rc"
