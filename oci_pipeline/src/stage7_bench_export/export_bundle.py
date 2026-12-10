#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import load_context, setup_logger
from src.stage7_bench_export import postgis_benchmark

FASTAPI_ROUTER_CODE = '''"""HIMA-LENS Drop-In FastAPI Router for H3 Res 9 Risk, Live Rainfall Interpolation & GenAI Briefings."""
from __future__ import annotations

import json
import os
import sqlite3
import urllib.request
from typing import Any

import psycopg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/api/v1/risk", tags=["HIMA-LENS Risk Intelligence"])

PG_DSN = os.environ.get("HIMALENS_PG_DSN", "postgresql://himalens:himalens_local@localhost:5432/himalens")
BRIEFINGS_SQLITE = os.environ.get("HIMALENS_BRIEFINGS_SQLITE", "/mnt/data/export/hp_top5000_briefings.sqlite")


class BriefingRequest(BaseModel):
    h3_id: str


def _interpolate_rainfall_risk(row: dict[str, Any], rain_24h_mm: float) -> float:
    buckets = [
        (0.0, float(row["risk_rain_0mm"])),
        (25.0, float(row["risk_rain_25mm"])),
        (60.0, float(row["risk_rain_60mm"])),
        (120.0, float(row["risk_rain_120mm"])),
        (200.0, float(row["risk_rain_200mm"])),
    ]
    if rain_24h_mm <= buckets[0][0]:
        return buckets[0][1]
    if rain_24h_mm >= buckets[-1][0]:
        return buckets[-1][1]
    for (x0, y0), (x1, y1) in zip(buckets[:-1], buckets[1:]):
        if x0 <= rain_24h_mm <= x1:
            t = (rain_24h_mm - x0) / (x1 - x0)
            return round(y0 + t * (y1 - y0), 4)
    return buckets[0][1]


@router.get("/cell/{h3_id}")
def get_cell_risk(h3_id: str) -> dict[str, Any]:
    with psycopg.connect(PG_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT h3_id, district, lat, lon, slope_p90, twi_p90, qcrit_min, dist_road_m_min,
                   s2_scar_frac, risk_rain_0mm, risk_rain_25mm, risk_rain_60mm,
                   risk_rain_120mm, risk_rain_200mm, risk_tier, top_drivers_json
            FROM h3_risk_res9 WHERE h3_id = %s
            """,
            (h3_id,),
        )
        rec = cur.fetchone()
    if not rec:
        raise HTTPException(status_code=404, detail=f"H3 cell {h3_id} not found")

    cols = [
        "h3_id", "district", "lat", "lon", "slope_p90", "twi_p90", "qcrit_min",
        "dist_road_m_min", "s2_scar_frac", "risk_rain_0mm", "risk_rain_25mm",
        "risk_rain_60mm", "risk_rain_120mm", "risk_rain_200mm", "risk_tier", "top_drivers_json",
    ]
    payload = dict(zip(cols, rec))

    if os.path.exists(BRIEFINGS_SQLITE):
        conn_sq = sqlite3.connect(BRIEFINGS_SQLITE)
        b_row = conn_sq.execute(
            "SELECT risk_summary, primary_mechanism, immediate_field_action, long_term_countermeasure FROM briefings WHERE h3_id = ?",
            (h3_id,),
        ).fetchone()
        conn_sq.close()
        if b_row:
            payload["cached_briefing"] = {
                "risk_summary": b_row[0],
                "primary_mechanism": b_row[1],
                "immediate_field_action": b_row[2],
                "long_term_countermeasure": b_row[3],
            }
    return payload


@router.get("/live")
def get_live_district_risk(lat: float = 31.7088, lon: float = 76.9320, limit: int = 250) -> dict[str, Any]:
    url = f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}&daily=precipitation_sum&forecast_days=1&timezone=Asia/Kolkata"
    with urllib.request.urlopen(url, timeout=15) as resp:
        wx = json.loads(resp.read().decode("utf-8"))
    rain_24h = float((wx.get("daily", {}).get("precipitation_sum") or [0.0])[0] or 0.0)

    with psycopg.connect(PG_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT h3_id, district, lat, lon, risk_rain_0mm, risk_rain_25mm,
                   risk_rain_60mm, risk_rain_120mm, risk_rain_200mm
            FROM h3_risk_res9
            WHERE geom && ST_MakeEnvelope(%s - 0.15, %s - 0.15, %s + 0.15, %s + 0.15, 4326)
            LIMIT %s
            """,
            (lon, lat, lon, lat, limit),
        )
        rows = cur.fetchall()

    out = []
    for r in rows:
        d = {
            "h3_id": r[0], "district": r[1], "lat": r[2], "lon": r[3],
            "risk_rain_0mm": r[4], "risk_rain_25mm": r[5], "risk_rain_60mm": r[6],
            "risk_rain_120mm": r[7], "risk_rain_200mm": r[8],
        }
        d["live_risk_score"] = _interpolate_rainfall_risk(d, rain_24h)
        out.append(d)

    return {"live_24h_rain_mm": rain_24h, "cells": out}


@router.post("/briefing")
def generate_briefing_fallback(req: BriefingRequest) -> dict[str, Any]:
    cell = get_cell_risk(req.h3_id)
    if "cached_briefing" in cell:
        return {"source": "precomputed_cache", **cell["cached_briefing"]}
    # Grounded deterministic fallback when GEMINI_API_KEY is absent
    return {
        "source": "physical_telemetry_template",
        "h3_id": req.h3_id,
        "risk_summary": f"Slope p90 {cell['slope_p90']:.1f} deg with SHALSTAB critical threshold {cell['qcrit_min']:.1f} mm/day.",
        "primary_mechanism": "Shallow translational saturation / road-cut daylighting failure",
        "immediate_field_action": "Clear catch-water drains, inspect toe cracking, and stage highway warning cones before heavy monsoon onset.",
        "long_term_countermeasure": "IS:14458 plum concrete / gabion breast wall with horizontal sub-surface weep drains.",
    }
'''

