#!/usr/bin/env python3
"""
Stage 0: Hardware, Block Volume & Multi-Source Input Verification and Cleaning
Fuses:
  - Optional external CSV/GeoJSON (HISTORICAL_LANDSLIDES_PATH)
  - HIMA-LENS 14,190 deduplicated landslide points (data/landslides_clean.geojson)
  - HIMA-LENS 17,122 statewide + 1,802 Mandi landslide polygons
  - HIMA-LENS 13 benchmark historical disasters & non-hidden community reports
  - GSI Bhukosh 934 lithology field records (data/geotech_standards/bhukosh_geology_index.json)
  - ArcGIS .lpkx packages (Mandi_lithology, Mandi_geomorphology, Mandi_LULC, Mandi_roads)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

import geopandas as gpd
import pandas as pd
from shapely.geometry import Point

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import get_system_ram_gb, load_context, setup_logger
from src.common.spatial import CRS_UTM43N, CRS_WGS84, bbox_polygon_wgs84, extract_lpkx


def _check_hardware(ctx, logger) -> dict:
    usage = shutil.disk_usage(ctx.data_root)
    free_gb = round(usage.free / (1024 ** 3), 2)
    total_gb = round(usage.total / (1024 ** 3), 2)
    ram_gb = round(get_system_ram_gb(), 2)
    nproc = os.cpu_count() or 1
    if free_gb < 200.0:
        logger.warning(
            "Free disk on %s is %.2f GB (< 200 GB recommended for full HP run).",
            ctx.data_root,
            free_gb,
        )
    hw = {
        "cpu_logical": nproc,
        "max_workers_resolved": ctx.max_workers,
        "ram_total_gb": ram_gb,
        "gdal_cachemax_mb": ctx.gdal_cachemax_mb,
        "data_root": str(ctx.data_root),
        "disk_total_gb": total_gb,
        "disk_free_gb": free_gb,
    }
    logger.info("Hardware audit: %s", json.dumps(hw))
    return hw


def _load_hp_boundary_and_buffer(ctx, logger) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    dist_path = ctx.resolve_local_asset(ctx.raw["local_assets"]["district_boundaries_geojson"])
    if dist_path is not None and dist_path.exists():
        districts = gpd.read_file(dist_path).to_crs(CRS_WGS84)
        districts["district_name"] = districts["name"].astype(str).str.strip()
        logger.info("Loaded %d official HP district boundaries from %s", len(districts), dist_path)
    else:
        logger.warning("Local district_boundaries.geojson missing; falling back to bbox AOI.")
        districts = bbox_polygon_wgs84(ctx.raw["bboxes"]["full"])
        districts["district_name"] = "Himachal Pradesh"

    hp_union_utm = districts.to_crs(CRS_UTM43N).dissolve().reset_index(drop=True)
    hp_buf_utm = hp_union_utm.copy()
    hp_buf_utm["geometry"] = hp_buf_utm.geometry.buffer(5000.0)
    hp_buf_wgs = hp_buf_utm.to_crs(CRS_WGS84)
    return districts, hp_buf_wgs


def _clean_coordinate_frame(df: pd.DataFrame, lat_col: str, lon_col: str) -> gpd.GeoDataFrame:
    df = df.copy()
    df[lat_col] = pd.to_numeric(df[lat_col], errors="coerce")
    df[lon_col] = pd.to_numeric(df[lon_col], errors="coerce")
    df = df.dropna(subset=[lat_col, lon_col])
    df = df[(df[lat_col].between(29.5, 34.0)) & (df[lon_col].between(75.0, 80.0))]
    geom = [Point(xy) for xy in zip(df[lon_col], df[lat_col])]
    return gpd.GeoDataFrame(df, geometry=geom, crs=CRS_WGS84)


def _ingest_all_landslide_points(ctx, hp_buf_wgs: gpd.GeoDataFrame, lat_col: str, lon_col: str, logger) -> gpd.GeoDataFrame:
    frames: list[gpd.GeoDataFrame] = []

    # 1. External CSV/GeoJSON if provided by user
    ext_csv = Path(os.environ.get("HISTORICAL_LANDSLIDES_PATH") or ctx.raw["paths"]["historical_landslides_csv"])
    if ext_csv.exists():
        logger.info("Reading external landslide dataset: %s", ext_csv)
        if ext_csv.suffix.lower() in (".geojson", ".json", ".parquet", ".gpkg"):
            gdf = gpd.read_parquet(ext_csv) if ext_csv.suffix.lower() == ".parquet" else gpd.read_file(ext_csv)
            gdf = gdf.to_crs(CRS_WGS84)
        else:
            df = pd.read_csv(ext_csv)
            # Detect lat/lon flexibly if user didn't match exact case
            cols_lower = {c.lower(): c for c in df.columns}
            l_lat = cols_lower.get(lat_col.lower()) or cols_lower.get("lat") or cols_lower.get("latitude")
            l_lon = cols_lower.get(lon_col.lower()) or cols_lower.get("lon") or cols_lower.get("lng") or cols_lower.get("longitude")
            if not (l_lat and l_lon):
                raise ValueError(f"Could not locate lat/lon columns in {ext_csv}. Columns={list(df.columns)}")
            gdf = _clean_coordinate_frame(df, l_lat, l_lon)
        gdf["dataset_origin"] = "user_external_input"
        frames.append(gdf)
    else:
        logger.info("External path %s not present; fusing built-in HIMA-LENS inventories.", ext_csv)

    # 2. Local HIMA-LENS 14,190 deduplicated landslide points
    pts_path = ctx.resolve_local_asset(ctx.raw["local_assets"]["landslides_points_geojson"])
    if pts_path and pts_path.exists():
        pts_gdf = gpd.read_file(pts_path).to_crs(CRS_WGS84)
        pts_gdf["dataset_origin"] = "himalens_master_14190"
        logger.info("Loaded %d points from %s", len(pts_gdf), pts_path.name)
        frames.append(pts_gdf)

    # 3. Historical benchmark catastrophes
    hist_path = ctx.resolve_local_asset(ctx.raw["local_assets"]["historical_events_json"])
    if hist_path and hist_path.exists():
        events = json.loads(hist_path.read_text(encoding="utf-8"))
        rows = []
        for ev in events:
            coords = ev.get("coordinates")
            lat_v = lon_v = None
            if isinstance(coords, dict):
                lat_v = coords.get("lat") or coords.get("latitude")
                lon_v = coords.get("lng") or coords.get("lon") or coords.get("longitude")
            elif isinstance(coords, (list, tuple)) and len(coords) == 2:
                lat_v, lon_v = coords[0], coords[1]
            if lat_v is not None and lon_v is not None:
                rows.append({
                    "id": f"HIST_{ev.get('id')}",
                    "district": ev.get("district", "Unknown"),
                    "activity": "Active",
                    "movement_type": ev.get("category", "Catastrophic Slide"),
                    "material_type": "Mixed Rock/Debris",
                    "year": str(ev.get("year_tag", "Historical")),
                    "triggering": "Rainfall / Cloudburst",
                    "lat": float(lat_v),
                    "lon": float(lon_v),
                    "dataset_origin": "historical_benchmarks",
                })
        if rows:
            frames.append(_clean_coordinate_frame(pd.DataFrame(rows), "lat", "lon"))
            logger.info("Loaded %d historical disaster benchmarks", len(rows))

    # 4. Verified non-hidden community reports
    comm_path = ctx.resolve_local_asset(ctx.raw["local_assets"]["community_reports_json"])
    if comm_path and comm_path.exists():
        reports = json.loads(comm_path.read_text(encoding="utf-8"))
        rows = []
        for r in reports:
            if r.get("is_hidden"):
                continue
            if r.get("latitude") is None or r.get("longitude") is None:
                continue
            rows.append({
                "id": str(r.get("id", "")),
                "district": r.get("district", "Unknown"),
                "activity": "Active",
                "movement_type": r.get("movement_type", "Slide"),
                "material_type": "Field Report",
                "year": str(r.get("incident_date", "Recent"))[:4],
                "triggering": "Field Verified",
                "lat": float(r["latitude"]),
                "lon": float(r["longitude"]),
                "dataset_origin": "community_reports",
            })
        if rows:
            frames.append(_clean_coordinate_frame(pd.DataFrame(rows), "lat", "lon"))
            logger.info("Loaded %d non-hidden community field reports", len(rows))

    if not frames:
        raise RuntimeError("No historical landslide datasets found in inputs or repo!")

    combined = pd.concat(frames, ignore_index=True)
    combined_gdf = gpd.GeoDataFrame(combined, geometry="geometry", crs=CRS_WGS84)
    combined_gdf = combined_gdf[combined_gdf.geometry.notnull() & (~combined_gdf.geometry.is_empty)].copy()

    # Clip strictly to HP boundary + 5 km buffer
    clipped = gpd.sjoin(combined_gdf, hp_buf_wgs[["geometry"]], how="inner", predicate="within").drop(columns=["index_right"])

    # Deduplicate near-identical coordinates (~11m tolerance via 4 decimal places + UTM grid 10m)
    utm = clipped.to_crs(CRS_UTM43N)
    clipped["utm_x_10m"] = (utm.geometry.x / 10.0).round().astype("int64")
    clipped["utm_y_10m"] = (utm.geometry.y / 10.0).round().astype("int64")
    before = len(clipped)
    clipped = clipped.drop_duplicates(subset=["utm_x_10m", "utm_y_10m"]).drop(columns=["utm_x_10m", "utm_y_10m"]).reset_index(drop=True)
    clipped["lon"] = clipped.geometry.x
    clipped["lat"] = clipped.geometry.y

    # Standardize key schema columns
    for col, default in [
        ("id", ""),
        ("district", "Unknown"),
        ("activity", "Unknown"),
        ("movement_type", "Slide"),
        ("material_type", "Unknown"),
        ("triggering", "Unknown"),
        ("geology", "Not recorded"),
        ("hydrologic", "Not recorded"),
        ("landuse_la", "Not recorded"),
        ("source", "HIMA-LENS"),
    ]:
        if col not in clipped.columns:
            clipped[col] = default
        else:
            clipped[col] = clipped[col].fillna(default).astype(str)

    logger.info("Fused landslide points: %d before dedup -> %d clean unique points in HP+5km", before, len(clipped))
    return clipped


def _ingest_landslide_polygons(ctx, hp_buf_wgs: gpd.GeoDataFrame, logger) -> gpd.GeoDataFrame:
    frames: list[gpd.GeoDataFrame] = []
    hp_poly = ctx.resolve_local_asset(ctx.raw["local_assets"]["landslide_polygons_hp_geojson"])
    mandi_poly = ctx.resolve_local_asset(ctx.raw["local_assets"]["landslide_polygons_mandi_geojson"])

    if hp_poly and hp_poly.exists():
        g = gpd.read_file(hp_poly).to_crs(CRS_WGS84)
        g["poly_origin"] = "hp_statewide_polygons"
        frames.append(g)
        logger.info("Loaded %d statewide landslide polygons", len(g))

    if mandi_poly and mandi_poly.exists():
        gm = gpd.read_file(mandi_poly).to_crs(CRS_WGS84)
        gm["poly_origin"] = "mandi_fullres_polygons"
        frames.append(gm)
        logger.info("Loaded %d Mandi full-res landslide polygons", len(gm))

    if not frames:
        raise RuntimeError("No landslide polygon files found in static/data/")

    # Prefer full-res Mandi polygons where IDs collide
    polys = pd.concat(frames, ignore_index=True)
    polys = gpd.GeoDataFrame(polys, geometry="geometry", crs=CRS_WGS84)
    polys["geometry"] = polys.geometry.make_valid()
    polys = polys[polys.geometry.notnull() & (~polys.geometry.is_empty)].copy()
    if "id" in polys.columns:
        polys = polys.sort_values("poly_origin").drop_duplicates(subset=["id"], keep="last")

    clipped = gpd.sjoin(polys, hp_buf_wgs[["geometry"]], how="inner", predicate="intersects").drop(columns=["index_right"])
    utm = clipped.to_crs(CRS_UTM43N)
    clipped["area_m2_utm"] = utm.geometry.area.round(2)
    clipped = clipped[clipped["area_m2_utm"] > 10.0].reset_index(drop=True)
    logger.info("Clean landslide polygons inside HP+5km: %d", len(clipped))
    return clipped


def _ingest_bhukosh_and_lpkx(ctx, logger) -> dict:
    info: dict = {"bhukosh_count": 0, "lpkx_extracted": []}
    bhukosh_path = ctx.resolve_local_asset(ctx.raw["local_assets"]["bhukosh_geology_index_json"])
    if bhukosh_path and bhukosh_path.exists():
        records = json.loads(bhukosh_path.read_text(encoding="utf-8"))
        df = pd.DataFrame(records)
        if {"lat", "lng"}.issubset(df.columns):
            gdf = _clean_coordinate_frame(df, "lat", "lng")
            out_bhu = ctx.clean_dir / "hp_bhukosh_geology.parquet"
            gdf.to_parquet(out_bhu, index=False)
            info["bhukosh_count"] = len(gdf)
            logger.info("Saved %d GSI Bhukosh geology records to %s", len(gdf), out_bhu)

    lpkx_dir = ctx.resolve_local_asset(ctx.raw["local_assets"]["lpkx_dir"])
    if lpkx_dir and lpkx_dir.exists():
        unpack_root = ctx.clean_dir / "lpkx_unpacked"
        for lpkx_file in sorted(lpkx_dir.glob("*.lpkx")):
            target = unpack_root / lpkx_file.stem
            try:
                extract_lpkx(lpkx_file, target)
                info["lpkx_extracted"].append(lpkx_file.name)
            except Exception as exc:
                logger.warning("Could not unpack %s: %s", lpkx_file.name, exc)
        logger.info("Extracted .lpkx archives: %s", info["lpkx_extracted"])

    # Stage repo standards PDFs into DDMP RAG input folder if empty
    ddmp_dir = ctx.inputs_dir / "ddmp_pdfs"
    ddmp_dir.mkdir(parents=True, exist_ok=True)
    if not any(ddmp_dir.glob("*.pdf")):
        for pdf_name in ctx.raw["local_assets"].get("standards_pdfs", []):
            src_pdf = ctx.resolve_local_asset(pdf_name)
            if src_pdf and src_pdf.exists():
                shutil.copy2(src_pdf, ddmp_dir / src_pdf.name)
                logger.info("Copied reference standard PDF into RAG folder: %s", src_pdf.name)
    return info


def run_stage0(mode: str, lat_col: str = "latitude", lon_col: str = "longitude", force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage0_prep", ctx.logs_dir)

    out_pts = ctx.clean_dir / "hp_landslides_clean.parquet"
    out_polys = ctx.clean_dir / "hp_landslide_polygons_clean.parquet"
    out_districts = ctx.clean_dir / "hp_districts.parquet"
    out_schema = ctx.clean_dir / "stage0_hardware_schema.json"

    if not force and is_task_done(ctx.checkpoints_dir, "stage0_clean", [out_pts, out_polys, out_districts, out_schema]):
        logger.info("Stage 0 checkpoint already complete; reusing cached clean datasets.")
        return json.loads(out_schema.read_text(encoding="utf-8"))

    hw = _check_hardware(ctx, logger)
    districts, hp_buf_wgs = _load_hp_boundary_and_buffer(ctx, logger)
    districts.to_parquet(out_districts, index=False)

    pts_clean = _ingest_all_landslide_points(ctx, hp_buf_wgs, lat_col, lon_col, logger)
    pts_clean.to_parquet(out_pts, index=False)

    polys_clean = _ingest_landslide_polygons(ctx, hp_buf_wgs, logger)
    polys_clean.to_parquet(out_polys, index=False)

    extra_info = _ingest_bhukosh_and_lpkx(ctx, logger)

    summary = {
        "hardware": hw,
        "points_count": len(pts_clean),
        "points_columns": list(pts_clean.columns),
        "points_by_origin": pts_clean["dataset_origin"].value_counts().to_dict(),
        "polygons_count": len(polys_clean),
        "polygons_columns": list(polys_clean.columns),
        "districts_count": len(districts),
        **extra_info,
    }
    out_schema.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    mark_task_done(
        ctx.checkpoints_dir,
        "stage0_clean",
        mode=mode,
        outputs={
            "points": str(out_pts),
            "polygons": str(out_polys),
            "districts": str(out_districts),
            "schema": str(out_schema),
        },
        metrics=summary,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 0: Hardware & Multi-Source Input Verification")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--lat-col", default="latitude")
    parser.add_argument("--lon-col", default="longitude")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    summary = run_stage0(args.mode, lat_col=args.lat_col, lon_col=args.lon_col, force=args.force)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
