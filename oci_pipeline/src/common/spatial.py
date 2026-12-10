from __future__ import annotations

import logging
import subprocess
import zipfile
from pathlib import Path
from typing import Iterable

import geopandas as gpd
from shapely.geometry import box

logger = logging.getLogger("himalens.spatial")

CRS_WGS84 = "EPSG:4326"
CRS_UTM43N = "EPSG:32643"
CRS_WEBMERC = "EPSG:3857"


def bbox_polygon_wgs84(bbox_cfg: dict, buffer_deg: float = 0.0) -> gpd.GeoDataFrame:
    geom = box(
        float(bbox_cfg["min_lon"]) - buffer_deg,
        float(bbox_cfg["min_lat"]) - buffer_deg,
        float(bbox_cfg["max_lon"]) + buffer_deg,
        float(bbox_cfg["max_lat"]) + buffer_deg,
    )
    return gpd.GeoDataFrame({"name": [bbox_cfg.get("name", "AOI")]}, geometry=[geom], crs=CRS_WGS84)


def buffered_boundary_utm(boundary_gdf: gpd.GeoDataFrame, buffer_km: float) -> gpd.GeoDataFrame:
    utm = boundary_gdf.to_crs(CRS_UTM43N)
    if buffer_km > 0:
        utm = utm.copy()
        utm["geometry"] = utm.geometry.buffer(buffer_km * 1000.0)
    return utm


def run_cmd(cmd: list[str], env: dict[str, str] | None = None) -> str:
    logger.info("Running: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout


def extract_lpkx(lpkx_path: Path, out_dir: Path) -> Path:
    """Unpack an ArcGIS .lpkx (7z or zip) container cleanly into out_dir if not already extracted."""
    marker = out_dir / ".extracted.done"
    if marker.exists() and out_dir.exists():
        return out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(lpkx_path, "rb") as f:
        magic = f.read(6)
    if magic.startswith(b"7z\xbc\xaf\x27\x1c"):
        run_cmd(["7z", "x", "-y", f"-o{out_dir}", str(lpkx_path)])
    else:
        with zipfile.ZipFile(lpkx_path, "r") as zf:
            zf.extractall(out_dir)
    marker.write_text("ok\n", encoding="utf-8")
    return out_dir


def find_first_matching(root: Path, suffixes: Iterable[str]) -> Path | None:
    suffixes_l = tuple(s.lower() for s in suffixes)
    for p in root.rglob("*"):
        if p.name.lower().endswith(suffixes_l):
            return p
    return None
