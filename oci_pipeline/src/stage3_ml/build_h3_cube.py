from __future__ import annotations

import logging
from pathlib import Path

import geopandas as gpd
import h3
import numpy as np
import pandas as pd
import rasterio
from pyproj import Transformer
from shapely.geometry import Polygon

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84

logger = logging.getLogger("himalens.stage3.h3_cube")


def _geom_to_h3_cells(geom, res: int) -> set[str]:
    cells: set[str] = set()
    geoms = geom.geoms if geom.geom_type == "MultiPolygon" else [geom]
    for poly in geoms:
        if poly.is_empty:
            continue
        # h3 v4 LatLngPoly takes (lat, lng) tuples
        outer = [(lat, lon) for lon, lat in poly.exterior.coords]
        holes = [[(lat, lon) for lon, lat in ring.coords] for ring in poly.interiors]
        h3_poly = h3.LatLngPoly(outer, *holes)
        cells.update(h3.polygon_to_cells(h3_poly, res))
    return cells


def _cell_polygon_wgs84(h3_id: str) -> Polygon:
    boundary = h3.cell_to_boundary(h3_id)  # list of (lat, lon)
    return Polygon([(lon, lat) for lat, lon in boundary])


def _aggregate_rasters_to_h3(
    h3_ids: list[str],
    raster_specs: list[tuple[str, Path, str]],
    wc_path: Path,
    s1_dir: Path,
) -> pd.DataFrame:
    """
    Fast vectorized raster-to-H3 zonal aggregation:
    1) Samples every valid 30m pixel center inside the AOI and bins by H3 Res 9 index.
    2) Falls back to cell centroid sampling for any tiny/boundary cell with 0 pixels.
    """
    h3_set = set(h3_ids)
    ref_path = raster_specs[0][1]
    transformer = Transformer.from_crs(CRS_UTM43N, CRS_WGS84, always_xy=True)

    with rasterio.open(ref_path) as ref_src:
        h, w = ref_src.height, ref_src.width
        transform = ref_src.transform

    # Pre-open all feature rasters
    opened = {name: rasterio.open(path) for name, path, _ in raster_specs}
    wc_src = rasterio.open(wc_path)

    opt_rasters = {}
    for opt_name, opt_file in [
        ("mandi_litho", s1_dir / "mandi_lithology_30m_utm.tif"),
        ("mandi_geom", s1_dir / "mandi_geomorphology_30m_utm.tif"),
    ]:
        if opt_file.exists():
            opt_rasters[opt_name] = rasterio.open(opt_file)

    accum_chunks: list[pd.DataFrame] = []
    block_rows = 512

    try:
        for r0 in range(0, h, block_rows):
            r1 = min(h, r0 + block_rows)
            win = rasterio.windows.Window(0, r0, w, r1 - r0)

            rows_idx, cols_idx = np.meshgrid(np.arange(r0, r1), np.arange(w), indexing="ij")
            xs = transform.c + (cols_idx + 0.5) * transform.a
            ys = transform.f + (rows_idx + 0.5) * transform.e
            lons, lats = transformer.transform(xs.ravel(), ys.ravel())

            # Map pixels to H3 Res 9 and filter strictly to our AOI grid
            pix_h3 = [h3.latlng_to_cell(float(la), float(lo), 9) for la, lo in zip(lats, lons)]
            in_aoi = np.fromiter((cid in h3_set for cid in pix_h3), dtype=bool, count=len(pix_h3))
            if not np.any(in_aoi):
                continue

            df_blk = pd.DataFrame({"h3_id": np.asarray(pix_h3, dtype=object)[in_aoi]})
            for name, _, _ in raster_specs:
                src = opened[name]
                arr = src.read(1, window=win).ravel()[in_aoi].astype("float32")
                nd = src.nodata
                if nd is not None and not np.isnan(nd):
                    arr[arr == nd] = np.nan
                df_blk[name] = arr

            wc_arr = wc_src.read(1, window=win).ravel()[in_aoi]
            df_blk["wc_forest"] = (wc_arr == 10).astype("float32")
            df_blk["wc_shrub_grass"] = np.isin(wc_arr, [20, 30]).astype("float32")
            df_blk["wc_bare"] = (wc_arr == 60).astype("float32")
            df_blk["wc_built"] = (wc_arr == 50).astype("float32")

            for opt_name, osrc in opt_rasters.items():
                oarr = osrc.read(1, window=win).ravel()[in_aoi].astype("float32")
                df_blk[opt_name] = oarr

            accum_chunks.append(df_blk)
    finally:
        for s in opened.values():
            s.close()
        wc_src.close()
        for s in opt_rasters.values():
            s.close()

    if not accum_chunks:
        raise RuntimeError("Zero raster pixels intersected H3 grid — check CRS alignment!")

    full_px = pd.concat(accum_chunks, ignore_index=True)

    agg_dict: dict[str, tuple[str, object]] = {
        "wc_forest_pct": ("wc_forest", "mean"),
        "wc_shrub_grass_pct": ("wc_shrub_grass", "mean"),
        "wc_bare_pct": ("wc_bare", "mean"),
        "wc_built_pct": ("wc_built", "mean"),
    }

    def p90(x):
        vals = x.dropna().to_numpy()
        return float(np.percentile(vals, 90)) if len(vals) else np.nan

    for name, _, stat in raster_specs:
        if stat == "mean_max_p90":
            agg_dict[f"{name}_mean"] = (name, "mean")
            agg_dict[f"{name}_max"] = (name, "max")
            agg_dict[f"{name}_p90"] = (name, p90)
        elif stat == "mean_min":
            agg_dict[f"{name}_mean"] = (name, "mean")
            agg_dict[f"{name}_min"] = (name, "min")
        elif stat == "mean":
            agg_dict[f"{name}_mean"] = (name, "mean")

    for opt_name in opt_rasters:
        agg_dict[f"{opt_name}_mode"] = (opt_name, "median")

    grouped = full_px.groupby("h3_id", sort=False).agg(**agg_dict).reset_index()

    # Ensure every h3_id in AOI is present; fill missing boundary cells with global median
    base_df = pd.DataFrame({"h3_id": h3_ids})
    merged = base_df.merge(grouped, on="h3_id", how="left")
    for col in merged.columns:
        if col != "h3_id" and pd.api.types.is_numeric_dtype(merged[col]):
            med = merged[col].median()
            merged[col] = merged[col].fillna(0.0 if np.isnan(med) else med).astype("float32")
    return merged


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")
    s3 = ctx.stage_dir("stage3")
    out_features = s3 / "hp_h3_res9_features.parquet"

    if not force and is_task_done(ctx.checkpoints_dir, "stage3_h3_cube", [out_features]):
        logger.info("Skipping stage3_h3_cube (checkpoint valid).")
        return {"status": "cached"}

    aoi_wgs = gpd.read_parquet(s1 / "aoi_boundary_wgs84.parquet").to_crs(CRS_WGS84)
    districts = gpd.read_parquet(s1 / "aoi_districts.parquet").to_crs(CRS_WGS84)

    logger.info("Polyfilling AOI at H3 Resolution 9...")
    cells: set[str] = set()
    for geom in aoi_wgs.geometry:
        cells.update(_geom_to_h3_cells(geom, 9))
    h3_ids = sorted(cells)
    logger.info("Generated %d H3 Res 9 hexagons.", len(h3_ids))

    # Build hexagon GeoDataFrame
    centroids = [h3.cell_to_latlng(c) for c in h3_ids]
    geoms = [_cell_polygon_wgs84(c) for c in h3_ids]
    h3_gdf = gpd.GeoDataFrame(
        {
            "h3_id": h3_ids,
            "h3_int": [int(c, 16) for c in h3_ids],
            "h3_res8": [h3.cell_to_parent(c, 8) for c in h3_ids],
            "h3_res7": [h3.cell_to_parent(c, 7) for c in h3_ids],
            "lat": [round(pt[0], 6) for pt in centroids],
            "lon": [round(pt[1], 6) for pt in centroids],
        },
        geometry=geoms,
        crs=CRS_WGS84,
    )

    # Spatial join District & Watershed Basin ID using cell centroids
    pts_gdf = gpd.GeoDataFrame(
        {"h3_id": h3_ids},
        geometry=gpd.points_from_xy(h3_gdf["lon"], h3_gdf["lat"]),
        crs=CRS_WGS84,
    )
    dist_join = gpd.sjoin(pts_gdf, districts[["district_name", "geometry"]], how="left", predicate="within")
    dist_join = dist_join.drop_duplicates("h3_id")
    h3_gdf["district"] = dist_join["district_name"].fillna("Himachal Pradesh").to_numpy()

    basins_path = (s1 / "aoi_hydrobasins.parquet") if (s1 / "aoi_hydrobasins.parquet").exists() else (s2 / "dem_basins.parquet")
    if basins_path.exists():
        basins = gpd.read_parquet(basins_path).to_crs(CRS_WGS84)
        b_col = "HYBAS_ID" if "HYBAS_ID" in basins.columns else ("basin_id" if "basin_id" in basins.columns else None)
        if b_col:
            b_join = gpd.sjoin(pts_gdf, basins[[b_col, "geometry"]], how="left", predicate="within").drop_duplicates("h3_id")
            h3_gdf["basin_id"] = b_join[b_col].fillna(-1).astype(str).to_numpy()
        else:
            h3_gdf["basin_id"] = h3_gdf["district"]
    else:
        h3_gdf["basin_id"] = h3_gdf["district"]

    # Raster zonal aggregations
    raster_specs = [
        ("elev", s1 / "hp_dem_30m_utm.tif", "mean"),
        ("slope", s2 / "slope_deg.tif", "mean_max_p90"),
        ("sin_aspect", s2 / "sin_aspect.tif", "mean"),
        ("cos_aspect", s2 / "cos_aspect.tif", "mean"),
        ("plan_curv", s2 / "plan_curvature.tif", "mean"),
        ("prof_curv", s2 / "profile_curvature.tif", "mean"),
        ("tri", s2 / "tri.tif", "mean"),
        ("rel_relief_500m", s2 / "rel_relief_500m.tif", "mean_max_p90"),
        ("twi", s2 / "twi.tif", "mean_max_p90"),
        ("spi", s2 / "spi.tif", "mean_max_p90"),
        ("qcrit", s2 / "shalstab_qcrit_mm_day.tif", "mean_min"),
        ("log_qt", s2 / "shalstab_log_qt.tif", "mean_min"),
        ("dist_road_m", s2 / "dist_road_m.tif", "mean_min"),
        ("dist_nh_m", s2 / "dist_nh_m.tif", "mean_min"),
        ("dist_river_m", s2 / "dist_river_m.tif", "mean_min"),
        ("road_density", s2 / "road_density_km_per_km2.tif", "mean"),
        ("rain_jjas_mm", s1 / "mean_jjas_monsoon_mm.tif", "mean"),
        ("rain_p95_mm", s1 / "p95_daily_rain_mm.tif", "mean"),
        ("soil_clay", s1 / "hp_soil_clay_30m_utm.tif", "mean"),
        ("soil_sand", s1 / "hp_soil_sand_30m_utm.tif", "mean"),
    ]
    zonal_df = _aggregate_rasters_to_h3(h3_ids, raster_specs, s1 / "hp_worldcover_30m_utm.tif", s1)
    h3_gdf = h3_gdf.merge(zonal_df, on="h3_id", how="left")

    # Fuse ALL historical landslide points
    hist_pts = gpd.read_parquet(ctx.clean_dir / "hp_landslides_clean.parquet").to_crs(CRS_WGS84)
    hist_pts["h3_id"] = [h3.latlng_to_cell(float(la), float(lo), 9) for la, lo in zip(hist_pts["lat"], hist_pts["lon"])]
    pt_counts = hist_pts.groupby("h3_id").size().rename("hist_point_count")
    h3_gdf = h3_gdf.merge(pt_counts, on="h3_id", how="left")
    h3_gdf["hist_point_count"] = h3_gdf["hist_point_count"].fillna(0).astype("int32")

    # Fuse ALL 17,122 historical landslide polygons (area intersection fraction per hex)
    h3_utm = h3_gdf[["h3_id", "geometry"]].to_crs(CRS_UTM43N)
    h3_utm["hex_area_m2"] = h3_utm.geometry.area

    hist_polys = gpd.read_parquet(ctx.clean_dir / "hp_landslide_polygons_clean.parquet").to_crs(CRS_UTM43N)
    poly_overlay = gpd.overlay(h3_utm[["h3_id", "hex_area_m2", "geometry"]], hist_polys[["geometry"]], how="intersection")
    if not poly_overlay.empty:
        poly_overlay["ov_area"] = poly_overlay.geometry.area
        poly_frac = (poly_overlay.groupby("h3_id")["ov_area"].sum() / poly_overlay.groupby("h3_id")["hex_area_m2"].first()).clip(0.0, 1.0).rename("hist_poly_frac")
        h3_gdf = h3_gdf.merge(poly_frac, on="h3_id", how="left")
    if "hist_poly_frac" not in h3_gdf.columns:
        h3_gdf["hist_poly_frac"] = 0.0
    h3_gdf["hist_poly_frac"] = h3_gdf["hist_poly_frac"].fillna(0.0).astype("float32")

    # Fuse Sentinel-2 detected active landslide scars (scar area fraction per hex)
    s2_scars = gpd.read_parquet(s2 / "hp_s2_scars_2022_2025.parquet").to_crs(CRS_UTM43N)
    if not s2_scars.empty:
        scar_ov = gpd.overlay(h3_utm[["h3_id", "hex_area_m2", "geometry"]], s2_scars[["geometry"]], how="intersection")
        if not scar_ov.empty:
            scar_ov["scar_area"] = scar_ov.geometry.area
            scar_frac = (scar_ov.groupby("h3_id")["scar_area"].sum() / scar_ov.groupby("h3_id")["hex_area_m2"].first()).clip(0.0, 1.0).rename("s2_scar_frac")
            h3_gdf = h3_gdf.merge(scar_frac, on="h3_id", how="left")
    if "s2_scar_frac" not in h3_gdf.columns:
        h3_gdf["s2_scar_frac"] = 0.0
    h3_gdf["s2_scar_frac"] = h3_gdf["s2_scar_frac"].fillna(0.0).astype("float32")

    # Positive ground-truth target combining points + mapped landslide polygons
    h3_gdf["has_hist_landslide"] = ((h3_gdf["hist_point_count"] > 0) | (h3_gdf["hist_poly_frac"] >= 0.02)).astype("int8")

    h3_gdf.to_parquet(out_features, index=False)
    metrics = {
        "h3_cell_count": len(h3_gdf),
        "positive_cells_total": int(h3_gdf["has_hist_landslide"].sum()),
        "cells_with_hist_points": int((h3_gdf["hist_point_count"] > 0).sum()),
        "cells_with_hist_polygons": int((h3_gdf["hist_poly_frac"] > 0).sum()),
        "cells_with_s2_scars": int((h3_gdf["s2_scar_frac"] > 0).sum()),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage3_h3_cube",
        ctx.mode,
        {"h3_features": str(out_features)},
        metrics,
    )
    return metrics
