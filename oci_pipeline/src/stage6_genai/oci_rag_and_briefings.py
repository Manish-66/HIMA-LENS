#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import oci
import pandas as pd
from pydantic import BaseModel, Field
from pypdf import PdfReader
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import load_context, setup_logger


class BriefingSchema(BaseModel):
    h3_id: str
    risk_summary: str = Field(..., min_length=10, max_length=1200)
    primary_mechanism: str
    immediate_field_action: str
    long_term_countermeasure: str


def _call_chat(genai_client, compartment_id: str, chat_model: str, prompt: str, max_tokens: int = 450, temperature: float = 0.2) -> str:
    if chat_model.startswith("cohere."):
        chat_request = oci.generative_ai_inference.models.CohereChatRequest(
            api_format=oci.generative_ai_inference.models.BaseChatRequest.API_FORMAT_COHERE,
            message=prompt,
            max_tokens=max_tokens,
            temperature=temperature,
        )
    else:
        chat_request = oci.generative_ai_inference.models.GenericChatRequest(
            api_format=oci.generative_ai_inference.models.BaseChatRequest.API_FORMAT_GENERIC,
            messages=[
                oci.generative_ai_inference.models.Message(
                    role="USER",
                    content=[oci.generative_ai_inference.models.TextContent(text=prompt)],
                )
            ],
            max_tokens=max_tokens,
            temperature=temperature,
        )
    chat_detail = oci.generative_ai_inference.models.ChatDetails(
        compartment_id=compartment_id,
        serving_mode=oci.generative_ai_inference.models.OnDemandServingMode(model_id=chat_model),
        chat_request=chat_request,
    )
    resp = genai_client.chat(chat_detail)
    cr = resp.data.chat_response
    if chat_model.startswith("cohere."):
        return cr.text
    return cr.choices[0].message.content[0].text


def _init_oci_clients(ctx, logger):
    enabled_env = os.environ.get("ENABLE_OCI_GENAI_STAGE", "").lower()
    if enabled_env == "false" or not ctx.raw["oci_genai"].get("enabled", True):
        logger.info("Stage 6 disabled via config/env; skipping cleanly.")
        return None, None, None, None

    compartment_id = os.environ.get("OCI_COMPARTMENT_ID") or ctx.raw["oci_genai"].get("compartment_id", "")
    endpoint = os.environ.get("OCI_GENAI_ENDPOINT") or ctx.raw["oci_genai"].get("endpoint", "")

    cfg_path = Path(os.path.expanduser(ctx.raw["oci_genai"].get("config_path", "~/.oci/config")))
    try:
        if cfg_path.exists():
            oci_cfg = oci.config.from_file(str(cfg_path), ctx.raw["oci_genai"].get("profile", "DEFAULT"))
            region = oci_cfg.get("region", "ap-hyderabad-1")
            if not compartment_id or "<FILL_ME>" in compartment_id:
                compartment_id = oci_cfg.get("tenancy", "")
            if not endpoint or "<FILL_ME>" in endpoint:
                endpoint = f"https://inference.generativeai.{region}.oci.oraclecloud.com"
            genai_client = oci.generative_ai_inference.GenerativeAiInferenceClient(config=oci_cfg, service_endpoint=endpoint)
            mgmt_ep = endpoint.replace("inference.generativeai.", "generativeai.")
            mgmt_client = oci.generative_ai.GenerativeAiClient(config=oci_cfg, service_endpoint=mgmt_ep)
        else:
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
            if not compartment_id or "<FILL_ME>" in compartment_id:
                compartment_id = signer.tenancy_id
            region = getattr(signer, "region", None) or "ap-hyderabad-1"
            if not endpoint or "<FILL_ME>" in endpoint:
                endpoint = f"https://inference.generativeai.{region}.oci.oraclecloud.com"
            genai_client = oci.generative_ai_inference.GenerativeAiInferenceClient(config={}, signer=signer, service_endpoint=endpoint)
            mgmt_ep = endpoint.replace("inference.generativeai.", "generativeai.")
            mgmt_client = oci.generative_ai.GenerativeAiClient(config={}, signer=signer, service_endpoint=mgmt_ep)

        # Verify authorization before starting batch
        models = mgmt_client.list_models(compartment_id=compartment_id).data.items
        model_caps = {m.display_name: list(m.capabilities) for m in models}
        logger.info("OCI GenAI connected (%s). Available models: %s", endpoint, list(model_caps.keys()))
        probe_kwargs = {"config": oci_cfg} if cfg_path.exists() else {"config": {}, "signer": signer}
        probe_client = oci.generative_ai_inference.GenerativeAiInferenceClient(
            **probe_kwargs,
            service_endpoint=endpoint,
            retry_strategy=oci.retry.NoneRetryStrategy(),
            timeout=(8, 15),
        )
        return genai_client, probe_client, compartment_id, endpoint, model_caps
    except Exception as exc:
        logger.warning("OCI GenAI auth/endpoint unavailable (%s); skipping Stage 6 cleanly.", exc)
        return None, None, None, None, None


