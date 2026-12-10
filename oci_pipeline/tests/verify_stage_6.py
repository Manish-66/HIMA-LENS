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
    out_jsonl = ctx.mode_export_dir / "hp_top5000_briefings.jsonl"
    if not out_jsonl.exists():
        print(f"[SKIP Stage 6] mode={mode} (OCI GenAI stage not enabled/configured).")
        return
    assert_file_nonempty(out_jsonl)
    lines = [json.loads(l) for l in out_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) > 0
    assert {"h3_id", "risk_summary", "immediate_field_action"}.issubset(lines[0].keys())
    print(f"[PASS Stage 6] mode={mode}, briefings={len(lines):,}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["test", "full"], default="test")
    verify(ap.parse_args().mode)
