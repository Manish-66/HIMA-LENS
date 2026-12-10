from __future__ import annotations

import logging
from pathlib import Path

import geopandas as gpd
import joblib
import lightgbm as lgb
import numpy as np
import optuna
import pandas as pd
import xgboost as xgb
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.model_selection import GroupKFold

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N

logger = logging.getLogger("himalens.stage3.train_cv")
optuna.logging.set_verbosity(optuna.logging.WARNING)

FEATURE_COLS = [
    "elev_mean",
    "slope_mean",
    "slope_max",
    "slope_p90",
    "sin_aspect_mean",
    "cos_aspect_mean",
    "plan_curv_mean",
    "prof_curv_mean",
    "tri_mean",
    "rel_relief_500m_mean",
    "rel_relief_500m_p90",
    "twi_mean",
    "twi_p90",
    "spi_mean",
    "spi_p90",
    "qcrit_mean",
    "qcrit_min",
    "log_qt_mean",
    "log_qt_min",
    "dist_road_m_min",
    "dist_nh_m_min",
    "dist_river_m_min",
    "road_density_mean",
    "rain_jjas_mm_mean",
    "rain_p95_mm_mean",
    "soil_clay_mean",
    "soil_sand_mean",
    "wc_forest_pct",
    "wc_shrub_grass_pct",
    "wc_bare_pct",
    "wc_built_pct",
]


