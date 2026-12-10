#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.config import load_context, setup_logger
from src.stage2_physics import proximity, scar_detection, shalstab, terrain_hydrology


def run_stage2(mode: str, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage2_physics", ctx.logs_dir)
    logger.info("Starting Stage 2 physics & scar detection (%s mode).", mode)

    results = {}
    results["terrain_hydrology"] = terrain_hydrology.run(ctx, force=force)
    results["shalstab"] = shalstab.run(ctx, force=force)
    results["proximity"] = proximity.run(ctx, force=force)
    results["scar_detection"] = scar_detection.run(ctx, force=force)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 2: Physics, Hydrology & Sentinel-2 Scars")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    res = run_stage2(args.mode, force=args.force)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
