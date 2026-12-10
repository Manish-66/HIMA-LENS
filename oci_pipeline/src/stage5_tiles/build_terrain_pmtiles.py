from __future__ import annotations

import logging
import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from io import BytesIO
from pathlib import Path

import mercantile
import numpy as np
import rasterio
from PIL import Image
from rasterio import transform as rio_transform
from rasterio.enums import Resampling
from rasterio.warp import reproject, transform_bounds
from rio_rgbify.encoders import data_to_rgb

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_WEBMERC, run_cmd

logger = logging.getLogger("himalens.stage5.terrain")

_G_SRC: rasterio.DatasetReader | None = None


def _init_tile_worker(dem_path: str) -> None:
    global _G_SRC
    _G_SRC = rasterio.open(dem_path)


def _render_rgb_tile(tile_tuple: tuple[int, int, int]) -> tuple[int, int, int, bytes] | None:
    x, y, z = tile_tuple
    xy_bounds = mercantile.xy_bounds(x, y, z)
    dst_aff = rio_transform.from_bounds(xy_bounds.left, xy_bounds.bottom, xy_bounds.right, xy_bounds.top, 256, 256)

    out = np.full((256, 256), -9999.0, dtype="float32")
    reproject(
        rasterio.band(_G_SRC, 1),
        out,
        dst_transform=dst_aff,
        dst_crs=CRS_WEBMERC,
        src_nodata=_G_SRC.nodata if _G_SRC.nodata is not None else -9999.0,
        dst_nodata=-9999.0,
        resampling=Resampling.bilinear,
    )

    valid_mask = (out != -9999.0) & (~np.isnan(out))
    if not np.any(valid_mask):
        return None
    # Clamp nodata collar pixels cleanly to 0m rather than -9999m ocean pits
    elev = np.where(valid_mask, np.clip(out, -500.0, 9000.0), 0.0)
    rgb = data_to_rgb(elev, baseval=-10000.0, interval=0.1)

    with BytesIO() as buf:
        im = Image.fromarray(np.rollaxis(rgb, 0, 3))
        im.save(buf, format="webp", lossless=True)
        return (x, y, z, buf.getvalue())


