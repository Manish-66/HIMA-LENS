#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.config import load_context, setup_logger
from src.stage5_tiles import build_terrain_pmtiles, build_vector_pmtiles


def run_stage5(mode: str, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage5_tiles", ctx.logs_dir)
    logger.info("Starting Stage 5 PMTiles generation (%s mode).", mode)
    return {
        "vectors": build_vector_pmtiles.run(ctx, force=force),
        "terrain": build_terrain_pmtiles.run(ctx, force=force),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 5: Vector & 3D Terrain-RGB PMTiles")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_stage5(args.mode, force=args.force), indent=2))


if __name__ == "__main__":
    main()
