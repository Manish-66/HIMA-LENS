#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.config import load_context, setup_logger
from src.stage4_routing import highway_criticality, hospital_isochrones
from src.stage4_routing.graph_builder import build_routable_graph


def run_stage4(mode: str, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage4_routing", ctx.logs_dir)
    logger.info("Starting Stage 4 Highway Criticality & Hospital Isochrones (%s mode).", mode)

    bundle = build_routable_graph(ctx)
    res_crit = highway_criticality.run(ctx, bundle=bundle, force=force)
    res_iso = hospital_isochrones.run(ctx, bundle=bundle, force=force)
    return {"criticality": res_crit, "isochrones": res_iso}


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 4: Highway Criticality & Isochrones")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_stage4(args.mode, force=args.force), indent=2))


if __name__ == "__main__":
    main()
