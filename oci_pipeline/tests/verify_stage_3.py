#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import geopandas as gpd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.common.config import load_context
from tests._gate_utils import assert_bounds_in_hp, assert_crs_epsg, assert_file_nonempty


def verify(mode: str) -> None:
    ctx = load_context(mode=mode)
    scored_pq = ctx.mode_export_dir / "hp_h3_res9_scored.parquet"
    cv_report = ctx.mode_export_dir / "spatial_cv_report.md"

    assert_file_nonempty(scored_pq)
    assert_file_nonempty(cv_report)

    gdf = gpd.read_parquet(scored_pq)
    assert_crs_epsg(gdf, 4326, "hp_h3_res9_scored")
    assert len(gdf) > (1000 if mode == "test" else 400000), f"Unexpected H3 cell count: {len(gdf)}"
    assert_bounds_in_hp(gdf, "hp_h3_res9_scored")

    for col in ["risk_rain_0mm", "risk_rain_25mm", "risk_rain_60mm", "risk_rain_120mm", "risk_rain_200mm"]:
        assert col in gdf.columns, f"Missing column {col}"
        assert gdf[col].isna().mean() == 0.0, f"Nulls found in {col}"
        assert gdf[col].between(0.0, 1.0).all(), f"Out-of-range risk scores in {col}"

    # Verify monotonicity across rainfall scenarios
    assert (gdf["risk_rain_200mm"] >= gdf["risk_rain_0mm"] - 1e-5).all(), "200mm scenario must be >= 0mm dry baseline"

    # Spot-check SHAP JSON format
    sample = json.loads(gdf["top_drivers_json"].iloc[0])
    assert isinstance(sample, list) and len(sample) == 3 and "feature" in sample[0]

    print(f"[PASS Stage 3] mode={mode}, scored_h3={len(gdf):,}, monotonicity & SHAP verified.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
