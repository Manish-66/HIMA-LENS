from __future__ import annotations

import logging
import multiprocessing
from concurrent.futures import ProcessPoolExecutor

import geopandas as gpd
import igraph as ig
import numpy as np

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84
from src.stage4_routing.graph_builder import build_routable_graph

logger = logging.getLogger("himalens.stage4.criticality")

_G_BASE: ig.Graph | None = None
_G_SETTLE_NODES: list[int] = []
_G_SETTLE_WEIGHTS: np.ndarray | None = None
_G_HUB_NODES: list[int] = []
_G_BASELINE_MIN: np.ndarray | None = None


def _init_worker(
    edges_list,
    weights,
    n_verts: int,
    settle_nodes: list[int],
    settle_weights: np.ndarray,
    hub_nodes: list[int],
    baseline_min: np.ndarray,
):
    global _G_BASE, _G_SETTLE_NODES, _G_SETTLE_WEIGHTS, _G_HUB_NODES, _G_BASELINE_MIN
    g = ig.Graph(n=n_verts, edges=edges_list, directed=False)
    g.es["weight"] = weights
    _G_BASE = g
    _G_SETTLE_NODES = settle_nodes
    _G_SETTLE_WEIGHTS = settle_weights
    _G_HUB_NODES = hub_nodes
    _G_BASELINE_MIN = baseline_min


def _eval_edge_cut(task: tuple[int, list[int], float, int, int]) -> dict:
    corridor_id, edge_indices, max_risk, u_ref, v_ref = task
    g_mod = _G_BASE.copy()
    g_mod.delete_edges(edge_indices)

    # Compute shortest distance from all hub nodes to every unique settlement vertex without these edges
    if _G_HUB_NODES and _G_SETTLE_NODES:
        mat = g_mod.distances(source=_G_HUB_NODES, target=_G_SETTLE_NODES, weights="weight")
        min_post = np.min(np.asarray(mat, dtype="float64"), axis=0)
        cut_mask = np.isinf(min_post) & np.isfinite(_G_BASELINE_MIN)
        isolated = int(np.sum(_G_SETTLE_WEIGHTS[cut_mask]))
    else:
        isolated = 0

    # Detour penalty across the cut endpoints (u_ref -> v_ref)
    d_base = _G_BASE.distances(source=[u_ref], target=[v_ref], weights="weight")[0][0]
    d_cut = g_mod.distances(source=[u_ref], target=[v_ref], weights="weight")[0][0]
    if np.isinf(d_cut):
        detour_min = 240.0  # Total corridor severance penalty (minutes equivalent)
    else:
        detour_min = float(max(0.0, d_cut - d_base))

    iso_factor = min(1.0, isolated / 25.0)
    detour_factor = min(1.0, detour_min / 180.0)
    crit_score = float(np.clip(max_risk * (0.45 + 0.35 * iso_factor + 0.20 * detour_factor), 0.0, 1.0))

    return {
        "corridor_id": corridor_id,
        "isolated_settlements": isolated,
        "detour_penalty_min": round(detour_min, 1),
        "criticality_score": round(crit_score, 4),
    }


