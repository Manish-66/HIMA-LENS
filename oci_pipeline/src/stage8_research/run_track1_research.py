#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import geopandas as gpd
import joblib
import lightgbm as lgb
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import optuna
import pandas as pd
import rasterio
from catboost import CatBoostClassifier
from rasterio.enums import Resampling
from rasterio.windows import from_bounds
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    precision_recall_curve,
    roc_auc_score,
    roc_curve,
)
from sklearn.model_selection import GroupKFold
import xgboost as xgb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import load_context, setup_logger
from src.common.spatial import CRS_UTM43N, CRS_WGS84
from src.stage3_ml.train_spatial_cv import FEATURE_COLS, _build_cv_dataset, _resolve_groups

optuna.logging.set_verbosity(optuna.logging.WARNING)

TERRAIN_COLS = [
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
]
HYDRO_PROX_SOIL_COLS = [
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


def _extract_year_int(val: object) -> int | None:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    m = re.search(r"(19|20)\d{2}", str(val))
    return int(m.group(0)) if m else None


def _eval_probs(y_true: np.ndarray, probs: np.ndarray) -> dict[str, float]:
    probs = np.clip(probs, 1e-6, 1.0 - 1e-6)
    return {
        "roc_auc": round(float(roc_auc_score(y_true, probs)), 4),
        "pr_auc": round(float(average_precision_score(y_true, probs)), 4),
        "brier": round(float(brier_score_loss(y_true, probs)), 4),
    }


def _tune_xgb(X_tr: np.ndarray, y_tr: np.ndarray, groups_tr: np.ndarray, n_splits: int, n_trials: int, seed: int) -> dict:
    gkf = GroupKFold(n_splits=n_splits)
    spw = float((y_tr == 0).sum() / max(1, (y_tr == 1).sum()))

    def obj(trial: optuna.Trial) -> float:
        p = {
            "n_estimators": trial.suggest_int("n_estimators", 250, 700),
            "max_depth": trial.suggest_int("max_depth", 4, 8),
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.12, log=True),
            "subsample": trial.suggest_float("subsample", 0.7, 0.95),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.6, 0.95),
            "min_child_weight": trial.suggest_int("min_child_weight", 2, 16),
            "reg_lambda": trial.suggest_float("reg_lambda", 0.5, 10.0, log=True),
            "scale_pos_weight": spw,
            "tree_method": "hist",
            "eval_metric": "auc",
            "random_state": seed,
            "n_jobs": 14,
        }
        aucs = []
        for tr, va in gkf.split(X_tr, y_tr, groups_tr):
            m = xgb.XGBClassifier(**p)
            m.fit(X_tr[tr], y_tr[tr])
            aucs.append(roc_auc_score(y_tr[va], m.predict_proba(X_tr[va])[:, 1]))
        return float(np.mean(aucs))

    st = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=seed))
    st.optimize(obj, n_trials=n_trials)
    return {
        **st.best_params,
        "scale_pos_weight": spw,
        "tree_method": "hist",
        "eval_metric": "auc",
        "random_state": seed,
        "n_jobs": 14,
    }


def _tune_lgb(X_tr: np.ndarray, y_tr: np.ndarray, groups_tr: np.ndarray, n_splits: int, n_trials: int, seed: int) -> dict:
    gkf = GroupKFold(n_splits=n_splits)

    def obj(trial: optuna.Trial) -> float:
        p = {
            "n_estimators": trial.suggest_int("n_estimators", 250, 700),
            "max_depth": trial.suggest_int("max_depth", 4, 8),
            "num_leaves": trial.suggest_int("num_leaves", 20, 90),
            "learning_rate": trial.suggest_float("learning_rate", 0.02, 0.12, log=True),
            "subsample": trial.suggest_float("subsample", 0.7, 0.95),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.6, 0.95),
            "min_child_samples": trial.suggest_int("min_child_samples", 15, 60),
            "class_weight": "balanced",
            "random_state": seed,
            "n_jobs": 14,
            "verbose": -1,
        }
        aucs = []
        for tr, va in gkf.split(X_tr, y_tr, groups_tr):
            m = lgb.LGBMClassifier(**p)
            m.fit(X_tr[tr], y_tr[tr])
            aucs.append(roc_auc_score(y_tr[va], m.predict_proba(X_tr[va])[:, 1]))
        return float(np.mean(aucs))

    st = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=seed))
    st.optimize(obj, n_trials=n_trials)
    return {
        **st.best_params,
        "class_weight": "balanced",
        "random_state": seed,
        "n_jobs": 14,
        "verbose": -1,
    }


