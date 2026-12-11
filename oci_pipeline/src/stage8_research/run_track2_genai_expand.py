#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import docx
import geopandas as gpd
import numpy as np
import oci
import pandas as pd
from pypdf import PdfReader
from sklearn.feature_extraction.text import TfidfVectorizer

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import load_context, setup_logger
from src.stage6_genai.oci_rag_and_briefings import (
    _generate_single_briefing,
    _init_oci_clients,
    _select_working_chat_model,
)


def _extract_all_manual_chunks(doc_dir: Path, logger) -> list[dict]:
    chunks: list[dict] = []
    if not doc_dir.exists():
        return chunks

    for pdf_path in sorted(doc_dir.glob("*.pdf")):
        try:
            reader = PdfReader(str(pdf_path))
            for p_idx, page in enumerate(reader.pages):
                txt = (page.extract_text() or "").strip()
                if len(txt) < 80:
                    continue
                for start in range(0, len(txt), 900):
                    snippet = txt[start : start + 1000].strip()
                    if len(snippet) >= 60:
                        chunks.append({"doc_name": pdf_path.name, "page": p_idx + 1, "chunk_text": snippet})
        except Exception as exc:
            logger.warning("Failed parsing PDF %s: %s", pdf_path.name, exc)

    for docx_path in sorted(doc_dir.glob("*.docx")):
        try:
            doc = docx.Document(str(docx_path))
            parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            for tbl in doc.tables:
                for row in tbl.rows:
                    row_txt = " | ".join(c.text.strip() for c in row.cells if c.text and c.text.strip())
                    if row_txt:
                        parts.append(row_txt)
            full_txt = "\n".join(parts)
            for idx, start in enumerate(range(0, len(full_txt), 900), start=1):
                snippet = full_txt[start : start + 1000].strip()
                if len(snippet) >= 60:
                    chunks.append({"doc_name": docx_path.name, "page": idx, "chunk_text": snippet})
        except Exception as exc:
            logger.warning("Failed parsing DOCX %s: %s", docx_path.name, exc)

    return chunks


