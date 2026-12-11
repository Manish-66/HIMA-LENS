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


def sample_sys_stats() -> tuple[float, float, float, float, float, int, float]:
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

    def cpu_sample() -> tuple[int, int]:
        parts = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:8]]
        return sum(parts), parts[3] + parts[4]

    def rx_bytes() -> int:
        for line in Path("/proc/net/dev").read_text().splitlines():
            if "ens3" in line or "eth0" in line:
                return int(line.split(":")[1].split()[0])
        return 0

    t0, i0 = cpu_sample()
    r0 = rx_bytes()
    time.sleep(0.5)
    t1, i1 = cpu_sample()
    r1 = rx_bytes()
    cpu_pct = 100.0 * (1.0 - (i1 - i0) / max(1, t1 - t0))
    mbps = ((r1 - r0) * 8.0) / (0.5 * 1e6)

    try:
        out = subprocess.check_output(
            ["pgrep", "-fc", r"src/stage|multiprocessing\.spawn|run_track"], text=True
        ).strip()
        n_procs = int(out)
    except Exception:
        n_procs = 0

    return used_gb, tot_gb, disk_free_gb, disk_tot_gb, mbps, n_procs, cpu_pct


def get_latest_activity(is_stage8: bool) -> str:
    log_dir = DATA_ROOT / "logs"
    if is_stage8:
        candidates = [p for p in log_dir.glob("stage8_*.log")] + [p for p in log_dir.glob("track*_stdout.log")]
        candidates = [p for p in candidates if p.exists() and p.stat().st_size > 0]
    else:
        candidates = [p for p in log_dir.glob("*.log") if "watchdog" not in p.name]
    if not candidates:
        return ""
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    lines = [l.strip() for l in newest.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
    for l in reversed(lines[-10:]):
        if " | " in l:
            parts = l.split(" | ", 3)
            if len(parts) == 4:
                return f"[{parts[0][11:19]} UTC] {parts[3].strip()}"
        return l
    return ""


def _build_stage8_message(done: set[str], stats: tuple) -> str:
    used_gb, tot_gb, disk_free_gb, disk_tot_gb, mbps, n_procs, cpu_pct = stats
    ist_now = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%d-%b %H:%M:%S IST")

    # Track 1 progress from stage8_track1_research.log
    t1_done = "stage8_track1_research" in done
    t1_step = "DONE (Ablations+Hindcast+22.7k Patches+Figs)" if t1_done else "Initializing..."
    t1_frac = 1.0 if t1_done else 0.05
    t1_log = DATA_ROOT / "logs" / "stage8_track1_research.log"
    if not t1_done and t1_log.exists():
        txt = t1_log.read_text(encoding="utf-8", errors="ignore")
        if "Saved " in txt and "EO patches" in txt:
            t1_frac, t1_step = 0.88, "Rendering 300-DPI Figures & Atlas"
        elif "Extracting " in txt:
            t1_frac, t1_step = 0.68, "Extracting 22.7k 64x64x14 EO+DEM Patches"
        elif "Temporal Hindcast" in txt:
            t1_frac, t1_step = 0.50, "Running 2023 Out-of-Time Hindcast"
        elif "Ablation tuning" in txt:
            t1_frac, t1_step = 0.22, "Tuning XGB/LGB (80 trials) + CatBoost"

    # Track 2 progress (30k -> 91k briefings)
    b91 = EXPORT_ROOT / "hp_top91713_briefings.jsonl"
    b30 = EXPORT_ROOT / "hp_top30000_briefings.jsonl"
    if b91.exists():
        b_target = 91713
        b_cnt = sum(1 for l in b91.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip())
    elif b30.exists():
        b_target = 30000
        b_cnt = sum(1 for l in b30.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip())
    else:
        b_target = 30000
        b_cnt = 5000
    t2_done = ("stage8_track2_genai" in done and b_target == 30000 and not b91.exists()) or (
        "stage8_track2_91k" in done
    )
    f_t2 = 1.0 if t2_done else min(0.99, b_cnt / float(b_target))

    # Track 4 (PyTorch Multimodal Vision DL)
    t4_done = "stage8_track4_vision" in done
    t4_log = DATA_ROOT / "logs" / "stage8_track4_vision.log"
    t4_frac = 1.0 if t4_done else 0.0
    t4_status = "DONE" if t4_done else ("Queued (waits for Track 1 EO patches)" if not t1_done else "Starting...")
    if not t4_done and t4_log.exists():
        lines = [l.strip() for l in t4_log.read_text(encoding="utf-8", errors="ignore").splitlines() if "Epoch" in l or "Fold" in l]
        if lines:
            t4_status = lines[-1].split(" | ")[-1][:42]
            t4_frac = 0.45

    # Track 5 (SQLite Telemetry + Integration pack)
    t5_done = "stage8_sqlite_bundle" in done
    f_t5 = 1.0 if t5_done else 0.0

    overall = 0.35 * t1_frac + 0.35 * f_t2 + 0.25 * t4_frac + 0.05 * f_t5
    all_done = t1_done and t2_done and t4_done and t5_done
    state_tag = "ALL RESEARCH COMPLETE" if all_done else ("RUNNING MAX-POWER" if n_procs > 0 else "IDLE")

    rows = [
        f"Base Pipeline (S0-S7): ████████████████ 100% DONE",
        f"Research+Scale Total : {bar(overall, 16)} {overall*100:5.1f}%",
        "",
        f"Track 1 (ML+2023+Patches): {bar(t1_frac, 10)} {t1_frac*100:3.0f}%",
        f"  -> {t1_step}",
        f"Track 2 (RAG + Briefings): {bar(f_t2, 10)} {b_cnt:,}/{b_target:,}",
        f"Track 4 (PyTorch EO CNN) : {bar(t4_frac, 10)} {t4_status}",
        f"SQLite Unified Pack      : {'DONE' if t5_done else 'QUEUED'}",
        "",
        f"CPU : {cpu_pct:5.1f}% (16 vCPU) | Workers: {n_procs}",
        f"RAM : {used_gb:4.1f}/{tot_gb:.1f} GB ({used_gb/tot_gb*100:2.0f}%) | NIC: {mbps:.0f} Mbps",
        f"Disk: {disk_free_gb:.1f}/{disk_tot_gb:.0f} GB free",
    ]
    latest = get_latest_activity(is_stage8=True)
    header = f"<b>HIMA-LENS OCI Research &amp; Scaling — {state_tag}</b>\n<i>Updated {ist_now}</i>"
    msg = f"{header}\n<pre>{html.escape(chr(10).join(rows))}</pre>"
    if latest:
        msg += f"\n<b>Latest:</b> <code>{html.escape(latest)}</code>"
    return msg


def build_status_message() -> str:
    ckpt_dir = DATA_ROOT / "checkpoints" / MODE
    done = {p.stem for p in ckpt_dir.glob("*.done")} if ckpt_dir.exists() else set()
    stats = sample_sys_stats()

    if "stage7_export_bundle" in done and (
        any("stage8" in p.name or "track" in p.name for p in (DATA_ROOT / "logs").glob("*.log"))
    ):
        return _build_stage8_message(done, stats)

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
    overall = 0.04 * f_s0 + 0.08 * f_s1_open + 0.48 * f_s1_s2 + 0.12 * f_s2 + 0.12 * f_s3 + 0.05 * f_s4 + 0.05 * f_s5 + 0.04 * f_s6 + 0.02 * f_s7

    used_gb, tot_gb, disk_free_gb, disk_tot_gb, mbps, n_procs, cpu_pct = stats
    ist_now = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%d-%b %H:%M:%S IST")
    latest_line = get_latest_activity(is_stage8=False)
    state_tag = "COMPLETE" if "stage7_export_bundle" in done else ("RUNNING" if n_procs > 0 else "RECOVERING")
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
        f"CPU : {cpu_pct:5.1f}% | Workers: {n_procs}",
        f"RAM : {used_gb:4.1f}/{tot_gb:.1f} GB ({used_gb/tot_gb*100:2.0f}%) | NIC: {mbps:.0f} Mbps",
        f"Disk: {disk_free_gb:.1f}/{disk_tot_gb:.0f} GB free",
    ])
    header = f"<b>HIMA-LENS OCI ({html.escape(MODE)}) — {state_tag}</b>\n<i>Updated {ist_now}</i>"
    msg = f"{header}\n<pre>{html.escape(chr(10).join(rows))}</pre>"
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
