from __future__ import annotations

import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.features import shapes
from scipy import ndimage
from shapely.geometry import shape

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84, run_cmd

logger = logging.getLogger("himalens.stage2.scars")


def _align_slope_to_10m(slope_30m: Path, ref_s2_10m: Path, out_slope_10m: Path) -> None:
    with rasterio.open(ref_s2_10m) as src:
        xmin, ymin, xmax, ymax = src.bounds
        w, h = src.width, src.height
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_UTM43N,
        "-te", str(xmin), str(ymin), str(xmax), str(ymax),
        "-ts", str(w), str(h),
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE",
        str(slope_30m), str(out_slope_10m),
    ])


def _detect_year_scars(
    year: int,
    pre_tif: Path,
    post_tif: Path,
    slope_10m: Path,
    wc_10m: Path,
    cfg: dict,
) -> gpd.GeoDataFrame:
    min_slope = float(cfg["min_slope_deg"])
    max_dndvi = float(cfg["max_delta_ndvi"])
    min_dbsi = float(cfg["min_delta_bsi"])
    min_area = float(cfg["min_area_m2"])

    with (
        rasterio.open(pre_tif) as s_pre,
        rasterio.open(post_tif) as s_post,
        rasterio.open(slope_10m) as s_slp,
        rasterio.open(wc_10m) as s_wc,
    ):
        h, w = s_pre.height, s_pre.width
        transform = s_pre.transform
        px_area = abs(transform.a * transform.e)
        min_pixels = max(1, int(np.ceil(min_area / px_area)))

        # Read 4 bands (B02, B04, B08, B11)
        pre = s_pre.read().astype("float32")
        post = s_post.read().astype("float32")
        slp = s_slp.read(1).astype("float32")
        wc = s_wc.read(1)

        def calc_indices(arr):
            b02, b04, b08, b11 = arr[0], arr[1], arr[2], arr[3]
            eps = 1e-6
            ndvi = (b08 - b04) / (b08 + b04 + eps)
            bsi = ((b11 + b04) - (b08 + b02)) / ((b11 + b04) + (b08 + b02) + eps)
            return ndvi, bsi

        ndvi_pre, bsi_pre = calc_indices(pre)
        ndvi_post, bsi_post = calc_indices(post)

        d_ndvi = ndvi_post - ndvi_pre
        d_bsi = bsi_post - bsi_pre

        # Exclude snow/ice (70), permanent water (80), cropland (40), built-up (50)
        excluded_lc = np.isin(wc, [40, 50, 70, 80])
        valid = (~np.isnan(d_ndvi)) & (~np.isnan(d_bsi)) & (~excluded_lc)
        scar_mask = valid & (slp > min_slope) & (d_ndvi < max_dndvi) & (d_bsi > min_dbsi)

        labeled, num_feat = ndimage.label(scar_mask, structure=np.ones((3, 3), dtype=int))
        if num_feat == 0:
            return gpd.GeoDataFrame(
                {"year": [], "area_m2": [], "mean_slope": [], "mean_dndvi": [], "mean_dbsi": [], "severity": []},
                geometry=[],
                crs=CRS_UTM43N,
            )

        counts = np.bincount(labeled.ravel())
        keep_labels = np.where(counts >= min_pixels)[0]
        keep_labels = keep_labels[keep_labels > 0]
        if len(keep_labels) == 0:
            return gpd.GeoDataFrame(
                {"year": [], "area_m2": [], "mean_slope": [], "mean_dndvi": [], "mean_dbsi": [], "severity": []},
                geometry=[],
                crs=CRS_UTM43N,
            )

        filtered = np.where(np.isin(labeled, keep_labels), labeled, 0).astype("int32")
        # Vectorized per-label mean across all scar objects in O(pixels) instead of O(scars * pixels)
        mean_slp_arr = ndimage.mean(np.nan_to_num(slp, nan=0.0), labels=filtered, index=keep_labels)
        mean_dndvi_arr = ndimage.mean(np.nan_to_num(d_ndvi, nan=0.0), labels=filtered, index=keep_labels)
        mean_dbsi_arr = ndimage.mean(np.nan_to_num(d_bsi, nan=0.0), labels=filtered, index=keep_labels)
        stat_map = {
            int(lbl): (float(ms), float(mdn), float(mdb))
            for lbl, ms, mdn, mdb in zip(keep_labels, mean_slp_arr, mean_dndvi_arr, mean_dbsi_arr)
        }
        rows = []
        for geom_dict, lbl_val in shapes(filtered, mask=(filtered > 0), transform=transform):
            lbl = int(lbl_val)
            poly = shape(geom_dict)
            if poly.area < min_area or lbl not in stat_map:
                continue
            m_slp, m_dndvi, m_dbsi = stat_map[lbl]
            sev = float(np.clip(abs(m_dndvi) * 1.2 + m_dbsi * 1.4 + (m_slp / 60.0) * 0.4, 0.0, 1.0))
            rows.append({
                "year": year,
                "area_m2": round(poly.area, 1),
                "mean_slope": round(m_slp, 2),
                "mean_dndvi": round(m_dndvi, 4),
                "mean_dbsi": round(m_dbsi, 4),
                "severity": round(sev, 3),
                "geometry": poly,
            })

        return gpd.GeoDataFrame(rows, geometry="geometry", crs=CRS_UTM43N) if rows else gpd.GeoDataFrame(
            {"year": [], "area_m2": [], "mean_slope": [], "mean_dndvi": [], "mean_dbsi": [], "severity": []},
            geometry=[],
            crs=CRS_UTM43N,
        )


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")
    s2_s2_dir = s1 / "sentinel2"
    out_scars = s2 / "hp_s2_scars_2022_2025.parquet"

    if not force and is_task_done(ctx.checkpoints_dir, "stage2_scars", [out_scars]):
        logger.info("Skipping stage2_scars (checkpoint valid).")
        return {"status": "cached"}

    pre_files = sorted(s2_s2_dir.glob("s2_*_pre_10m_utm.tif"))
    if not pre_files:
        raise RuntimeError(f"No Sentinel-2 pre-monsoon composites found in {s2_s2_dir}")

    slope_10m = s2 / "slope_10m_utm.tif"
    _align_slope_to_10m(s2 / "slope_deg.tif", pre_files[0], slope_10m)

    # Align wc_10m strictly to S2 grid if dimensions differ
    wc_10m = s1 / "hp_worldcover_10m_utm.tif"
    wc_s2_aligned = s2 / "wc_10m_s2_aligned.tif"
    with rasterio.open(pre_files[0]) as ref:
        xmin, ymin, xmax, ymax = ref.bounds
        w, h = ref.width, ref.height
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_UTM43N,
        "-te", str(xmin), str(ymin), str(xmax), str(ymax),
        "-ts", str(w), str(h),
        "-r", "near",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE",
        str(wc_10m), str(wc_s2_aligned),
    ])

    cfg = ctx.raw["physics"]["scar_detection"]
    yearly_gdfs = []
    for pre_tif in pre_files:
        yr = int(pre_tif.name.split("_")[1])
        post_tif = s2_s2_dir / f"s2_{yr}_post_10m_utm.tif"
        if not post_tif.exists():
            continue
        gdf_yr = _detect_year_scars(yr, pre_tif, post_tif, slope_10m, wc_s2_aligned, cfg)
        logger.info("Detected %d candidate Sentinel-2 landslide scars in %d", len(gdf_yr), yr)
        yearly_gdfs.append(gdf_yr)

    if yearly_gdfs:
        all_scars = gpd.GeoDataFrame(pd.concat(yearly_gdfs, ignore_index=True), geometry="geometry", crs=CRS_UTM43N)
    else:
        all_scars = gpd.GeoDataFrame(
            {"year": [], "area_m2": [], "mean_slope": [], "mean_dndvi": [], "mean_dbsi": [], "severity": []},
            geometry=[],
            crs=CRS_UTM43N,
        )

    all_scars_wgs = all_scars.to_crs(CRS_WGS84)
    all_scars_wgs.to_parquet(out_scars, index=False)

    metrics = {
        "total_scars": len(all_scars_wgs),
        "total_scar_area_km2": round(float(all_scars["area_m2"].sum() / 1e6) if len(all_scars) else 0.0, 3),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage2_scars",
        ctx.mode,
        {"scars_parquet": str(out_scars)},
        metrics,
    )
    return metrics