def _select_working_chat_model(probe_client, compartment_id: str, pref_chat: str, model_caps: dict, logger) -> str | None:
    ordered = [pref_chat, "cohere.command-a-03-2025", "openai.gpt-oss-120b", "meta.llama-3.3-70b-instruct"]
    ordered.extend([m for m, c in model_caps.items() if "CHAT" in c and m not in ordered])
    seen: set[str] = set()
    for mid in ordered:
        if not mid or mid in seen or mid not in model_caps:
            continue
        seen.add(mid)
        try:
            txt = _call_chat(probe_client, compartment_id, mid, "Reply with ONLY: OK", max_tokens=16, temperature=0.0)
            if txt:
                logger.info("Selected verified OCI chat model: %s", mid)
                return mid
        except Exception as exc:
            logger.info("OCI chat candidate %s unavailable (%s); trying next.", mid, getattr(exc, "message", exc))
    return None


def _build_ddmp_rag_embeddings(ctx, genai_client, compartment_id: str, model_caps: dict, logger) -> tuple[int, dict | None]:
    pdf_dir = ctx.inputs_dir / "ddmp_pdfs"
    out_pq = ctx.mode_export_dir / "hp_ddmp_rag_embeddings.parquet"
    pdfs = sorted(pdf_dir.glob("*.pdf")) if pdf_dir.exists() else []
    if not pdfs:
        logger.info("No PDFs found in %s; skipping DDMP RAG embeddings.", pdf_dir)
        return 0, None

    chunks = []
    for pdf_path in pdfs:
        try:
            reader = PdfReader(str(pdf_path))
            for p_idx, page in enumerate(reader.pages):
                txt = (page.extract_text() or "").strip()
                if len(txt) < 80:
                    continue
                for start in range(0, len(txt), 900):
                    snippet = txt[start : start + 1000].strip()
                    if len(snippet) >= 60:
                        chunks.append({
                            "doc_name": pdf_path.name,
                            "page": p_idx + 1,
                            "chunk_text": snippet,
                        })
        except Exception as exc:
            logger.warning("Failed parsing %s: %s", pdf_path.name, exc)

    if not chunks:
        return 0, None

    texts = [c["chunk_text"] for c in chunks]
    rag_vec = TfidfVectorizer(max_features=4096, stop_words="english")
    rag_mat = rag_vec.fit_transform(texts)
    rag_index = {"chunks": chunks, "vectorizer": rag_vec, "matrix": rag_mat}

    if out_pq.exists():
        logger.info("DDMP RAG embeddings already present at %s (%d chunks).", out_pq, len(chunks))
        return len(chunks), rag_index

    embed_models = [name for name, caps in model_caps.items() if "TEXT_EMBEDDINGS" in caps or "embed" in name.lower()]
    embeddings: list[list[float]] = []

    if embed_models:
        pref_emb = ctx.raw["oci_genai"].get("embed_model", "cohere.embed-v4.0")
        embed_model = pref_emb if pref_emb in embed_models else embed_models[0]
        logger.info("Embedding %d PDF chunks using OCI GenAI model: %s", len(chunks), embed_model)
        for i in range(0, len(chunks), 48):
            batch = [c["chunk_text"] for c in chunks[i : i + 48]]
            for attempt in range(4):
                try:
                    req = oci.generative_ai_inference.models.EmbedTextDetails(
                        inputs=batch,
                        serving_mode=oci.generative_ai_inference.models.OnDemandServingMode(model_id=embed_model),
                        compartment_id=compartment_id,
                        input_type="SEARCH_DOCUMENT",
                        truncate="END",
                    )
                    resp = genai_client.embed_text(req)
                    embeddings.extend(resp.data.embeddings)
                    break
                except Exception as exc:
                    if attempt == 3:
                        raise
                    time.sleep(2 ** attempt)
    else:
        logger.info("No OCI TEXT_EMBEDDINGS model in region; computing 256-dim TF-IDF + SVD embeddings for %d PDF chunks.", len(chunks))
        n_comp = max(8, min(256, rag_mat.shape[0] - 1, rag_mat.shape[1] - 1))
        dense = TruncatedSVD(n_components=n_comp, random_state=42).fit_transform(rag_mat).astype("float32")
        norms = np.linalg.norm(dense, axis=1, keepdims=True) + 1e-8
        dense = dense / norms
        embeddings = dense.tolist()

    df = pd.DataFrame(chunks)
    df["embedding"] = embeddings
    df.to_parquet(out_pq, index=False)
    logger.info("Exported %d DDMP RAG embeddings to %s", len(df), out_pq)
    return len(df), rag_index