MAPLIBRE_TS_CODE = '''// HIMA-LENS Drop-In MapLibre GL JS + PMTiles Layer Integration (Next.js 14)
import maplibregl from 'maplibre-gl';
import { Protocol } from 'pmtiles';

export type RainfallScenarioField =
  | 'risk_rain_0mm'
  | 'risk_rain_25mm'
  | 'risk_rain_60mm'
  | 'risk_rain_120mm'
  | 'risk_rain_200mm';

export function registerHimaLensLayers(
  map: maplibregl.Map,
  cdnBaseUrl: string,
  scenarioField: RainfallScenarioField = 'risk_rain_120mm',
  onHighwayClick?: (props: Record<string, unknown>) => void,
) {
  const protocol = new Protocol();
  maplibregl.addProtocol('pmtiles', protocol.tile);

  map.addSource('himalens-terrain', {
    type: 'raster-dem',
    url: `pmtiles://${cdnBaseUrl}/hp_terrain_rgb.pmtiles`,
    tileSize: 256,
    encoding: 'mapbox',
  });

  map.setTerrain({ source: 'himalens-terrain', exaggeration: 1.35 });

  map.addSource('himalens-vectors', {
    type: 'vector',
    url: `pmtiles://${cdnBaseUrl}/hp_himalens_vectors.pmtiles`,
  });

  const riskPaint = {
    'fill-color': [
      'interpolate',
      ['linear'],
      ['get', scenarioField],
      0.0, '#10b981',
      0.35, '#f59e0b',
      0.65, '#f97316',
      0.85, '#dc2626',
    ] as any,
    'fill-opacity': 0.58,
  };

  map.addLayer({ id: 'h3-risk-z7', type: 'fill', source: 'himalens-vectors', 'source-layer': 'h3_risk_z7', minzoom: 6, maxzoom: 8.9, paint: riskPaint });
  map.addLayer({ id: 'h3-risk-z8', type: 'fill', source: 'himalens-vectors', 'source-layer': 'h3_risk_z8', minzoom: 9, maxzoom: 10.9, paint: riskPaint });
  map.addLayer({ id: 'h3-risk-z9', type: 'fill', source: 'himalens-vectors', 'source-layer': 'h3_risk_z9', minzoom: 11, maxzoom: 15, paint: riskPaint });

  map.addLayer({
    id: 's2-active-scars',
    type: 'fill',
    source: 'himalens-vectors',
    'source-layer': 's2_scars',
    paint: { 'fill-color': '#e11d48', 'fill-opacity': 0.72, 'fill-outline-color': '#ffffff' },
  });

  map.addLayer({
    id: 'highway-criticality',
    type: 'line',
    source: 'himalens-vectors',
    'source-layer': 'highway_criticality',
    paint: {
      'line-color': ['interpolate', ['linear'], ['get', 'criticality_score'], 0.3, '#facc15', 0.85, '#ef4444'],
      'line-width': ['interpolate', ['linear'], ['zoom'], 6, 1.5, 13, 5.5],
    },
  });

  if (onHighwayClick) {
    map.on('click', 'highway-criticality', (e) => {
      if (e.features && e.features[0]?.properties) onHighwayClick(e.features[0].properties);
    });
  }
}
'''


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_stage7(mode: str, skip_postgis: bool = False, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage7_bench_export", ctx.logs_dir)
    export_dir = ctx.mode_export_dir
    integ_dir = export_dir / "integration"
    integ_dir.mkdir(parents=True, exist_ok=True)

    bench_metrics = {}
    if not skip_postgis:
        try:
            bench_metrics = postgis_benchmark.run(ctx, force=force)
        except Exception as exc:
            logger.warning("PostGIS/k6 benchmark skipped or failed (%s); continuing export packaging.", exc)
            bench_metrics = {"status": f"skipped: {exc}"}

    (integ_dir / "fastapi_h3_risk_router.py").write_text(FASTAPI_ROUTER_CODE, encoding="utf-8")
    (integ_dir / "maplibre_himalens_layers.ts").write_text(MAPLIBRE_TS_CODE, encoding="utf-8")

    # Download script & Day 5 OCI VM cleanup checklist
    download_sh = f"""#!/usr/bin/env bash
set -euo pipefail
# Download permanent HIMA-LENS export bundle from OCI VM to local laptop or cloud storage
OCI_HOST="${{1:-ubuntu@<OCI_VM_IP>}}"
SSH_KEY="${{2:-~/.ssh/oci_key.pem}}"
LOCAL_DST="${{3:-./himalens_export_bundle}}"
mkdir -p "$LOCAL_DST"
rsync -avh --progress -e "ssh -i $SSH_KEY" "${{OCI_HOST}}:{export_dir}/" "$LOCAL_DST/"
# Optional R2 / Object Storage sync:
# rclone copy "{export_dir}/" r2:himalens-artifacts/ --progress
"""
    (export_dir / "download_to_local.sh").write_text(download_sh, encoding="utf-8")

    cleanup_md = """# Day 5 OCI VM Cleanup & Cost-Termination Checklist

1. Verify `SHA256SUMS.txt` and `MANIFEST.json` locally after running `download_to_local.sh`.
2. Confirm `hp_himalens_vectors.pmtiles`, `hp_terrain_rgb.pmtiles`, and `hp_h3_res9_scored.parquet` open cleanly locally.
3. In OCI Console: **Terminate Compute Instance** (`VM.Standard.E5.Flex`) and **Delete Detached Block Volume** (`/mnt/data`) so zero compute/storage charges accrue.
"""
    (export_dir / "day5_cleanup_checklist.md").write_text(cleanup_md, encoding="utf-8")

    # Generate MANIFEST.json and SHA256SUMS.txt
    manifest_files = []
    sha_lines = []
    total_bytes = 0
    for fpath in sorted(export_dir.rglob("*")):
        if not fpath.is_file() or fpath.name in ("MANIFEST.json", "SHA256SUMS.txt"):
            continue
        rel = fpath.relative_to(export_dir).as_posix()
        size = fpath.stat().st_size
        digest = _sha256(fpath)
        total_bytes += size
        manifest_files.append({"path": rel, "size_bytes": size, "size_mb": round(size / (1024 ** 2), 3), "sha256": digest})
        sha_lines.append(f"{digest}  {rel}")

    manifest = {
        "mode": ctx.mode,
        "total_size_gb": round(total_bytes / (1024 ** 3), 4),
        "file_count": len(manifest_files),
        "files": manifest_files,
        "postgis_benchmark": bench_metrics,
    }
    (export_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (export_dir / "SHA256SUMS.txt").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")

    mark_task_done(
        ctx.checkpoints_dir,
        "stage7_export_bundle",
        ctx.mode,
        {"manifest": str(export_dir / "MANIFEST.json"), "sha256": str(export_dir / "SHA256SUMS.txt")},
        {"total_size_gb": manifest["total_size_gb"], "file_count": manifest["file_count"]},
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 7: PostGIS Benchmark & Export Packager")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--skip-postgis", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_stage7(args.mode, skip_postgis=args.skip_postgis, force=args.force), indent=2))


if __name__ == "__main__":
    main()
