from __future__ import annotations

import logging
import urllib.request
from pathlib import Path

import geopandas as gpd

from src.common.checkpoint import is_task_done, mark_task_done, retry_with_backoff
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N, CRS_WGS84, bbox_polygon_wgs84, buffered_boundary_utm

logger = logging.getLogger("himalens.stage1.boundaries")


def _get_aoi_gdf(ctx: PipelineContext) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    districts = gpd.read_parquet(ctx.clean_dir / "hp_districts.parquet").to_crs(CRS_WGS84)
    if ctx.mode == "test":
        bbox_gdf = bbox_polygon_wgs84(ctx.bbox, buffer_deg=0.0)
        clipped = gpd.clip(districts, bbox_gdf)
        if clipped.empty:
            clipped = bbox_gdf.assign(district_name="Mandi")
        return clipped.reset_index(drop=True), bbox_gdf
    return districts.reset_index(drop=True), districts.dissolve().reset_index(drop=True)


@retry_with_backoff(max_attempts=3, base_delay_s=2.0)
def _try_download_hydrobasins(out_zip: Path) -> bool:
    # HydroSHEDS / HydroBASINS Asia Level 07 standard shapefile endpoint
    url = "https://data.hydrosheds.org/file/hydrobasins/standard/hybas_as_lev07_v1c.zip"
    req = urllib.request.Request(url, headers={"User-Agent": "HIMA-LENS-Pipeline/1.0"})
    with urllib.request.urlopen(req, timeout=45) as resp, open(out_zip, "wb") as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
    return out_zip.exists() and out_zip.stat().st_size > 10000


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    out_dist = s1 / "aoi_districts.parquet"
    out_wgs = s1 / "aoi_boundary_wgs84.parquet"
    out_utm_buf = s1 / "aoi_buffered_utm.parquet"
    out_basins = s1 / "aoi_hydrobasins.parquet"

    if not force and is_task_done(ctx.checkpoints_dir, "stage1_boundaries", [out_dist, out_wgs, out_utm_buf]):
        logger.info("Skipping stage1_boundaries (checkpoint valid).")
        return {"status": "cached"}

    aoi_dist, aoi_wgs = _get_aoi_gdf(ctx)
    aoi_dist.to_parquet(out_dist, index=False)
    aoi_wgs.to_parquet(out_wgs, index=False)

    buf_km = float(ctx.bbox.get("buffer_km", 10.0))
    utm_buf = buffered_boundary_utm(aoi_wgs, buf_km)
    utm_buf.to_parquet(out_utm_buf, index=False)

    hydro_status = "dem_watershed_fallback"
    hybas_zip = ctx.raw_dir / "hybas_as_lev07_v1c.zip"
    try:
        if not hybas_zip.exists():
            _try_download_hydrobasins(hybas_zip)
        if hybas_zip.exists():
            hy = gpd.read_file(f"zip://{hybas_zip}").to_crs(CRS_WGS84)
            hy_clip = gpd.sjoin(hy, aoi_wgs[["geometry"]], how="inner", predicate="intersects").drop(columns=["index_right"])
            if not hy_clip.empty:
                hy_clip.to_crs(CRS_UTM43N).to_parquet(out_basins, index=False)
                hydro_status = f"hydrobasins_lev07 ({len(hy_clip)} basins)"
    except Exception as exc:
        logger.warning("HydroBASINS download unavailable (%s); Stage 2 will derive basins from DEM.", exc)

    metrics = {
        "mode": ctx.mode,
        "districts_count": len(aoi_dist),
        "buffer_km": buf_km,
        "hydrobasins": hydro_status,
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage1_boundaries",
        ctx.mode,
        {"districts": str(out_dist), "aoi_wgs": str(out_wgs), "aoi_utm_buf": str(out_utm_buf)},
        metrics,
    )
    return metrics
