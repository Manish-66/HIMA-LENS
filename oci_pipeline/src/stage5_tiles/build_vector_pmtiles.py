from __future__ import annotations

import logging
from pathlib import Path

import geopandas as gpd
import h3
import pandas as pd
from shapely.geometry import Polygon

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_WGS84, run_cmd

logger = logging.getLogger("himalens.stage5.vectors")

RISK_COLS = [
    "risk_rain_0mm",
    "risk_rain_25mm",
    "risk_rain_60mm",
    "risk_rain_120mm",
    "risk_rain_200mm",
]


def _aggregate_parent_h3(gdf: gpd.GeoDataFrame, parent_col: str, tier_cfg: dict) -> gpd.GeoDataFrame:
    agg_spec = {col: "max" for col in RISK_COLS}
    agg_spec["qcrit_min"] = "min"
    agg_spec["s2_scar_frac"] = "max"
    agg_spec["hist_point_count"] = "sum"

    grp = gdf.groupby(parent_col, as_index=False).agg(agg_spec).rename(columns={parent_col: "h3_id"})
    low_m = float(tier_cfg["low_max"])
    mod_m = float(tier_cfg["moderate_max"])
    high_m = float(tier_cfg["high_max"])

    tiers = []
    for s in grp["risk_rain_120mm"]:
        tiers.append("LOW" if s < low_m else ("MODERATE" if s < mod_m else ("HIGH" if s < high_m else "CRITICAL")))
    grp["risk_tier"] = tiers

    geoms = [Polygon([(lon, lat) for lat, lon in h3.cell_to_boundary(c)]) for c in grp["h3_id"]]
    return gpd.GeoDataFrame(grp, geometry=geoms, crs=CRS_WGS84)


def _export_geojsonseq(gdf: gpd.GeoDataFrame, out_path: Path) -> Path:
    if gdf.empty:
        out_path.write_text("", encoding="utf-8")
        return out_path
    gdf.to_crs(CRS_WGS84).to_file(out_path, driver="GeoJSONSeq")
    return out_path


def _tippecanoe_layer(src_seq: Path, out_mbtiles: Path, layer_name: str, zmin: int, zmax: int, extra_flags: list[str], workers: int) -> None:
    cmd = [
        "tippecanoe",
        "-o", str(out_mbtiles),
        "--force",
        "--read-parallel",
        "-l", layer_name,
        "-Z", str(zmin),
        "-z", str(zmax),
        "--no-tile-stats",
        *extra_flags,
        str(src_seq),
    ]
    run_cmd(cmd)


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s2 = ctx.stage_dir("stage2")
    s5 = ctx.stage_dir("stage5")
    out_pmtiles = ctx.mode_export_dir / ctx.raw["tiles"]["vector_archive"]

    if not force and is_task_done(ctx.checkpoints_dir, "stage5_vectors", [out_pmtiles]):
        logger.info("Skipping stage5_vectors (checkpoint valid).")
        return {"status": "cached"}

    scored_h3 = gpd.read_parquet(ctx.mode_export_dir / "hp_h3_res9_scored.parquet").to_crs(CRS_WGS84)
    tile_h3_cols = ["h3_id", *RISK_COLS, "qcrit_min", "s2_scar_frac", "risk_tier", "geometry"]
    h3_z9 = scored_h3[tile_h3_cols].copy()
    for c in RISK_COLS + ["qcrit_min", "s2_scar_frac"]:
        h3_z9[c] = h3_z9[c].astype(float).round(3)

    tier_cfg = ctx.raw["ml"]["risk_tiers"]
    h3_z8 = _aggregate_parent_h3(scored_h3, "h3_res8", tier_cfg)
    h3_z7 = _aggregate_parent_h3(scored_h3, "h3_res7", tier_cfg)

    scars = gpd.read_parquet(s2 / "hp_s2_scars_2022_2025.parquet").to_crs(CRS_WGS84)
    highways = gpd.read_file(ctx.mode_export_dir / "hp_highway_criticality.geojson").to_crs(CRS_WGS84)
    isochrones = gpd.read_file(ctx.mode_export_dir / "hp_hospital_isochrones.geojson").to_crs(CRS_WGS84)

    aoi_wgs = gpd.read_parquet(ctx.stage_dir("stage1") / "aoi_boundary_wgs84.parquet").to_crs(CRS_WGS84)
    hist_pts = gpd.read_parquet(ctx.clean_dir / "hp_landslides_clean.parquet").to_crs(CRS_WGS84)
    hist_pts = gpd.sjoin(hist_pts, aoi_wgs[["geometry"]], how="inner", predicate="within").drop(columns=["index_right"])
    hist_pts_slim = hist_pts[[c for c in ["id", "district", "movement_type", "material_type", "year", "dataset_origin", "geometry"] if c in hist_pts.columns]]

    hist_polys = gpd.read_parquet(ctx.clean_dir / "hp_landslide_polygons_clean.parquet").to_crs(CRS_WGS84)
    hist_polys = gpd.sjoin(hist_polys, aoi_wgs[["geometry"]], how="inner", predicate="intersects").drop(columns=["index_right"])
    hist_polys_slim = hist_polys[[c for c in ["id", "district", "material_type", "area_m2_utm", "geometry"] if c in hist_polys.columns]]

    seq_dir = s5 / "geojsonseq"
    seq_dir.mkdir(parents=True, exist_ok=True)

    layer_jobs = [
        ("h3_risk_z7", h3_z7, 6, 8, ["--coalesce-densest-as-needed"]),
        ("h3_risk_z8", h3_z8, 9, 10, ["--coalesce-densest-as-needed"]),
        ("h3_risk_z9", h3_z9, 11, 14, ["--drop-densest-as-needed", "--extend-zooms-if-still-dropping"]),
        ("s2_scars", scars, 9, 14, ["--drop-densest-as-needed"]),
        ("highway_criticality", highways, 6, 14, ["--no-line-simplification"]),
        ("hospital_isochrones", isochrones, 6, 12, ["--coalesce-densest-as-needed"]),
        ("historical_landslides", hist_pts_slim, 6, 14, ["--drop-densest-as-needed", "-r1"]),
        ("historical_polygons", hist_polys_slim, 9, 14, ["--drop-densest-as-needed"]),
    ]

    mbtiles_parts: list[str] = []
    for name, gdf, zmin, zmax, flags in layer_jobs:
        if gdf.empty:
            logger.info("Skipping empty vector layer: %s", name)
            continue
        seq_file = _export_geojsonseq(gdf, seq_dir / f"{name}.geojsonseq")
        mbt = s5 / f"{name}.mbtiles"
        _tippecanoe_layer(seq_file, mbt, name, zmin, zmax, flags, ctx.max_workers)
        mbtiles_parts.append(str(mbt))

    merged_mbtiles = s5 / "merged_vectors.mbtiles"
    run_cmd(["tile-join", "-f", "-o", str(merged_mbtiles), "--no-tile-size-limit", *mbtiles_parts])
    run_cmd(["pmtiles", "convert", str(merged_mbtiles), str(out_pmtiles)])

    show_out = run_cmd(["pmtiles", "show", str(out_pmtiles)])
    logger.info("Vector PMTiles summary:\n%s", show_out)

    metrics = {
        "vector_pmtiles_mb": round(out_pmtiles.stat().st_size / (1024 ** 2), 2),
        "layers_packed": len(mbtiles_parts),
        "pmtiles_show": show_out[:1200],
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage5_vectors",
        ctx.mode,
        {"vector_pmtiles": str(out_pmtiles)},
        metrics,
    )
    return metrics
