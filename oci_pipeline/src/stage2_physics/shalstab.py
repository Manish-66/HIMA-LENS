from __future__ import annotations

import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from scipy.spatial import cKDTree

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import PipelineContext
from src.common.spatial import CRS_UTM43N

logger = logging.getLogger("himalens.stage2.shalstab")

# Physical rock mechanics priors matching HIMA-LENS core/geology_engine.py
LITHOLOGY_PRIORS = [
    (("quartzite", "granite", "gneiss", "basalt", "gabbro", "granitoid"), 38.0, 22.0),
    (("dolomite", "limestone", "marble"), 35.0, 16.0),
    (("sandstone", "conglomerate", "siltstone"), 32.0, 10.0),
    (("schist", "amphibolite"), 30.0, 9.0),
    (("phyllite", "slate", "shale", "claystone", "mudstone"), 27.0, 6.0),
]

# ESA WorldCover 2021 effective root cohesion bonus (kPa)
ROOT_COHESION_KPA = {
    10: 12.0,  # Tree cover
    20: 4.5,   # Shrubland
    30: 2.5,   # Grassland
    40: 1.5,   # Cropland
    50: 0.0,   # Built-up
    60: 0.0,   # Bare / sparse vegetation
    70: 0.0,   # Snow and ice
    80: 0.0,   # Permanent water
    90: 1.0,   # Herbaceous wetland
}


def _lithology_to_phi_c(rock_text: str) -> tuple[float, float]:
    low = (rock_text or "").lower()
    for keywords, phi, c_kpa in LITHOLOGY_PRIORS:
        if any(k in low for k in keywords):
            return phi, c_kpa
    return 31.0, 8.0


def _build_bhukosh_kdtree(ctx: PipelineContext) -> tuple[cKDTree | None, np.ndarray, np.ndarray]:
    bhu_pq = ctx.clean_dir / "hp_bhukosh_geology.parquet"
    if not bhu_pq.exists():
        return None, np.array([]), np.array([])
    bhu = gpd.read_parquet(bhu_pq).to_crs(CRS_UTM43N)
    if bhu.empty:
        return None, np.array([]), np.array([])
    coords = np.column_stack([bhu.geometry.x.to_numpy(), bhu.geometry.y.to_numpy()])
    phis = np.zeros(len(bhu), dtype="float32")
    cs = np.zeros(len(bhu), dtype="float32")
    for idx, txt in enumerate(bhu["geology"].astype(str)):
        p, c = _lithology_to_phi_c(txt)
        phis[idx] = p
        cs[idx] = c
    return cKDTree(coords), phis, cs


