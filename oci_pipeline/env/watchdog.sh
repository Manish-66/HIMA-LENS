#!/usr/bin/env bash
set -uo pipefail

DATA_ROOT="${DATA_ROOT:-/mnt/data/himalens}"
REPO_DIR="${DATA_ROOT}/repo/oci_pipeline"
MODE="${1:-full}"
TG_ENV="${DATA_ROOT}/.telegram.env"
WATCH_LOG="${DATA_ROOT}/logs/watchdog_${MODE}.log"
STATE_FILE="${DATA_ROOT}/logs/.watchdog_${MODE}_seen_ckpts"

mkdir -p "${DATA_ROOT}/logs"
touch "${STATE_FILE}"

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

fast_fail_count=0
last_fail_epoch=0
last_heartbeat=$(date +%s)

# Pre-seed existing completed checkpoints so startup does not replay historical alerts
ckpt_dir="${DATA_ROOT}/checkpoints/${MODE}"
if [[ -d "${ckpt_dir}" && ! -s "${STATE_FILE}" ]]; then
  for done_f in $(ls -tr "${ckpt_dir}"/*.done 2>/dev/null || true); do
    basename "${done_f}" .done >> "${STATE_FILE}"
  done
fi

log_msg "Watchdog started (mode=${MODE}, repo=${REPO_DIR})."
send_tg "HIMA-LENS watchdog active (mode=${MODE}) on himalens-oci."

while true; do
  latest_log="$(ls -t "${DATA_ROOT}/logs/run_all_${MODE}_"*.log 2>/dev/null | head -n 1 || true)"

  # 1. Notify newly completed checkpoints
  ckpt_dir="${DATA_ROOT}/checkpoints/${MODE}"
  if [[ -d "${ckpt_dir}" ]]; then
    for done_f in $(ls -tr "${ckpt_dir}"/*.done 2>/dev/null || true); do
      cname="$(basename "${done_f}" .done)"
      if ! grep -Fxq "${cname}" "${STATE_FILE}"; then
        echo "${cname}" >> "${STATE_FILE}"
        log_msg "Milestone completed: ${cname}"
        send_tg "HIMA-LENS (${MODE}): Completed ${cname}"
      fi
    done
  fi

  # 2. Check completion banner
  if [[ -n "${latest_log}" ]] && grep -q "PIPELINE COMPLETE (${MODE})" "${latest_log}"; then
    disk_line="$(df -h / | awk 'NR==2{print $4 " free (" $5 " used)"}')"
    log_msg "Pipeline complete detected in ${latest_log}. Exiting watchdog."
    send_tg "HIMA-LENS (${MODE}) COMPLETE! All Stages 0-7 finished. Disk: ${disk_line}. Log: $(basename "${latest_log}")"
    exit 0
  fi

  # 3. Check if pipeline process or tmux runner is alive
  is_alive=0
  if tmux has-session -t "himalens-${MODE}" 2>/dev/null; then
    is_alive=1
  elif pgrep -f "run_all\.sh --mode ${MODE}|src/stage.*--mode ${MODE}" >/dev/null 2>&1; then
    is_alive=1
  fi

  if [[ "${is_alive}" -eq 0 ]]; then
    now_epoch=$(date +%s)
    elapsed_since_last=$(( now_epoch - last_fail_epoch ))
    if [[ "${last_fail_epoch}" -gt 0 && "${elapsed_since_last}" -lt 300 ]]; then
      fast_fail_count=$(( fast_fail_count + 1 ))
    else
      fast_fail_count=1
    fi
    last_fail_epoch="${now_epoch}"

    err_tail="No log found"
    if [[ -n "${latest_log}" ]]; then
      err_tail="$(tail -n 12 "${latest_log}" | tr -cd '\11\12\15\40-\176' | tail -c 1200)"
    fi

    if [[ "${fast_fail_count}" -ge 3 ]]; then
      log_msg "CRITICAL: ${fast_fail_count} consecutive quick failures (<5m). Halting auto-restart."
      send_tg "CRITICAL STOP: HIMA-LENS (${MODE}) crashed ${fast_fail_count}x quickly and halted auto-restart.
Last log ($(basename "${latest_log:-none}")):
${err_tail}"
      exit 1
    fi

    log_msg "Runner stopped unexpectedly (attempt ${fast_fail_count}/3). Restarting in 30s..."
    send_tg "WARNING: HIMA-LENS (${MODE}) stopped unexpectedly. Auto-restarting in 30s (attempt ${fast_fail_count}/3).
Tail:
${err_tail}"
    sleep 30

    rm -f "${DATA_ROOT}/stage1/${MODE}/sentinel2/"*.tmp 2>/dev/null || true
    tmux new-session -d -s "himalens-${MODE}" "cd '${REPO_DIR}' && ./run_all.sh --mode '${MODE}'"
    log_msg "Relaunched tmux session himalens-${MODE}."
  fi

  # 4. Periodic 4-hour liveness heartbeat
  now_epoch=$(date +%s)
  if [[ $(( now_epoch - last_heartbeat )) -ge 14400 ]]; then
    last_heartbeat="${now_epoch}"
    s1_tail="$(tail -n 1 "${DATA_ROOT}/logs/stage1_ingest.log" 2>/dev/null || echo 'running')"
    disk_line="$(df -h / | awk 'NR==2{print $4 " free"}')"
    send_tg "HIMA-LENS (${MODE}) heartbeat OK | Disk: ${disk_line} | Latest: ${s1_tail}"
  fi

  sleep 60
done
