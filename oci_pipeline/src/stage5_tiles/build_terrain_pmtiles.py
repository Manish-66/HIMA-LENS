from __future__ import annotations

import logging
import sys
from pathlib import Path

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_WEBMERC, run_cmd

logger = logging.getLogger("himalens.stage5.terrain")


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s5 = ctx.stage_dir("stage5")
    out_terrain = ctx.mode_export_dir / ctx.raw["tiles"]["terrain_archive"]
    out_hillshade = ctx.mode_export_dir / "hp_hillshade.pmtiles"

    if not force and is_task_done(ctx.checkpoints_dir, "stage5_terrain", [out_terrain]):
        logger.info("Skipping stage5_terrain (checkpoint valid).")
        return {"status": "cached"}

    dem_wgs = s1 / "hp_dem_30m_wgs84.tif"
    dem_3857 = s5 / "hp_dem_3857.tif"
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_WEBMERC,
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(dem_wgs), str(dem_3857),
    ])

    zmin = int(ctx.raw["tiles"].get("terrain_zoom_min", 6))
    zmax = int(ctx.raw["tiles"].get("terrain_zoom_max", 12))
    z13_limit_mb = float(ctx.raw["tiles"].get("terrain_zoom_13_max_mb", 1536))

    rio_bin = str(Path(sys.executable).parent / "rio")
    terrain_mbt = s5 / "hp_terrain_rgb.mbtiles"
    run_cmd([
        rio_bin, "rgbify",
        "-b", "-10000",
        "-i", "0.1",
        "--min-z", str(zmin),
        "--max-z", str(zmax),
        "--format", "webp",
        "-j", str(ctx.max_workers),
        str(dem_3857),
        str(terrain_mbt),
    ])

    base_mb = terrain_mbt.stat().st_size / (1024 ** 2)
    # Try including zoom 13 if output stays well under size budget
    if base_mb < (z13_limit_mb * 0.25):
        terrain_mbt_13 = s5 / "hp_terrain_rgb_z13.mbtiles"
        try:
            run_cmd([
                rio_bin, "rgbify",
                "-b", "-10000",
                "-i", "0.1",
                "--min-z", str(zmin),
                "--max-z", "13",
                "--format", "webp",
                "-j", str(ctx.max_workers),
                str(dem_3857),
                str(terrain_mbt_13),
            ])
            if (terrain_mbt_13.stat().st_size / (1024 ** 2)) <= z13_limit_mb:
                terrain_mbt = terrain_mbt_13
                zmax = 13
        except Exception as exc:
            logger.warning("Zoom 13 Terrain-RGB skipped (%s); keeping z%d-%d.", exc, zmin, zmax)

    run_cmd(["pmtiles", "convert", str(terrain_mbt), str(out_terrain)])
    show_out = run_cmd(["pmtiles", "show", str(out_terrain)])
    logger.info("Terrain-RGB PMTiles summary:\n%s", show_out)

    # Also bake crisp multidirectional hillshade GeoTIFF/COG for high-contrast cartography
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
