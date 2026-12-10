#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# HIMA-LENS Master Pipeline Runner (tmux-safe, checkpointed, gated)
# Usage:
#   ./run_all.sh --mode test            # Smoke-test Mandi District (Stages 0-7)
#   ./run_all.sh --mode full            # Full Himachal Pradesh inside tmux
# ==============================================================================

MODE="test"
FORCE_FLAG=""
SKIP_GENAI="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="$2"
      shift 2
      ;;
    --force)
      FORCE_FLAG="--force"
      shift
      ;;
    --skip-genai)
      SKIP_GENAI="true"
      shift
      ;;
    *)
      echo "Unknown flag: $1"
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_ROOT="${DATA_ROOT:-/mnt/data/himalens}"
VENV_PY="${DATA_ROOT}/venv/bin/python"
if [[ -x "${VENV_PY}" ]]; then
  export PATH="${DATA_ROOT}/venv/bin:${PATH}"
else
  VENV_PY="$(command -v python3)"
fi

LOG_DIR="${DATA_ROOT}/logs"
mkdir -p "${LOG_DIR}"
MASTER_LOG="${LOG_DIR}/run_all_${MODE}_$(date -u +%Y%m%d_%H%M%S).log"

exec > >(tee -a "${MASTER_LOG}") 2>&1

log_step() {
  echo ""
  echo "================================================================="
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $1 (mode=${MODE})"
  echo "================================================================="
}

cd "${SCRIPT_DIR}"

log_step "STAGE 0: Hardware, Block Volume & Multi-Source Input Verification"
"${VENV_PY}" src/stage0_prep/stage0_check_and_clean.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_0.py --mode "${MODE}"

log_step "STAGE 1: Himachal Open Data Ingestion"
"${VENV_PY}" src/stage1_ingest/run_stage1.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_1.py --mode "${MODE}"

log_step "STAGE 2: Geotechnical Physics, Hydrology & Sentinel-2 Scars"
"${VENV_PY}" src/stage2_physics/run_stage2.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_2.py --mode "${MODE}"

log_step "STAGE 3: H3 Res 9 Cube, Spatial-CV ML, Rainfall Matrix & TreeSHAP"
"${VENV_PY}" src/stage3_ml/run_stage3.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_3.py --mode "${MODE}"

log_step "STAGE 4: Highway Choke-Point Criticality & Hospital Isochrones"
"${VENV_PY}" src/stage4_routing/run_stage4.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_4.py --mode "${MODE}"

log_step "STAGE 5: Multi-Zoom Vector & 3D Terrain-RGB PMTiles"
"${VENV_PY}" src/stage5_tiles/run_stage5.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_5.py --mode "${MODE}"

if [[ "${SKIP_GENAI}" == "false" ]]; then
  log_step "STAGE 6: OCI Document Understanding RAG & Top-5000 Briefings"
  "${VENV_PY}" src/stage6_genai/oci_rag_and_briefings.py --mode "${MODE}" ${FORCE_FLAG}
  "${VENV_PY}" tests/verify_stage_6.py --mode "${MODE}"
fi

log_step "STAGE 7: PostGIS Benchmark, Export Bundle & Integration Patch"
"${VENV_PY}" src/stage7_bench_export/export_bundle.py --mode "${MODE}" ${FORCE_FLAG}
"${VENV_PY}" tests/verify_stage_7.py --mode "${MODE}"

log_step "PIPELINE COMPLETE (${MODE})"
echo "Master log: ${MASTER_LOG}"
