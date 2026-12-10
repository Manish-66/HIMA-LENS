from __future__ import annotations

import logging

import geopandas as gpd
import igraph as ig
import numpy as np
from shapely.geometry import MultiPoint

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84
from src.stage4_routing.graph_builder import build_routable_graph

logger = logging.getLogger("himalens.stage4.isochrones")


def run(ctx: PipelineContext, bundle: dict | None = None, force: bool = False) -> dict:
    out_iso = ctx.mode_export_dir / "hp_hospital_isochrones.geojson"
    if not force and is_task_done(ctx.checkpoints_dir, "stage4_isochrones", [out_iso]):
        logger.info("Skipping stage4_isochrones (checkpoint valid).")
        return {"status": "cached"}

    if bundle is None:
        bundle = build_routable_graph(ctx)

    g: ig.Graph = bundle["graph"]
    node_coords: np.ndarray = bundle["node_coords"]
    hubs: gpd.GeoDataFrame = bundle["hubs"]

    if hubs.empty:
        empty = gpd.GeoDataFrame({"minutes": [], "hubs_count": []}, geometry=[], crs=CRS_WGS84)
        empty.to_file(out_iso, driver="GeoJSON")
        mark_task_done(ctx.checkpoints_dir, "stage4_isochrones", ctx.mode, {"isochrones": str(out_iso)}, {"polygons": 0})
        return {"polygons": 0}

    hub_nodes = sorted(set(hubs["graph_node"].astype(int).tolist()))
    dist_mat = np.asarray(g.distances(source=hub_nodes, weights="weight"), dtype="float64")
    min_minutes = np.min(dist_mat, axis=0)

    buckets = sorted([int(m) for m in ctx.raw["routing"]["isochrone_minutes"]])
    rows = []
    for cutoff in buckets:
        reach_idx = np.where(min_minutes <= float(cutoff))[0]
        if len(reach_idx) < 3:
            continue
        pts = MultiPoint(node_coords[reach_idx])
        # Buffered road-vertex hull gives realistic mountain valley corridor coverage (1.2 km lateral buffer)
        geom_utm = pts.buffer(1200.0).simplify(150.0, preserve_topology=True)
        rows.append({
            "minutes": cutoff,
            "reachable_nodes": int(len(reach_idx)),
            "hubs_count": len(hub_nodes),
            "geometry": geom_utm,
        })

    iso_gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=CRS_UTM43N).to_crs(CRS_WGS84) if rows else gpd.GeoDataFrame(
        {"minutes": [], "reachable_nodes": [], "hubs_count": []}, geometry=[], crs=CRS_WGS84
    )
    iso_gdf.to_file(out_iso, driver="GeoJSON")

    metrics = {"isochrone_bands": len(iso_gdf), "hubs_count": len(hub_nodes)}
    mark_task_done(ctx.checkpoints_dir, "stage4_isochrones", ctx.mode, {"isochrones": str(out_iso)}, metrics)
    return metrics
