from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import geopandas as gpd
import psycopg

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_WGS84

logger = logging.getLogger("himalens.stage7.postgis")

SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS postgis;

DROP TABLE IF EXISTS h3_risk_res9 CASCADE;
CREATE TABLE h3_risk_res9 (
    h3_id TEXT PRIMARY KEY,
    h3_int BIGINT NOT NULL,
    h3_res8 TEXT NOT NULL,
    h3_res7 TEXT NOT NULL,
    district TEXT,
    basin_id TEXT,
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    slope_p90 REAL,
    twi_p90 REAL,
    qcrit_min REAL,
    dist_road_m_min REAL,
    s2_scar_frac REAL,
    risk_rain_0mm REAL,
    risk_rain_25mm REAL,
    risk_rain_60mm REAL,
    risk_rain_120mm REAL,
    risk_rain_200mm REAL,
    risk_tier TEXT,
    top_drivers_json JSONB,
    geom geometry(Polygon, 4326) NOT NULL
);

CREATE INDEX idx_h3_int_btree ON h3_risk_res9 USING btree (h3_int);
CREATE INDEX idx_h3_geom_gist ON h3_risk_res9 USING gist (geom);
CREATE INDEX idx_h3_geom_spgist ON h3_risk_res9 USING spgist (geom);
CREATE INDEX idx_h3_risk120 ON h3_risk_res9 (risk_rain_120mm DESC);
"""


def _load_h3_to_postgis(dsn: str, scored_pq: Path, schema_sql_path: Path) -> int:
    schema_sql_path.write_text(SCHEMA_SQL, encoding="utf-8")
    gdf = gpd.read_parquet(scored_pq).to_crs(CRS_WGS84)

    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            rows = [
                (
                    r["h3_id"],
                    int(r["h3_int"]),
                    r["h3_res8"],
                    r["h3_res7"],
                    str(r.get("district", "")),
                    str(r.get("basin_id", "")),
                    float(r["lat"]),
                    float(r["lon"]),
                    float(r.get("slope_p90", 0.0)),
                    float(r.get("twi_p90", 0.0)),
                    float(r.get("qcrit_min", 0.0)),
                    float(r.get("dist_road_m_min", 0.0)),
                    float(r.get("s2_scar_frac", 0.0)),
                    float(r.get("risk_rain_0mm", 0.0)),
                    float(r.get("risk_rain_25mm", 0.0)),
                    float(r.get("risk_rain_60mm", 0.0)),
                    float(r.get("risk_rain_120mm", 0.0)),
                    float(r.get("risk_rain_200mm", 0.0)),
                    str(r.get("risk_tier", "LOW")),
                    str(r.get("top_drivers_json", "[]")),
                    r["geometry"].wkt,
                )
                for r in gdf.to_dict("records")
            ]
            cur.executemany(
                """
                INSERT INTO h3_risk_res9 (
                    h3_id, h3_int, h3_res8, h3_res7, district, basin_id, lat, lon,
                    slope_p90, twi_p90, qcrit_min, dist_road_m_min, s2_scar_frac,
                    risk_rain_0mm, risk_rain_25mm, risk_rain_60mm, risk_rain_120mm, risk_rain_200mm,
                    risk_tier, top_drivers_json, geom
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s::jsonb, ST_GeomFromText(%s, 4326)
                )
                """,
                rows,
            )
            cur.execute("VACUUM ANALYZE h3_risk_res9;")
    return len(gdf)


def _run_explain_queries(dsn: str, sample_int: int, bbox: dict) -> dict:
    minx, miny = float(bbox["min_lon"]), float(bbox["min_lat"])
    cx = (minx + float(bbox["max_lon"])) / 2.0
    cy = (miny + float(bbox["max_lat"])) / 2.0
    env_wkt = f"ST_MakeEnvelope({cx - 0.08}, {cy - 0.08}, {cx + 0.08}, {cy + 0.08}, 4326)"

    results = {}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            # 1. H3 BIGINT B-Tree point lookup
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) SELECT h3_id, risk_rain_120mm FROM h3_risk_res9 WHERE h3_int = %s;", (sample_int,))
            results["h3_btree_exec_ms"] = cur.fetchone()[0][0]["Execution Time"]

            # 2. GiST viewport query
            cur.execute("SET enable_indexscan = on;")
            cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) SELECT h3_id, risk_rain_120mm FROM h3_risk_res9 WHERE geom && {env_wkt};")
            results["gist_bbox_exec_ms"] = cur.fetchone()[0][0]["Execution Time"]

            # 3. Dynamic ST_AsMVT latency
            cur.execute(
                """
                EXPLAIN (ANALYZE, FORMAT JSON)
                WITH tile_env AS (SELECT ST_Transform(ST_TileEnvelope(11, 1462, 830), 4326) AS g)
                SELECT ST_AsMVT(q, 'h3_risk', 4096, 'mvt_geom') FROM (
                    SELECT h3_id, risk_rain_120mm, ST_AsMVTGeom(ST_Transform(geom, 3857), ST_TileEnvelope(11, 1462, 830)) AS mvt_geom
                    FROM h3_risk_res9, tile_env WHERE geom && tile_env.g
                ) q;
                """
            )
            results["st_asmvt_exec_ms"] = cur.fetchone()[0][0]["Execution Time"]
    return results


def _run_k6_pmtiles_vs_mvt(ctx: PipelineContext, dsn: str, s7_dir: Path) -> dict:
    vec_pmtiles = ctx.mode_export_dir / ctx.raw["tiles"]["vector_archive"]
    k6_script = s7_dir / "bench_tiles.js"
    k6_summary = s7_dir / "k6_summary.json"

    class RangeHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(ctx.mode_export_dir), **kwargs)

        def do_GET(self):
            if self.path.startswith("/mvt"):
                with psycopg.connect(dsn) as conn, conn.cursor() as cur:
                    cur.execute(
                        """
                        WITH tile_env AS (SELECT ST_Transform(ST_TileEnvelope(11, 1462, 830), 4326) AS g)
                        SELECT COALESCE(ST_AsMVT(q, 'h3_risk', 4096, 'mvt_geom'), ''::bytea) FROM (
                            SELECT h3_id, risk_rain_120mm, ST_AsMVTGeom(ST_Transform(geom, 3857), ST_TileEnvelope(11, 1462, 830)) AS mvt_geom
                            FROM h3_risk_res9, tile_env WHERE geom && tile_env.g
                        ) q;
                        """
                    )
                    mvt_bytes = bytes(cur.fetchone()[0])
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.mapbox-vector-tile")
                self.send_header("Content-Length", str(len(mvt_bytes)))
                self.end_headers()
                self.wfile.write(mvt_bytes)
                return
            super().do_GET()

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    k6_js = f"""
import http from 'k6/http';
import {{ Trend }} from 'k6/metrics';

