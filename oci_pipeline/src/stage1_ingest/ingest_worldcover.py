from __future__ import annotations

import logging
import math
import urllib.request
from pathlib import Path

import geopandas as gpd
import rasterio

from src.common.checkpoint import is_task_done, mark_task_done, retry_with_backoff
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84, find_first_matching, run_cmd

logger = logging.getLogger("himalens.stage1.worldcover")


def _wc_tile_names(minx: float, miny: float, maxx: float, maxy: float) -> list[str]:
    tiles: list[str] = []
    lat_start = int(math.floor(miny / 3.0) * 3)
    lat_end = int(math.floor(maxy / 3.0) * 3)
    lon_start = int(math.floor(minx / 3.0) * 3)
    lon_end = int(math.floor(maxx / 3.0) * 3)
    for lat in range(lat_start, lat_end + 1, 3):
        for lon in range(lon_start, lon_end + 1, 3):
            ns = f"N{abs(lat):02d}" if lat >= 0 else f"S{abs(lat):02d}"
            ew = f"E{abs(lon):03d}" if lon >= 0 else f"W{abs(lon):03d}"
            tiles.append(f"ESA_WorldCover_10m_2021_v200_{ns}{ew}_Map.tif")
    return tiles


@retry_with_backoff(max_attempts=4, base_delay_s=2.0)
def _download_wc_tile(filename: str, out_tif: Path) -> None:
    if out_tif.exists() and out_tif.stat().st_size > 500_000:
        return
    url = f"https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/{filename}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HIMA-LENS-Pipeline/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, open(out_tif, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        if out_tif.exists() and out_tif.stat().st_size > 500_000:
            return
    except Exception as exc:
        logger.warning("HTTPS WorldCover failed for %s (%s); trying aws s3 cp", filename, exc)

    run_cmd(["aws", "s3", "cp", "--no-sign-request", f"s3://esa-worldcover/v200/2021/map/{filename}", str(out_tif)])


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    out_wc_30m = s1 / "hp_worldcover_30m_utm.tif"
    out_wc_10m = s1 / "hp_worldcover_10m_utm.tif"
    out_mandi_lulc = s1 / "mandi_lulc_30m_utm.tif"

    if not force and is_task_done(ctx.checkpoints_dir, "stage1_worldcover", [out_wc_30m, out_wc_10m]):
        logger.info("Skipping stage1_worldcover (checkpoint valid).")
        return {"status": "cached"}

    utm_buf = gpd.read_parquet(s1 / "aoi_buffered_utm.parquet")
    minx, miny, maxx, maxy = utm_buf.to_crs(CRS_WGS84).total_bounds

    dem_utm = s1 / "hp_dem_30m_utm.tif"
    with rasterio.open(dem_utm) as src:
        xmin, ymin, xmax, ymax = src.bounds
        w, h = src.width, src.height

    wc_dir = ctx.raw_dir / "esa_worldcover_2021"
    wc_dir.mkdir(parents=True, exist_ok=True)
    tile_names = _wc_tile_names(minx, miny, maxx, maxy)
    tile_paths: list[str] = []
    for fname in tile_names:
        p = wc_dir / fname
        _download_wc_tile(fname, p)
        tile_paths.append(str(p))

    vrt = s1 / "worldcover_mosaic.vrt"
    run_cmd(["gdalbuildvrt", "-overwrite", str(vrt), *tile_paths])

    # Exact 30m DEM-aligned WorldCover for H3 / SHALSTAB
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_UTM43N,
        "-te", str(xmin), str(ymin), str(xmax), str(ymax),
        "-ts", str(w), str(h),
        "-r", "mode",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(vrt), str(out_wc_30m),
    ])

    # 10m WorldCover for Sentinel-2 scar masking
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_UTM43N,
        "-te", str(xmin), str(ymin), str(xmax), str(ymax),
        "-tr", "10", "10",
        "-r", "near",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(vrt), str(out_wc_10m),
    ])

    # Optional enrichment: align local Mandi_LULC.lpkx / Mandi_lithology / Mandi_geomorphology rasters
    lpkx_root = ctx.clean_dir / "lpkx_unpacked"
    mandi_rasters_aligned = []
    for folder_name, out_name in [
        ("Mandi_LULC", "mandi_lulc_30m_utm.tif"),
        ("Mandi_lithology", "mandi_lithology_30m_utm.tif"),
        ("Mandi_geomorphology", "mandi_geomorphology_30m_utm.tif"),
    ]:
        gdb_dir = find_first_matching(lpkx_root / folder_name, [".gdb"]) if (lpkx_root / folder_name).exists() else None
        if gdb_dir is not None:
            out_r = s1 / out_name
            try:
                run_cmd([
                    "gdalwarp", "-overwrite",
                    "-t_srs", CRS_UTM43N,
                    "-te", str(xmin), str(ymin), str(xmax), str(ymax),
                    "-ts", str(w), str(h),
                    "-r", "near",
                    "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE",
                    str(gdb_dir), str(out_r),
                ])
                mandi_rasters_aligned.append(out_name)
            except Exception as exc:
                logger.warning("Optional local %s alignment skipped (%s).", folder_name, exc)

    metrics = {
        "tiles_downloaded": len(tile_paths),
        "wc_30m_mb": round(out_wc_30m.stat().st_size / (1024 ** 2), 2),
        "mandi_local_rasters_aligned": mandi_rasters_aligned,
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_worldcover",
        ctx.mode,
        {"wc_30m": str(out_wc_30m), "wc_10m": str(out_wc_10m)},
        metrics,
    )
    return metrics