def _run_ablations_and_uncertainty(ctx, res_dir: Path, n_trials: int, logger) -> tuple[dict, pd.DataFrame, dict]:
    s3 = ctx.stage_dir("stage3")
    gdf = gpd.read_parquet(s3 / "hp_h3_res9_features.parquet")
    scored_gdf = gpd.read_parquet(ctx.mode_export_dir / "hp_h3_res9_scored.parquet")
    ml_cfg = ctx.raw["ml"]
    seed = int(ml_cfg["random_state"])

    df = _build_cv_dataset(gdf, float(ml_cfg["neg_buffer_m"]), float(ml_cfg["negative_ratio"]), seed)
    groups, n_splits, grp_src = _resolve_groups(df, int(ml_cfg["cv_folds"]))
    gkf = GroupKFold(n_splits=n_splits)

    X_all = df[FEATURE_COLS].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(dtype="float32")
    y_all = df["target"].to_numpy(dtype="int32")

    # 1. Physics-only baseline (SHALSTAB)
    qcrit_inv = np.clip(1.0 / np.maximum(df["qcrit_min"].to_numpy(dtype="float32"), 1.0), 0.0, 1.0)
    shalstab_raw = -df["log_qt_min"].to_numpy(dtype="float32")
    shalstab_prob = (shalstab_raw - np.nanpercentile(shalstab_raw, 2)) / max(
        1e-6, (np.nanpercentile(shalstab_raw, 98) - np.nanpercentile(shalstab_raw, 2))
    )
    shalstab_prob = np.clip(0.6 * shalstab_prob + 0.4 * qcrit_inv, 0.0, 1.0)

    # 2. Tune XGB & LGB (80 trials each) + CatBoost
    logger.info("Ablation tuning XGBoost (%d trials) & LightGBM (%d trials) on %d-fold %s...", n_trials, n_trials, n_splits, grp_src)
    xgb_params = _tune_xgb(X_all, y_all, groups, n_splits, n_trials, seed)
    lgb_params = _tune_lgb(X_all, y_all, groups, n_splits, n_trials, seed)
    spw = float((y_all == 0).sum() / max(1, (y_all == 1).sum()))
    cat_params = {
        "iterations": 800,
        "depth": 6,
        "learning_rate": 0.05,
        "l2_leaf_reg": 4.0,
        "scale_pos_weight": spw,
        "random_seed": seed,
        "thread_count": 14,
        "verbose": False,
    }

    # Feature-subset OOF ablations
    terrain_idx = [FEATURE_COLS.index(c) for c in TERRAIN_COLS]
    hydro_idx = [FEATURE_COLS.index(c) for c in HYDRO_PROX_SOIL_COLS]

    oof_terrain = np.zeros(len(y_all), dtype="float64")
    oof_hydro = np.zeros(len(y_all), dtype="float64")
    oof_xgb = np.zeros(len(y_all), dtype="float64")
    oof_lgb = np.zeros(len(y_all), dtype="float64")
    oof_cat = np.zeros(len(y_all), dtype="float64")

    for tr, va in gkf.split(X_all, y_all, groups):
        m_ter = xgb.XGBClassifier(**{**xgb_params, "n_estimators": 300})
        m_ter.fit(X_all[tr][:, terrain_idx], y_all[tr])
        oof_terrain[va] = m_ter.predict_proba(X_all[va][:, terrain_idx])[:, 1]

        m_hyd = xgb.XGBClassifier(**{**xgb_params, "n_estimators": 300})
        m_hyd.fit(X_all[tr][:, hydro_idx], y_all[tr])
        oof_hydro[va] = m_hyd.predict_proba(X_all[va][:, hydro_idx])[:, 1]

        m_xgb = xgb.XGBClassifier(**xgb_params)
        m_xgb.fit(X_all[tr], y_all[tr])
        oof_xgb[va] = m_xgb.predict_proba(X_all[va])[:, 1]

        m_lgb = lgb.LGBMClassifier(**lgb_params)
        m_lgb.fit(X_all[tr], y_all[tr])
        oof_lgb[va] = m_lgb.predict_proba(X_all[va])[:, 1]

        m_cat = CatBoostClassifier(**cat_params)
        m_cat.fit(X_all[tr], y_all[tr])
        oof_cat[va] = m_cat.predict_proba(X_all[va])[:, 1]

    oof_ens = (oof_xgb + oof_lgb + oof_cat) / 3.0
    iso = IsotonicRegression(out_of_bounds="clip").fit(oof_ens, y_all)
    oof_ens_cal = iso.predict(oof_ens)

    # Split conformal nonconformity score at 90% coverage (alpha = 0.10)
    nonconf = np.where(y_all == 1, 1.0 - oof_ens_cal, oof_ens_cal)
    q_90 = float(np.quantile(nonconf, 0.90))

    # Full fit ensemble + score all 486,852 H3 cells with ensemble disagreement & conformal intervals
    full_xgb = xgb.XGBClassifier(**xgb_params).fit(X_all, y_all)
    full_lgb = lgb.LGBMClassifier(**lgb_params).fit(X_all, y_all)
    full_cat = CatBoostClassifier(**cat_params).fit(X_all, y_all)

    X_state = gdf[FEATURE_COLS].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(dtype="float32")
    p_xgb = full_xgb.predict_proba(X_state)[:, 1]
    p_lgb = full_lgb.predict_proba(X_state)[:, 1]
    p_cat = full_cat.predict_proba(X_state)[:, 1]
    p_stack = np.vstack([p_xgb, p_lgb, p_cat])
    p_mean = np.mean(p_stack, axis=0)
    p_std = np.std(p_stack, axis=0)
    p_cal = iso.predict(p_mean)

    unc_df = pd.DataFrame({
        "h3_id": gdf["h3_id"].astype(str),
        "prob_xgb": np.round(p_xgb, 4),
        "prob_lgb": np.round(p_lgb, 4),
        "prob_catboost": np.round(p_cat, 4),
        "prob_ensemble_cal": np.round(p_cal, 4),
        "ensemble_std": np.round(p_std, 4),
        "conformal_ci90_low": np.round(np.clip(p_cal - q_90, 0.0, 1.0), 4),
        "conformal_ci90_high": np.round(np.clip(p_cal + q_90, 0.0, 1.0), 4),
        "conformal_set_ambiguous": ((p_cal >= 1.0 - q_90) & (p_cal <= q_90)).astype(int),
    })
    unc_pq = res_dir / "hp_h3_res9_uncertainty.parquet"
    unc_df.to_parquet(unc_pq, index=False)

    joblib.dump(
        {
            "xgb": full_xgb,
            "lgb": full_lgb,
            "catboost": full_cat,
            "isotonic": iso,
            "conformal_q90": q_90,
            "feature_cols": FEATURE_COLS,
            "xgb_params": xgb_params,
            "lgb_params": lgb_params,
        },
        res_dir / "hp_ensemble_bundle.joblib",
        compress=3,
    )

    ablation = {
        "SHALSTAB Physics Only": _eval_probs(y_all, shalstab_prob),
        "DEM Terrain Only (11 feats)": _eval_probs(y_all, oof_terrain),
        "Hydro+Prox+Soil+LULC Only (20 feats)": _eval_probs(y_all, oof_hydro),
        f"XGBoost Full ({n_trials} Optuna trials)": _eval_probs(y_all, oof_xgb),
        f"LightGBM Full ({n_trials} Optuna trials)": _eval_probs(y_all, oof_lgb),
        "CatBoost Full": _eval_probs(y_all, oof_cat),
        "3-Model Ensemble (Raw Mean)": _eval_probs(y_all, oof_ens),
        "3-Model Ensemble (Calibrated)": _eval_probs(y_all, oof_ens_cal),
    }

    # Global XGB feature gain importance
    imp = pd.Series(full_xgb.feature_importances_, index=FEATURE_COLS).sort_values(ascending=False)

    # Curve bundle for figures
    curves = {
        "y_all": y_all,
        "SHALSTAB Physics": shalstab_prob,
        "Terrain Only": oof_terrain,
        "XGBoost": oof_xgb,
        "LightGBM": oof_lgb,
        "CatBoost": oof_cat,
        "Ensemble": oof_ens_cal,
        "feat_imp": imp,
    }
    meta = {
        "cv_group": grp_src,
        "cv_folds": n_splits,
        "dataset_rows": int(len(df)),
        "conformal_q90": round(q_90, 4),
        "ambiguous_state_cells": int(unc_df["conformal_set_ambiguous"].sum()),
        "ablation": ablation,
        "xgb_params": xgb_params,
        "lgb_params": lgb_params,
    }
    return meta, scored_gdf, curves


