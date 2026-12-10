from __future__ import annotations

import logging
import os
import warnings
from pathlib import Path

os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "6")
os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "2")
os.environ.setdefault("GDAL_HTTP_TIMEOUT", "30")
os.environ.setdefault("GDAL_HTTP_MULTIPLEX", "YES")
os.environ.setdefault("VSI_CACHE", "TRUE")
os.environ.setdefault("VSI_CACHE_SIZE", "50000000")

import dask.config
import geopandas as gpd
import numpy as np
import pystac_client
import rasterio
import stackstac
import xarray as xr

from src.common.checkpoint import is_task_done, mark_task_done, retry_with_backoff
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84

logger = logging.getLogger("himalens.stage1.sentinel2")

S2_ASSETS = ["blue", "red", "nir", "swir16", "scl"]
# Valid clear SCL classes: 4 (vegetation), 5 (not vegetated), 6 (water), 7 (unclassified)
VALID_SCL = (4, 5, 6, 7)


@retry_with_backoff(max_attempts=4, base_delay_s=3.0)
def _search_stac(stac_url: str, collection: str, bbox_wgs: list[float], dt_range: str, max_cloud: float, max_per_tile: int = 4):
    client = pystac_client.Client.open(stac_url)
    search = client.search(
        collections=[collection],
        bbox=bbox_wgs,
        datetime=dt_range,
        query={"eo:cloud_cover": {"lt": max_cloud}},
    )
    items = list(search.items())
    # Group by MGRS tile (grid:code / s2:mgrs_tile) and keep cleanest scenes to keep median fast & cloud-free
    by_tile: dict[str, list] = {}
    for it in items:
        props = it.properties
        tile = props.get("grid:code") or f"{props.get('s2:utm_zone', '')}{props.get('s2:latitude_band', '')}{props.get('s2:grid_square', '')}" or "ALL"
        by_tile.setdefault(str(tile), []).append(it)
    selected = []
    for tile, tile_items in sorted(by_tile.items()):
        tile_items.sort(key=lambda x: float(x.properties.get("eo:cloud_cover", 100.0)))
        selected.extend(tile_items[:max_per_tile])
    logger.info("STAC matched %d scenes across %d tiles -> selected %d cleanest scenes (%s)", len(items), len(by_tile), len(selected), dt_range)
    return selected


