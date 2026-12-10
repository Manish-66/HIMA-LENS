#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.common.config import load_context
from tests._gate_utils import assert_bounds_in_hp, assert_crs_epsg, assert_file_nonempty


def verify(mode: str) -> None:
    ctx = load_context(mode=mode)
    s2 = ctx.stage_dir("stage2")

    checks = {
        "slope_deg.tif": (0.0, 90.0),
        "twi.tif": (0.0, 35.0),
        "shalstab_qcrit_mm_day.tif": (0.0, 500.0),
        "dist_road_m.tif": (0.0, 100000.0),
        "dist_river_m.tif": (0.0, 100000.0),
    }
    for fname, (lo, hi) in checks.items():
        p = s2 / fname
        assert_file_nonempty(p)
        with rasterio.open(p) as src:
            assert_crs_epsg(src, 32643, fname)
            arr = src.read(1)
            valid = arr[(arr != src.nodata) & (~np.isnan(arr))] if src.nodata is not None else arr[~np.isnan(arr)]
            assert valid.size > 0, f"{fname} has zero valid pixels"
            assert valid.min() >= lo - 0.1 and valid.max() <= hi + 0.1, f"{fname} range [{valid.min()}, {valid.max()}] outside [{lo}, {hi}]"

    scars_pq = s2 / "hp_s2_scars_2022_2025.parquet"
    assert_file_nonempty(scars_pq)
    scars = gpd.read_parquet(scars_pq)
    assert_crs_epsg(scars, 4326, "hp_s2_scars")
    if not scars.empty:
        assert (scars["area_m2"] >= 400.0).all()
        assert_bounds_in_hp(scars, "hp_s2_scars")

    assert_file_nonempty(ctx.mode_export_dir / "physics_assumptions.md")
    print(f"[PASS Stage 2] mode={mode}, scars_detected={len(scars):,}, physics bounds verified.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