def _run_temporal_hindcast(ctx, logger) -> tuple[dict, pd.DataFrame]:
    s3 = ctx.stage_dir("stage3")
    gdf = gpd.read_parquet(s3 / "hp_h3_res9_features.parquet")
    pts = gpd.read_parquet(ctx.clean_dir / "hp_landslides_clean.parquet").to_crs(CRS_WGS84)
    pts["yr_int"] = pts["year"].apply(_extract_year_int)

    # Map points to H3 cell indices using spatial join against H3 polygons
    joined = gpd.sjoin(pts[["yr_int", "geometry"]], gdf[["h3_id", "geometry"]], how="inner", predicate="intersects")
    pre_2023_ids = set(joined[(joined["yr_int"].isna()) | (joined["yr_int"] <= 2022)]["h3_id"].astype(str))
    y2023_ids = set(joined[joined["yr_int"] == 2023]["h3_id"].astype(str)) - pre_2023_ids

    logger.info("Temporal Hindcast: pre-2023 H3 cells=%d | unseen 2023 monsoon H3 cells=%d", len(pre_2023_ids), len(y2023_ids))

    # Build train set strictly on pre_2023_ids (and exclude all y2023_ids + 500m buffer around pre_2023 from negatives)
    gdf["pre2023_pos"] = gdf["h3_id"].astype(str).isin(pre_2023_ids).astype(int)
    pos_tr = gdf[gdf["pre2023_pos"] == 1].copy()
    pos_utm = pos_tr[["geometry"]].to_crs(CRS_UTM43N).buffer(500.0).union_all()
    near_pre = gdf[["geometry"]].to_crs(CRS_UTM43N).geometry.centroid.within(pos_utm).to_numpy()
    neg_pool = gdf[(gdf["pre2023_pos"] == 0) & (~gdf["h3_id"].astype(str).isin(y2023_ids)) & (~near_pre)].copy()
    neg_tr = neg_pool.sample(n=min(len(neg_pool), len(pos_tr) * 3), random_state=42)

    df_tr = pd.concat([pos_tr, neg_tr], ignore_index=True)
    X_tr = df_tr[FEATURE_COLS].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(dtype="float32")
    y_tr = df_tr["pre2023_pos"].to_numpy(dtype="int32")

    spw = float((y_tr == 0).sum() / max(1, (y_tr == 1).sum()))
    m_xgb = xgb.XGBClassifier(n_estimators=450, max_depth=6, learning_rate=0.05, subsample=0.85, colsample_bytree=0.8, scale_pos_weight=spw, tree_method="hist", random_state=42, n_jobs=14)
    m_lgb = lgb.LGBMClassifier(n_estimators=450, max_depth=6, num_leaves=45, learning_rate=0.05, subsample=0.85, colsample_bytree=0.8, class_weight="balanced", random_state=42, n_jobs=14, verbose=-1)
    m_cat = CatBoostClassifier(iterations=600, depth=6, learning_rate=0.05, scale_pos_weight=spw, random_seed=42, thread_count=14, verbose=False)
    m_xgb.fit(X_tr, y_tr)
    m_lgb.fit(X_tr, y_tr)
    m_cat.fit(X_tr, y_tr)

    # Evaluate on unseen state cells outside pre-2023 training positives
    unseen = gdf[gdf["pre2023_pos"] == 0].copy()
    X_un = unseen[FEATURE_COLS].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(dtype="float32")
    unseen["hindcast_prob"] = (
        m_xgb.predict_proba(X_un)[:, 1] + m_lgb.predict_proba(X_un)[:, 1] + m_cat.predict_proba(X_un)[:, 1]
    ) / 3.0
    unseen["is_2023_monsoon"] = unseen["h3_id"].astype(str).isin(y2023_ids).astype(int)

    metrics = _eval_probs(unseen["is_2023_monsoon"].to_numpy(), unseen["hindcast_prob"].to_numpy())
    unseen_sorted = unseen.sort_values("hindcast_prob", ascending=False).reset_index(drop=True)
    tot_pos = max(1, int(unseen_sorted["is_2023_monsoon"].sum()))
    capture = {}
    for pct in (5, 10, 20, 30):
        k = max(1, int(len(unseen_sorted) * (pct / 100.0)))
        capture[f"capture_top_{pct}pct"] = round(float(unseen_sorted.iloc[:k]["is_2023_monsoon"].sum() / tot_pos), 4)

    # Cumulative capture curve table for plotting
    fracs = np.linspace(0.01, 1.0, 100)
    cum_vals = [float(unseen_sorted.iloc[: max(1, int(len(unseen_sorted) * f))]["is_2023_monsoon"].sum() / tot_pos) for f in fracs]
    cap_df = pd.DataFrame({"area_frac": fracs, "monsoon_2023_capture": cum_vals})

    return {
        "train_pre2023_pos_cells": len(pre_2023_ids),
        "test_2023_unseen_pos_cells": int(unseen["is_2023_monsoon"].sum()),
        "test_unseen_state_cells": int(len(unseen)),
        **metrics,
        **capture,
    }, cap_df