def _build_terrain_mbtiles(dem_3857: Path, out_mbt: Path, min_z: int, max_z: int, workers: int) -> int:
    with rasterio.open(dem_3857) as src:
        w, s, e, n = transform_bounds(src.crs, "EPSG:4326", *src.bounds, densify_pts=21)

    tiles = [(t.x, t.y, t.z) for t in mercantile.tiles(w, s, e, n, range(min_z, max_z + 1))]
    logger.info("Encoding %d Terrain-RGB tiles (z%d-z%d) across %d workers...", len(tiles), min_z, max_z, workers)

    if out_mbt.exists():
        out_mbt.unlink()

    conn = sqlite3.connect(str(out_mbt))
    cur = conn.cursor()
    cur.execute("CREATE TABLE tiles (zoom_level integer, tile_column integer, tile_row integer, tile_data blob);")
    cur.execute("CREATE TABLE metadata (name text, value text);")
    meta_rows = [
        ("format", "webp"),
        ("name", "himalens_terrain_rgb"),
        ("description", "Copernicus GLO-30 Mapbox Terrain-RGB"),
        ("version", "1"),
        ("type", "baselayer"),
        ("minzoom", str(min_z)),
        ("maxzoom", str(max_z)),
        ("bounds", f"{w:.6f},{s:.6f},{e:.6f},{n:.6f}"),
    ]
    cur.executemany("INSERT INTO metadata (name, value) VALUES (?, ?);", meta_rows)

    written = 0
    if workers <= 1 or len(tiles) < 32:
        _init_tile_worker(str(dem_3857))
        for t in tiles:
            res = _render_rgb_tile(t)
            if res is not None:
                x, y, z, data = res
                tiley = (1 << z) - y - 1
                cur.execute("INSERT INTO tiles VALUES (?, ?, ?, ?);", (z, x, tiley, data))
                written += 1
    else:
        with ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_tile_worker,
            initargs=(str(dem_3857),),
        ) as pool:
            for res in pool.map(_render_rgb_tile, tiles, chunksize=16):
                if res is not None:
                    x, y, z, data = res
                    tiley = (1 << z) - y - 1
                    cur.execute("INSERT INTO tiles VALUES (?, ?, ?, ?);", (z, x, tiley, data))
                    written += 1

    conn.commit()
    conn.close()
    return written


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s5 = ctx.stage_dir("stage5")
    out_terrain = ctx.mode_export_dir / ctx.raw["tiles"]["terrain_archive"]

    if not force and is_task_done(ctx.checkpoints_dir, "stage5_terrain", [out_terrain]):
        logger.info("Skipping stage5_terrain (checkpoint valid).")
        return {"status": "cached"}

    dem_wgs = s1 / "hp_dem_30m_wgs84.tif"
    dem_3857 = s5 / "hp_dem_3857.tif"
    run_cmd([
        "gdalwarp", "-overwrite",
        "-t_srs", CRS_WEBMERC,
        "-srcnodata", "-9999", "-dstnodata", "-9999",
        "-r", "bilinear",
        "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE", "-co", "BIGTIFF=YES",
        str(dem_wgs), str(dem_3857),
    ])

    zmin = int(ctx.raw["tiles"].get("terrain_zoom_min", 6))
    zmax = int(ctx.raw["tiles"].get("terrain_zoom_max", 12))
    z13_limit_mb = float(ctx.raw["tiles"].get("terrain_zoom_13_max_mb", 1536))

    terrain_mbt = s5 / "hp_terrain_rgb.mbtiles"
    tile_count = _build_terrain_mbtiles(dem_3857, terrain_mbt, zmin, zmax, ctx.max_workers)

    base_mb = terrain_mbt.stat().st_size / (1024 ** 2)
    if base_mb < (z13_limit_mb * 0.25):
        terrain_mbt_13 = s5 / "hp_terrain_rgb_z13.mbtiles"
        try:
            cnt13 = _build_terrain_mbtiles(dem_3857, terrain_mbt_13, zmin, 13, ctx.max_workers)
            if (terrain_mbt_13.stat().st_size / (1024 ** 2)) <= z13_limit_mb:
                terrain_mbt = terrain_mbt_13
                zmax = 13
                tile_count = cnt13
        except Exception as exc:
            logger.warning("Zoom 13 Terrain-RGB skipped (%s); keeping z%d-%d.", exc, zmin, zmax)

    run_cmd(["pmtiles", "convert", str(terrain_mbt), str(out_terrain)])
    show_out = run_cmd(["pmtiles", "show", str(out_terrain)])
    logger.info("Terrain-RGB PMTiles summary:\n%s", show_out)

    # Multidirectional hillshade COG for high-contrast cartographic baseplates
    hillshade_tif = ctx.mode_export_dir / "hp_hillshade_cog.tif"
    run_cmd([
        "gdaldem", "hillshade",
        str(s1 / "hp_dem_30m_utm.tif"),
        str(s5 / "hillshade_raw.tif"),
        "-multidirectional", "-compute_edges",
        "-co", "TILED=YES", "-co", "COMPRESS=DEFLATE",
    ])
    run_cmd([
        "gdal_translate",
        str(s5 / "hillshade_raw.tif"),
        str(hillshade_tif),
        "-of", "COG",
        "-co", "COMPRESS=DEFLATE", "-co", "NUM_THREADS=ALL_CPUS",
    ])

    metrics = {
        "terrain_zoom_range": f"{zmin}-{zmax}",
        "terrain_tile_count": tile_count,
        "terrain_pmtiles_mb": round(out_terrain.stat().st_size / (1024 ** 2), 2),
        "hillshade_cog_mb": round(hillshade_tif.stat().st_size / (1024 ** 2), 2),
    }
    mark_task_done(
        ctx.checkpoints_dir,
        "stage5_terrain",
        ctx.mode,
        {"terrain_pmtiles": str(out_terrain), "hillshade_cog": str(hillshade_tif)},
        metrics,
    )
    return metrics
