from __future__ import annotations

import logging
import math
import urllib.request
from pathlib import Path

import geopandas as gpd

from src.common.checkpoint import is_task_done, mark_task_done, retry_with_backoff
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84, run_cmd

logger = logging.getLogger("himalens.stage1.dem")


def _tile_names_for_bounds(minx: float, miny: float, maxx: float, maxy: float) -> list[str]:
    tiles: list[str] = []
    for lat in range(math.floor(miny), math.floor(maxy) + 1):
        for lon in range(math.floor(minx), math.floor(maxx) + 1):
            ns = f"N{abs(lat):02d}" if lat >= 0 else f"S{abs(lat):02d}"
            ew = f"E{abs(lon):03d}" if lon >= 0 else f"W{abs(lon):03d}"
            tiles.append(f"Copernicus_DSM_COG_10_{ns}_00_{ew}_00_DEM")
    return tiles


@retry_with_backoff(max_attempts=4, base_delay_s=2.0)
def _download_tile(tile_name: str, out_tif: Path) -> None:
    if out_tif.exists() and out_tif.stat().st_size > 100_000:
        return
    # Primary: direct public HTTPS mirror of s3://copernicus-dem-30m
    https_url = f"https://copernicus-dem-30m.s3.amazonaws.com/{tile_name}/{tile_name}.tif"
    try:
        req = urllib.request.Request(https_url, headers={"User-Agent": "HIMA-LENS-Pipeline/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(out_tif, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        if out_tif.exists() and out_tif.stat().st_size > 100_000:
            return
    except Exception as exc:
        logger.warning("HTTPS Copernicus tile fetch failed for %s (%s); trying aws s3 cp --no-sign-request", tile_name, exc)

    s3_uri = f"s3://copernicus-dem-30m/{tile_name}/{tile_name}.tif"
    run_cmd(["aws", "s3", "cp", "--no-sign-request", s3_uri, str(out_tif)])


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    out_dem_utm = s1 / "hp_dem_30m_utm.tif"
    out_dem_wgs = s1 / "hp_dem_30m_wgs84.tif"
    if not force and is_task_done(ctx.checkpoints_dir, "stage1_dem", [out_dem_utm, out_dem_wgs]):
        logger.info("Skipping stage1_dem (checkpoint valid).")
        return {"status": "cached"}

    utm_buf = gpd.read_parquet(s1 / "aoi_buffered_utm.parquet")
    wgs_buf = utm_buf.to_crs(CRS_WGS84)
    minx, miny, maxx, maxy = wgs_buf.total_bounds

    tiles_dir = ctx.raw_dir / "copernicus_dem_30m"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    tile_names = _tile_names_for_bounds(minx, miny, maxx, maxy)
    logger.info("Fetching %d Copernicus GLO-30 DEM tiles: %s", len(tile_names), tile_names)

    tile_paths: list[str] = []
    for name in tile_names:
        p = tiles_dir / f"{name}.tif"
        _download_tile(name, p)
        tile_paths.append(str(p))

    vrt_path = s1 / "dem_mosaic.vrt"
    run_cmd(["gdalbuildvrt", "-overwrite", str(vrt_path), *tile_paths])

    # Clip to buffered AOI in WGS84 (for Terrain-RGB / Stage 5)
    cutline_wgs = s1 / "aoi_buffered_wgs84.gpkg"
    wgs_buf.to_file(cutline_wgs, driver="GPKG")
    run_cmd([
        "gdalwarp", "-overwrite",
        "-cutline", str(cutline_wgs), "-crop_to_cutline",
        "-t_srs", CRS_WGS84,
        "-dstnodata", "-9999",
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(vrt_path), str(out_dem_wgs),
    ])

    # Warp onto crisp 30m EPSG:32643 grid for hydrology & physics
    res = str(float(ctx.raw["compute"].get("dem_resolution_m", 30.0)))
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_UTM43N,
        "-srcnodata", "-9999", "-dstnodata", "-9999",
        "-tr", res, res, "-tap",
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(out_dem_wgs), str(out_dem_utm),
    ])

    metrics = {
        "tiles_downloaded": len(tile_paths),
        "dem_utm_mb": round(out_dem_utm.stat().st_size / (1024 ** 2), 2),
        "dem_wgs_mb": round(out_dem_wgs.stat().st_size / (1024 ** 2), 2),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_dem",
        ctx.mode,
        {"dem_utm": str(out_dem_utm), "dem_wgs": str(out_dem_wgs)},
        metrics,
    )
    return metrics
