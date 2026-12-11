#!/usr/bin/env python3
from __future__ import annotations

import html
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA_ROOT = Path(os.environ.get("DATA_ROOT", "/mnt/data/himalens"))
EXPORT_ROOT = Path(os.environ.get("EXPORT_DIR", "/mnt/data/export"))
MODE = sys.argv[1] if len(sys.argv) > 1 else "full"

TG_ENV = DATA_ROOT / ".telegram.env"
MSG_ID_FILE = DATA_ROOT / "logs" / f".watchdog_{MODE}_status_msgid"
LAST_TEXT_FILE = DATA_ROOT / "logs" / f".watchdog_{MODE}_last_text"

S1_OPEN = [
    "stage1_boundaries",
    "stage1_dem",
    "stage1_worldcover",
    "stage1_soilgrids",
    "stage1_osm",
    "stage1_rainfall",
]
S2_COMPOSITES = [
    "2022_pre",
    "2022_post",
    "2023_pre",
    "2023_post",
    "2024_pre",
    "2024_post",
    "2025_pre",
    "2025_post",
]
STAGE2 = ["stage2_terrain_hydrology", "stage2_shalstab", "stage2_proximity", "stage2_scars"]
STAGE3 = ["stage3_h3_cube", "stage3_train_cv", "stage3_rainfall_shap"]
STAGE4 = ["stage4_criticality", "stage4_isochrones"]
STAGE5 = ["stage5_vectors", "stage5_terrain"]
STAGE7 = ["stage7_postgis", "stage7_export_bundle"]

EST_HP_S2_BLOCKS = 51


def load_tg_env() -> tuple[str, str]:
    if not TG_ENV.exists():
        return "", ""
    token, chat_id = "", ""
    for line in TG_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("TG_BOT_TOKEN="):
            token = line.split("=", 1)[1].strip().strip('"').strip("'")
        elif line.startswith("TG_CHAT_ID="):
            chat_id = line.split("=", 1)[1].strip().strip('"').strip("'")
    return token, chat_id


def bar(frac: float, width: int = 14) -> str:
    frac = max(0.0, min(1.0, frac))
    filled = int(round(frac * width))
    return ("█" * filled) + ("░" * (width - filled))


def sample_sys_stats() -> tuple[float, float, float, float, float, int]:
    st = os.statvfs("/")
    disk_free_gb = (st.f_bavail * st.f_frsize) / (1024 ** 3)
    disk_tot_gb = (st.f_blocks * st.f_frsize) / (1024 ** 3)

    meminfo = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        meminfo[k] = int(v.strip().split()[0])
    tot_gb = meminfo["MemTotal"] / (1024 ** 2)
    avail_gb = meminfo.get("MemAvailable", meminfo["MemFree"]) / (1024 ** 2)
    used_gb = max(0.0, tot_gb - avail_gb)

    def rx_bytes() -> int:
        for line in Path("/proc/net/dev").read_text().splitlines():
            if "ens3" in line or "eth0" in line:
                return int(line.split(":")[1].split()[0])
        return 0

    r0 = rx_bytes()
    time.sleep(0.5)
    r1 = rx_bytes()
    mbps = ((r1 - r0) * 8.0) / (0.5 * 1e6)

    try:
        out = subprocess.check_output(["pgrep", "-fc", r"src/stage|multiprocessing\.spawn"], text=True).strip()
        n_procs = int(out)
    except Exception:
        n_procs = 0

    return used_gb, tot_gb, disk_free_gb, disk_tot_gb, mbps, n_procs