def _patch_worker(payload: tuple) -> tuple[list[np.ndarray], list[int]]:
    coords_chunk, paths = payload
    half = 320.0  # 64 x 10m = 640m -> +/- 320m around centroid
    out_arrs = []
    out_ids = []
    with (
        rasterio.open(paths["pre"]) as src_pre,
        rasterio.open(paths["post"]) as src_post,
        rasterio.open(paths["dem"]) as src_dem,
        rasterio.open(paths["slope"]) as src_slp,
        rasterio.open(paths["twi"]) as src_twi,
        rasterio.open(paths["shalstab"]) as src_shl,
    ):
        for idx, x_utm, y_utm in coords_chunk:
            b = (x_utm - half, y_utm - half, x_utm + half, y_utm + half)
            try:
                pre_w = from_bounds(*b, transform=src_pre.transform)
                post_w = from_bounds(*b, transform=src_post.transform)
                pre = src_pre.read(window=pre_w, out_shape=(4, 64, 64), boundless=True, fill_value=np.nan, resampling=Resampling.bilinear)
                post = src_post.read(window=post_w, out_shape=(4, 64, 64), boundless=True, fill_value=np.nan, resampling=Resampling.bilinear)

                dndvi_pre = (pre[2] - pre[1]) / np.maximum(pre[2] + pre[1], 1e-4)
                dndvi_post = (post[2] - post[1]) / np.maximum(post[2] + post[1], 1e-4)
                dndvi = dndvi_post - dndvi_pre

                bsi_pre = ((pre[3] + pre[1]) - (pre[2] + pre[0])) / np.maximum((pre[3] + pre[1]) + (pre[2] + pre[0]), 1e-4)
                bsi_post = ((post[3] + post[1]) - (post[2] + post[0])) / np.maximum((post[3] + post[1]) + (post[2] + post[0]), 1e-4)
                dbsi = bsi_post - bsi_pre

                dem = src_dem.read(1, window=from_bounds(*b, transform=src_dem.transform), out_shape=(64, 64), boundless=True, fill_value=0.0, resampling=Resampling.bilinear)
                slp = src_slp.read(1, window=from_bounds(*b, transform=src_slp.transform), out_shape=(64, 64), boundless=True, fill_value=0.0, resampling=Resampling.bilinear)
                twi = src_twi.read(1, window=from_bounds(*b, transform=src_twi.transform), out_shape=(64, 64), boundless=True, fill_value=0.0, resampling=Resampling.bilinear)
                shl = src_shl.read(1, window=from_bounds(*b, transform=src_shl.transform), out_shape=(64, 64), boundless=True, fill_value=0.0, resampling=Resampling.bilinear)

                # Normalize dNDVI/dBSI/DEM slightly? Store raw physical float16 cleanly
                # 14 channels: pre(4), post(4), dNDVI, dBSI, elev, slope, twi, log_qt
                stack = np.vstack([
                    pre,
                    post,
                    dndvi[None, ...],
                    dbsi[None, ...],
                    dem[None, ...],
                    slp[None, ...],
                    twi[None, ...],
                    shl[None, ...],
                ]).astype("float16")
                stack = np.nan_to_num(stack, nan=0.0, posinf=0.0, neginf=0.0)
                out_arrs.append(stack)
                out_ids.append(idx)
            except Exception:
                continue
    return out_arrs, out_ids