def _write_assumptions_doc(ctx: PipelineContext, out_md: Path) -> None:
    cfg = ctx.raw["physics"]["shalstab"]
    content = f"""# HIMA-LENS SHALSTAB Infinite-Slope Physics Documentation

Generated automatically by Stage 2 (`src/stage2_physics/shalstab.py`).

## 1. Governing Equation (Montgomery & Dietrich, 1994)
At soil depth $z = {cfg['soil_depth_m']}\\text{{ m}}$, soil unit weight $\\gamma_s = {cfg['soil_unit_weight_kn_m3']}\\text{{ kN/m}}^3$, water unit weight $\\gamma_w = {cfg['water_unit_weight_kn_m3']}\\text{{ kN/m}}^3$, and lateral transmissivity $T = {cfg['transmissivity_m2_day']}\\text{{ m}}^2/\\text{{day}}$:

$$m_{{\\text{{crit}}}} = \\frac{{\\gamma_s}}{{\\gamma_w}}\\left(1 - \\frac{{\\tan\\beta}}{{\\tan\\phi'}}\\right) + \\frac{{C'}}{{\\gamma_w z \\cos^2\\beta \\tan\\phi'}}$$

$$q_{{\\text{{crit}}}} = \\frac{{T \\sin\\beta}}{{a}} \\cdot \\operatorname{{clip}}(m_{{\\text{{crit}}}}, 0, 1) \\times 1000\\quad [\\text{{mm/day}}]$$

## 2. Spatially Varying Geotechnical Parameter Priors
- **Effective Friction Angle ($\\phi'$):** Coupled from ISRIC SoilGrids (250m sand/clay ratio: $26^\\circ$ clay-rich to $36^\\circ$ sandy colluvium) blended with GSI Bhukosh bedrock geology (`bhukosh_geology_index.json`, 934 stations):
  - Quartzite/Granite/Gneiss: $38^\\circ$
  - Dolomite/Limestone: $35^\\circ$
  - Sandstone/Siltstone: $32^\\circ$
  - Schist: $30^\\circ$
  - Phyllite/Slate/Shale: $27^\\circ$
- **Effective Cohesion ($C'$):** Sum of SoilGrids clay cohesion + Bhukosh bedrock matrix cohesion + ESA WorldCover 2021 root cohesion bonus:
  - Forest (`10`): $+12.0\\text{{ kPa}}$
  - Shrubland (`20`): $+4.5\\text{{ kPa}}$
  - Grassland (`30`): $+2.5\\text{{ kPa}}$
  - Bare/Scree (`60`) & Built-up (`50`): $0.0\\text{{ kPa}}$

## 3. Physical Bounds & Regime Flags
- `q_crit == 0`: Unconditionally unstable even when dry ($m_{{\\text{{crit}}}} \\le 0$).
- `q_crit >= 500 mm/day`: Unconditionally stable under steady saturation ($m_{{\\text{{crit}}}} \\ge 1$), capped at $500\\text{{ mm/day}}$.
- $\\tan\\beta$ clamped to $\\ge {cfg['min_tan_slope']}$.
"""
    out_md.write_text(content, encoding="utf-8")