def _retrieve_rag_context(row: dict[str, Any], rag_index: dict | None) -> str:
    if not rag_index:
        return "None"
    query = (
        f"Himachal Pradesh slope stability {row.get('district', '')} "
        f"slope {row.get('slope_p90', 0):.0f} deg road cut bio-engineering retaining drainage mitigation"
    )
    q_vec = rag_index["vectorizer"].transform([query])
    scores = (rag_index["matrix"] @ q_vec.T).toarray().ravel()
    top_idx = np.argsort(scores)[-2:][::-1]
    refs = []
    for idx in top_idx:
        if scores[idx] > 0:
            ch = rag_index["chunks"][int(idx)]
            refs.append(f"[{ch['doc_name']} p.{ch['page']}]: {ch['chunk_text'][:260]}")
    return " | ".join(refs) if refs else "None"


def _generate_single_briefing(
    row: dict[str, Any],
    genai_client,
    compartment_id: str,
    chat_model: str,
    rag_index: dict | None = None,
) -> dict[str, Any]:
    rag_ctx = _retrieve_rag_context(row, rag_index)
    prompt = (
        "Return ONLY valid raw JSON (no markdown fences) with exact keys: "
        "h3_id, risk_summary, primary_mechanism, immediate_field_action, long_term_countermeasure.\n"
        f"Cell Metrics (Himachal Pradesh, District={row['district']}): h3_id={row['h3_id']}, "
        f"slope_p90={row['slope_p90']:.1f}deg, twi_p90={row['twi_p90']:.2f}, qcrit_min={row['qcrit_min']:.1f}mm/day, "
        f"dist_road_m={row['dist_road_m_min']:.1f}m, s2_scar_frac={row['s2_scar_frac']:.3f}, "
        f"risk_rain_120mm={row['risk_rain_120mm']:.3f}, top_shap_drivers={row['top_drivers_json']}.\n"
        f"Reference Guidelines: {rag_ctx}"
    )
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            raw_txt = _call_chat(genai_client, compartment_id, chat_model, prompt, max_tokens=450, temperature=0.2)
            clean = raw_txt.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            match = re.search(r"\{.*\}", clean, flags=re.DOTALL)
            payload = json.loads(match.group(0) if match else clean)
            payload["h3_id"] = str(row["h3_id"])
            for k in ("risk_summary", "primary_mechanism", "immediate_field_action", "long_term_countermeasure"):
                if k not in payload or not str(payload[k]).strip():
                    payload[k] = "Pending field geotechnical inspection."
                else:
                    payload[k] = str(payload[k]).strip()
            payload["risk_summary"] = payload["risk_summary"][:1180]
            parsed = BriefingSchema(**payload)
            return parsed.model_dump()
        except Exception as exc:
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def run_stage6(mode: str, force: bool = False) -> dict:
    ctx = load_context(mode=mode)
    logger = setup_logger("stage6_genai", ctx.logs_dir)

    out_jsonl = ctx.mode_export_dir / "hp_top5000_briefings.jsonl"
    out_sqlite = ctx.mode_export_dir / "hp_top5000_briefings.sqlite"

    if not force and is_task_done(ctx.checkpoints_dir, "stage6_genai", [out_jsonl, out_sqlite]):
        logger.info("Skipping stage6_genai (checkpoint valid).")
        return {"status": "cached"}

    genai_client, probe_client, compartment_id, _, model_caps = _init_oci_clients(ctx, logger)
    if genai_client is None:
        return {"status": "skipped_unconfigured"}

    rag_count, rag_index = _build_ddmp_rag_embeddings(ctx, genai_client, compartment_id, model_caps, logger)

    scored = gpd.read_parquet(ctx.mode_export_dir / "hp_h3_res9_scored.parquet")
    scored["priority_rank"] = scored["risk_rain_120mm"] + 0.15 * (scored["dist_road_m_min"] < 250.0).astype(float)
    top_k = 200 if ctx.mode == "test" else int(ctx.raw["oci_genai"].get("top_k_cells", 5000))
    targets = scored.sort_values("priority_rank", ascending=False).head(top_k)

    if force:
        out_jsonl.unlink(missing_ok=True)
        out_sqlite.unlink(missing_ok=True)

    done_ids: set[str] = set()
    if out_jsonl.exists() and not force:
        for line in out_jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done_ids.add(json.loads(line)["h3_id"])

    todo = [row for row in targets.to_dict("records") if row["h3_id"] not in done_ids]
    pref_chat = ctx.raw["oci_genai"].get("chat_model", "cohere.command-a-03-2025")
    chat_model = _select_working_chat_model(probe_client, compartment_id, pref_chat, model_caps, logger)
    if not chat_model:
        logger.warning("No working OCI GenAI CHAT model available; skipping Stage 6 cleanly.")
        return {"status": "skipped_no_working_chat_model", "rag_chunks_embedded": rag_count}
    logger.info("Generating briefings for %d H3 cells using OCI model: %s", len(todo), chat_model)
    max_conc = int(ctx.raw["oci_genai"].get("max_concurrent", 4))

    generated = 0
    with open(out_jsonl, "a", encoding="utf-8") as f_out:
        with ThreadPoolExecutor(max_workers=max_conc) as pool:
            futs = {pool.submit(_generate_single_briefing, r, genai_client, compartment_id, chat_model, rag_index): r["h3_id"] for r in todo}
            for fut in as_completed(futs):
                try:
                    item = fut.result()
                    f_out.write(json.dumps(item) + "\n")
                    f_out.flush()
                    generated += 1
                except Exception as exc:
                    logger.warning("Briefing failed for %s: %s", futs[fut], exc)

    records = [json.loads(l) for l in out_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not records:
        out_jsonl.unlink(missing_ok=True)
        raise RuntimeError("Stage 6 produced 0 valid briefings; check OCI GenAI responses/logs.")
    conn = sqlite3.connect(str(out_sqlite))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS briefings (h3_id TEXT PRIMARY KEY, risk_summary TEXT, primary_mechanism TEXT, immediate_field_action TEXT, long_term_countermeasure TEXT)"
    )
    conn.executemany(
        "INSERT OR REPLACE INTO briefings VALUES (:h3_id, :risk_summary, :primary_mechanism, :immediate_field_action, :long_term_countermeasure)",
        records,
    )
    conn.commit()
    conn.close()

    metrics = {"rag_chunks_embedded": rag_count, "briefings_total": len(records), "briefings_new": generated, "chat_model": chat_model}
    mark_task_done(
        ctx.checkpoints_dir,
        "stage6_genai",
        ctx.mode,
        {"jsonl": str(out_jsonl), "sqlite": str(out_sqlite)},
        metrics,
    )
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 6: OCI GenAI Briefings & RAG")
    parser.add_argument("--mode", choices=["test", "full"], default="test")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_stage6(args.mode, force=args.force), indent=2))


if __name__ == "__main__":
    main()
