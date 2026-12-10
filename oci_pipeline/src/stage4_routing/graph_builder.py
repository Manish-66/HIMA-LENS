from __future__ import annotations

import logging
import re
from pathlib import Path

import geopandas as gpd
import igraph as ig
import numpy as np
import pandas as pd
import rasterio
from scipy.spatial import cKDTree
from shapely.geometry import LineString

from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84

logger = logging.getLogger("himalens.stage4.graph")

SPEED_KMPH = {
    "motorway": 55.0,
    "trunk": 45.0,
    "trunk_link": 35.0,
    "primary": 40.0,
    "primary_link": 30.0,
    "secondary": 34.0,
    "tertiary": 26.0,
    "unclassified": 20.0,
    "residential": 18.0,
    "service": 14.0,
    "track": 10.0,
}

NH_REGEX = re.compile(r"\bNH[\s\-]?(3|5|154|305|505|707|\d+)\b", re.IGNORECASE)


def _sample_raster_points(src: rasterio.DatasetReader, xs: np.ndarray, ys: np.ndarray, default: float = 0.0) -> np.ndarray:
    vals = np.array([v[0] for v in src.sample(zip(xs, ys))], dtype="float32")
    nd = src.nodata
    bad = np.isnan(vals) | ((vals == nd) if nd is not None else False)
    vals[bad] = default
    return vals


def build_routable_graph(ctx: PipelineContext) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")

    roads = gpd.read_parquet(s1 / "hp_roads.parquet").to_crs(CRS_UTM43N)
    roads = roads[roads.geometry.notnull() & (~roads.geometry.is_empty)].copy()
    roads = roads.explode(index_parts=False).reset_index(drop=True)
    roads = roads[roads.geometry.geom_type == "LineString"].reset_index(drop=True)

    # Extract endpoints snapped to 5m spatial tolerance so near-meeting segments connect cleanly
    def snap(pt):
        return (round(pt[0] / 5.0) * 5, round(pt[1] / 5.0) * 5)

    start_pts = [snap(g.coords[0]) for g in roads.geometry]
    end_pts = [snap(g.coords[-1]) for g in roads.geometry]
    mids = roads.geometry.interpolate(0.5, normalized=True)

    with rasterio.open(s2 / "slope_deg.tif") as src_slp:
        slopes = _sample_raster_points(src_slp, mids.x.to_numpy(), mids.y.to_numpy(), default=10.0)

    unique_nodes = {}
    node_coords = []
    edges = []
    edge_meta = []

    def get_nid(xy):
        nid = unique_nodes.get(xy)
        if nid is None:
            nid = len(node_coords)
            unique_nodes[xy] = nid
            node_coords.append(xy)
        return nid

    for idx, row in roads.iterrows():
        u = get_nid(start_pts[idx])
        v = get_nid(end_pts[idx])
        if u == v:
            continue
        length_m = float(row.geometry.length)
        if length_m < 1.0:
            continue

        hw = str(row.get("highway") or "unclassified").lower()
        base_kmph = SPEED_KMPH.get(hw, 20.0)
        # Mountain grade penalty: steeper hill slopes reduce average travel speed
        slp_deg = float(np.clip(slopes[idx], 0.0, 65.0))
        grade_factor = 1.0 + 0.025 * max(0.0, slp_deg - 5.0)
        eff_kmph = max(6.0, base_kmph / grade_factor)
        travel_min = (length_m / 1000.0) / eff_kmph * 60.0

        ref_str = str(row.get("ref") or "")
        name_str = str(row.get("name") or "")
        nh_match = NH_REGEX.search(ref_str) or NH_REGEX.search(name_str)
        nh_tag = f"NH-{nh_match.group(1)}" if nh_match else ""

        edges.append((u, v))
        edge_meta.append({
            "edge_idx": len(edges) - 1,
            "u": u,
            "v": v,
            "road_id": str(row.get("id") or idx),
            "name": name_str or hw.title(),
            "ref": ref_str,
            "nh_tag": nh_tag,
            "highway": hw,
            "length_m": round(length_m, 1),
            "travel_min": round(travel_min, 4),
            "geometry": row.geometry,
        })

    g = ig.Graph(n=len(node_coords), edges=edges, directed=False)
    g.es["weight"] = [m["travel_min"] for m in edge_meta]

    node_arr = np.array(node_coords, dtype="float64")
    node_tree = cKDTree(node_arr)

    # Map settlements & hospitals to nearest road graph vertices
    settlements = gpd.read_parquet(s1 / "hp_settlements.parquet").to_crs(CRS_UTM43N)
    if not settlements.empty:
        s_coords = np.column_stack([settlements.geometry.x, settlements.geometry.y])
        dists, s_nodes = node_tree.query(s_coords)
        settlements["graph_node"] = s_nodes
        settlements["snap_dist_m"] = dists
        settlements = settlements[settlements["snap_dist_m"] <= 5000.0].reset_index(drop=True)

    # Combine configured regional tertiary hubs + OSM hospitals inside AOI
    aoi_wgs = gpd.read_parquet(s1 / "aoi_boundary_wgs84.parquet").to_crs(CRS_WGS84)
    hub_rows = [
        {"name": h["name"], "lat": h["lat"], "lon": h["lon"]}
        for h in ctx.raw["routing"]["hub_cities"]
    ]
    hubs_gdf = gpd.GeoDataFrame(
        hub_rows,
        geometry=gpd.points_from_xy([h["lon"] for h in hub_rows], [h["lat"] for h in hub_rows]),
        crs=CRS_WGS84,
    )
    hubs_in_aoi = gpd.sjoin(hubs_gdf, aoi_wgs[["geometry"]], how="inner", predicate="within").drop(columns=["index_right"])
    osm_hosp = gpd.read_parquet(s1 / "hp_hospitals.parquet").to_crs(CRS_WGS84)
    if hubs_in_aoi.empty and not osm_hosp.empty:
        hubs_in_aoi = osm_hosp[["name", "geometry"]].head(12)
    elif not osm_hosp.empty:
        hubs_in_aoi = gpd.GeoDataFrame(
            pd.concat([hubs_in_aoi[["name", "geometry"]], osm_hosp[["name", "geometry"]].head(15)], ignore_index=True),
            geometry="geometry",
            crs=CRS_WGS84,
        )

    hubs_utm = hubs_in_aoi.to_crs(CRS_UTM43N)
    if not hubs_utm.empty:
        h_coords = np.column_stack([hubs_utm.geometry.x, hubs_utm.geometry.y])
        _, h_nodes = node_tree.query(h_coords)
        hubs_utm["graph_node"] = h_nodes

    edges_gdf = gpd.GeoDataFrame(edge_meta, geometry="geometry", crs=CRS_UTM43N)
    logger.info("Built routable graph: %d nodes, %d edges, %d settlements, %d hospital hubs", g.vcount(), g.ecount(), len(settlements), len(hubs_utm))

    return {
        "graph": g,
        "node_coords": node_arr,
        "edges_gdf": edges_gdf,
        "settlements": settlements,
        "hubs": hubs_utm,
    }
