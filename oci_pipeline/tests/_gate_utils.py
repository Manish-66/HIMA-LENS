from __future__ import annotations

import sys
from pathlib import Path

import geopandas as gpd

HP_BOUNDS = (75.2, 30.0, 79.4, 33.6)


def assert_file_nonempty(path: Path) -> None:
    assert path.exists(), f"Missing required file: {path}"
    assert path.stat().st_size > 0, f"Empty file: {path}"


def assert_crs_epsg(obj, expected_epsg: int, label: str = "dataset") -> None:
    crs = obj.crs
    assert crs is not None, f"{label} missing CRS"
    epsg = crs.to_epsg()
    assert epsg == expected_epsg, f"{label} expected EPSG:{expected_epsg}, got EPSG:{epsg} ({crs})"


def assert_bounds_in_hp(gdf: gpd.GeoDataFrame, label: str) -> None:
    if gdf.empty:
        raise AssertionError(f"{label} is empty!")
    wgs = gdf.to_crs("EPSG:4326")
    minx, miny, maxx, maxy = wgs.total_bounds
    assert minx >= HP_BOUNDS[0] and maxx <= HP_BOUNDS[2], f"{label} longitude out of HP bounds: {minx:.3f}..{maxx:.3f}"
    assert miny >= HP_BOUNDS[1] and maxy <= HP_BOUNDS[3], f"{label} latitude out of HP bounds: {miny:.3f}..{maxy:.3f}"
