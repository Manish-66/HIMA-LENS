#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import geopandas as gpd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.common.config import load_context
from tests._gate_utils import assert_bounds_in_hp, assert_file_nonempty


def verify(mode: str) -> None:
    ctx = load_context(mode=mode)
    crit = ctx.mode_export_dir / "hp_highway_criticality.geojson"
    iso = ctx.mode_export_dir / "hp_hospital_isochrones.geojson"

    assert_file_nonempty(crit)
    assert_file_nonempty(iso)

    crit_gdf = gpd.read_file(crit)
    iso_gdf = gpd.read_file(iso)
    assert len(crit_gdf) > 0, "Zero critical highway corridors output"
    assert crit_gdf["criticality_score"].between(0.0, 1.0).all()
    assert_bounds_in_hp(crit_gdf, "hp_highway_criticality")
    if not iso_gdf.empty:
        assert set(iso_gdf["minutes"].tolist()).issubset({30, 60, 120})
        assert_bounds_in_hp(iso_gdf, "hp_hospital_isochrones")

    print(f"[PASS Stage 4] mode={mode}, corridors={len(crit_gdf):,}, isochrone_bands={len(iso_gdf)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
