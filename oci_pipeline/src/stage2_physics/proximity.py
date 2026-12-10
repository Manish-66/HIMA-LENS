from __future__ import annotations

import logging
import re
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.features import rasterize
from scipy import ndimage

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, run_cmd

logger = logging.getLogger("himalens.stage2.proximity")

NH_PATTERN = re.compile(r"\bNH[\s\-]?(3|5|154|305|505|707|\d+)\b", re.IGNORECASE)


def _rasterize_binary(gdf: gpd.GeoDataFrame, ref_tif: Path, out_tif: Path) -> int:
    with rasterio.open(ref_tif) as src:
        prof = src.profile.copy()
        h, w = src.height, src.width
        transform = src.transform

    prof.update(dtype="uint8", count=1, nodata=0, compress="deflate", tiled=True, BIGTIFF="YES")
    if gdf.empty:
        arr = np.zeros((h, w), dtype="uint8")
    else:
        shapes = [(geom, 1) for geom in gdf.geometry if geom is not None and not geom.is_empty]
        arr = rasterize(shapes, out_shape=(h, w), transform=transform, fill=0, dtype="uint8", all_touched=True)

    with rasterio.open(out_tif, "w", **prof) as dst:
        dst.write(arr, 1)
    return int(np.sum(arr > 0))


def _compute_proximity_m(src_mask_tif: Path, dst_dist_tif: Path) -> None:
    run_cmd([
        "gdal_proximity.py",
        str(src_mask_tif),
        str(dst_dist_tif),
        "-values", "1",
        "-distunits", "GEO",
        "-ot", "Float32",
        "-co", "TILED=YES",
        "-co", "COMPRESS=DEFLATE",
        "-co", "BIGTIFF=YES",
    ])


def _compute_road_density(road_mask_tif: Path, out_density_tif: Path) -> None:
    """Approximate road length density (km per km2) inside a ~1 km focal window."""
    with rasterio.open(road_mask_tif) as src:
        prof = src.profile.copy()
        res_m = src.res[0]
        h, w = src.height, src.width
        win_px = max(5, int(round(1000.0 / res_m)) | 1)  # ~33x33 px ~ 1 km2
        area_km2 = ((win_px * res_m) ** 2) / 1e6
        prof.update(dtype="float32", nodata=-9999.0, compress="deflate", tiled=True, BIGTIFF="YES")

        arr = src.read(1).astype("float32")
        # Each hit pixel contributes ~res_m meters of road centerline
        road_km = ndimage.uniform_filter(arr * (res_m / 1000.0), size=win_px, mode="nearest") * (win_px * win_px) / area_km2
        with rasterio.open(out_density_tif, "w", **prof) as dst:
            dst.write(np.clip(road_km, 0.0, 40.0).astype("float32"), 1)


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")

    out_road_d = s2 / "dist_road_m.tif"
    out_nh_d = s2 / "dist_nh_m.tif"
    out_riv_d = s2 / "dist_river_m.tif"
    out_dens = s2 / "road_density_km_per_km2.tif"

    if not force and is_task_done(ctx.checkpoints_dir, "stage2_proximity", [out_road_d, out_nh_d, out_riv_d, out_dens]):
        logger.info("Skipping stage2_proximity (checkpoint valid).")
        return {"status": "cached"}

    dem_utm = s1 / "hp_dem_30m_utm.tif"
    roads = gpd.read_parquet(s1 / "hp_roads.parquet").to_crs(CRS_UTM43N)
    rivers = gpd.read_parquet(s1 / "hp_rivers.parquet").to_crs(CRS_UTM43N)

    # Filter National Highways cleanly via ref / highway / name
    is_nh = (
        roads.get("ref", "").astype(str).str.contains(NH_PATTERN, na=False)
        | roads.get("highway", "").astype(str).str.lower().isin(["trunk", "trunk_link", "motorway"])
        | roads.get("name", "").astype(str).str.contains(NH_PATTERN, na=False)
    )
    nh_roads = roads[is_nh].copy()

    road_mask = s2 / "_tmp_road_mask.tif"
    nh_mask = s2 / "_tmp_nh_mask.tif"
    riv_mask = s2 / "_tmp_riv_mask.tif"

    road_px = _rasterize_binary(roads, dem_utm, road_mask)
    nh_px = _rasterize_binary(nh_roads, dem_utm, nh_mask)
    riv_px = _rasterize_binary(rivers, dem_utm, riv_mask)

    _compute_proximity_m(road_mask, out_road_d)
    _compute_proximity_m(nh_mask if nh_px > 0 else road_mask, out_nh_d)
    _compute_proximity_m(riv_mask if riv_px > 0 else road_mask, out_riv_d)
    _compute_road_density(road_mask, out_dens)

    metrics = {"road_pixels": road_px, "nh_pixels": nh_px, "river_pixels": riv_px}
    mark_task_done(
        ctx.checkpoints_dir,
        "stage2_proximity",
        ctx.mode,
        {
            "dist_road_m": str(out_road_d),
            "dist_nh_m": str(out_nh_d),
            "dist_river_m": str(out_riv_d),
            "road_density": str(out_dens),
        },
        metrics,
    )
    return metrics