def get_latest_activity() -> tuple[str, bool]:
    log_dir = DATA_ROOT / "logs"
    master_logs = sorted(log_dir.glob(f"run_all_{MODE}_*.log"), key=lambda p: p.stat().st_mtime)
    is_complete = False
    if master_logs:
        m_tail = master_logs[-1].read_text(encoding="utf-8", errors="ignore").splitlines()[-10:]
        if any(f"PIPELINE COMPLETE ({MODE})" in l for l in m_tail):
            is_complete = True

    # Pick whichever stage/master log updated most recently so block progress shows cleanly
    candidates = [p for p in log_dir.glob("*.log") if "watchdog" not in p.name]
    if not candidates:
        return "", is_complete
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    lines = [l.strip() for l in newest.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
    for l in reversed(lines[-10:]):
        if " | " in l:
            parts = l.split(" | ", 3)
            if len(parts) == 4:
                return f"[{parts[0][11:19]} UTC] {parts[3].strip()}", is_complete
        return l, is_complete
    return "", is_complete


def build_status_message() -> str:
    ckpt_dir = DATA_ROOT / "checkpoints" / MODE
    done = {p.stem for p in ckpt_dir.glob("*.done")} if ckpt_dir.exists() else set()

    f_s0 = 1.0 if "stage0_clean" in done else 0.0
    f_s1_open = sum(1 for t in S1_OPEN if t in done) / len(S1_OPEN)

    s2_dir = DATA_ROOT / "stage1" / MODE / "sentinel2"
    s2_fracs: dict[str, float] = {}
    s2_active: list[tuple[str, int]] = []
    for tag in S2_COMPOSITES:
        if f"stage1_s2_{tag}" in done:
            s2_fracs[tag] = 1.0
        else:
            bdir = s2_dir / f".blk_s2_{tag}_10m_utm"
            if bdir.exists():
                cnt = len([p for p in bdir.glob("blk_*") if p.suffix in (".npy", ".z") and ".tmp" not in p.name])
                s2_active.append((tag, cnt))
                s2_fracs[tag] = min(0.98, cnt / float(EST_HP_S2_BLOCKS))
            else:
                s2_fracs[tag] = 0.0
    f_s1_s2 = sum(s2_fracs.values()) / len(S2_COMPOSITES)

    f_s2 = sum(1 for t in STAGE2 if t in done) / len(STAGE2)
    f_s3 = sum(1 for t in STAGE3 if t in done) / len(STAGE3)
    f_s4 = sum(1 for t in STAGE4 if t in done) / len(STAGE4)
    f_s5 = sum(1 for t in STAGE5 if t in done) / len(STAGE5)

    exp_dir = (EXPORT_ROOT / "test_mandi") if MODE == "test" else EXPORT_ROOT
    b_jsonl = exp_dir / "hp_top5000_briefings.jsonl"
    b_target = 200 if MODE == "test" else 5000
    b_lines = 0
    if "stage6_genai" in done:
        f_s6 = 1.0
        b_lines = b_target
    elif b_jsonl.exists():
        b_lines = sum(1 for l in b_jsonl.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip())
        f_s6 = min(0.98, b_lines / float(b_target))
    else:
        f_s6 = 0.0

    f_s7 = sum(1 for t in STAGE7 if t in done) / len(STAGE7)

    overall = (
        0.04 * f_s0
        + 0.08 * f_s1_open
        + 0.48 * f_s1_s2
        + 0.12 * f_s2
        + 0.12 * f_s3
        + 0.05 * f_s4
        + 0.05 * f_s5
        + 0.04 * f_s6
        + 0.02 * f_s7
    )

    used_gb, tot_gb, disk_free_gb, disk_tot_gb, mbps, n_procs = sample_sys_stats()
    ist_now = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%d-%b %H:%M:%S IST")
    latest_line, is_complete = get_latest_activity()

    state_tag = "COMPLETE" if is_complete else ("RUNNING" if n_procs > 0 else "RECOVERING")
    s1_s2_done = sum(1 for t in S2_COMPOSITES if f"stage1_s2_{t}" in done)

    rows = [
        f"Overall  {bar(overall, 16)} {overall*100:5.1f}%",
        "",
        f"S0 Inputs     : {'DONE' if f_s0 == 1 else 'WAIT'}",
        f"S1 OpenData   : {sum(1 for t in S1_OPEN if t in done)}/{len(S1_OPEN)} DONE",
        f"S1 Sentinel-2 : {bar(f_s1_s2, 10)} {s1_s2_done}/{len(S2_COMPOSITES)} ({f_s1_s2*100:2.0f}%)",
    ]
    for tag, cnt in s2_active:
        pct = min(100, int(round((cnt / EST_HP_S2_BLOCKS) * 100)))
        rows.append(f"  {tag:<9} {bar(cnt / EST_HP_S2_BLOCKS, 10)} {cnt:>2}/{EST_HP_S2_BLOCKS} ({pct:2d}%)")
    rows.extend([
        f"S2 Physics    : {bar(f_s2, 10)} {sum(1 for t in STAGE2 if t in done)}/{len(STAGE2)}",
        f"S3 ML + SHAP  : {bar(f_s3, 10)} {sum(1 for t in STAGE3 if t in done)}/{len(STAGE3)}",
        f"S4 Routing    : {bar(f_s4, 10)} {sum(1 for t in STAGE4 if t in done)}/{len(STAGE4)}",
        f"S5 PMTiles    : {bar(f_s5, 10)} {sum(1 for t in STAGE5 if t in done)}/{len(STAGE5)}",
        f"S6 GenAI RAG  : {bar(f_s6, 10)} {b_lines}/{b_target}",
        f"S7 Export+DB  : {bar(f_s7, 10)} {sum(1 for t in STAGE7 if t in done)}/{len(STAGE7)}",
        "",
        f"RAM : {used_gb:4.1f}/{tot_gb:.1f} GB ({used_gb/tot_gb*100:2.0f}%) | Workers: {n_procs}",
        f"NIC : {mbps:4.0f} Mbps   | Disk: {disk_free_gb:.1f}/{disk_tot_gb:.0f} GB free",
    ])

    body = "\n".join(rows)
    header = f"<b>HIMA-LENS OCI ({html.escape(MODE)}) — {state_tag}</b>\n<i>Updated {ist_now}</i>"
    msg = f"{header}\n<pre>{html.escape(body)}</pre>"
    if latest_line:
        msg += f"\n<b>Latest:</b> <code>{html.escape(latest_line)}</code>"
    return msg


def tg_call(token: str, method: str, params: dict) -> dict:
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> None:
    token, chat_id = load_tg_env()
    if not token or not chat_id:
        return
    text = build_status_message()
    if LAST_TEXT_FILE.exists() and LAST_TEXT_FILE.read_text(encoding="utf-8") == text:
        return

    msg_id = MSG_ID_FILE.read_text(encoding="utf-8").strip() if MSG_ID_FILE.exists() else ""
    if msg_id:
        try:
            tg_call(
                token,
                "editMessageText",
                {"chat_id": chat_id, "message_id": msg_id, "text": text, "parse_mode": "HTML"},
            )
            LAST_TEXT_FILE.write_text(text, encoding="utf-8")
            return
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")
            if "message is not modified" in body.lower():
                return
            if exc.code == 429:
                return

    res = tg_call(
        token,
        "sendMessage",
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_notification": "true"},
    )
    new_id = (res.get("result") or {}).get("message_id")
    if new_id:
        MSG_ID_FILE.write_text(str(new_id), encoding="utf-8")
        LAST_TEXT_FILE.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
