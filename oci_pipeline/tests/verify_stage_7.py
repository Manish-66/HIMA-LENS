#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.common.config import load_context
from tests._gate_utils import assert_file_nonempty


def verify(mode: str) -> None:
    ctx = load_context(mode=mode)
    ed = ctx.mode_export_dir
    for req in [
        ed / "MANIFEST.json",
        ed / "SHA256SUMS.txt",
        ed / "download_to_local.sh",
        ed / "day5_cleanup_checklist.md",
        ed / "integration" / "fastapi_h3_risk_router.py",
        ed / "integration" / "maplibre_himalens_layers.ts",
    ]:
        assert_file_nonempty(req)

    manifest = json.loads((ed / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["total_size_gb"] < 15.0, f"Export bundle exceeded 15 GB target: {manifest['total_size_gb']} GB"
    print(f"[PASS Stage 7] mode={mode}, files={manifest['file_count']}, total_size={manifest['total_size_gb']} GB")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
