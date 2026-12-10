from __future__ import annotations

import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.features import shapes
from scipy import ndimage
from shapely.geometry import shape
from whitebox import WhiteboxTools

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, run_cmd

logger = logging.getLogger("himalens.stage2.terrain")


def _compute_aspect_trig_curv_relief(dem_utm: Path, s2_dir: Path) -> None:
    aspect_tif = s2_dir / "aspect_deg.tif"
    sin_tif = s2_dir / "sin_aspect.tif"
    cos_tif = s2_dir / "cos_aspect.tif"
    plan_tif = s2_dir / "plan_curvature.tif"
    prof_tif = s2_dir / "profile_curvature.tif"
    relief_tif = s2_dir / "rel_relief_500m.tif"

    with rasterio.open(aspect_tif) as src:
        asp = src.read(1).astype("float32")
        prof = src.profile.copy()
        nodata = src.nodata

    prof.update(dtype="float32", nodata=-9999.0, compress="deflate", tiled=True, BIGTIFF="YES")
    valid_asp = (asp != nodata) & (~np.isnan(asp)) & (asp >= 0)
    rad = np.deg2rad(np.where(valid_asp, asp, 0.0))
    sin_a = np.where(valid_asp, np.sin(rad), -9999.0).astype("float32")
    cos_a = np.where(valid_asp, np.cos(rad), -9999.0).astype("float32")

    with rasterio.open(sin_tif, "w", **prof) as d1, rasterio.open(cos_tif, "w", **prof) as d2:
        d1.write(sin_a, 1)
        d2.write(cos_a, 1)

    # Curvatures & 500m local relief in windowed blocks (with 10px halo to prevent seam artifacts)
    with rasterio.open(dem_utm) as src:
        h, w = src.height, src.width
        res_x, res_y = src.res
        dem_nodata = src.nodata
        win_px = max(3, int(round(500.0 / res_x)) | 1)  # ~17x17 pixels for 500m at 30m
        halo = max(12, win_px)
        block = 1024

        with (
            rasterio.open(plan_tif, "w", **prof) as d_plan,
            rasterio.open(prof_tif, "w", **prof) as d_prof,
            rasterio.open(relief_tif, "w", **prof) as d_rel,
        ):
            for r0 in range(0, h, block):
                for c0 in range(0, w, block):
                    r1 = min(h, r0 + block)
                    c1 = min(w, c0 + block)
                    hr0, hc0 = max(0, r0 - halo), max(0, c0 - halo)
                    hr1, hc1 = min(h, r1 + halo), min(w, c1 + halo)

                    win_read = rasterio.windows.Window(hc0, hr0, hc1 - hc0, hr1 - hr0)
                    z = src.read(1, window=win_read).astype("float64")
                    mask = (z == dem_nodata) | np.isnan(z)
                    if np.all(mask):
                        empty = np.full((r1 - r0, c1 - c0), -9999.0, dtype="float32")
                        w_out = rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0)
                        d_plan.write(empty, 1, window=w_out)
                        d_prof.write(empty, 1, window=w_out)
                        d_rel.write(empty, 1, window=w_out)
                        continue

                    z_fill = np.where(mask, np.nanmean(z), z)
                    zy, zx = np.gradient(z_fill, res_y, res_x)
                    zyy, zyx = np.gradient(zy, res_y, res_x)
                    zxy, zxx = np.gradient(zx, res_y, res_x)

                    p = zx ** 2 + zy ** 2
                    q = p + 1.0
                    p_safe = np.where(p > 1e-8, p, 1e-8)

                    # Zevenbergen-Thorne profile and planform curvature
                    prof_c = -(zxx * zx ** 2 + 2.0 * zxy * zx * zy + zyy * zy ** 2) / (p_safe * (q ** 1.5))
                    plan_c = -(zxx * zy ** 2 - 2.0 * zxy * zx * zy + zyy * zx ** 2) / (p_safe ** 1.5)
                    prof_c = np.where((p <= 1e-8) | mask, 0.0, np.clip(prof_c, -0.5, 0.5))
                    plan_c = np.where((p <= 1e-8) | mask, 0.0, np.clip(plan_c, -0.5, 0.5))

                    # 500m local relief (max - min)
                    z_for_max = np.where(mask, -1e9, z)
                    z_for_min = np.where(mask, 1e9, z)
                    rel = ndimage.maximum_filter(z_for_max, size=win_px) - ndimage.minimum_filter(z_for_min, size=win_px)
                    rel = np.where(mask | (rel > 6000.0) | (rel < 0.0), -9999.0, rel)

                    sr0, sc0 = r0 - hr0, c0 - hc0
                    sr1, sc1 = sr0 + (r1 - r0), sc0 + (c1 - c0)
                    w_out = rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0)
                    d_plan.write(np.where(mask[sr0:sr1, sc0:sc1], -9999.0, plan_c[sr0:sr1, sc0:sc1]).astype("float32"), 1, window=w_out)
                    d_prof.write(np.where(mask[sr0:sr1, sc0:sc1], -9999.0, prof_c[sr0:sr1, sc0:sc1]).astype("float32"), 1, window=w_out)
                    d_rel.write(rel[sr0:sr1, sc0:sc1].astype("float32"), 1, window=w_out)


