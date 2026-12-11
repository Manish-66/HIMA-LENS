#!/usr/bin/env python3
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import geopandas as gpd
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import mark_task_done
from src.common.config import load_context, setup_logger


def build_unified_sqlite() -> dict:
    ctx = load_context(mode="full")
    logger = setup_logger("stage8_sqlite_bundle", ctx.logs_dir)
    t0 = time.time()

    scored_pq = ctx.mode_export_dir / "hp_h3_res9_scored.parquet"
    unc_pq = ctx.mode_export_dir / "research" / "hp_h3_res9_uncertainty.parquet"
    out_db = ctx.mode_export_dir / "hp_h3_telemetry.sqlite"
    tmp_db = ctx.mode_export_dir / "hp_h3_telemetry.sqlite.tmp"
    tmp_db.unlink(missing_ok=True)

    df = pd.DataFrame(gpd.read_parquet(scored_pq).drop(columns=["geometry"]))
    if unc_pq.exists():
        unc = pd.read_parquet(unc_pq)
        df = df.merge(unc, on="h3_id", how="left")

    conn = sqlite3.connect(str(tmp_db))
    df.to_sql("h3_telemetry", conn, if_exists="replace", index=False)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_h3_id ON h3_telemetry (h3_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_h3_lat_lon ON h3_telemetry (lat, lon)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_h3_district_tier ON h3_telemetry (district, risk_tier)")

    rag_pq = ctx.mode_export_dir / "hp_ddmp_rag_embeddings.parquet"
    if rag_pq.exists():
        rag_df = pd.read_parquet(rag_pq)[["doc_name", "page", "chunk_text"]]
        rag_df.to_sql("manual_chunks", conn, if_exists="replace", index=False)

    # Load richest available briefings file into the same SQLite DB for 1-file app deployment
    briefing_candidates = [
        ctx.mode_export_dir / "hp_top91713_briefings.jsonl",
        ctx.mode_export_dir / "hp_top30000_briefings.jsonl",
        ctx.mode_export_dir / "hp_top5000_briefings.jsonl",
    ]
    b_src = next((p for p in briefing_candidates if p.exists() and p.stat().st_size > 0), None)
    b_count = 0
    if b_src is not None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS briefings (h3_id TEXT PRIMARY KEY, risk_summary TEXT, primary_mechanism TEXT, immediate_field_action TEXT, long_term_countermeasure TEXT)"
        )
        recs = [json.loads(l) for l in b_src.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
        conn.executemany(
            "INSERT OR REPLACE INTO briefings VALUES (:h3_id, :risk_summary, :primary_mechanism, :immediate_field_action, :long_term_countermeasure)",
            recs,
        )
        b_count = len(recs)

    # Also store highway choke-point nearest lookup table
    hw_path = ctx.mode_export_dir / "hp_highway_criticality.geojson"
    if hw_path.exists():
        hw = gpd.read_file(hw_path)
        hw["lat"] = hw.geometry.centroid.y
        hw["lon"] = hw.geometry.centroid.x
        hw_df = pd.DataFrame(hw.drop(columns=["geometry"]))
        hw_df.to_sql("highway_corridors", conn, if_exists="replace", index=False)

    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    tmp_db.replace(out_db)

    metrics = {
        "rows_h3": len(df),
        "briefings_packed": b_count,
        "has_uncertainty": unc_pq.exists(),
        "size_mb": round(out_db.stat().st_size / (1024 ** 2), 2),
        "runtime_s": round(time.time() - t0, 1),
    }
    mark_task_done(ctx.checkpoints_dir, "stage8_sqlite_bundle", "full", {"sqlite": str(out_db)}, metrics)
    logger.info("Built unified HIMA-LENS SQLite pack: %s", json.dumps(metrics))
    return metrics


if __name__ == "__main__":
    print(json.dumps(build_unified_sqlite(), indent=2))
