#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.config import load_context, setup_logger
from src.stage1_ingest import (
    ingest_boundaries,
    ingest_dem,
    ingest_osm,
    ingest_rainfall,
    ingest_sentinel2,
    ingest_soilgrids,
    ingest_worldcover,
)


def run_stage1(mode: str, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage1_ingest", ctx.logs_dir)
    logger.info("Starting Stage 1 ingestion (%s mode) with %d workers.", mode, ctx.max_workers)

    results = {}
    results["boundaries"] = ingest_boundaries.run(ctx, force=force)
    results["dem"] = ingest_dem.run(ctx, force=force)
    results["worldcover"] = ingest_worldcover.run(ctx, force=force)
    results["soilgrids"] = ingest_soilgrids.run(ctx, force=force)
    results["osm"] = ingest_osm.run(ctx, force=force)
    results["rainfall"] = ingest_rainfall.run(ctx, force=force)
    results["sentinel2"] = ingest_sentinel2.run(ctx, force=force)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 1: Himachal Pradesh Open Data Ingestion")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    res = run_stage1(args.mode, force=args.force)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
