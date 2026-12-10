#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import geopandas as gpd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.common.config import load_context
from tests._gate_utils import assert_bounds_in_hp, assert_crs_epsg, assert_file_nonempty


def verify(mode: str) -> None:
    ctx = load_context(mode=mode)
    pts_pq = ctx.clean_dir / "hp_landslides_clean.parquet"
    polys_pq = ctx.clean_dir / "hp_landslide_polygons_clean.parquet"
    dist_pq = ctx.clean_dir / "hp_districts.parquet"

    for p in (pts_pq, polys_pq, dist_pq):
        assert_file_nonempty(p)

    pts = gpd.read_parquet(pts_pq)
    polys = gpd.read_parquet(polys_pq)
    dists = gpd.read_parquet(dist_pq)

    assert len(pts) >= 14000, f"Expected >= 14,000 landslide points, got {len(pts)}"
    assert len(polys) >= 16500, f"Expected >= 16,500 landslide polygons in HP+5km, got {len(polys)}"
    assert len(dists) == 12, f"Expected 12 HP districts, got {len(dists)}"
    assert_crs_epsg(pts, 4326, "hp_landslides_clean")
    assert pts["lat"].isna().mean() == 0.0 and pts["lon"].isna().mean() == 0.0
    assert_bounds_in_hp(pts, "hp_landslides_clean")
    assert_bounds_in_hp(polys, "hp_landslide_polygons_clean")
    print(f"[PASS Stage 0] points={len(pts):,}, polygons={len(polys):,}, districts={len(dists)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
