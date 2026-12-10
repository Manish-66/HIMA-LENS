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


def _compute_native_treeshap(bundle: dict, X: np.ndarray, n_threads: int) -> np.ndarray:
    """
    Use native C++ multithreaded TreeSHAP directly inside XGBoost / LightGBM.
    Avoids Linux fork() + OpenMP deadlocks while remaining 100% exact TreeSHAP.
    """
    winner = bundle["winner"]
    if winner == "XGBoost":
        booster = bundle["xgb_model"].get_booster()
        booster.set_param({"nthread": n_threads})
        # pred_contribs returns (N, F + 1) with bias in last column
        contribs = booster.predict(xgb.DMatrix(X), pred_contribs=True)
        return np.asarray(contribs[:, :-1], dtype="float32")
    else:
        lgb_model = bundle["lgb_model"]
        lgb_model.set_params(n_jobs=n_threads)
        contribs = np.asarray(lgb_model.predict(X, pred_contrib=True), dtype="float32")
        return contribs[:, :-1]


def _format_top3_drivers(X_chunk: np.ndarray, shap_chunk: np.ndarray, cols: list[str]) -> list[str]:
    top3_idx = np.argsort(-np.abs(shap_chunk), axis=1)[:, :3]
    out: list[str] = []
    for row_i in range(len(X_chunk)):
        idxs = top3_idx[row_i]
        drivers = [
            {
                "feature": cols[int(j)],
                "value": round(float(X_chunk[row_i, int(j)]), 3),
                "impact": round(float(shap_chunk[row_i, int(j)]), 4),
            }
            for j in idxs
        ]
        out.append(json.dumps(drivers))
    return out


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

    logger.info("Computing native multithreaded C++ TreeSHAP across %d H3 Res 9 hexagons (%d threads)...", len(X), ctx.max_workers)
    chunk_size = 50000
    top_drivers: list[str] = []
    for i in range(0, len(X), chunk_size):
        X_ch = X[i : i + chunk_size]
        shap_ch = _compute_native_treeshap(bundle, X_ch, ctx.max_workers)
        top_drivers.extend(_format_top3_drivers(X_ch, shap_ch, cols))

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