def _extract_eo_patches(ctx, res_dir: Path, logger) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")
    s3 = ctx.stage_dir("stage3")
    gdf = gpd.read_parquet(s3 / "hp_h3_res9_features.parquet")

    pos = gdf[gdf["has_hist_landslide"] == 1].copy()
    neg = gdf[gdf["has_hist_landslide"] == 0].copy()
    neg["slope_bin"] = pd.qcut(neg["slope_p90"].rank(method="first"), q=4, labels=False)
    neg_sub = neg.groupby("slope_bin", group_keys=False).apply(lambda x: x.sample(n=min(len(x), len(pos) // 4), random_state=42)).drop(columns=["slope_bin"])

    samples = pd.concat([pos, neg_sub], ignore_index=True).reset_index(drop=True)
    pts_utm = samples[["geometry"]].to_crs(CRS_UTM43N).geometry.centroid
    samples["utm_x"] = pts_utm.x.to_numpy()
    samples["utm_y"] = pts_utm.y.to_numpy()

    paths = {
        "pre": str(s1 / "sentinel2" / "s2_2023_pre_10m_utm.tif"),
        "post": str(s1 / "sentinel2" / "s2_2023_post_10m_utm.tif"),
        "dem": str(s1 / "hp_dem_30m_utm.tif"),
        "slope": str(s2 / "slope_10m_utm.tif"),
        "twi": str(s2 / "twi.tif"),
        "shalstab": str(s2 / "shalstab_log_qt.tif"),
    }

    coords = [(i, float(samples.loc[i, "utm_x"]), float(samples.loc[i, "utm_y"])) for i in range(len(samples))]
    n_workers = min(14, max(2, ctx.max_workers))
    chunks = [coords[i::n_workers] for i in range(n_workers)]
    logger.info("Extracting %d 14-channel 64x64 EO+Terrain patches across %d workers...", len(coords), n_workers)

    t0 = time.time()
    all_patches = np.zeros((len(samples), 14, 64, 64), dtype="float16")
    kept_mask = np.zeros(len(samples), dtype=bool)
    with ProcessPoolExecutor(max_workers=n_workers) as pool:
        for arrs, ids in pool.map(_patch_worker, [(c, paths) for c in chunks]):
            for a, idx in zip(arrs, ids):
                all_patches[idx] = a
                kept_mask[idx] = True

    all_patches = all_patches[kept_mask]
    meta_df = samples.loc[kept_mask, ["h3_id", "district", "basin_id", "lat", "lon", "has_hist_landslide", "slope_p90", "qcrit_min"]].reset_index(drop=True)
    out_npz = res_dir / "hp_eo_patches_64x64_14ch.npz"
    out_idx = res_dir / "hp_eo_patches_index.parquet"
    np.savez_compressed(
        out_npz,
        X=all_patches,
        y=meta_df["has_hist_landslide"].to_numpy(dtype="int8"),
        channels=np.array([
            "s2_2023_pre_B02", "s2_2023_pre_B04", "s2_2023_pre_B08", "s2_2023_pre_B11",
            "s2_2023_post_B02", "s2_2023_post_B04", "s2_2023_post_B08", "s2_2023_post_B11",
            "s2_dNDVI", "s2_dBSI", "dem_elev_m", "slope_deg_10m", "twi", "shalstab_log_qt",
        ]),
    )
    meta_df.to_parquet(out_idx, index=False)
    dt = time.time() - t0
    logger.info("Saved %d EO patches (%.1f MB) in %.1fs", len(meta_df), out_npz.stat().st_size / (1024 ** 2), dt)
    return {
        "patch_count": int(len(meta_df)),
        "pos_patches": int(meta_df["has_hist_landslide"].sum()),
        "neg_patches": int((meta_df["has_hist_landslide"] == 0).sum()),
        "shape": list(all_patches.shape),
        "size_mb": round(out_npz.stat().st_size / (1024 ** 2), 2),
        "runtime_s": round(dt, 1),
    }


def _generate_figures_and_tables(ctx, res_dir: Path, curves: dict, ablation: dict, hindcast: dict, cap_df: pd.DataFrame, scored_gdf: gpd.GeoDataFrame) -> None:
    plt.rcParams.update({"font.size": 10, "axes.grid": True, "grid.alpha": 0.25})

    # Fig 1: ROC + PR Comparison
    fig, axes = plt.subplots(1, 2, figsize=(12.5, 5.2), dpi=300)
    y = curves["y_all"]
    for label, key, lw in [
        ("SHALSTAB Physics", "SHALSTAB Physics", 1.6),
        ("Terrain Only", "Terrain Only", 1.6),
        ("LightGBM", "LightGBM", 1.8),
        ("XGBoost", "XGBoost", 1.8),
        ("CatBoost", "CatBoost", 1.8),
        ("3-Model Calibrated Ensemble", "Ensemble", 2.5),
    ]:
        p = curves[key]
        fpr, tpr, _ = roc_curve(y, p)
        auc_v = roc_auc_score(y, p)
        axes[0].plot(fpr, tpr, lw=lw, label=f"{label} (AUC={auc_v:.3f})")
        prec, rec, _ = precision_recall_curve(y, p)
        ap_v = average_precision_score(y, p)
        axes[1].plot(rec, prec, lw=lw, label=f"{label} (AP={ap_v:.3f})")
    axes[0].plot([0, 1], [0, 1], "k--", lw=1, alpha=0.5)
    axes[0].set_title("5-Fold HydroBASINS Spatial Block CV: ROC Curves")
    axes[0].set_xlabel("False Positive Rate")
    axes[0].set_ylabel("True Positive Rate")
    axes[0].legend(loc="lower right", fontsize=8.5)
    axes[1].set_title("5-Fold Spatial Block CV: Precision-Recall Curves")
    axes[1].set_xlabel("Recall")
    axes[1].set_ylabel("Precision")
    axes[1].legend(loc="lower left", fontsize=8.5)
    fig.tight_layout()
    fig.savefig(res_dir / "fig1_spatial_cv_roc_pr.png", dpi=300)
    plt.close(fig)

    # Fig 2: 2023 Out-of-Time Monsoon Hindcast Capture Curve
    fig, ax = plt.subplots(figsize=(7.5, 5.0), dpi=300)
    ax.plot(cap_df["area_frac"] * 100.0, cap_df["monsoon_2023_capture"] * 100.0, lw=2.5, color="#b91c1c", label=f"Pre-2023 Trained Ensemble (AUC={hindcast['roc_auc']:.3f})")
    ax.plot([0, 100], [0, 100], "k--", lw=1.1, alpha=0.5, label="Random Baseline")
    ax.axvline(20, color="#1d4ed8", ls=":", lw=1.2, label=f"Top 20% Risk Area Captures {hindcast['capture_top_20pct']*100:.1f}% of 2023 Landslides")
    ax.set_title("Out-of-Time Validation: Unseen 2023 Himachal Monsoon Landslides")
    ax.set_xlabel("Cumulative Statewide Area Flagged (%)")
    ax.set_ylabel("Unseen 2023 Landslides Captured (%)")
    ax.legend(loc="lower right", fontsize=9)
    fig.tight_layout()
    fig.savefig(res_dir / "fig2_temporal_hindcast_2023.png", dpi=300)
    plt.close(fig)

    # Fig 3: Ablation + Top-15 Feature Importance
    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.5), dpi=300)
    ab_names = list(ablation.keys())
    ab_aucs = [ablation[k]["roc_auc"] for k in ab_names]
    axes[0].barh(ab_names, ab_aucs, color="#0f766e")
    axes[0].set_xlim(0.5, 0.95)
    axes[0].invert_yaxis()
    axes[0].set_title("Physics & Feature Group Ablation (Spatial CV ROC-AUC)")
    for i, v in enumerate(ab_aucs):
        axes[0].text(v + 0.005, i, f"{v:.4f}", va="center", fontsize=8.5)

    imp = curves["feat_imp"].head(15)
    axes[1].barh(imp.index.tolist(), imp.values.tolist(), color="#1e40af")
    axes[1].invert_yaxis()
    axes[1].set_title("Top-15 Landslide Susceptibility Drivers (XGBoost Gain)")
    axes[1].set_xlabel("Relative Feature Importance")
    fig.tight_layout()
    fig.savefig(res_dir / "fig3_ablation_and_importance.png", dpi=300)
    plt.close(fig)

    # District & NH Highway Summaries
    dist_tbl = (
        scored_gdf.groupby("district")
        .agg(
            total_h3_cells=("h3_id", "count"),
            critical_cells=("risk_tier", lambda s: int((s == "CRITICAL").sum())),
            high_cells=("risk_tier", lambda s: int((s == "HIGH").sum())),
            moderate_cells=("risk_tier", lambda s: int((s == "MODERATE").sum())),
            mean_risk_120mm=("risk_rain_120mm", "mean"),
            mean_slope_p90=("slope_p90", "mean"),
            hist_landslide_cells=("has_hist_landslide", "sum"),
            s2_scar_cells=("s2_scar_frac", lambda s: int((s > 0).sum())),
        )
        .reset_index()
        .sort_values("critical_cells", ascending=False)
    )
    dist_tbl["critical_pct"] = (dist_tbl["critical_cells"] / dist_tbl["total_h3_cells"] * 100.0).round(2)
    dist_tbl["mean_risk_120mm"] = dist_tbl["mean_risk_120mm"].round(4)
    dist_tbl["mean_slope_p90"] = dist_tbl["mean_slope_p90"].round(2)
    dist_tbl.to_csv(res_dir / "hp_district_risk_summary.csv", index=False)

    hw_gdf = gpd.read_file(ctx.mode_export_dir / "hp_highway_criticality.geojson")
    hw_cols = [c for c in hw_gdf.columns if c != "geometry"]
    hw_df = pd.DataFrame(hw_gdf[hw_cols]).sort_values("criticality_score", ascending=False)
    hw_df.head(50).to_csv(res_dir / "hp_top50_chokepoints.csv", index=False)

    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.2), dpi=300)
    axes[0].barh(dist_tbl["district"], dist_tbl["critical_cells"], color="#dc2626", label="CRITICAL")
    axes[0].barh(dist_tbl["district"], dist_tbl["high_cells"], left=dist_tbl["critical_cells"], color="#f59e0b", label="HIGH")
    axes[0].invert_yaxis()
    axes[0].set_title("Himachal Pradesh District High & Critical H3 Cells")
    axes[0].set_xlabel("H3 Resolution 9 Cell Count (~0.1 km² per cell)")
    axes[0].legend()

    top_nh = hw_df[hw_df["is_priority_nh"] == 1].head(15) if "is_priority_nh" in hw_df.columns else hw_df.head(15)
    labels = [f"{r.get('name', 'NH')} ({int(r.get('isolated_settlements', 0))} sett.)" for _, r in top_nh.iterrows()]
    axes[1].barh(labels, top_nh["criticality_score"].tolist(), color="#7c2d12")
    axes[1].invert_yaxis()
    axes[1].set_title("Top-15 National Highway Corridor Choke Points")
    axes[1].set_xlabel("Composite Criticality Score")
    fig.tight_layout()
    fig.savefig(res_dir / "fig4_district_and_chokepoints.png", dpi=300)
    plt.close(fig)


