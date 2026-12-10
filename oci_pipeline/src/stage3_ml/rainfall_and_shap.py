from __future__ import annotations

import json
import logging
from pathlib import Path

import geopandas as gpd
import joblib
import numpy as np
import pandas as pd
import xgboost as xgb

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext

logger = logging.getLogger("himalens.stage3.shap_matrix")


def _compute_native_treeshap_drivers(
    bundle: dict,
    X: np.ndarray,
    cols: list[str],
    n_threads: int,
) -> list[str]:
    """
    Compute exact TreeSHAP values via XGBoost / LightGBM native multi-threaded C++
    engines (pred_contribs=True / pred_contrib=True), avoiding Linux fork()+OpenMP deadlocks.
    """
    winner = bundle["winner"]
    model = bundle["xgb_model"] if winner == "XGBoost" else bundle["lgb_model"]

    batch_size = 50000
    top_drivers: list[str] = []

    if winner == "XGBoost":
        booster = model.get_booster()
        booster.set_param({"nthread": n_threads})
        for i in range(0, len(X), batch_size):
            X_blk = X[i : i + batch_size]
            contribs = booster.predict(xgb.DMatrix(X_blk, feature_names=cols), pred_contribs=True)[:, :-1]
            top_idx_mat = np.argsort(-np.abs(contribs), axis=1)[:, :3]
            for r in range(len(X_blk)):
                idxs = top_idx_mat[r]
                top_drivers.append(json.dumps([
                    {
                        "feature": cols[j],
                        "value": round(float(X_blk[r, j]), 3),
                        "impact": round(float(contribs[r, j]), 4),
                    }
                    for j in idxs
                ]))
    else:
        for i in range(0, len(X), batch_size):
            X_blk = X[i : i + batch_size]
            contribs = np.asarray(model.predict(X_blk, pred_contrib=True), dtype="float32")[:, :-1]
            top_idx_mat = np.argsort(-np.abs(contribs), axis=1)[:, :3]
            for r in range(len(X_blk)):
                idxs = top_idx_mat[r]
                top_drivers.append(json.dumps([
                    {
                        "feature": cols[j],
                        "value": round(float(X_blk[r, j]), 3),
                        "impact": round(float(contribs[r, j]), 4),
                    }
                    for j in idxs
                ]))
    return top_drivers


def _compute_rainfall_risk(p_base: np.ndarray, qcrit: np.ndarray, slope_p90: np.ndarray, rain_mm: float) -> np.ndarray:
    """
    Couples calibrated static ML susceptibility with physical SHALSTAB threshold q_crit:
    - If 24h rain >= q_crit on sloped terrain (slope_p90 >= 8 deg), hydrological destabilization lifts probability.
    - Flat floodplains (slope_p90 < 6 deg or q_crit >= 450) remain damped against spurious slide triggers.
    """
    if rain_mm <= 0.0:
        return np.clip(p_base, 0.0, 1.0).astype("float32")

    q_safe = np.maximum(qcrit, 5.0)
    excess_ratio = np.clip((rain_mm - q_safe) / np.maximum(q_safe, 25.0), -1.0, 3.0)
    slope_gate = np.clip((slope_p90 - 6.0) / 14.0, 0.0, 1.0)
    rain_norm = np.clip(rain_mm / 200.0, 0.0, 1.0)

    # Smooth physical boost in logit/probability space
    surge = slope_gate * (0.14 * rain_norm + 0.24 * (1.0 / (1.0 + np.exp(-2.5 * excess_ratio))))
    p_dyn = 1.0 - (1.0 - np.clip(p_base, 0.0, 0.995)) * np.exp(-surge * 1.45)
    return np.clip(p_dyn, 0.0, 1.0).astype("float32")


def _assign_risk_tier(score: np.ndarray, cfg: dict) -> list[str]:
    low_m = float(cfg["low_max"])
    mod_m = float(cfg["moderate_max"])
    high_m = float(cfg["high_max"])
    tiers = []
    for s in score:
        if s < low_m:
            tiers.append("LOW")
        elif s < mod_m:
            tiers.append("MODERATE")
        elif s < high_m:
            tiers.append("HIGH")
        else:
            tiers.append("CRITICAL")
    return tiers


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s3 = ctx.stage_dir("stage3")
    features_pq = s3 / "hp_h3_res9_features.parquet"
    bundle_path = s3 / "hp_model_bundle.joblib"
    out_scored = ctx.mode_export_dir / "hp_h3_res9_scored.parquet"

    if not force and is_task_done(ctx.checkpoints_dir, "stage3_rainfall_shap", [out_scored]):
        logger.info("Skipping stage3_rainfall_shap (checkpoint valid).")
        return {"status": "cached"}

    gdf = gpd.read_parquet(features_pq)
    bundle = joblib.load(bundle_path)
    cols = bundle["feature_cols"]
    model = bundle["xgb_model"] if bundle["winner"] == "XGBoost" else bundle["lgb_model"]
    calibrator = bundle["calibrator"]

    X = gdf[cols].to_numpy(dtype="float32")
    raw_prob = model.predict_proba(X)[:, 1]
    p_base = calibrator.predict(raw_prob).astype("float32")

    qcrit = gdf["qcrit_min"].to_numpy(dtype="float32")
    slope_p90 = gdf["slope_p90"].to_numpy(dtype="float32")
    scenarios = [int(v) for v in ctx.raw["ml"]["rainfall_scenarios_mm"]]

    for mm in scenarios:
        gdf[f"risk_rain_{mm}mm"] = _compute_rainfall_risk(p_base, qcrit, slope_p90, float(mm))

    gdf["risk_tier"] = _assign_risk_tier(gdf["risk_rain_120mm"].to_numpy(), ctx.raw["ml"]["risk_tiers"])

    logger.info("Running native C++ multi-threaded TreeSHAP across %d H3 Res 9 hexagons (%d threads)...", len(X), ctx.max_workers)
    top_drivers = _compute_native_treeshap_drivers(bundle, X, cols, ctx.max_workers)

    gdf["top_drivers_json"] = top_drivers
    gdf.to_parquet(out_scored, index=False)

    tier_counts = pd.Series(gdf["risk_tier"]).value_counts().to_dict()
    metrics = {
        "scored_cells": len(gdf),
        "tier_counts_120mm": tier_counts,
        "output_mb": round(out_scored.stat().st_size / (1024 ** 2), 2),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage3_rainfall_shap",
        ctx.mode,
        {"scored_parquet": str(out_scored)},
        metrics,
    )
    return metrics
