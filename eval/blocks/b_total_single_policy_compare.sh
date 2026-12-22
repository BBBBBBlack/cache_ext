#!/bin/bash
set -euo pipefail

# Run the archived single-worker transport with a selectable external feeder.
SCRIPT_DIR=$(dirname "$(realpath -- "$0")")
BASE_DIR=$(realpath -- "$SCRIPT_DIR/../..")
DATASET=${DATASET:-msr}
FEEDER_SOURCE=binary
RESULTS_DIR_SET=false
[[ -z ${RESULTS_DIR:-} ]] || RESULTS_DIR_SET=true

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            echo "Usage: b_total_single_policy_compare.sh [a_total key=value options]"
            echo "Fixed: replay_backend=legacy workers=1. Select feeder_source=binary|raw (default: binary)."
            echo "By default, results go under results/blocks/legacy_<feeder>_<dataset>_<timestamp>_<pid>."
            "$SCRIPT_DIR/a_total_single_policy_compare.sh" --help
            exit 0 ;;
        dataset=*) DATASET=${arg#*=} ;;
        feeder_source=*) FEEDER_SOURCE=${arg#*=} ;;
        results_dir=*) RESULTS_DIR_SET=true ;;
        workers=*|replay_backend=*)
            echo "[Error] b_total fixes workers=1 and replay_backend=legacy; do not override them" >&2
            exit 2 ;;
    esac
done
case "$FEEDER_SOURCE" in binary|raw) ;; *) echo "[Error] feeder_source must be binary or raw" >&2; exit 2 ;; esac

extra=("workers=1" "replay_backend=legacy")
if [[ $RESULTS_DIR_SET == false ]]; then
    extra+=("results_dir=$BASE_DIR/results/blocks/legacy_${FEEDER_SOURCE}_${DATASET}_$(date +%Y%m%d-%H%M%S)_$$")
fi
exec "$SCRIPT_DIR/a_total_single_policy_compare.sh" "$@" "${extra[@]}"
