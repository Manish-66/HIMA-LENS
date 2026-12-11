from __future__ import annotations

import logging
import multiprocessing
import os
import shutil
import time
import warnings
import zlib
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "10")
os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "3")
os.environ.setdefault("GDAL_HTTP_TIMEOUT", "60")
os.environ.setdefault("GDAL_HTTP_MULTIPLEX", "YES")
os.environ.setdefault("VSI_CACHE", "TRUE")
os.environ.setdefault("VSI_CACHE_SIZE", "50000000")

import dask.config
import geopandas as gpd
import numpy as np
import pystac
import pystac_client
import rasterio
import shapely
import stackstac
import xarray as xr
from pyproj import Transformer
from rasterio.errors import RasterioIOError
from rasterio.features import geometry_mask
from shapely.geometry import box as shapely_box
from shapely.geometry import shape as shapely_shape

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


def _compute_block_median(
    blk_items,
    blk_bounds_utm: tuple[float, float, float, float],
    res_m: float,
    expected_shape: tuple[int, int, int],
    gdal_env,
    inside_blk: np.ndarray,
) -> np.ndarray:
    """Compute cloud-masked temporal median for a single block with per-block retries."""
    last_exc: Exception | None = None
    for attempt in range(5):
        err_as_nodata = (RasterioIOError,) if attempt == 4 else (RasterioIOError("HTTP response code: 404"),)
        try:
            blk_stack = stackstac.stack(
                blk_items,
                assets=S2_ASSETS,
                epsg=32643,
                resolution=res_m,
                bounds=blk_bounds_utm,
                snap_bounds=False,
                chunksize=(-1, 1, 1024, 1024),
                dtype="float32",
                fill_value=np.float32(np.nan),
                rescale=False,
                gdal_env=gdal_env,
                errors_as_nodata=err_as_nodata,
            )
            scl = blk_stack.sel(band="scl")
            valid_mask = xr.zeros_like(scl, dtype=bool)
            for cls in VALID_SCL:
                valid_mask = valid_mask | (scl == cls)

            spectral = blk_stack.sel(band=["blue", "red", "nir", "swir16"]).where(valid_mask)
            med_blk = spectral.median(dim="time", skipna=True).astype("float32")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                arr = med_blk.compute().to_numpy()
                if arr.shape != expected_shape:
                    arr = arr[:, : expected_shape[1], : expected_shape[2]]
                if np.any(~np.isnan(arr)) and np.nanmax(arr) > 2.0:
                    arr = arr / 10000.0
            arr = np.clip(arr, 0.0, 1.0).astype("float32")
            arr[:, ~inside_blk] = np.nan
            return arr
        except Exception as exc:
            last_exc = exc
            delay = 4.0 * (2 ** attempt)
            logger.warning("  Block retry %d/5 after error (%s); sleeping %.0fs...", attempt + 1, exc, delay)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _build_seasonal_composite(
    items,
    aoi_utm_geom,
    bounds_utm: tuple[float, float, float, float],
    res_m: float,
    out_tif: Path,
) -> dict:
    """
    Windowed streaming composite: processes 4096x4096 pixel blocks sequentially
    with per-block retry + .npy block cache so transient S3 glitches never discard work.
    """
    if len(items) == 0:
        raise RuntimeError(f"Zero Sentinel-2 STAC scenes matched for {out_tif.name}")

    gdal_env = stackstac.DEFAULT_GDAL_ENV.updated(
        always=dict(
            GDAL_HTTP_MAX_RETRY="10",
            GDAL_HTTP_RETRY_DELAY="3",
            GDAL_HTTP_TIMEOUT="60",
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
            AWS_NO_SIGN_REQUEST="YES",
        )
    )
    # Probe grid metadata without touching raster pixels so block grids align identically
    ref_stack = stackstac.stack(
        items[:1],
        assets=S2_ASSETS,
        epsg=32643,
        resolution=res_m,
        bounds=bounds_utm,
        snap_bounds=True,
        chunksize=(-1, 1, 1024, 1024),
        dtype="float32",
        fill_value=np.float32(np.nan),
        rescale=False,
        gdal_env=gdal_env,
    )

    h = int(ref_stack.sizes["y"])
    w = int(ref_stack.sizes["x"])
    x0_grid = float(ref_stack.x.values[0])
    y0_grid = float(ref_stack.y.values[0])
    xmin, ymin, xmax, ymax = x0_grid, y0_grid - h * res_m, x0_grid + w * res_m, y0_grid
    transform = rasterio.transform.from_bounds(xmin, ymin, xmax, ymax, w, h)

    # Mask outside HP polygon so empty bounding-box corners don't waste HTTP COG fetches
    aoi_inside = geometry_mask([aoi_utm_geom], out_shape=(h, w), transform=transform, invert=True, all_touched=True)
    utm_to_wgs = Transformer.from_crs(CRS_UTM43N, CRS_WGS84, always_xy=True)
    item_geoms = [
        (it, shapely_shape(it.geometry) if getattr(it, "geometry", None) else shapely_box(*it.bbox))
        for it in items
    ]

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

    blk = 4096
    valid_px_count = 0
    aoi_px_count = int(np.sum(aoi_inside))
    total_blocks = ((h + blk - 1) // blk) * ((w + blk - 1) // blk)
    done_blocks = 0

    tmp_tif = out_tif.with_suffix(".tif.tmp")
    blk_cache_dir = out_tif.parent / f".blk_{out_tif.stem}"
    blk_cache_dir.mkdir(parents=True, exist_ok=True)
    with rasterio.open(tmp_tif, "w", **profile) as dst:
        dst.descriptions = ("B02_blue", "B04_red", "B08_nir", "B11_swir1")
        for r0 in range(0, h, blk):
            r1 = min(h, r0 + blk)
            for c0 in range(0, w, blk):
                c1 = min(w, c0 + blk)
                done_blocks += 1
                win = rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0)
                inside_blk = aoi_inside[r0:r1, c0:c1]

                if not np.any(inside_blk):
                    empty = np.full((4, r1 - r0, c1 - c0), np.nan, dtype="float32")
                    dst.write(empty, window=win)
                    continue

                exp_shape = (4, r1 - r0, c1 - c0)
                blk_npy = blk_cache_dir / f"blk_{done_blocks:03d}.npy"
                blk_z = blk_cache_dir / f"blk_{done_blocks:03d}.z"
                loaded_arr = None
                if blk_z.exists():
                    try:
                        raw = zlib.decompress(blk_z.read_bytes())
                        arr_cand = np.frombuffer(raw, dtype="float32").reshape(exp_shape).copy()
                        loaded_arr = arr_cand
                    except Exception:
                        blk_z.unlink(missing_ok=True)
                elif blk_npy.exists():
                    try:
                        arr_cand = np.load(blk_npy)
                        if arr_cand.shape == exp_shape:
                            loaded_arr = arr_cand
                    except Exception:
                        blk_npy.unlink(missing_ok=True)

                if loaded_arr is not None:
                    dst.write(loaded_arr, window=win)
                    valid_px_count += int(np.sum((~np.isnan(loaded_arr[0])) & inside_blk))
                    continue

                blk_xmin = x0_grid + c0 * res_m
                blk_xmax = x0_grid + c1 * res_m
                blk_ymax = y0_grid - r0 * res_m
                blk_ymin = y0_grid - r1 * res_m
                wgs_minx, wgs_miny, wgs_maxx, wgs_maxy = utm_to_wgs.transform_bounds(blk_xmin, blk_ymin, blk_xmax, blk_ymax)
                blk_wgs_box = shapely_box(wgs_minx, wgs_miny, wgs_maxx, wgs_maxy).buffer(0.01)
                blk_items = [it for it, geom in item_geoms if blk_wgs_box.intersects(geom)]

                if not blk_items:
                    empty = np.full(exp_shape, np.nan, dtype="float32")
                    dst.write(empty, window=win)
                    continue

                t_blk = time.time()
                arr = _compute_block_median(
                    blk_items,
                    (blk_xmin, blk_ymin, blk_xmax, blk_ymax),
                    res_m,
                    exp_shape,
                    gdal_env,
                    inside_blk,
                )
                tmp_z = blk_z.with_suffix(".tmp.z")
                tmp_z.write_bytes(zlib.compress(arr.astype("float32", copy=False).tobytes(), level=1))
                tmp_z.replace(blk_z)
                dst.write(arr, window=win)

                valid_px_count += int(np.sum((~np.isnan(arr[0])) & inside_blk))
                logger.info(
                    "  %s block %d/%d complete (%d scenes, %.1fs)",
                    out_tif.name,
                    done_blocks,
                    total_blocks,
                    len(blk_items),
                    time.time() - t_blk,
                )

    tmp_tif.replace(out_tif)
    shutil.rmtree(blk_cache_dir, ignore_errors=True)
    valid_pct = float((valid_px_count / max(1, aoi_px_count)) * 100.0)
    return {
        "scenes": len(items),
        "valid_pixel_pct": round(valid_pct, 2),
        "size_mb": round(out_tif.stat().st_size / (1024 ** 2), 2),
    }