def run_track1(n_trials: int = 80, force: bool = False) -> dict:
    ctx = load_context(mode="full")
    logger = setup_logger("stage8_track1_research", ctx.logs_dir)
    res_dir = ctx.mode_export_dir / "research"
    res_dir.mkdir(parents=True, exist_ok=True)
    out_json = res_dir / "research_summary.json"
    out_md = res_dir / "RESEARCH_REPORT.md"

    if not force and is_task_done(ctx.checkpoints_dir, "stage8_track1_research", [out_json, out_md]):
        logger.info("Skipping stage8_track1_research (checkpoint valid).")
        return {"status": "cached"}

    t0 = time.time()
    ablation_meta, scored_gdf, curves = _run_ablations_and_uncertainty(ctx, res_dir, n_trials, logger)
    hindcast_meta, cap_df = _run_temporal_hindcast(ctx, logger)
    patch_meta = _extract_eo_patches(ctx, res_dir, logger)
    _generate_figures_and_tables(ctx, res_dir, curves, ablation_meta["ablation"], hindcast_meta, cap_df, scored_gdf)

    summary = {
        "completed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runtime_s": round(time.time() - t0, 1),
        "ablation_and_conformal": ablation_meta,
        "temporal_hindcast_2023": hindcast_meta,
        "eo_patches": patch_meta,
    }
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    lines = [
        "# HIMA-LENS Research Evaluation & Thesis Benchmark Suite",
        "",
        "## 1. Physics vs ML Ablation (5-Fold HydroBASINS Spatial Block CV)",
        "| Configuration | Spatial ROC-AUC | PR-AUC | Brier Score |",
        "| :--- | :---: | :---: | :---: |",
    ]
    for name, m in ablation_meta["ablation"].items():
        lines.append(f"| {name} | `{m['roc_auc']:.4f}` | `{m['pr_auc']:.4f}` | `{m['brier']:.4f}` |")

    lines.extend([
        "",
        "## 2. Out-of-Time 2023 Monsoon Hindcast (Trained Strictly Pre-2023)",
        f"- **Training Positives (`<= 2022`):** `{hindcast_meta['train_pre2023_pos_cells']:,}` H3 cells",
        f"- **Unseen `2023` Monsoon Positives:** `{hindcast_meta['test_2023_unseen_pos_cells']:,}` H3 cells across `{hindcast_meta['test_unseen_state_cells']:,}` unseen cells",
        f"- **2023 Out-of-Time ROC-AUC:** `{hindcast_meta['roc_auc']:.4f}` | **PR-AUC:** `{hindcast_meta['pr_auc']:.4f}`",
        f"- **Top 10% Risk Area Capture:** `{hindcast_meta['capture_top_10pct']*100:.2f}%` of unseen 2023 landslides",
        f"- **Top 20% Risk Area Capture:** `{hindcast_meta['capture_top_20pct']*100:.2f}%` of unseen 2023 landslides",
        "",
        "## 3. Split Conformal Uncertainty Quantification (`90%` Coverage Target)",
        f"- **Conformal Nonconformity Quantile (`q90`):** `{ablation_meta['conformal_q90']}`",
        f"- **Ambiguous Statewide Cells Flagged for Field Review:** `{ablation_meta['ambiguous_state_cells']:,}`",
        "",
        "## 4. Multimodal `64x64` EO + Terrain Patch Dataset (`14` Channels @ `10m`)",
        f"- **Total Labeled Patches:** `{patch_meta['patch_count']:,}` (`{patch_meta['pos_patches']:,}` landslide / `{patch_meta['neg_patches']:,}` slope-matched negatives)",
        f"- **Tensor Shape:** `{patch_meta['shape']}` | **Size:** `{patch_meta['size_mb']} MB`",
    ])
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    mark_task_done(
        ctx.checkpoints_dir,
        "stage8_track1_research",
        "full",
        {"report": str(out_md), "json": str(out_json), "patches": str(res_dir / "hp_eo_patches_64x64_14ch.npz")},
        summary,
    )
    logger.info("Track 1 COMPLETE in %.1fs -> %s", summary["runtime_s"], res_dir)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Track 1: Hindcast, Ablations, Conformal Uncertainty & EO Patches")
    ap.add_argument("--trials", type=int, default=80)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    print(json.dumps(run_track1(n_trials=args.trials, force=args.force), indent=2))


if __name__ == "__main__":
    main()