def _chunk_key(c: dict) -> str:
    raw = f"{c['doc_name']}|{c['page']}|{c['chunk_text']}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def run_track2(target_cells: int = 30000, max_concurrent: int = 10, force: bool = False) -> dict:
    ctx = load_context(mode="full")
    logger = setup_logger("stage8_track2_genai", ctx.logs_dir)

    out_rag = ctx.mode_export_dir / "hp_ddmp_rag_embeddings.parquet"
    old_jsonl = ctx.mode_export_dir / "hp_top5000_briefings.jsonl"
    out_jsonl = ctx.mode_export_dir / f"hp_top{target_cells}_briefings.jsonl"
    out_sqlite = ctx.mode_export_dir / f"hp_top{target_cells}_briefings.sqlite"

    ckpt_key = "stage8_track2_91k" if target_cells >= 90000 else "stage8_track2_genai"
    if not force and is_task_done(ctx.checkpoints_dir, ckpt_key, [out_rag, out_jsonl, out_sqlite]):
        logger.info("Skipping %s (checkpoint valid).", ckpt_key)
        return {"status": "cached"}

    genai_client, probe_client, compartment_id, _, model_caps = _init_oci_clients(ctx, logger)
    if genai_client is None:
        raise RuntimeError("OCI GenAI auth unavailable for Track 2.")

    # 1. Expand RAG embeddings across all PDFs & DOCX engineering standards
    chunks = _extract_all_manual_chunks(ctx.inputs_dir / "ddmp_pdfs", logger)
    cached_vecs: dict[str, list[float]] = {}
    if out_rag.exists() and not force:
        old_df = pd.read_parquet(out_rag)
        for _, r in old_df.iterrows():
            k = _chunk_key({"doc_name": r["doc_name"], "page": int(r["page"]), "chunk_text": r["chunk_text"]})
            cached_vecs[k] = list(r["embedding"])

    embed_models = [name for name, caps in model_caps.items() if "TEXT_EMBEDDINGS" in caps or "embed" in name.lower()]
    pref_emb = ctx.raw["oci_genai"].get("embed_model", "cohere.embed-v4.0")
    embed_model = pref_emb if pref_emb in embed_models else embed_models[0]

    to_embed_idx = [i for i, c in enumerate(chunks) if _chunk_key(c) not in cached_vecs]
    logger.info("RAG docs: %d total chunks (%d cached, %d new to embed via %s)", len(chunks), len(chunks) - len(to_embed_idx), len(to_embed_idx), embed_model)

    for start in range(0, len(to_embed_idx), 48):
        batch_ids = to_embed_idx[start : start + 48]
        batch_texts = [chunks[i]["chunk_text"] for i in batch_ids]
        for attempt in range(4):
            try:
                req = oci.generative_ai_inference.models.EmbedTextDetails(
                    inputs=batch_texts,
                    serving_mode=oci.generative_ai_inference.models.OnDemandServingMode(model_id=embed_model),
                    compartment_id=compartment_id,
                    input_type="SEARCH_DOCUMENT",
                    truncate="END",
                )
                resp = genai_client.embed_text(req)
                for idx_local, emb in zip(batch_ids, resp.data.embeddings):
                    cached_vecs[_chunk_key(chunks[idx_local])] = list(emb)
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)

    rag_df = pd.DataFrame(chunks)
    rag_df["embedding"] = [cached_vecs[_chunk_key(c)] for c in chunks]
    rag_df.to_parquet(out_rag, index=False)
    logger.info("Saved expanded RAG embeddings: %d chunks across %d docs -> %s", len(rag_df), rag_df["doc_name"].nunique(), out_rag)

    rag_vec = TfidfVectorizer(max_features=4096, stop_words="english")
    rag_mat = rag_vec.fit_transform([c["chunk_text"] for c in chunks])
    rag_index = {"chunks": chunks, "vectorizer": rag_vec, "matrix": rag_mat}

    # 2. Seed from existing briefings (5k/30k) and expand to target_cells (all CRITICAL + HIGH)
    done_records: dict[str, dict] = {}
    mid_jsonl = ctx.mode_export_dir / "hp_top30000_briefings.jsonl"
    for src_jsonl in (old_jsonl, mid_jsonl, out_jsonl):
        if src_jsonl.exists() and not force:
            for line in src_jsonl.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    done_records[str(rec["h3_id"])] = rec

    if force:
        out_jsonl.unlink(missing_ok=True)
        out_sqlite.unlink(missing_ok=True)
        done_records.clear()
    elif not out_jsonl.exists() and done_records:
        with open(out_jsonl, "w", encoding="utf-8") as f_seed:
            for rec in done_records.values():
                f_seed.write(json.dumps(rec) + "\n")

    scored = gpd.read_parquet(ctx.mode_export_dir / "hp_h3_res9_scored.parquet")
    scored["tier_weight"] = scored["risk_tier"].map({"CRITICAL": 2.0, "HIGH": 1.0, "MODERATE": 0.3, "LOW": 0.0}).fillna(0.0)
    scored["priority_rank"] = scored["tier_weight"] + scored["risk_rain_120mm"] + 0.15 * (scored["dist_road_m_min"] < 250.0).astype(float)
    targets = scored.sort_values("priority_rank", ascending=False).head(target_cells)

    todo = [r for r in targets.to_dict("records") if str(r["h3_id"]) not in done_records]
    pref_chat = ctx.raw["oci_genai"].get("chat_model", "cohere.command-a-03-2025")
    chat_model = _select_working_chat_model(probe_client, compartment_id, pref_chat, model_caps, logger)
    if not chat_model:
        raise RuntimeError("No working OCI chat model available.")

    logger.info("Generating %d additional H3 briefings (%d cached, target=%d) via %s (concurrency=%d)...", len(todo), len(done_records), target_cells, chat_model, max_concurrent)
    generated = 0
    failed = 0
    t_start = time.time()
    with open(out_jsonl, "a", encoding="utf-8") as f_out:
        with ThreadPoolExecutor(max_workers=max_concurrent) as pool:
            futs = {pool.submit(_generate_single_briefing, r, genai_client, compartment_id, chat_model, rag_index): str(r["h3_id"]) for r in todo}
            for fut in as_completed(futs):
                try:
                    item = fut.result()
                    f_out.write(json.dumps(item) + "\n")
                    f_out.flush()
                    done_records[item["h3_id"]] = item
                    generated += 1
                    if generated % 500 == 0:
                        rate = generated / max(1.0, time.time() - t_start)
                        eta_min = (len(todo) - generated) / max(0.01, rate) / 60.0
                        logger.info("Track 2 progress: %d/%d new (%d total, %.2f/s, ETA %.1f min)", generated, len(todo), len(done_records), rate, eta_min)
                except Exception as exc:
                    failed += 1
                    if failed <= 20:
                        logger.warning("Briefing failed for %s: %s", futs[fut], exc)

    conn = sqlite3.connect(str(out_sqlite))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS briefings (h3_id TEXT PRIMARY KEY, risk_summary TEXT, primary_mechanism TEXT, immediate_field_action TEXT, long_term_countermeasure TEXT)"
    )
    conn.executemany(
        "INSERT OR REPLACE INTO briefings VALUES (:h3_id, :risk_summary, :primary_mechanism, :immediate_field_action, :long_term_countermeasure)",
        list(done_records.values()),
    )
    conn.commit()
    conn.close()

    metrics = {
        "rag_chunks_embedded": len(rag_df),
        "rag_docs_count": int(rag_df["doc_name"].nunique()),
        "briefings_total": len(done_records),
        "briefings_new": generated,
        "briefings_failed": failed,
        "chat_model": chat_model,
    }
    mark_task_done(
        ctx.checkpoints_dir,
        ckpt_key,
        "full",
        {"rag": str(out_rag), "jsonl": str(out_jsonl), "sqlite": str(out_sqlite)},
        metrics,
    )
    logger.info("Track 2 COMPLETE: %s", json.dumps(metrics))
    return metrics


def main() -> None:
    ap = argparse.ArgumentParser(description="Track 2: Expand RAG + 30k OCI GenAI Briefings")
    ap.add_argument("--target-cells", type=int, default=30000)
    ap.add_argument("--concurrency", type=int, default=10)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    print(json.dumps(run_track2(target_cells=args.target_cells, max_concurrent=args.concurrency, force=args.force), indent=2))


if __name__ == "__main__":
    main()