const mvtTrend = new Trend('mvt_duration');
const pmTrend = new Trend('pmtiles_duration');

export const options = {{ vus: 8, duration: '10s' }};

export default function () {{
  const r1 = http.get('http://127.0.0.1:{port}/mvt');
  mvtTrend.add(r1.timings.duration);
  const r2 = http.get('http://127.0.0.1:{port}/{vec_pmtiles.name}', {{ headers: {{ Range: 'bytes=0-16383' }} }});
  pmTrend.add(r2.timings.duration);
}}
"""
    k6_script.write_text(k6_js, encoding="utf-8")
    try:
        subprocess.run(["k6", "run", "--summary-export", str(k6_summary), str(k6_script)], check=True, capture_output=True, text=True)
    finally:
        server.shutdown()
        server.server_close()

    if k6_summary.exists():
        data = json.loads(k6_summary.read_text(encoding="utf-8"))
        metrics = data.get("metrics", {})
        mvt_m = metrics.get("mvt_duration", {})
        pm_m = metrics.get("pmtiles_duration", {})
        mvt_vals = mvt_m.get("values", mvt_m)
        pm_vals = pm_m.get("values", pm_m)
        return {
            "mvt_p95_ms": round(float(mvt_vals.get("p(95)", 0.0)), 2),
            "pmtiles_p95_ms": round(float(pm_vals.get("p(95)", 0.0)), 2),
        }
    return {}


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s7 = ctx.stage_dir("stage7")
    out_report = ctx.mode_export_dir / "postgis_benchmark_report.md"
    out_sql = ctx.mode_export_dir / "schema_migrations.sql"

    if not force and is_task_done(ctx.checkpoints_dir, "stage7_postgis", [out_report, out_sql]):
        logger.info("Skipping stage7_postgis (checkpoint valid).")
        return {"status": "cached"}

    dsn = ctx.raw["postgis"]["dsn"]
    scored_pq = ctx.mode_export_dir / "hp_h3_res9_scored.parquet"
    rows_loaded = _load_h3_to_postgis(dsn, scored_pq, out_sql)

    gdf_head = gpd.read_parquet(scored_pq).head(1)
    sample_int = int(gdf_head["h3_int"].iloc[0])
    explain_stats = _run_explain_queries(dsn, sample_int, ctx.bbox)
    k6_stats = _run_k6_pmtiles_vs_mvt(ctx, dsn, s7)

    report = f"""# HIMA-LENS PostGIS & PMTiles Scale Benchmark ({ctx.mode.upper()})

- **Total H3 Res 9 Polygons Loaded:** {rows_loaded:,}
- **Indexes Provisioned:** `idx_h3_int_btree` (H3 `BIGINT`), `idx_h3_geom_gist` (`GiST`), `idx_h3_geom_spgist` (`SP-GiST`)

## PostgreSQL `EXPLAIN ANALYZE` Query Latency
| Query Pattern | Execution Time (ms) |
| :--- | :---: |
| **H3 `BIGINT` B-Tree Lookup** | `{explain_stats.get('h3_btree_exec_ms', 'N/A'):.3f} ms` |
| **Viewport `GiST` BBox Query** | `{explain_stats.get('gist_bbox_exec_ms', 'N/A'):.3f} ms` |
| **Dynamic PostGIS `ST_AsMVT` (z11)** | `{explain_stats.get('st_asmvt_exec_ms', 'N/A'):.3f} ms` |

## `k6` Concurrency Benchmark (8 VUs, 10s)
| Delivery Path | p95 Latency (ms) |
| :--- | :---: |
| **Dynamic PostGIS `ST_AsMVT`** | `{k6_stats.get('mvt_p95_ms', 'N/A')} ms` |
| **Static `hp_himalens_vectors.pmtiles` (HTTP Range)** | `{k6_stats.get('pmtiles_p95_ms', 'N/A')} ms` |
"""
    out_report.write_text(report, encoding="utf-8")

    metrics = {"rows_loaded": rows_loaded, **explain_stats, **k6_stats}
    mark_task_done(
        ctx.checkpoints_dir,
        "stage7_postgis",
        ctx.mode,
        {"benchmark_report": str(out_report), "schema_sql": str(out_sql)},
        metrics,
    )
    return metrics