def run(ctx: PipelineContext, force: bool = False) -> dict:
    s1 = ctx.stage_dir("stage1")
    s2 = ctx.stage_dir("stage2")

    out_qcrit = s2 / "shalstab_qcrit_mm_day.tif"
    out_logqt = s2 / "shalstab_log_qt.tif"
    out_md = ctx.mode_export_dir / "physics_assumptions.md"

    if not force and is_task_done(ctx.checkpoints_dir, "stage2_shalstab", [out_qcrit, out_logqt, out_md]):
        logger.info("Skipping stage2_shalstab (checkpoint valid).")
        return {"status": "cached"}

    cfg = ctx.raw["physics"]["shalstab"]
    z = float(cfg["soil_depth_m"])
    gamma_s = float(cfg["soil_unit_weight_kn_m3"])
    gamma_w = float(cfg["water_unit_weight_kn_m3"])
    T = float(cfg["transmissivity_m2_day"])
    min_tan = float(cfg["min_tan_slope"])

    tree, bhu_phi, bhu_c = _build_bhukosh_kdtree(ctx)

    slope_tif = s2 / "slope_deg.tif"
    sca_tif = s2 / "specific_catchment_area.tif"
    wc_tif = s1 / "hp_worldcover_30m_utm.tif"
    clay_tif = s1 / "hp_soil_clay_30m_utm.tif"
    sand_tif = s1 / "hp_soil_sand_30m_utm.tif"

    with (
        rasterio.open(slope_tif) as src_s,
        rasterio.open(sca_tif) as src_a,
        rasterio.open(wc_tif) as src_w,
        rasterio.open(clay_tif) as src_cl,
        rasterio.open(sand_tif) as src_sa,
    ):
        prof = src_s.profile.copy()
        prof.update(dtype="float32", nodata=-9999.0, compress="deflate", tiled=True, BIGTIFF="YES")
        h, w = src_s.height, src_s.width
        transform = src_s.transform
        s_nd, a_nd = src_s.nodata, src_a.nodata

        q_vals = []
        with rasterio.open(out_qcrit, "w", **prof) as dst_q, rasterio.open(out_logqt, "w", **prof) as dst_l:
            for r0 in range(0, h, 512):
                r1 = min(h, r0 + 512)
                win = rasterio.windows.Window(0, r0, w, r1 - r0)
                slp = src_s.read(1, window=win).astype("float64")
                sca = src_a.read(1, window=win).astype("float64")
                wc = src_w.read(1, window=win)
                clay = src_cl.read(1, window=win).astype("float64")  # SoilGrids g/kg (0-1000)
                sand = src_sa.read(1, window=win).astype("float64")

                bad = (slp == s_nd) | np.isnan(slp) | (sca == a_nd) | np.isnan(sca) | (sca <= 0)
                # Normalize SoilGrids g/kg -> fraction [0, 1]
                clay_f = np.clip(np.where(clay > 0, clay / 1000.0, 0.25), 0.05, 0.70)
                sand_f = np.clip(np.where(sand > 0, sand / 1000.0, 0.40), 0.05, 0.85)

                soil_phi = 26.0 + 11.0 * sand_f - 4.0 * clay_f
                soil_c_kpa = 2.0 + 18.0 * clay_f

                if tree is not None:
                    rows_idx, cols_idx = np.meshgrid(np.arange(r0, r1), np.arange(w), indexing="ij")
                    xs = transform.c + (cols_idx + 0.5) * transform.a
                    ys = transform.f + (rows_idx + 0.5) * transform.e
                    _, nn_idx = tree.query(np.column_stack([xs.ravel(), ys.ravel()]))
                    rock_phi = bhu_phi[nn_idx].reshape(slp.shape)
                    rock_c = bhu_c[nn_idx].reshape(slp.shape)
                    phi_deg = np.clip(0.55 * soil_phi + 0.45 * rock_phi, 22.0, 45.0)
                    base_c_kpa = 0.5 * soil_c_kpa + 0.5 * rock_c
                else:
                    phi_deg = np.clip(soil_phi, 24.0, 40.0)
                    base_c_kpa = soil_c_kpa

                root_c = np.zeros_like(slp)
                for cls_id, bonus in ROOT_COHESION_KPA.items():
                    root_c[wc == cls_id] = bonus
                total_c_kpa = np.clip(base_c_kpa + root_c, 1.0, 45.0)

                beta = np.deg2rad(np.where(bad, 1.0, slp))
                sin_b = np.maximum(np.sin(beta), min_tan)
                cos_b = np.maximum(np.cos(beta), 0.1)
                tan_b = np.maximum(np.tan(beta), min_tan)
                tan_phi = np.tan(np.deg2rad(phi_deg))

                m_crit = (gamma_s / gamma_w) * (1.0 - (tan_b / tan_phi)) + (total_c_kpa / (gamma_w * z * (cos_b ** 2) * tan_phi))
                m_clipped = np.clip(m_crit, 0.0, 1.0)
                a_safe = np.maximum(np.where(bad, 30.0, sca), 1.0)

                q_m_day = (T * sin_b / a_safe) * m_clipped
                q_mm_day = np.where(m_crit <= 0.0, 0.0, np.where(m_crit >= 1.0, 500.0, np.clip(q_m_day * 1000.0, 0.0, 500.0)))
                log_qt = np.log10(np.maximum(q_m_day / T, 1e-6))

                q_out = np.where(bad, -9999.0, q_mm_day).astype("float32")
                l_out = np.where(bad, -9999.0, log_qt).astype("float32")
                dst_q.write(q_out, 1, window=win)
                dst_l.write(l_out, 1, window=win)

                valid_q = q_out[~bad]
                if valid_q.size > 0:
                    q_vals.append(float(np.median(valid_q)))

    _write_assumptions_doc(ctx, out_md)
    metrics = {"median_qcrit_mm_day": round(float(np.median(q_vals)) if q_vals else 0.0, 2)}
    mark_task_done(
        ctx.checkpoints_dir,
        "stage2_shalstab",
        ctx.mode,
        {"qcrit": str(out_qcrit), "log_qt": str(out_logqt), "assumptions_md": str(out_md)},
        metrics,
    )
    return metrics