@retry_with_backoff(max_attempts=3, base_delay_s=4.0)
def _build_seasonal_composite(
    items,
    bounds_utm: tuple[float, float, float, float],
    res_m: float,
    out_tif: Path,
) -> dict:
    if len(items) == 0:
        raise RuntimeError(f"Zero Sentinel-2 STAC scenes matched for {out_tif.name}")

    gdal_env = stackstac.DEFAULT_GDAL_ENV.updated(
        always=dict(
            GDAL_HTTP_MAX_RETRY="6",
            GDAL_HTTP_RETRY_DELAY="2",
            GDAL_HTTP_TIMEOUT="30",
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
            AWS_NO_SIGN_REQUEST="YES",
        )
    )
    stack = stackstac.stack(
        items,
        assets=S2_ASSETS,
        epsg=32643,
        resolution=res_m,
        bounds=bounds_utm,
        chunksize=(-1, 1, 512, 512),
        dtype="float32",
        fill_value=np.float32(np.nan),
        rescale=False,
        gdal_env=gdal_env,
    )

    scl = stack.sel(band="scl")
    valid_mask = xr.zeros_like(scl, dtype=bool)
    for cls in VALID_SCL:
        valid_mask = valid_mask | (scl == cls)

    spectral = stack.sel(band=["blue", "red", "nir", "swir16"]).where(valid_mask)
    median_comp = spectral.median(dim="time", skipna=True).astype("float32")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        computed = median_comp.compute()

    arr = computed.to_numpy()  # shape: (4, H, W)
    # Earth Search L2A C1 scale (DN 0-10000 -> reflectance)
    if np.nanmax(arr) > 2.0:
        arr = arr / 10000.0
    arr = np.clip(arr, 0.0, 1.0).astype("float32")

    h, w = arr.shape[1], arr.shape[2]
    xmin, ymin, xmax, ymax = bounds_utm
    transform = rasterio.transform.from_bounds(xmin, ymin, xmax, ymax, w, h)

    profile = {
        "driver": "GTiff",
        "height": h,
        "width": w,
        "count": 4,
        "dtype": "float32",
        "crs": CRS_UTM43N,
        "transform": transform,
        "nodata": np.nan,
        "tiled": True,
        "compress": "deflate",
        "BIGTIFF": "YES",
    }
    with rasterio.open(out_tif, "w", **profile) as dst:
        dst.write(arr)
        dst.descriptions = ("B02_blue", "B04_red", "B08_nir", "B11_swir1")

    valid_pct = float(np.mean(~np.isnan(arr[0])) * 100.0)
    return {"scenes": len(items), "valid_pixel_pct": round(valid_pct, 2), "size_mb": round(out_tif.stat().st_size / (1024 ** 2), 2)}


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2_dir = s1 / "sentinel2"
    s2_dir.mkdir(parents=True, exist_ok=True)

    s2_cfg = ctx.raw["data_sources"]["sentinel2"]
    years = list(s2_cfg["years"])
    # In smoke-test mode, use most recent 2 monsoon seasons so Stage 1 completes fast while proving multi-year flow
    if ctx.mode == "test" and len(years) > 2:
        years = years[-2:]

    expected_files = []
    for yr in years:
        expected_files.append(s2_dir / f"s2_{yr}_pre_10m_utm.tif")
        expected_files.append(s2_dir / f"s2_{yr}_post_10m_utm.tif")

    if not force and is_task_done(ctx.checkpoints_dir, "stage1_sentinel2", expected_files):
        logger.info("Skipping stage1_sentinel2 (checkpoint valid).")
        return {"status": "cached"}

    aoi_wgs = gpd.read_parquet(s1 / "aoi_boundary_wgs84.parquet").to_crs(CRS_WGS84)
    bbox_wgs = [float(x) for x in aoi_wgs.total_bounds]
    aoi_utm = aoi_wgs.to_crs(CRS_UTM43N)
    bounds_utm = tuple(float(x) for x in aoi_utm.total_bounds)

    stac_url = ctx.raw["data_sources"]["earth_search_stac"]
    collection = s2_cfg["collection"]
    max_cloud = float(s2_cfg["max_cloud_pct"])
    res_m = float(ctx.raw["compute"].get("s2_resolution_m", 10.0))

    summary = {}
    # Cap concurrent HTTP COG streams to 6 to prevent AWS S3 vsicurl connection drops
    with dask.config.set(scheduler="threads", num_workers=min(ctx.max_workers, 6)):
        for yr in years:
            for season, win_key in [("pre", "pre_monsoon_window"), ("post", "post_monsoon_window")]:
                out_tif = s2_dir / f"s2_{yr}_{season}_10m_utm.tif"
                task_key = f"stage1_s2_{yr}_{season}"
                if not force and is_task_done(ctx.checkpoints_dir, task_key, [out_tif]):
                    continue
                start_mmdd, end_mmdd = s2_cfg[win_key]
                dt_range = f"{yr}-{start_mmdd}/{yr}-{end_mmdd}"
                logger.info("Querying Sentinel-2 %s (%s)...", task_key, dt_range)
                items = _search_stac(stac_url, collection, bbox_wgs, dt_range, max_cloud)
                meta = _build_seasonal_composite(items, bounds_utm, res_m, out_tif)
                summary[f"{yr}_{season}"] = meta
                mark_task_done(ctx.checkpoints_dir, task_key, ctx.mode, {"tif": str(out_tif)}, meta)

    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_sentinel2",
        ctx.mode,
        {f.stem: str(f) for f in expected_files},
        summary,
    )
    return summary
