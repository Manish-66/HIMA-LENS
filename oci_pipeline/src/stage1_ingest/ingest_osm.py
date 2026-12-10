from __future__ import annotations

import logging
import urllib.request
from pathlib import Path

import geopandas as gpd
import pandas as pd
from pyrosm import OSM

from src.common.checkpoint import is_task_done, mark_task_done, retry_with_backoff
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84, run_cmd

logger = logging.getLogger("himalens.stage1.osm")


@retry_with_backoff(max_attempts=3, base_delay_s=5.0)
def _download_pbf(url: str, dst: Path) -> None:
    if dst.exists() and dst.stat().st_size > 10_000_000:
        return
    logger.info("Downloading Geofabrik PBF (%s) -> %s", url, dst)
    run_cmd(["aria2c", "-x8", "-s8", "-k1M", "--allow-overwrite=true", "-d", str(dst.parent), "-o", dst.name, url])


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    out_roads = s1 / "hp_roads.parquet"
    out_rivers = s1 / "hp_rivers.parquet"
    out_settlements = s1 / "hp_settlements.parquet"
    out_hospitals = s1 / "hp_hospitals.parquet"

    if not force and is_task_done(ctx.checkpoints_dir, "stage1_osm", [out_roads, out_rivers, out_settlements, out_hospitals]):
        logger.info("Skipping stage1_osm (checkpoint valid).")
        return {"status": "cached"}

    pbf_url = ctx.raw["data_sources"]["geofabrik_pbf_url"]
    pbf_raw = ctx.raw_dir / "northern-zone-latest.osm.pbf"
    _download_pbf(pbf_url, pbf_raw)

    utm_buf = gpd.read_parquet(s1 / "aoi_buffered_utm.parquet")
    minx, miny, maxx, maxy = utm_buf.to_crs(CRS_WGS84).total_bounds
    bbox_str = f"{minx:.5f},{miny:.5f},{maxx:.5f},{maxy:.5f}"

    aoi_pbf = s1 / f"aoi_{ctx.mode}.osm.pbf"
    run_cmd(["osmium", "extract", "-b", bbox_str, "--overwrite", "-o", str(aoi_pbf), str(pbf_raw)])

    osm = OSM(str(aoi_pbf))

    # 1. Roads (driving + service) preserving ref tags (NH3, NH5, NH154, NH305, NH505, NH707)
    roads = osm.get_network(network_type="driving")
    if roads is None or roads.empty:
        raise RuntimeError("OSM road network extraction returned 0 rows!")
    keep_cols = [c for c in ["id", "name", "ref", "highway", "surface", "lanes", "maxspeed", "oneway", "length", "geometry"] if c in roads.columns]
    roads = roads[keep_cols].to_crs(CRS_WGS84).copy()
    roads["source_layer"] = "osm"

    # Merge additional local Mandi rural roads if in Mandi or full HP
    mandi_roads_path = ctx.resolve_local_asset(ctx.raw["local_assets"]["mandi_roads_geojson"])
    if mandi_roads_path and mandi_roads_path.exists():
        mr = gpd.read_file(mandi_roads_path).to_crs(CRS_WGS84)
        mr = gpd.clip(mr, gpd.read_parquet(s1 / "aoi_buffered_utm.parquet").to_crs(CRS_WGS84))
        if not mr.empty:
            mr_norm = gpd.GeoDataFrame({
                "id": mr.get("id", "").astype(str),
                "name": mr.get("name", "Mandi Rural Road").astype(str),
                "ref": "",
                "highway": mr.get("category", "unclassified").astype(str),
                "source_layer": "himalens_mandi_roads",
                "geometry": mr.geometry,
            }, crs=CRS_WGS84)
            roads = gpd.GeoDataFrame(pd.concat([roads, mr_norm], ignore_index=True), geometry="geometry", crs=CRS_WGS84)
            logger.info("Merged %d local Mandi road geometries into road layer.", len(mr_norm))

    for col in roads.columns:
        if col == "geometry":
            continue
        if col == "length":
            roads[col] = pd.to_numeric(roads[col], errors="coerce").fillna(0.0).astype("float64")
        else:
            roads[col] = roads[col].fillna("").astype(str)

    roads.to_parquet(out_roads, index=False)

    # 2. Waterways / Rivers
    rivers = osm.get_data_by_custom_criteria(
        custom_filter={"waterway": ["river", "stream", "canal", "drain"]},
        filter_type="keep",
        keep_nodes=False,
        keep_ways=True,
        keep_relations=True,
    )
    if rivers is None or rivers.empty:
        rivers = gpd.GeoDataFrame({"name": [], "waterway": []}, geometry=[], crs=CRS_WGS84)
    else:
        rivers = rivers[[c for c in ["id", "name", "waterway", "geometry"] if c in rivers.columns]].to_crs(CRS_WGS84).copy()
        for col in rivers.columns:
            if col != "geometry":
                rivers[col] = rivers[col].fillna("").astype(str)
    rivers.to_parquet(out_rivers, index=False)

    # 3. Settlements
    settlements = osm.get_data_by_custom_criteria(
        custom_filter={"place": ["city", "town", "village", "hamlet"]},
        filter_type="keep",
        keep_nodes=True,
        keep_ways=False,
        keep_relations=False,
    )
    if settlements is None or settlements.empty:
        settlements = gpd.GeoDataFrame({"name": [], "place": []}, geometry=[], crs=CRS_WGS84)
    else:
        settlements = settlements[[c for c in ["id", "name", "place", "population", "geometry"] if c in settlements.columns]].to_crs(CRS_WGS84).copy()
        for col in settlements.columns:
            if col != "geometry":
                settlements[col] = settlements[col].fillna("").astype(str)
    settlements.to_parquet(out_settlements, index=False)

    # 4. Hospitals & Health Centers
    hospitals = osm.get_data_by_custom_criteria(
        custom_filter={"amenity": ["hospital", "clinic"], "healthcare": ["hospital", "clinic"]},
        filter_type="keep",
        keep_nodes=True,
        keep_ways=True,
        keep_relations=False,
    )
    if hospitals is None or hospitals.empty:
        hospitals = gpd.GeoDataFrame({"name": [], "amenity": []}, geometry=[], crs=CRS_WGS84)
    else:
        hospitals = hospitals.to_crs(CRS_UTM43N).copy()
        hospitals["geometry"] = hospitals.geometry.centroid
        hospitals = hospitals[[c for c in ["id", "name", "amenity", "geometry"] if c in hospitals.columns]].to_crs(CRS_WGS84).copy()
        for col in hospitals.columns:
            if col != "geometry":
                hospitals[col] = hospitals[col].fillna("").astype(str)
    hospitals.to_parquet(out_hospitals, index=False)

    metrics = {
        "roads": len(roads),
        "rivers": len(rivers),
        "settlements": len(settlements),
        "hospitals": len(hospitals),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_osm",
        ctx.mode,
        {
            "roads": str(out_roads),
            "rivers": str(out_rivers),
            "settlements": str(out_settlements),
            "hospitals": str(out_hospitals),
        },
        metrics,
    )
    return metrics