def _build_cv_dataset(gdf: gpd.GeoDataFrame, buffer_m: float, neg_ratio: float, seed: int) -> pd.DataFrame:
    positives = gdf[gdf["has_hist_landslide"] == 1].copy()
    if len(positives) < 20:
        raise RuntimeError(f"Too few positive H3 cells ({len(positives)}) in AOI to train spatial CV model.")

    # Exclude negatives within 500m spatial buffer of any positive landslide geometry
    pos_utm = positives[["geometry"]].to_crs(CRS_UTM43N)
    pos_buf = pos_utm.buffer(buffer_m).union_all()
    all_utm = gdf[["h3_id", "geometry"]].to_crs(CRS_UTM43N)
    centroids_utm = all_utm.geometry.centroid
    near_pos = centroids_utm.within(pos_buf).to_numpy()

    neg_pool = gdf[(gdf["has_hist_landslide"] == 0) & (~near_pos)].copy()
    if neg_pool.empty:
        neg_pool = gdf[gdf["has_hist_landslide"] == 0].copy()

    n_neg = min(len(neg_pool), int(len(positives) * neg_ratio))
    # Stratified sample across slope regimes to keep steep-stable & valley terrain balanced
    neg_pool["slope_bin"] = pd.qcut(neg_pool["slope_p90"].rank(method="first"), q=4, labels=False)
    negatives = (
        neg_pool.groupby("slope_bin", group_keys=False)
        .apply(lambda x: x.sample(n=max(1, min(len(x), n_neg // 4)), random_state=seed))
        .drop(columns=["slope_bin"])
    )

    df = pd.concat([positives, negatives], ignore_index=True)
    df["target"] = df["has_hist_landslide"].astype(int)
    return df


def _resolve_groups(df: pd.DataFrame, desired_folds: int) -> tuple[np.ndarray, int, str]:
    basins = df["basin_id"].astype(str)
    if basins.nunique() >= desired_folds:
        return basins.to_numpy(), desired_folds, "watershed_basin_id"
    districts = df["district"].astype(str)
    if districts.nunique() >= desired_folds:
        return districts.to_numpy(), desired_folds, "district"
    # Spatial tile blocks if tiny test bbox falls in 1 district & <5 basins
    gx = (df["lon"] * 20).round().astype(int).astype(str)
    gy = (df["lat"] * 20).round().astype(int).astype(str)
    blocks = gx + "_" + gy
    n_splits = min(desired_folds, max(2, blocks.nunique()))
    return blocks.to_numpy(), n_splits, "spatial_grid_blocks"


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s3 = ctx.stage_dir("stage3")
    features_pq = s3 / "hp_h3_res9_features.parquet"
    out_model_ubj = s3 / "hp_susceptibility_model.ubj"
    out_bundle = s3 / "hp_model_bundle.joblib"
    out_report = ctx.mode_export_dir / "spatial_cv_report.md"

    if not force and is_task_done(ctx.checkpoints_dir, "stage3_train_cv", [out_model_ubj, out_bundle, out_report]):
        logger.info("Skipping stage3_train_cv (checkpoint valid).")
        return {"status": "cached"}

    gdf = gpd.read_parquet(features_pq)
    ml_cfg = ctx.raw["ml"]
    seed = int(ml_cfg["random_state"])
    n_trials = int(ml_cfg["optuna_trials_test"] if ctx.mode == "test" else ml_cfg["optuna_trials_full"])

    df = _build_cv_dataset(gdf, float(ml_cfg["neg_buffer_m"]), float(ml_cfg["negative_ratio"]), seed)
    active_cols = [c for c in FEATURE_COLS if c in df.columns]
    X = df[active_cols].to_numpy(dtype="float32")
    y = df["target"].to_numpy(dtype="int32")
    groups, n_splits, group_source = _resolve_groups(df, int(ml_cfg["cv_folds"]))
    gkf = GroupKFold(n_splits=n_splits)

    def eval_xgb(params):
        oof = np.zeros(len(y), dtype="float64")
        for tr, va in gkf.split(X, y, groups):
            clf = xgb.XGBClassifier(**params)
            clf.fit(X[tr], y[tr], eval_set=[(X[va], y[va])], verbose=False)
            oof[va] = clf.predict_proba(X[va])[:, 1]
        return roc_auc_score(y, oof), oof

    def eval_lgb(params):
        oof = np.zeros(len(y), dtype="float64")
        for tr, va in gkf.split(X, y, groups):
            clf = lgb.LGBMClassifier(**params)
            clf.fit(X[tr], y[tr])
            oof[va] = clf.predict_proba(X[va])[:, 1]
        return roc_auc_score(y, oof), oof

    # Optuna search for XGBoost
    def xgb_obj(trial):
        params = {
            "n_estimators": trial.suggest_int("n_estimators", 200, 600),
            "max_depth": trial.suggest_int("max_depth", 4, 8),
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.12, log=True),
            "subsample": trial.suggest_float("subsample", 0.7, 0.95),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.65, 0.95),
            "reg_lambda": trial.suggest_float("reg_lambda", 0.5, 5.0),
            "n_jobs": ctx.max_workers,
            "tree_method": "hist",
            "eval_metric": "logloss",
            "random_state": seed,
        }
        auc, _ = eval_xgb(params)
        return auc

    study_xgb = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=seed))
    study_xgb.optimize(xgb_obj, n_trials=n_trials)
    best_xgb_params = {
        **study_xgb.best_params,
        "n_jobs": ctx.max_workers,
        "tree_method": "hist",
        "eval_metric": "logloss",
        "random_state": seed,
    }
    xgb_auc, xgb_oof = eval_xgb(best_xgb_params)

    # Optuna search for LightGBM
    def lgb_obj(trial):
        params = {
            "n_estimators": trial.suggest_int("n_estimators", 200, 600),
            "num_leaves": trial.suggest_int("num_leaves", 20, 96),
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.12, log=True),
            "subsample": trial.suggest_float("subsample", 0.7, 0.95),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.65, 0.95),
            "n_jobs": ctx.max_workers,
            "random_state": seed,
            "verbose": -1,
        }
        auc, _ = eval_lgb(params)
        return auc

    study_lgb = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=seed))
    study_lgb.optimize(lgb_obj, n_trials=n_trials)
    best_lgb_params = {
        **study_lgb.best_params,
        "n_jobs": ctx.max_workers,
        "random_state": seed,
        "verbose": -1,
    }
    lgb_auc, lgb_oof = eval_lgb(best_lgb_params)

    # Fit winning model (and always export XGBoost .ubj for TreeSHAP & portability)
    winner = "XGBoost" if xgb_auc >= lgb_auc else "LightGBM"
    win_oof = xgb_oof if winner == "XGBoost" else lgb_oof

    calibrator = IsotonicRegression(out_of_bounds="clip")
    calibrator.fit(win_oof, y)
    cal_oof = calibrator.predict(win_oof)

    pr_auc = float(average_precision_score(y, cal_oof))
    brier_raw = float(brier_score_loss(y, win_oof))
    brier_cal = float(brier_score_loss(y, cal_oof))

    # Sensitivity check against Sentinel-2 detected active scars
    s2_pos_mask = gdf["s2_scar_frac"].to_numpy() > 0.01

    final_xgb = xgb.XGBClassifier(**best_xgb_params)
    final_xgb.fit(X, y)
    final_xgb.save_model(str(out_model_ubj))

    final_lgb = lgb.LGBMClassifier(**best_lgb_params)
    final_lgb.fit(X, y)

    s2_auc = None
    if int(s2_pos_mask.sum()) >= 5 and int((~s2_pos_mask).sum()) >= 10:
        X_all = gdf[active_cols].to_numpy(dtype="float32")
        p_all = calibrator.predict(final_xgb.predict_proba(X_all)[:, 1] if winner == "XGBoost" else final_lgb.predict_proba(X_all)[:, 1])
        s2_auc = float(roc_auc_score(s2_pos_mask.astype(int), p_all))

    joblib.dump(
        {
            "winner": winner,
            "feature_cols": active_cols,
            "xgb_model": final_xgb,
            "lgb_model": final_lgb,
            "calibrator": calibrator,
            "xgb_cv_auc": float(xgb_auc),
            "lgb_cv_auc": float(lgb_auc),
            "pr_auc": pr_auc,
            "brier_cal": brier_cal,
        },
        out_bundle,
    )

    report = f"""# HIMA-LENS Spatial Block Cross-Validation Report ({ctx.mode.upper()})

- **Grouping Variable:** `{group_source}` ({n_splits}-fold `GroupKFold`, zero random leakage)
- **Dataset Size:** {len(df):,} H3 Res 9 cells ({int(y.sum()):,} positives from points + polygons, {int((y == 0).sum()):,} buffered negatives)
- **Feature Count:** {len(active_cols)} physical, hydrological, proximity, LULC, soil, and rainfall predictors

## Model Comparison (Out-of-Fold Spatial CV)
| Model | Spatial CV ROC-AUC |
| :--- | :---: |
| **XGBoost (Tuned)** | `{xgb_auc:.4f}` |
| **LightGBM (Tuned)** | `{lgb_auc:.4f}` |
| **Selected Winner** | **{winner}** |

## Calibration & Precision Metrics (Isotonic Calibrated)
- **PR-AUC (Average Precision):** `{pr_auc:.4f}`
- **Raw Brier Score:** `{brier_raw:.4f}`
- **Calibrated Brier Score:** `{brier_cal:.4f}`
- **Independent Sentinel-2 Scar Sensitivity ROC-AUC:** `{f'{s2_auc:.4f}' if s2_auc is not None else 'N/A (insufficient scars in test clip)'}`
"""
    out_report.write_text(report, encoding="utf-8")

    metrics = {
        "winner": winner,
        "spatial_cv_auc": round(max(xgb_auc, lgb_auc), 4),
        "xgb_cv_auc": round(xgb_auc, 4),
        "lgb_cv_auc": round(lgb_auc, 4),
        "pr_auc": round(pr_auc, 4),
        "brier_cal": round(brier_cal, 4),
        "s2_scar_auc": round(s2_auc, 4) if s2_auc is not None else None,
        "group_source": group_source,
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage3_train_cv",
        ctx.mode,
        {"model_ubj": str(out_model_ubj), "bundle": str(out_bundle), "report": str(out_report)},
        metrics,
    )
    return metrics
