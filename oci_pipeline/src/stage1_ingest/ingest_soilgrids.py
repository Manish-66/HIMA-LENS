from __future__ import annotations

import logging
from pathlib import Path

import rasterio

from src.common.checkpoint import is_task_done, mark_task_done, retry_with_backoff
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, run_cmd

logger = logging.getLogger("himalens.stage1.soilgrids")

SOIL_LAYERS = {
    "clay": "clay/clay_15-30cm_mean.vrt",
    "sand": "sand/sand_15-30cm_mean.vrt",
    "silt": "silt/silt_15-30cm_mean.vrt",
    "bdod": "bdod/bdod_15-30cm_mean.vrt",
}


@retry_with_backoff(max_attempts=4, base_delay_s=3.0)
def _warp_soilgrids_layer(vsicurl_url: str, dst_tif: Path, xmin: float, ymin: float, xmax: float, ymax: float, w: int, h: int) -> None:
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_UTM43N,
        "-te", str(xmin), str(ymin), str(xmax), str(ymax),
        "-ts", str(w), str(h),
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        vsicurl_url, str(dst_tif),
    ])


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    out_paths = {k: s1 / f"hp_soil_{k}_30m_utm.tif" for k in SOIL_LAYERS}

    if not force and is_task_done(ctx.checkpoints_dir, "stage1_soilgrids", list(out_paths.values())):
        logger.info("Skipping stage1_soilgrids (checkpoint valid).")
        return {"status": "cached"}

    dem_utm = s1 / "hp_dem_30m_utm.tif"
    with rasterio.open(dem_utm) as src:
        xmin, ymin, xmax, ymax = src.bounds
        w, h = src.width, src.height

    base_url = ctx.raw["data_sources"]["soilgrids_wcs_base"].rstrip("/")
    sizes = {}
    for prop, rel in SOIL_LAYERS.items():
        vsicurl = f"/vsicurl/{base_url}/{rel}"
        dst = out_paths[prop]
        logger.info("Streaming ISRIC SoilGrids %s -> %s", prop, dst.name)
        _warp_soilgrids_layer(vsicurl, dst, xmin, ymin, xmax, ymax, w, h)
        sizes[prop] = round(dst.stat().st_size / (1024 ** 2), 2)

    metrics = {"layers_mb": sizes}
    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_soilgrids",
        ctx.mode,
        {k: str(v) for k, v in out_paths.items()},
        metrics,
    )
    return metrics