def _compute_hydrology_wbt(dem_utm: Path, slope_tif: Path, s2_dir: Path, max_workers: int, build_basins: bool) -> dict:
    wbt = WhiteboxTools()
    wbt.set_working_dir(str(s2_dir))
    wbt.set_verbose_mode(False)
    wbt.set_max_procs(max_workers)

    breached_tif = s2_dir / "dem_breached.tif"
    sca_tif = s2_dir / "specific_catchment_area.tif"
    d8_ptr = s2_dir / "d8_pointer.tif"
    twi_tif = s2_dir / "twi.tif"
    spi_tif = s2_dir / "spi.tif"

    wbt.breach_depressions_least_cost(dem=str(dem_utm), output=str(breached_tif), dist=10, fill=True)
    wbt.d_inf_flow_accumulation(i=str(breached_tif), output=str(sca_tif), out_type="Specific Contributing Area")

    # Compute TWI & SPI in float32 matching DEM grid
    with rasterio.open(sca_tif) as src_a, rasterio.open(slope_tif) as src_s:
        prof = src_s.profile.copy()
        prof.update(dtype="float32", nodata=-9999.0, compress="deflate", tiled=True, BIGTIFF="YES")
        a_nodata = src_a.nodata
        s_nodata = src_s.nodata
        h, w = src_s.height, src_s.width

        with rasterio.open(twi_tif, "w", **prof) as dst_t, rasterio.open(spi_tif, "w", **prof) as dst_sp:
            for r0 in range(0, h, 1024):
                r1 = min(h, r0 + 1024)
                win = rasterio.windows.Window(0, r0, w, r1 - r0)
                a = src_a.read(1, window=win).astype("float64")
                slp = src_s.read(1, window=win).astype("float64")
                bad = (slp == s_nodata) | np.isnan(slp) | (a == a_nodata) | np.isnan(a) | (a <= 0)
                tan_b = np.maximum(np.tan(np.deg2rad(np.where(bad, 0.0, slp))), 0.001)
                a_safe = np.maximum(np.where(bad, 1.0, a), 1.0)
                twi = np.where(bad, -9999.0, np.clip(np.log(a_safe / tan_b), 0.0, 30.0))
                spi = np.where(bad, -9999.0, np.clip(a_safe * tan_b, 0.0, 1e7))
                dst_t.write(twi.astype("float32"), 1, window=win)
                dst_sp.write(spi.astype("float32"), 1, window=win)

    basins_info = "hydrobasins_used"
    if build_basins:
        basins_tif = s2_dir / "dem_basins.tif"
        basins_pq = s2_dir / "dem_basins.parquet"
        wbt.d8_pointer(dem=str(breached_tif), output=str(d8_ptr))
        wbt.basins(d8_pntr=str(d8_ptr), output=str(basins_tif))
        with rasterio.open(basins_tif) as src_b:
            arr_b = src_b.read(1)
            feats = [
                {"basin_id": int(val), "geometry": shape(geom)}
                for geom, val in shapes(arr_b, mask=(arr_b > 0), transform=src_b.transform)
                if int(val) > 0
            ]
        if feats:
            gdf_b = gpd.GeoDataFrame(feats, crs=CRS_UTM43N).dissolve(by="basin_id", as_index=False)
            # Keep meaningful basins (>= 0.5 km2)
            gdf_b["area_km2"] = gdf_b.geometry.area / 1e6
            gdf_b = gdf_b[gdf_b["area_km2"] >= 0.5].reset_index(drop=True)
            gdf_b.to_parquet(basins_pq, index=False)
            basins_info = f"dem_basins ({len(gdf_b)} polygons)"

    return {"basins": basins_info}


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")

    dem_utm = s1 / "hp_dem_30m_utm.tif"
    expected = [
        s2 / "slope_deg.tif",
        s2 / "aspect_deg.tif",
        s2 / "sin_aspect.tif",
        s2 / "cos_aspect.tif",
        s2 / "plan_curvature.tif",
        s2 / "profile_curvature.tif",
        s2 / "tri.tif",
        s2 / "rel_relief_500m.tif",
        s2 / "twi.tif",
        s2 / "spi.tif",
        s2 / "specific_catchment_area.tif",
    ]

    if not force and is_task_done(ctx.checkpoints_dir, "stage2_terrain_hydrology", expected):
        logger.info("Skipping stage2_terrain_hydrology (checkpoint valid).")
        return {"status": "cached"}

    # GDAL terrain morphometry
    run_cmd(["gdaldem", "slope", str(dem_utm), str(s2 / "slope_deg.tif"), "-compute_edges", "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE"])
    run_cmd(["gdaldem", "aspect", str(dem_utm), str(s2 / "aspect_deg.tif"), "-zero_for_flat", "-compute_edges", "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE"])
    run_cmd(["gdaldem", "TRI", str(dem_utm), str(s2 / "tri.tif"), "-compute_edges", "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE"])

    _compute_aspect_trig_curv_relief(dem_utm, s2)
    need_dem_basins = not (s1 / "aoi_hydrobasins.parquet").exists()
    hydro_meta = _compute_hydrology_wbt(dem_utm, s2 / "slope_deg.tif", s2, ctx.max_workers, build_basins=need_dem_basins)

    metrics = {**hydro_meta, "slope_mb": round((s2 / "slope_deg.tif").stat().st_size / (1024 ** 2), 2)}
    mark_task_done(
        ctx.checkpoints_dir,
        "stage2_terrain_hydrology",
        ctx.mode,
        {p.stem: str(p) for p in expected},
        metrics,
    )
    return metrics