def _worker_composite(payload: tuple) -> tuple[int, str, str, str, dict]:
    yr, season, task_key, item_dicts, aoi_wkb, bounds_utm, res_m, out_tif_str, dask_workers = payload
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    items = [pystac.Item.from_dict(d) for d in item_dicts]
    aoi_utm_geom = shapely.from_wkb(aoi_wkb)
    out_tif = Path(out_tif_str)
    with dask.config.set(scheduler="threads", num_workers=dask_workers):
        meta = _build_seasonal_composite(items, aoi_utm_geom, bounds_utm, res_m, out_tif)
    return yr, season, task_key, out_tif_str, meta


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2_dir = s1 / "sentinel2"
    s2_dir.mkdir(parents=True, exist_ok=True)

    s2_cfg = ctx.raw["data_sources"]["sentinel2"]
    years = list(s2_cfg["years"])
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
    aoi_utm_geom = aoi_utm.geometry.union_all()
    aoi_wkb = shapely.to_wkb(aoi_utm_geom)
    bounds_utm = tuple(float(x) for x in aoi_utm.total_bounds)

    stac_url = ctx.raw["data_sources"]["earth_search_stac"]
    collection = s2_cfg["collection"]
    max_cloud = float(s2_cfg["max_cloud_pct"])
    res_m = float(ctx.raw["compute"].get("s2_resolution_m", 10.0))

    pending = []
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
            pending.append((yr, season, task_key, items, out_tif))

    summary = {}
    if ctx.mode == "full" and len(pending) > 1:
        max_par = min(7, len(pending))
        dask_workers = 8
        logger.info("Launching %d Sentinel-2 composites in parallel (%d Dask threads each)...", max_par, dask_workers)
        payloads = [
            (yr, season, task_key, [it.to_dict() for it in items], aoi_wkb, bounds_utm, res_m, str(out_tif), dask_workers)
            for yr, season, task_key, items, out_tif in pending
        ]
        with ProcessPoolExecutor(max_workers=max_par, mp_context=multiprocessing.get_context("spawn")) as pool:
            futs = [pool.submit(_worker_composite, p) for p in payloads]
            for fut in as_completed(futs):
                yr, season, task_key, out_tif_str, meta = fut.result()
                summary[f"{yr}_{season}"] = meta
                mark_task_done(ctx.checkpoints_dir, task_key, ctx.mode, {"tif": out_tif_str}, meta)
                logger.info("Finished composite %s: %s", task_key, meta)
    else:
        with dask.config.set(scheduler="threads", num_workers=min(ctx.max_workers, 12)):
            for yr, season, task_key, items, out_tif in pending:
                meta = _build_seasonal_composite(items, aoi_utm_geom, bounds_utm, res_m, out_tif)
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
