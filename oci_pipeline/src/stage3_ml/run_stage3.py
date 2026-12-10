#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.config import load_context, setup_logger
from src.stage3_ml import build_h3_cube, rainfall_and_shap, train_spatial_cv


def run_stage3(mode: str, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage3_ml", ctx.logs_dir)
    logger.info("Starting Stage 3 H3 Cube, Spatial-CV ML & TreeSHAP (%s mode).", mode)

    results = {}
    results["h3_cube"] = build_h3_cube.run(ctx, force=force)
    results["train_cv"] = train_spatial_cv.run(ctx, force=force)
    results["rainfall_shap"] = rainfall_and_shap.run(ctx, force=force)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 3: H3 Res 9 ML & TreeSHAP")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    res = run_stage3(args.mode, force=args.force)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
