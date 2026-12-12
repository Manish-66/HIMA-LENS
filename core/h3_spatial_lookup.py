"""Spatial H3 telemetry, live rainfall, and engineering manual lookup for HIMA-LENS.

Uses the offline unified SQLite bundle (``hp_h3_telemetry.sqlite``) generated
by the OCI pipeline (486,852 Himachal Pradesh H3 Res 9 hexagons + conformal
uncertainty + highway criticality + precomputed OCI briefings + HPPWD/Cruden-Varnes
manual excerpts) and gracefully returns ``None`` if the bundle is not yet present locally.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

try:
    import h3  # type: ignore
except ImportError:
    h3 = None

BASE_DIR = Path(__file__).resolve().parent.parent
_RAIN_CACHE: dict[tuple[float, float], tuple[float, float]] = {}


def resolve_telemetry_db_path() -> Path | None:
    candidates = [
        os.environ.get("HIMALENS_TELEMETRY_DB", ""),
        str(BASE_DIR / "data" / "hp_h3_telemetry.sqlite"),
        "/mnt/data/export/hp_h3_telemetry.sqlite",
    ]
    for c in candidates:
        if c:
            p = Path(c)
            if p.exists() and p.is_file():
                return p
    return None


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_live_24h_rainfall_mm(lat: float, lng: float) -> float | None:
    key = (round(lat, 1), round(lng, 1))
    now = time.time()
    if key in _RAIN_CACHE:
        cached_at, val = _RAIN_CACHE[key]
        if now - cached_at < 900.0:
            return val
    try:
        url = (
            f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lng:.4f}"
            "&daily=precipitation_sum&forecast_days=1&timezone=Asia/Kolkata"
        )
        with urllib.request.urlopen(url, timeout=3.5) as resp:
            wx = json.loads(resp.read().decode("utf-8"))
        val = float((wx.get("daily", {}).get("precipitation_sum") or [0.0])[0] or 0.0)
        _RAIN_CACHE[key] = (now, val)
        return val
    except Exception:
        return None


def interpolate_rainfall_risk(row: dict[str, Any], rain_24h_mm: float) -> float | None:
    try:
        buckets = [
            (0.0, float(row["risk_rain_0mm"])),
            (25.0, float(row["risk_rain_25mm"])),
            (60.0, float(row["risk_rain_60mm"])),
            (120.0, float(row["risk_rain_120mm"])),
            (200.0, float(row["risk_rain_200mm"])),
        ]
    except (KeyError, TypeError, ValueError):
        return None
    if rain_24h_mm <= buckets[0][0]:
        return round(buckets[0][1], 4)
    if rain_24h_mm >= buckets[-1][0]:
        return round(buckets[-1][1], 4)
    for (x0, y0), (x1, y1) in zip(buckets[:-1], buckets[1:]):
        if x0 <= rain_24h_mm <= x1:
            t = (rain_24h_mm - x0) / max(1e-6, (x1 - x0))
            return round(y0 + t * (y1 - y0), 4)
    return round(buckets[0][1], 4)


def _search_manual_citations(conn: sqlite3.Connection, query_terms: list[str], top_k: int = 2) -> list[dict[str, Any]]:
    try:
        rows = conn.execute("SELECT doc_name, page, chunk_text FROM manual_chunks").fetchall()
    except Exception:
        return []
    if not rows:
        return []
    terms = [t.lower() for t in query_terms if len(t) >= 3]
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        doc_name = str(r["doc_name"])
        if doc_name.endswith(".docx") and "Data Collection Sheet" in doc_name:
            continue
        clean_txt = re.sub(r"\s+", " ", str(r["chunk_text"])).strip()
        txt_l = clean_txt.lower()
        if any(skip_w in txt_l for skip_w in ("sub-marine landslides", "tsunamis", "ocean or other water bodies")):
            continue
        distinct_hits = sum(1 for t in set(terms) if t in txt_l)
        if distinct_hits > 0:
            doc_bonus = 1.6 if "Bio-engineering" in doc_name else (1.3 if "Circular" in doc_name or "Cruden" in doc_name else 1.0)
            scored.append(
                (
                    distinct_hits * doc_bonus,
                    {"doc_name": doc_name, "page": int(r["page"]), "excerpt": clean_txt[:240]},
                )
            )
    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:top_k]]


def lookup_site_telemetry(lat: float, lng: float, movement_type: str = "", district: str = "") -> dict[str, Any] | None:
    """Resolve exact H3 Res 9 telemetry, conformal CI, highway criticality, briefing, and RAG citations."""
    db_path = resolve_telemetry_db_path()
    if db_path is None:
        return None

    try:
        with closing(_connect(db_path)) as conn:
            row = None
            if h3 is not None:
                try:
                    cid = h3.latlng_to_cell(lat, lng, 9)
                    row = conn.execute("SELECT * FROM h3_telemetry WHERE h3_id = ?", (cid,)).fetchone()
                except Exception:
                    row = None

            if row is None:
                # Pure SQLite bounding-box nearest centroid (<0.5ms via idx_h3_lat_lon)
                cos_lat = max(0.3, math.cos(math.radians(lat)))
                row = conn.execute(
                    """
                    SELECT * FROM h3_telemetry
                    WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?
                    ORDER BY ((lat - ?) * (lat - ?) + ((lon - ?) * ?) * ((lon - ?) * ?)) ASC
                    LIMIT 1
                    """,
                    (lat - 0.015, lat + 0.015, lng - 0.015, lng + 0.015, lat, lat, lng, cos_lat, lng, cos_lat),
                ).fetchone()

            if row is None:
                return None

            cell = dict(row)
            h3_id = str(cell["h3_id"])

            # Optional precomputed OCI briefing
            briefing = None
            try:
                b_row = conn.execute(
                    "SELECT risk_summary, primary_mechanism, immediate_field_action, long_term_countermeasure FROM briefings WHERE h3_id = ?",
                    (h3_id,),
                ).fetchone()
                if b_row:
                    briefing = dict(b_row)
            except Exception:
                pass

            # Optional nearest highway corridor criticality (within ~8 km)
            nearest_hw = None
            try:
                hw_row = conn.execute(
                    """
                    SELECT name, ref, nh_tag, highway, criticality_score, isolated_settlements, detour_penalty_min
                    FROM highway_corridors
                    WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?
                    ORDER BY ((lat - ?) * (lat - ?) + (lon - ?) * (lon - ?)) ASC
                    LIMIT 1
                    """,
                    (lat - 0.08, lat + 0.08, lng - 0.08, lng + 0.08, lat, lat, lng, lng),
                ).fetchone()
                if hw_row:
                    nearest_hw = dict(hw_row)
            except Exception:
                pass

            # Engineering manual RAG citations
            q_terms = [
                "retaining wall", "gabion", "bio-engineering", "vetiver",
                "weep hole", "drainage", "check dam", "revetment", movement_type,
            ]
            citations = _search_manual_citations(conn, q_terms, top_k=2)

        live_rain = fetch_live_24h_rainfall_mm(lat, lng)
        live_risk = interpolate_rainfall_risk(cell, live_rain) if live_rain is not None else None

        try:
            top_drivers = json.loads(cell.get("top_drivers_json") or "[]")
        except Exception:
            top_drivers = []

        raw_clay = float(cell.get("soil_clay_mean") or 0.0)
        raw_sand = float(cell.get("soil_sand_mean") or 0.0)
        clay_pct = round(raw_clay / 10.0, 1) if raw_clay > 100.0 else round(raw_clay, 1)
        sand_pct = round(raw_sand / 10.0, 1) if raw_sand > 100.0 else round(raw_sand, 1)

        return {
            "h3_id": h3_id,
            "db_source": db_path.name,
            "district": cell.get("district") or district,
            "elev_mean_m": round(float(cell.get("elev_mean") or 0.0), 1),
            "slope_mean_deg": round(float(cell.get("slope_mean") or 0.0), 1),
            "slope_p90_deg": round(float(cell.get("slope_p90") or 0.0), 1),
            "twi_p90": round(float(cell.get("twi_p90") or 0.0), 2),
            "shalstab_qcrit_mm_day": round(float(cell.get("qcrit_min") or 0.0), 1),
            "dist_road_m": round(float(cell.get("dist_road_m_min") or 0.0), 1),
            "dist_nh_m": round(float(cell.get("dist_nh_m_min") or 0.0), 1),
            "dist_river_m": round(float(cell.get("dist_river_m_min") or 0.0), 1),
            "soil_clay_pct": clay_pct,
            "soil_sand_pct": sand_pct,
            "rain_jjas_mm": round(float(cell.get("rain_jjas_mm_mean") or 0.0), 1),
            "rain_p95_mm": round(float(cell.get("rain_p95_mm_mean") or 0.0), 1),
            "s2_scar_frac": round(float(cell.get("s2_scar_frac") or 0.0), 4),
            "risk_tier": str(cell.get("risk_tier") or "MODERATE"),
            "risk_rain_0mm": round(float(cell.get("risk_rain_0mm") or 0.0), 4),
            "risk_rain_25mm": round(float(cell.get("risk_rain_25mm") or 0.0), 4),
            "risk_rain_60mm": round(float(cell.get("risk_rain_60mm") or 0.0), 4),
            "risk_rain_120mm": round(float(cell.get("risk_rain_120mm") or 0.0), 4),
            "risk_rain_200mm": round(float(cell.get("risk_rain_200mm") or 0.0), 4),
            "prob_ensemble_cal": round(float(cell.get("prob_ensemble_cal") or cell.get("risk_rain_120mm") or 0.0), 4),
            "ensemble_std": round(float(cell.get("ensemble_std") or 0.0), 4),
            "conformal_ci90_low": round(float(cell.get("conformal_ci90_low") or 0.0), 4),
            "conformal_ci90_high": round(float(cell.get("conformal_ci90_high") or 1.0), 4),
            "live_rain_24h_mm": live_rain,
            "live_risk_score": live_risk,
            "top_shap_drivers": top_drivers,
            "nearest_highway": nearest_hw,
            "oci_briefing": briefing,
            "manual_citations": citations,
        }
    except Exception:
        return None