def run(ctx: PipelineContext, bundle: dict | None = None, force: bool = False) -> dict:
    out_geo = ctx.mode_export_dir / "hp_highway_criticality.geojson"
    if not force and is_task_done(ctx.checkpoints_dir, "stage4_criticality", [out_geo]):
        logger.info("Skipping stage4_criticality (checkpoint valid).")
        return {"status": "cached"}

    if bundle is None:
        bundle = build_routable_graph(ctx)

    g: ig.Graph = bundle["graph"]
    edges_gdf: gpd.GeoDataFrame = bundle["edges_gdf"]
    settlements: gpd.GeoDataFrame = bundle["settlements"]
    hubs: gpd.GeoDataFrame = bundle["hubs"]

    scored_h3 = gpd.read_parquet(ctx.mode_export_dir / "hp_h3_res9_scored.parquet").to_crs(CRS_UTM43N)
    thresh = float(ctx.raw["routing"]["high_risk_threshold_120mm"])
    high_cells = scored_h3[scored_h3["risk_rain_120mm"] >= thresh][["h3_id", "risk_rain_120mm", "risk_tier", "geometry"]].copy()

    # Map road edges intersecting high-risk cells
    joined = gpd.sjoin(edges_gdf, high_cells, how="inner", predicate="intersects")
    if joined.empty:
        # Take top 10% riskiest road-adjacent cells if strict threshold is sparse in test mode
        fallback_cells = scored_h3.sort_values("risk_rain_120mm", ascending=False).head(max(50, len(scored_h3) // 15))
        joined = gpd.sjoin(edges_gdf, fallback_cells[["h3_id", "risk_rain_120mm", "risk_tier", "geometry"]], how="inner", predicate="intersects")

    agg_edges = (
        joined.groupby("edge_idx")
        .agg({"risk_rain_120mm": "max"})
        .reset_index()
    )
    cand_edges = edges_gdf.merge(agg_edges, on="edge_idx", how="inner")

    # Prioritize National Highways & Primary/Secondary corridors, keep manageable sweep size
    priority_mask = (cand_edges["nh_tag"] != "") | cand_edges["highway"].isin(["trunk", "primary", "secondary", "tertiary"])
    sweep_df = cand_edges[priority_mask].copy()
    if len(sweep_df) < 15:
        sweep_df = cand_edges.copy()
    sweep_df = sweep_df.sort_values("risk_rain_120mm", ascending=False).head(300 if ctx.mode == "test" else 1500).reset_index(drop=True)

    if not settlements.empty:
        counts = settlements["graph_node"].astype(int).value_counts().sort_index()
        settle_nodes = counts.index.tolist()
        settle_weights = counts.to_numpy(dtype="int64")
    else:
        settle_nodes = []
        settle_weights = np.array([], dtype="int64")
    hub_nodes = sorted(set(hubs["graph_node"].astype(int).tolist())) if not hubs.empty else []

    if hub_nodes and settle_nodes:
        base_mat = g.distances(source=hub_nodes, target=settle_nodes, weights="weight")
        baseline_min = np.min(np.asarray(base_mat, dtype="float64"), axis=0)
    else:
        baseline_min = np.array([], dtype="float64")

    tasks = [
        (int(i), [int(row["edge_idx"])], float(row["risk_rain_120mm"]), int(row["u"]), int(row["v"]))
        for i, row in sweep_df.iterrows()
    ]

    edges_tuples = [e.tuple for e in g.es]
    weights = list(g.es["weight"])

    logger.info("Running parallel edge-removal criticality sweep across %d highway corridors...", len(tasks))
    results = []
    if len(tasks) <= 20 or ctx.max_workers <= 1:
        _init_worker(edges_tuples, weights, g.vcount(), settle_nodes, settle_weights, hub_nodes, baseline_min)
        for t in tasks:
            results.append(_eval_edge_cut(t))
    else:
        with ProcessPoolExecutor(
            max_workers=min(ctx.max_workers, 24),
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_worker,
            initargs=(edges_tuples, weights, g.vcount(), settle_nodes, settle_weights, hub_nodes, baseline_min),
        ) as pool:
            for r in pool.map(_eval_edge_cut, tasks, chunksize=8):
                results.append(r)

    res_df = sweep_df.copy()
    res_df["isolated_settlements"] = [r["isolated_settlements"] for r in results]
    res_df["detour_penalty_min"] = [r["detour_penalty_min"] for r in results]
    res_df["criticality_score"] = [r["criticality_score"] for r in results]
    res_df = res_df.sort_values("criticality_score", ascending=False).reset_index(drop=True)

    out_gdf = res_df[[
        "road_id", "name", "ref", "nh_tag", "highway", "length_m",
        "risk_rain_120mm", "isolated_settlements", "detour_penalty_min", "criticality_score", "geometry"
    ]].to_crs(CRS_WGS84)
    out_gdf.to_file(out_geo, driver="GeoJSON")

    metrics = {
        "corridors_analyzed": len(out_gdf),
        "nh_corridors": int((out_gdf["nh_tag"] != "").sum()),
        "max_isolated_settlements": int(out_gdf["isolated_settlements"].max()) if len(out_gdf) else 0,
        "max_criticality_score": float(out_gdf["criticality_score"].max()) if len(out_gdf) else 0.0,
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage4_criticality",
        ctx.mode,
        {"highway_criticality": str(out_geo)},
        metrics,
    )
    return metrics
