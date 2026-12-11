#!/usr/bin/env bash
set -uo pipefail

DATA_ROOT="${DATA_ROOT:-/mnt/data/himalens}"
REPO_DIR="${DATA_ROOT}/repo/oci_pipeline"
TG_ENV="${DATA_ROOT}/.telegram.env"
WATCH_LOG="${DATA_ROOT}/logs/watchdog_stage8.log"
TG_PROG_PY="${REPO_DIR}/env/tg_progress.py"
PY_BIN="${DATA_ROOT}/venv/bin/python"
CKPT_DIR="${DATA_ROOT}/checkpoints/full"

mkdir -p "${DATA_ROOT}/logs"

send_tg() {
  local msg="$1"
  [[ -f "${TG_ENV}" ]] || return 0
  # shellcheck disable=SC1090
  source "${TG_ENV}"
  [[ -n "${TG_BOT_TOKEN:-}" && -n "${TG_CHAT_ID:-}" ]] || return 0
  curl -sS --max-time 15 -X POST \
    "https://api.telegram.org/bot${TG_BOT_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${TG_CHAT_ID}" \
    --data-urlencode "text=${msg}" >/dev/null 2>&1 || true
}

log_msg() {
  printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" | tee -a "${WATCH_LOG}"
}

log_msg "Stage 8 Research Watchdog started (max-utilization auto-chaining + 10s Telegram bar)."
t4_launched=0
t2_91k_launched=0
sqlite_launched=0

while true; do
  # 1. Refresh live Telegram progress bar
  "${PY_BIN}" "${TG_PROG_PY}" full >/dev/null 2>&1 || true

  # 2. Once Track 1 finishes, launch Track 4 (PyTorch 14-Ch EO-ResNet) on 14 CPU cores
  if [[ -f "${CKPT_DIR}/stage8_track1_research.done" && ! -f "${CKPT_DIR}/stage8_track4_vision.done" ]]; then
    if ! tmux has-session -t himalens-track4 2>/dev/null && [[ "${t4_launched}" -eq 0 ]]; then
      t4_launched=1
      log_msg "Track 1 complete! Installing CPU PyTorch + launching Track 4 EO-ResNet..."
      send_tg "Track 1 COMPLETE (Ablations + 2023 Hindcast + 22.7k EO Patches)! Launching Track 4 PyTorch EO-ResNet on 14 cores..."
      tmux new-session -d -s himalens-track4 "export PATH=\"\$HOME/.local/bin:\$PATH\"; uv pip install --python '${PY_BIN}' torch --index-url https://download.pytorch.org/whl/cpu >> '${DATA_ROOT}/logs/track4_stdout.log' 2>&1 && cd '${REPO_DIR}' && '${PY_BIN}' src/stage8_research/run_track4_vision_dl.py --epochs 14 --batch-size 128 >> '${DATA_ROOT}/logs/track4_stdout.log' 2>&1"
    fi
  fi

  # 3. Once Track 2 hits 30k briefings, expand to ALL 91,713 HIGH + CRITICAL cells
  if [[ -f "${CKPT_DIR}/stage8_track2_genai.done" && ! -f "${CKPT_DIR}/stage8_track2_91k.done" ]]; then
    if ! tmux has-session -t himalens-track2 2>/dev/null && [[ "${t2_91k_launched}" -eq 0 ]]; then
      t2_91k_launched=1
      log_msg "Track 2 (30k) complete! Expanding GenAI briefings to ALL 91,713 HIGH+CRITICAL cells..."
      send_tg "Track 2 hit 30,000 briefings! Continuing automatically to all 91,713 HIGH + CRITICAL cells..."
      tmux new-session -d -s himalens-track2 "cd '${REPO_DIR}' && '${PY_BIN}' src/stage8_research/run_track2_genai_expand.py --target-cells 91713 --concurrency 16 > '${DATA_ROOT}/logs/track2_91k_stdout.log' 2>&1"
    fi
  fi

  # 4. Once Track 1, Track 4, and Track 2 (91k) are all complete, build unified SQLite pack
  if [[ -f "${CKPT_DIR}/stage8_track1_research.done" && -f "${CKPT_DIR}/stage8_track4_vision.done" && -f "${CKPT_DIR}/stage8_track2_91k.done" ]]; then
    if [[ ! -f "${CKPT_DIR}/stage8_sqlite_bundle.done" && "${sqlite_launched}" -eq 0 ]]; then
      sqlite_launched=1
      log_msg "All Research + 91k GenAI tracks done! Building unified SQLite pack..."
      cd "${REPO_DIR}" && "${PY_BIN}" src/stage8_research/build_sqlite_pack.py >> "${WATCH_LOG}" 2>&1 || true
    fi
    if [[ -f "${CKPT_DIR}/stage8_sqlite_bundle.done" ]]; then
      "${PY_BIN}" "${TG_PROG_PY}" full >/dev/null 2>&1 || true
      disk_line="$(df -h / | awk 'NR==2{print $4 " free"}')"
      log_msg "ALL RESEARCH & SCALING COMPLETE! Exiting watchdog."
      send_tg "HIMA-LENS ALL RESEARCH + 91K BRIEFINGS + VISION CNN COMPLETE! Unified SQLite pack ready. Disk: ${disk_line}"
      exit 0
    fi
  fi

  sleep 10
done
