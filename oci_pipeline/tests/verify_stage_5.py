#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.common.config import load_context
from src.common.spatial import run_cmd
from tests._gate_utils import assert_file_nonempty


def verify(mode: str) -> None:
    ctx = load_context(mode=mode)
    vec = ctx.mode_export_dir / ctx.raw["tiles"]["vector_archive"]
    ter = ctx.mode_export_dir / ctx.raw["tiles"]["terrain_archive"]

    assert_file_nonempty(vec)
    assert_file_nonempty(ter)

    vec_info = run_cmd(["pmtiles", "show", str(vec)])
    ter_info = run_cmd(["pmtiles", "show", str(ter)])
    assert "h3_risk" in vec_info, "Vector PMTiles missing h3_risk layers"
    print(f"[PASS Stage 5] mode={mode}, vectors={vec.stat().st_size/(1024**2):.2f} MB, terrain={ter.stat().st_size/(1024**2):.2f} MB")
    assert len(ter_info) > 20


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
