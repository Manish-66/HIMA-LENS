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
    s1 = ctx.stage_dir("stage1")

    for rname in ["hp_dem_30m_utm.tif", "hp_worldcover_30m_utm.tif", "hp_soil_clay_30m_utm.tif", "mean_jjas_monsoon_mm.tif", "p95_daily_rain_mm.tif"]:
        rp = s1 / rname
        assert_file_nonempty(rp)
        with rasterio.open(rp) as src:
            assert_crs_epsg(src, 32643, rname)
            arr = src.read(1)
            assert arr.size > 0

    with rasterio.open(s1 / "hp_dem_30m_utm.tif") as dem:
        z = dem.read(1)
        valid = z[z != dem.nodata] if dem.nodata is not None else z
        assert valid.min() >= 150.0 and valid.max() <= 7200.0, f"Unexpected HP DEM elevation bounds: {valid.min()}..{valid.max()}"

    for vname in ["hp_roads.parquet", "hp_rivers.parquet", "hp_settlements.parquet"]:
        vp = s1 / vname
        assert_file_nonempty(vp)
        gdf = gpd.read_parquet(vp)
        assert_crs_epsg(gdf, 4326, vname)
        if vname == "hp_roads.parquet":
            assert len(gdf) > 100
            assert_bounds_in_hp(gdf, vname)

    s2_files = list((s1 / "sentinel2").glob("s2_*_10m_utm.tif"))
    assert len(s2_files) >= 2, f"Expected >= 2 Sentinel-2 composites, found {len(s2_files)}"
    print(f"[PASS Stage 1] mode={mode}, S2 composites={len(s2_files)}, all CRS & elevation checks passed.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
