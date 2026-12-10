from __future__ import annotations

import logging
from pathlib import Path

import rasterio
from rasterio.warp import transform_bounds as _orig_transform_bounds
import rio_rgbify.mbtiler as _rgb_mbtiler

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_WEBMERC, run_cmd

logger = logging.getLogger("himalens.stage5.terrain")


def _safe_transform_bounds(src_crs, dst_crs, left, bottom, right, top, densify_pts=21):
    # GDAL >= 3.8 rejects densify_pts=0 when target CRS is geographic (EPSG:4326)
    return _orig_transform_bounds(src_crs, dst_crs, left, bottom, right, top, densify_pts=max(2, int(densify_pts)))


def _run_rgbify_mbtiles(src_tif: Path, dst_mbtiles: Path, min_z: int, max_z: int, workers: int) -> None:
    _rgb_mbtiler.transform_bounds = _safe_transform_bounds
    with _rgb_mbtiler.RGBTiler(
        inpath=str(src_tif),
        outpath=str(dst_mbtiles),
        min_z=min_z,
        max_z=max_z,
        interval=0.1,
        base_val=-10000.0,
        format="webp",
    ) as tiler:
        tiler.run(workers)


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s5 = ctx.stage_dir("stage5")
    out_terrain = ctx.mode_export_dir / ctx.raw["tiles"]["terrain_archive"]

    if not force and is_task_done(ctx.checkpoints_dir, "stage5_terrain", [out_terrain]):
        logger.info("Skipping stage5_terrain (checkpoint valid).")
        return {"status": "cached"}

    dem_wgs = s1 / "hp_dem_30m_wgs84.tif"
    dem_3857 = s5 / "hp_dem_3857.tif"
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_WEBMERC,
        "-dstnodata", "0",
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(dem_wgs), str(dem_3857),
    ])

    zmin = int(ctx.raw["tiles"].get("terrain_zoom_min", 6))
    zmax = int(ctx.raw["tiles"].get("terrain_zoom_max", 12))
    z13_limit_mb = float(ctx.raw["tiles"].get("terrain_zoom_13_max_mb", 1536))

    terrain_mbt = s5 / "hp_terrain_rgb.mbtiles"
    logger.info("Encoding Terrain-RGB MBTiles z%d-%d via rio-rgbify (%d workers)...", zmin, zmax, ctx.max_workers)
    _run_rgbify_mbtiles(dem_3857, terrain_mbt, zmin, zmax, ctx.max_workers)

    base_mb = terrain_mbt.stat().st_size / (1024 ** 2)
    # Try including zoom 13 if output stays well under size budget
    if base_mb < (z13_limit_mb * 0.25):
        terrain_mbt_13 = s5 / "hp_terrain_rgb_z13.mbtiles"
        try:
            logger.info("Trying Terrain-RGB up to z13 (base z%d-%d is %.1f MB)...", zmin, zmax, base_mb)
            _run_rgbify_mbtiles(dem_3857, terrain_mbt_13, zmin, 13, ctx.max_workers)
            if (terrain_mbt_13.stat().st_size / (1024 ** 2)) <= z13_limit_mb:
                terrain_mbt = terrain_mbt_13
                zmax = 13
        except Exception as exc:
            logger.warning("Zoom 13 Terrain-RGB skipped (%s); keeping z%d-%d.", exc, zmin, zmax)

    run_cmd(["pmtiles", "convert", str(terrain_mbt), str(out_terrain)])
    show_out = run_cmd(["pmtiles", "show", str(out_terrain)])
    logger.info("Terrain-RGB PMTiles summary:\n%s", show_out)

    # Also bake crisp multidirectional hillshade COG for high-contrast cartography
    hillshade_tif = ctx.mode_export_dir / "hp_hillshade_cog.tif"
    run_cmd([
        "gdaldem", "hillshade",
        str(s1 / "hp_dem_30m_utm.tif"),
        str(s5 / "hillshade_raw.tif"),
        "-multidirectional", "-compute_edges",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE",
    ])
    run_cmd([
        "gdal_translate",
        str(s5 / "hillshade_raw.tif"),
        str(hillshade_tif),
        "-of", "COG",
        "-co", "COMPRESS=DEFLATE", "-co", "NUM_THREADS=ALL_CPUS",
    ])

    metrics = {
        "terrain_zoom_range": f"{zmin}-{zmax}",
        "terrain_pmtiles_mb": round(out_terrain.stat().st_size / (1024 ** 2), 2),
        "hillshade_cog_mb": round(hillshade_tif.stat().st_size / (1024 ** 2), 2),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage5_terrain",
        ctx.mode,
        {"terrain_pmtiles": str(out_terrain), "hillshade_cog": str(hillshade_tif)},
        metrics,
    )
    return metrics
