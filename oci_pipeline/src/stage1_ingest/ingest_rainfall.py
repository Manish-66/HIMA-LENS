from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from scipy.interpolate import griddata

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84

logger = logging.getLogger("himalens.stage1.rainfall")


def _fetch_open_meteo_batch(
    coords: list[tuple[float, float]],
    start_date: str,
    end_date: str,
    base_url: str,
) -> list[tuple[float, float, float, float]]:
    """
    Query Open-Meteo Historical Archive in batches of up to 15 coordinates per HTTP call
    with exponential + 429 cooldown backoff to eliminate TooManyRequests errors.
    """
    lats_str = ",".join(f"{la:.4f}" for la, _ in coords)
    lons_str = ",".join(f"{lo:.4f}" for _, lo in coords)
    params = urllib.parse.urlencode({
        "latitude": lats_str,
        "longitude": lons_str,
        "start_date": start_date,
        "end_date": end_date,
        "daily": "precipitation_sum",
        "timezone": "Asia/Kolkata",
    })
    url = f"{base_url}?{params}"

    delay = 5.0
    payload = None
    for attempt in range(1, 6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "HIMA-LENS-Pipeline/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 5:
                wait_s = 65.0 if attempt == 1 else min(120.0, delay * 4.0)
                logger.warning("Open-Meteo 429 rate-limit hit on batch (attempt %d/5); waiting %.0fs...", attempt, wait_s)
                time.sleep(wait_s)
                delay *= 2.0
                continue
            raise
        except Exception as exc:
            if attempt == 5:
                raise
            logger.warning("Open-Meteo batch fetch error (%s); retrying in %.0fs...", exc, delay)
            time.sleep(delay)
            delay *= 2.0

    # Multi-coord Open-Meteo returns a JSON list; single-coord returns a dict
    items = payload if isinstance(payload, list) else [payload]
    out: list[tuple[float, float, float, float]] = []
    for (req_lat, req_lon), item in zip(coords, items):
        daily = item.get("daily", {})
        dates = daily.get("time", [])
        precip = np.array([v if v is not None else np.nan for v in daily.get("precipitation_sum", [])], dtype="float64")
        if len(precip) == 0 or np.all(np.isnan(precip)):
            raise ValueError(f"Empty precipitation array for ({req_lat}, {req_lon})")

        jjas_mask = np.array([int(d[5:7]) in (6, 7, 8, 9) for d in dates], dtype=bool)
        years = max(1, len({d[:4] for d in dates}))
        mean_jjas_mm = float(np.nansum(precip[jjas_mask]) / years)
        wet_days = precip[~np.isnan(precip)]
        p95_daily = float(np.percentile(wet_days, 95))
        out.append((req_lon, req_lat, mean_jjas_mm, p95_daily))
    return out


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    out_jjas = s1 / "mean_jjas_monsoon_mm.tif"
    out_p95 = s1 / "p95_daily_rain_mm.tif"

    if not force and is_task_done(ctx.checkpoints_dir, "stage1_rainfall", [out_jjas, out_p95]):
        logger.info("Skipping stage1_rainfall (checkpoint valid).")
        return {"status": "cached"}

    dem_utm = s1 / "hp_dem_30m_utm.tif"
    with rasterio.open(dem_utm) as src:
        dem_bounds = src.bounds
        w, h = src.width, src.height
        dem_profile = src.profile.copy()

    wgs_buf = gpd.read_parquet(s1 / "aoi_buffered_utm.parquet").to_crs(CRS_WGS84)
    minx, miny, maxx, maxy = wgs_buf.total_bounds

    # Sample ~0.20 deg (test) or ~0.35 deg (full, matches ~35km ERA5 spacing) in batches of 15
    step = 0.20 if ctx.mode == "test" else 0.35
    lons = np.arange(minx, maxx + step * 0.5, step)
    lats = np.arange(miny, maxy + step * 0.5, step)
    grid_pts = [(float(la), float(lo)) for la in lats for lo in lons]
    years = ctx.raw["data_sources"]["rainfall"]["years"]
    start_date = f"{min(years)}-01-01"
    end_date = f"{max(years)}-12-31"
    base_url = ctx.raw["data_sources"]["rainfall"]["open_meteo_archive_url"]

    logger.info("Querying historical precipitation mesh (%d grid nodes in batches of 15, %s to %s)...", len(grid_pts), start_date, end_date)
    results = []
    batch_size = 15
    for i in range(0, len(grid_pts), batch_size):
        chunk = grid_pts[i : i + batch_size]
        results.extend(_fetch_open_meteo_batch(chunk, start_date, end_date, base_url))
        if i + batch_size < len(grid_pts):
            time.sleep(2.5)

    pts_gdf = gpd.GeoDataFrame(
        results,
        columns=["lon", "lat", "mean_jjas_mm", "p95_daily_mm"],
        geometry=gpd.points_from_xy([r[0] for r in results], [r[1] for r in results]),
        crs=CRS_WGS84,
    ).to_crs(CRS_UTM43N)

    xs = pts_gdf.geometry.x.to_numpy()
    ys = pts_gdf.geometry.y.to_numpy()
    vals_jjas = pts_gdf["mean_jjas_mm"].to_numpy()
    vals_p95 = pts_gdf["p95_daily_mm"].to_numpy()

    grid_x = np.linspace(dem_bounds.left + 15.0, dem_bounds.right - 15.0, w, dtype="float32")
    grid_y = np.linspace(dem_bounds.top - 15.0, dem_bounds.bottom + 15.0, h, dtype="float32")

    dem_profile.update(dtype="float32", count=1, compress="deflate", tiled=True, nodata=-9999.0, BIGTIFF="YES")
    chunk_rows = 512

    with rasterio.open(out_jjas, "w", **dem_profile) as dst_j, rasterio.open(out_p95, "w", **dem_profile) as dst_p:
        for r0 in range(0, h, chunk_rows):
            r1 = min(h, r0 + chunk_rows)
            gx, gy = np.meshgrid(grid_x, grid_y[r0:r1])
            j_block = griddata((xs, ys), vals_jjas, (gx, gy), method="linear")
            j_near = griddata((xs, ys), vals_jjas, (gx, gy), method="nearest")
            j_block = np.where(np.isnan(j_block), j_near, j_block).astype("float32")

            p_block = griddata((xs, ys), vals_p95, (gx, gy), method="linear")
            p_near = griddata((xs, ys), vals_p95, (gx, gy), method="nearest")
            p_block = np.where(np.isnan(p_block), p_near, p_block).astype("float32")

            win = rasterio.windows.Window(0, r0, w, r1 - r0)
            dst_j.write(j_block, 1, window=win)
            dst_p.write(p_block, 1, window=win)

    metrics = {
        "grid_nodes_fetched": len(results),
        "jjas_min_mm": float(np.min(vals_jjas)),
        "jjas_max_mm": float(np.max(vals_jjas)),
        "p95_max_mm": float(np.max(vals_p95)),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_rainfall",
        ctx.mode,
        {"mean_jjas_monsoon_mm": str(out_jjas), "p95_daily_rain_mm": str(out_p95)},
        metrics,
    )
    return metrics
