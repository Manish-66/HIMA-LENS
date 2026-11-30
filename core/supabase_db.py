"""Database and cloud storage adapter for HIMA-LENS community reports.

Supports Supabase PostgreSQL (via PostgREST) and Supabase Cloud Storage.
Falls back seamlessly to local disk and JSON storage when Supabase is not configured
or during offline local development.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import time
import uuid
from typing import Any
from werkzeug.datastructures import FileStorage

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from config import (
    COMMUNITY_REPORTS_PATH,
    COMMUNITY_REPORTS_UPLOAD_DIR,
    SUPABASE_BUCKET,
    SUPABASE_KEY,
    SUPABASE_URL,
)

logger = logging.getLogger(__name__)

MIME_TYPE_MAP = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "heif": "image/heif",
    "avif": "image/avif",
    "jfif": "image/jpeg",
}

_session: requests.Session | None = None


def _get_session() -> requests.Session:
    """Returns a thread-safe, pooled requests.Session with connection pooling and retries."""
    global _session
    if _session is None:
        _session = requests.Session()
        retries = Retry(
            total=3,
            backoff_factor=0.3,
            status_forcelist=[500, 502, 503, 504],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=retries)
        _session.mount("https://", adapter)
        _session.mount("http://", adapter)
    return _session


def is_supabase_configured() -> bool:
    """Returns True if Supabase URL and API Key are present."""
    return bool(SUPABASE_URL and SUPABASE_KEY)


def _supabase_headers(content_type: str = "application/json") -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": content_type,
    }


def is_valid_image_bytes(data: bytes) -> bool:
    """Validates image magic bytes to protect against MIME spoofing and payload injection."""
    if not data or len(data) < 12:
        return False
    # JPEG magic bytes (FF D8 FF)
    if data.startswith(b"\xff\xd8\xff"):
        return True
    # PNG magic bytes (89 50 4E 47 0D 0A 1A 0A)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    # GIF magic bytes
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return True
    # WebP magic bytes (RIFF....WEBP)
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return True
    # HEIC / HEIF / AVIF magic bytes (ftyp box)
    if len(data) >= 16 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"mif1", b"msf1", b"avif", b"avis"):
            return True
    # Fallback to PIL Image.verify if available
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(data))
        img.verify()
        return True
    except Exception:
        pass
    return False


def load_local_reports() -> list[dict[str, Any]]:
    """Loads reports from local JSON fallback file."""
    if not COMMUNITY_REPORTS_PATH.exists():
        return []
    try:
        with COMMUNITY_REPORTS_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                for r in data:
                    if isinstance(r, dict):
                        p_urls = r.get("photo_urls") or []
                        if isinstance(p_urls, str):
                            p_urls = [p_urls]
                        elif not isinstance(p_urls, list):
                            p_urls = []
                        if not p_urls and r.get("photo_url"):
                            p_urls = [r["photo_url"]]
                        r["photo_urls"] = p_urls
                        r["photo_url"] = p_urls[0] if p_urls else (r.get("photo_url") or "")
                return data
            return []
    except Exception as exc:
        logger.warning("Failed to read local reports JSON: %s", exc)
        return []


def save_local_reports(reports: list[dict[str, Any]]) -> None:
    """Saves reports to local JSON fallback file safely."""
    try:
        COMMUNITY_REPORTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with COMMUNITY_REPORTS_PATH.open("w", encoding="utf-8") as f:
            json.dump(reports, f, indent=2)
    except OSError as exc:
        logger.warning("Local filesystem write skipped (serverless environment): %s", exc)


MODERATED_REPORTS_PATH = COMMUNITY_REPORTS_PATH.parent / "moderated_reports.json"


def load_moderation_state() -> dict[str, list[str]]:
    """Loads persistent administrative moderation states (hidden, deleted, and verified report IDs)."""
    default_state: dict[str, list[str]] = {"hidden_ids": [], "deleted_ids": [], "verified_ids": []}
    if not MODERATED_REPORTS_PATH.exists():
        return default_state
    try:
        with MODERATED_REPORTS_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return {
                    "hidden_ids": list(data.get("hidden_ids") or []),
                    "deleted_ids": list(data.get("deleted_ids") or []),
                    "verified_ids": list(data.get("verified_ids") or []),
                }
    except Exception as exc:
        logger.warning("Failed to read moderated reports JSON: %s", exc)
    return default_state


def save_moderation_state(state: dict[str, Any]) -> None:
    """Persists administrative moderation states to disk."""
    try:
        MODERATED_REPORTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with MODERATED_REPORTS_PATH.open("w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except OSError as exc:
        logger.warning("Local filesystem write skipped for moderation state: %s", exc)


def fetch_community_reports(include_hidden: bool = False) -> list[dict[str, Any]]:
    """Fetches community reports from Supabase DB or falls back to local JSON.

    If include_hidden is False, filters out records with is_hidden=True or
    status in ('hidden', 'archived', 'rejected', 'deleted').
    """
    if not is_supabase_configured():
        reports = load_local_reports()
    else:
        url = f"{SUPABASE_URL}/rest/v1/community_reports?select=*&order=created_at.desc"
        try:
            resp = _get_session().get(url, headers=_supabase_headers(), timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                reports = data if isinstance(data, list) else load_local_reports()
            else:
                logger.warning(
                    "Supabase reports query returned status %s: %s",
                    resp.status_code,
                    resp.text[:200],
                )
                reports = load_local_reports()
        except Exception as exc:
            logger.warning("Supabase reports query exception: %s. Falling back to local data.", exc)
            reports = load_local_reports()

    # Merge Supabase reports with local reports so neither is dropped,
    # strictly prioritizing official IITM-CR- canonical records over legacy HL-CR- stubs.
    def _core_suffix(rep_id: str) -> str:
        s = str(rep_id or "").strip()
        for pfx in ("IITM-CR-", "HL-CR-", "IITM-STAR-"):
            if s.startswith(pfx):
                return s[len(pfx):]
        return s

    local_list = load_local_reports()
    local_lookup: dict[str, dict[str, Any]] = {}
    for lr in local_list:
        lid = str(lr.get("id") or "").strip()
        if lid:
            local_lookup[lid] = lr
            local_lookup[_core_suffix(lid)] = lr

    raw_candidates = []
    if isinstance(reports, list):
        raw_candidates.extend(reports)
    raw_candidates.extend(local_list)

    # Sort so that canonical IITM-CR- records and rich records with descriptions come first
    def _report_priority(rep: dict[str, Any]) -> tuple[int, int]:
        rid = str(rep.get("id") or "")
        pfx_prio = 0 if rid.startswith("IITM-CR-") else (1 if rid.startswith("HL-CR-") else 2)
        has_desc = 0 if (rep.get("description") or rep.get("notes")) else 1
        return (pfx_prio, has_desc)

    raw_candidates.sort(key=_report_priority)

    mod_state = load_moderation_state()
    deleted_set = {str(x).strip().casefold() for x in mod_state.get("deleted_ids", [])}
    hidden_set = {str(x).strip().casefold() for x in mod_state.get("hidden_ids", [])}
    verified_set = {str(x).strip().casefold() for x in mod_state.get("verified_ids", [])}

    seen_suffixes = set()
    seen_full_ids = set()
    merged_reports = []
    for r in raw_candidates:
        rid = str(r.get("id") or "").strip()
        if not rid:
            continue
        core = _core_suffix(rid)
        if core in seen_suffixes or rid in seen_full_ids:
            continue

        rid_lower = rid.casefold()
        core_lower = core.casefold()

        # Permanent deletion check: completely exclude if deleted by admin
        if rid_lower in deleted_set or core_lower in deleted_set:
            continue

        seen_suffixes.add(core)
        seen_full_ids.add(rid)

        # Apply persistent moderation states
        if rid_lower in hidden_set or core_lower in hidden_set:
            r["is_hidden"] = True
            r["status"] = "hidden"
        elif rid_lower in verified_set or core_lower in verified_set:
            r["is_hidden"] = False
            r["status"] = "verified"

        # Enrich remote row with rich local fields (especially photo_urls array)
        local_match = local_lookup.get(rid) or local_lookup.get(core)
        if local_match:
            if not r.get("photo_urls") and local_match.get("photo_urls"):
                r["photo_urls"] = list(local_match["photo_urls"])
            if not r.get("photo_url") and local_match.get("photo_url"):
                r["photo_url"] = local_match["photo_url"]
            if not r.get("description") and local_match.get("description"):
                r["description"] = local_match["description"]
            if not r.get("reporter_name") and local_match.get("reporter_name"):
                r["reporter_name"] = local_match["reporter_name"]
            if not r.get("movement_type") and local_match.get("movement_type"):
                r["movement_type"] = local_match["movement_type"]
            if not r.get("district") and local_match.get("district"):
                r["district"] = local_match["district"]

        # Unpack multi-photo URLs encoded with '||' delimiter in photo_url
        raw_p = str(r.get("photo_url") or "")
        if "||" in raw_p:
            p_urls = [x.strip() for x in raw_p.split("||") if x.strip()]
            r["photo_urls"] = p_urls
            r["photo_url"] = p_urls[0] if p_urls else ""
        elif not r.get("photo_urls") and raw_p:
            r["photo_urls"] = [raw_p]

        merged_reports.append(r)
    reports = merged_reports

    if include_hidden:
        return reports

    visible_reports = []
    for r in reports:
        rid = str(r.get("id") or "")
        desc = str(r.get("description") or "").lower()
        # Filter out automated test probe records and upload verification spam
        if (
            rid in ("IITM-CR-17525F02", "IITM-CR-001", "IITM-CR-TESTNOPHOT", "TEST-PROBE-001")
            or rid.startswith("TEST-")
            or r.get("reporter_name") == "Automated Test"
            or any(kw in desc for kw in ("upload test", "test probe", "simulated landslide", "none recorded", "pandoh reservoir with photo metadata", "test report", "verification test"))
        ):
            continue
        # Check boolean is_hidden column
        is_hidden_val = r.get("is_hidden")
        if is_hidden_val is True or str(is_hidden_val).strip().lower() in ("true", "1"):
            continue
        # Check text status column
        status_val = str(r.get("status") or "").strip().lower()
        if status_val in ("hidden", "archived", "rejected", "deleted"):
            continue
        visible_reports.append(r)

    # Sort newest first based on created_at or incident_date
    def _sort_timestamp(rep: dict[str, Any]) -> str:
        return str(rep.get("created_at") or rep.get("incident_date") or "")
    visible_reports.sort(key=_sort_timestamp, reverse=True)

    return visible_reports


def fetch_report_by_id(report_id: str) -> dict[str, Any] | None:
    """Fetches a single community report by its unique ID.

    Queries Supabase directly with `?id=eq.<id>` to avoid full-table scans.
    Falls back to scanning local reports if unconfigured or offline.
    Seamlessly resolves both 'IITM-STAR-' and 'HL-CR-' report prefixes.
    """
    clean_id = (report_id or "").strip()
    if not clean_id or clean_id == "IITM-CR-17525F02":
        return None

    mod_state = load_moderation_state()
    deleted_set = {str(x).strip().casefold() for x in mod_state.get("deleted_ids", [])}
    hidden_set = {str(x).strip().casefold() for x in mod_state.get("hidden_ids", [])}
    verified_set = {str(x).strip().casefold() for x in mod_state.get("verified_ids", [])}

    if clean_id.casefold() in deleted_set:
        return None

    def _lookup(target_id: str) -> dict[str, Any] | None:
        local_match = None
        clean_lower = target_id.casefold()
        for r in load_local_reports():
            rid = str(r.get("id", "")).strip().casefold()
            if rid == clean_lower or rid.endswith(clean_lower) or clean_lower.endswith(rid):
                local_match = r
                break

        remote_row = None
        if is_supabase_configured():
            url = f"{SUPABASE_URL}/rest/v1/community_reports?id=eq.{target_id}&limit=1"
            try:
                resp = _get_session().get(url, headers=_supabase_headers(), timeout=5)
                if resp.status_code == 200:
                    rows = resp.json()
                    if isinstance(rows, list) and len(rows) > 0:
                        remote_row = rows[0]
                else:
                    logger.warning(
                        "Supabase single report lookup returned status %s: %s",
                        resp.status_code,
                        resp.text[:200],
                    )
            except Exception as exc:
                logger.warning("Supabase single report lookup exception: %s. Falling back to local data.", exc)

        # Merge remote and local rows, ensuring photo_urls and ai_assessment are never lost
        final_rep = remote_row or local_match
        if final_rep:
            if local_match:
                # If remote is missing multi-photo array, restore from local backup
                if not final_rep.get("photo_urls") and local_match.get("photo_urls"):
                    final_rep["photo_urls"] = list(local_match["photo_urls"])
                elif local_match.get("photo_urls") and len(local_match["photo_urls"]) > len(final_rep.get("photo_urls") or []):
                    final_rep["photo_urls"] = list(local_match["photo_urls"])

                if not final_rep.get("ai_assessment") and local_match.get("ai_assessment"):
                    final_rep["ai_assessment"] = local_match["ai_assessment"]

            # Normalize photo_urls array
            p_urls = final_rep.get("photo_urls") or []
            if isinstance(p_urls, str):
                p_urls = [x.strip() for x in p_urls.split("||") if x.strip()]
            elif not isinstance(p_urls, list):
                p_urls = []
            if not p_urls and final_rep.get("photo_url"):
                raw_p = str(final_rep["photo_url"] or "")
                if "||" in raw_p:
                    p_urls = [x.strip() for x in raw_p.split("||") if x.strip()]
                elif "," in raw_p and ("http://" in raw_p or "https://" in raw_p):
                    p_urls = [x.strip() for x in raw_p.split(",") if x.strip()]
                else:
                    p_urls = [raw_p]
            final_rep["photo_urls"] = p_urls
            final_rep["photo_url"] = p_urls[0] if p_urls else (final_rep.get("photo_url") or "")

            rid_lower = str(final_rep.get("id") or "").strip().casefold()
            if rid_lower in deleted_set:
                return None
            if rid_lower in hidden_set:
                final_rep["is_hidden"] = True
                final_rep["status"] = "hidden"
            elif rid_lower in verified_set:
                final_rep["is_hidden"] = False
                final_rep["status"] = "verified"

            return final_rep

        return None

    result = _lookup(clean_id)
    if result:
        return result

    # Transparent fallback across IITM-CR-, HL-CR-, and IITM-STAR-
    candidates = []
    if clean_id.startswith("IITM-CR-"):
        suffix = clean_id[8:]
        candidates = ["HL-CR-" + suffix, "IITM-STAR-" + suffix]
    elif clean_id.startswith("HL-CR-"):
        suffix = clean_id[6:]
        candidates = ["IITM-CR-" + suffix, "IITM-STAR-" + suffix]
    elif clean_id.startswith("IITM-STAR-"):
        suffix = clean_id[10:]
        candidates = ["IITM-CR-" + suffix, "HL-CR-" + suffix]

    for alt in candidates:
        r = _lookup(alt)
        if r:
            return r

    return None


VALID_COMMUNITY_REPORT_COLUMNS = {
    "id", "latitude", "longitude", "district", "incident_date",
    "movement_type", "severity", "description", "reporter_name",
    "photo_url", "created_at", "is_hidden"
}


def save_community_report(report_data: dict[str, Any]) -> bool:
    """Saves a community report to Supabase DB and local JSON backup."""
    supabase_success = False

    if is_supabase_configured():
        url = f"{SUPABASE_URL}/rest/v1/community_reports"
        headers = _supabase_headers()
        headers["Prefer"] = "return=representation"
        
        # PostgREST schema whitelist: only send columns that exist in the Supabase community_reports table
        supabase_payload = {k: v for k, v in report_data.items() if k in VALID_COMMUNITY_REPORT_COLUMNS}
        p_urls_to_save = report_data.get("photo_urls") or []
        if isinstance(p_urls_to_save, list) and len(p_urls_to_save) > 1:
            supabase_payload["photo_url"] = "||".join(str(u).strip() for u in p_urls_to_save if str(u).strip())
        elif report_data.get("photo_url"):
            supabase_payload["photo_url"] = str(report_data["photo_url"]).strip()
        try:
            resp = _get_session().post(url, headers=headers, json=supabase_payload, timeout=8)
            if resp.status_code in (200, 201):
                supabase_success = True
            else:
                logger.warning(
                    "Supabase report insert returned %s: %s",
                    resp.status_code,
                    resp.text[:200],
                )
        except Exception as exc:
            logger.warning("Supabase report insert exception: %s", exc)

    # Ensure normalized photo_urls array and photo_url string
    p_urls = report_data.get("photo_urls") or []
    if isinstance(p_urls, str):
        p_urls = [p_urls]
    elif not isinstance(p_urls, list):
        p_urls = []
    if not p_urls and report_data.get("photo_url"):
        p_urls = [report_data["photo_url"]]
    report_data["photo_urls"] = p_urls
    report_data["photo_url"] = p_urls[0] if p_urls else (report_data.get("photo_url") or "")

    # Always attempt local backup (works during local dev; safely handled on serverless)
    local_reports = load_local_reports()
    idx = next((i for i, r in enumerate(local_reports) if r.get("id") == report_data.get("id")), -1)
    if idx >= 0:
        local_reports[idx] = report_data
    else:
        local_reports.insert(0, report_data)
    save_local_reports(local_reports)

    return supabase_success if is_supabase_configured() else True


def save_report_assessment(report_id: str, assessment: dict[str, Any]) -> bool:
    """Persists geotechnical AI assessment dossier into the report's `ai_assessment` JSONB column.

    Enables persistence across stateless/serverless cold starts (Vercel) and mirrors
    to local fallback file.
    """
    clean_id = (report_id or "").strip()
    if not clean_id or not assessment:
        return False

    supabase_success = False
    if is_supabase_configured():
        url = f"{SUPABASE_URL}/rest/v1/community_reports?id=eq.{clean_id}"
        headers = _supabase_headers()
        headers["Prefer"] = "return=minimal"
        try:
            resp = _get_session().patch(url, headers=headers, json={"ai_assessment": assessment}, timeout=8)
            if resp.status_code in (200, 204):
                supabase_success = True
            else:
                logger.warning(
                    "Supabase report assessment update returned %s: %s",
                    resp.status_code,
                    resp.text[:200],
                )
        except Exception as exc:
            logger.warning("Supabase report assessment update exception: %s", exc)

    # Mirror to local fallback file
    local_reports = load_local_reports()
    updated = False
    clean_id_lower = clean_id.casefold()
    for r in local_reports:
        if str(r.get("id", "")).strip().casefold() == clean_id_lower:
            r["ai_assessment"] = assessment
            updated = True
            break
    if updated:
        save_local_reports(local_reports)

    return supabase_success if is_supabase_configured() else True


def update_report_status(report_id: str, status: str, is_hidden: bool | None = None) -> bool:
    """Updates the moderation status ('verified', 'active', 'hidden', 'rejected') of a report."""
    clean_id = (report_id or "").strip()
    if not clean_id:
        return False

    clean_status = (status or "active").strip().lower()
    if is_hidden is None:
        is_hidden = (clean_status in ("hidden", "rejected", "deleted"))

    clean_id_lower = clean_id.casefold()

    # Update persistent moderation state
    mod_state = load_moderation_state()
    hidden_ids = {x for x in mod_state.get("hidden_ids", [])}
    verified_ids = {x for x in mod_state.get("verified_ids", [])}

    if is_hidden or clean_status == "hidden":
        hidden_ids.add(clean_id)
        verified_ids.discard(clean_id)
    else:
        hidden_ids.discard(clean_id)
        if clean_status == "verified":
            verified_ids.add(clean_id)
        else:
            verified_ids.discard(clean_id)

    mod_state["hidden_ids"] = sorted(list(hidden_ids))
    mod_state["verified_ids"] = sorted(list(verified_ids))
    save_moderation_state(mod_state)

    update_payload: dict[str, Any] = {
        "is_hidden": is_hidden,
    }

    supabase_ok = False
    if is_supabase_configured():
        url = f"{SUPABASE_URL}/rest/v1/community_reports?id=eq.{clean_id}"
        headers = _supabase_headers()
        headers["Prefer"] = "return=minimal"
        try:
            resp = _get_session().patch(url, headers=headers, json=update_payload, timeout=8)
            if resp.status_code in (200, 204):
                supabase_ok = True
            else:
                logger.warning("Supabase report status update returned %s: %s", resp.status_code, resp.text[:200])
        except Exception as exc:
            logger.warning("Supabase report status update exception: %s", exc)

    # Local fallback update
    local_reports = load_local_reports()
    updated = False
    for r in local_reports:
        if str(r.get("id", "")).strip().casefold() == clean_id_lower:
            r["status"] = clean_status
            r["is_hidden"] = is_hidden
            updated = True
            break
    if not updated and supabase_ok:
        rep = fetch_report_by_id(clean_id)
        if rep:
            rep["status"] = clean_status
            rep["is_hidden"] = is_hidden
            local_reports.insert(0, rep)
            updated = True
    if updated:
        save_local_reports(local_reports)

    return True


def delete_report(report_id: str) -> bool:
    """Permanently deletes a community report by ID."""
    clean_id = (report_id or "").strip()
    if not clean_id:
        return False

    clean_id_lower = clean_id.casefold()

    # Update persistent moderation state
    mod_state = load_moderation_state()
    deleted_ids = {x for x in mod_state.get("deleted_ids", [])}
    deleted_ids.add(clean_id)
    mod_state["deleted_ids"] = sorted(list(deleted_ids))
    mod_state["hidden_ids"] = [x for x in mod_state.get("hidden_ids", []) if x.casefold() != clean_id_lower]
    mod_state["verified_ids"] = [x for x in mod_state.get("verified_ids", []) if x.casefold() != clean_id_lower]
    save_moderation_state(mod_state)

    supabase_ok = False
    if is_supabase_configured():
        url = f"{SUPABASE_URL}/rest/v1/community_reports?id=eq.{clean_id}"
        headers = _supabase_headers()
        try:
            resp = _get_session().delete(url, headers=headers, timeout=8)
            if resp.status_code in (200, 204):
                supabase_ok = True
            else:
                logger.warning("Supabase report delete returned %s: %s", resp.status_code, resp.text[:200])
        except Exception as exc:
            logger.warning("Supabase report delete exception: %s", exc)

    # Local fallback delete
    local_reports = load_local_reports()
    initial_len = len(local_reports)
    filtered = [r for r in local_reports if str(r.get("id", "")).strip().casefold() != clean_id_lower]
    deleted_local = (len(filtered) < initial_len)
    if deleted_local:
        save_local_reports(filtered)

    return True


BROADCAST_FILE = COMMUNITY_REPORTS_PATH.parent / "active_broadcast.json"

DEFAULT_BROADCAST = {
    "is_active": True,
    "title": "REGIONAL PRECIPITATION ADVISORY",
    "message": "High porewater saturation active along Mandi & Kinnaur highway corridors. PWD rapid clearance teams dispatched.",
    "severity": "warning",
    "link": "/feed",
    "updated_at": "2026-10-22T06:00:00Z"
}


def get_active_broadcast() -> dict[str, Any]:
    """Retrieves the active highway/geotechnical emergency broadcast bulletin."""
    if BROADCAST_FILE.exists():
        try:
            with BROADCAST_FILE.open(encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            logger.debug("Failed reading broadcast file: %s", exc)
    return DEFAULT_BROADCAST


def set_active_broadcast(
    title: str,
    message: str,
    severity: str = "critical",
    link: str = "",
    is_active: bool = True
) -> dict[str, Any]:
    """Sets or broadcasts a statewide emergency hazard alert."""
    broadcast_data = {
        "is_active": bool(is_active),
        "title": (title or "EMERGENCY HAZARD NOTICE").strip().upper(),
        "message": (message or "").strip(),
        "severity": (severity or "critical").strip().lower(),
        "link": (link or "").strip(),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        BROADCAST_FILE.parent.mkdir(parents=True, exist_ok=True)
        with BROADCAST_FILE.open("w", encoding="utf-8") as f:
            json.dump(broadcast_data, f, indent=2)
    except OSError as exc:
        logger.warning("Failed writing broadcast file: %s", exc)
    return broadcast_data


def dismiss_active_broadcast() -> bool:
    """Dismisses/deactivates the live emergency broadcast."""
    current = get_active_broadcast()
    current["is_active"] = False
    try:
        with BROADCAST_FILE.open("w", encoding="utf-8") as f:
            json.dump(current, f, indent=2)
        return True
    except OSError as exc:
        logger.warning("Failed dismissing broadcast: %s", exc)
        return False


def upload_report_image(file: FileStorage, filename: str) -> str:
    """Uploads report image to Supabase Cloud Storage or local static folder.

    Validates binary header magic bytes to prevent MIME spoofing.
    Returns the public URL of the uploaded image, or an empty string on failure.
    """
    if not filename or not file:
        return ""

    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    unique_filename = f"report_{uuid.uuid4().hex[:12]}_{int(time.time())}.{ext}"
    content_type = MIME_TYPE_MAP.get(ext) or mimetypes.guess_type(filename)[0] or "image/jpeg"

    # Read binary content
    file.seek(0)
    file_bytes = file.read()

    # Validate image magic bytes
    if not is_valid_image_bytes(file_bytes):
        logger.warning("Rejected upload: file '%s' failed image magic byte verification.", filename)
        return ""

    if is_supabase_configured():
        upload_url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{unique_filename}"
        headers = _supabase_headers(content_type=content_type)
        headers["x-upsert"] = "false"  # Immutability: prevent overwriting existing assets

        try:
            resp = _get_session().post(upload_url, headers=headers, data=file_bytes, timeout=12)
            if resp.status_code in (200, 201):
                public_cdn_url = f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/{unique_filename}"
                return public_cdn_url
            logger.warning(
                "Supabase image upload failed with status %s: %s",
                resp.status_code,
                resp.text[:200],
            )
        except Exception as exc:
            logger.warning("Supabase image upload exception: %s", exc)

    # Local fallback save (used in local dev or if Supabase is unconfigured)
    try:
        COMMUNITY_REPORTS_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        save_path = COMMUNITY_REPORTS_UPLOAD_DIR / unique_filename
        with save_path.open("wb") as f:
            f.write(file_bytes)
        return f"/static/uploads/reports/{unique_filename}"
    except OSError as exc:
        logger.warning("Local image write skipped: %s", exc)
        return ""


def record_analytics_event(
    event_type: str,
    district: str,
    severity: str = "Moderate",
    movement_type: str = "Unknown",
    metadata: dict[str, Any] | None = None
) -> bool:
    """Inserts a telemetry event to Supabase analytics_events or falls back locally."""
    event_data = {
        "event_type": event_type,
        "district": district or "Unknown",
        "severity": severity or "Moderate",
        "movement_type": movement_type or "Unknown",
        "metadata": metadata or {},
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if is_supabase_configured():
        url = f"{SUPABASE_URL}/rest/v1/analytics_events"
        headers = _supabase_headers()
        headers["Prefer"] = "return=minimal"
        try:
            resp = _get_session().post(url, headers=headers, json=event_data, timeout=5)
            if resp.status_code in (200, 201):
                return True
        except Exception as exc:
            logger.debug("Failed recording analytics event to Supabase: %s", exc)
    return False


def fetch_analytics_summary(district: str = "all", time_range: str = "7d") -> dict[str, Any]:
    """Computes real-time analytics aggregation across reports and telemetry.

    Returns structured metrics, district risk density, movement classification breakdown,
    and recent activity ledger for the Admin Analytics Dashboard.
    """
    reports = fetch_community_reports(include_hidden=True)

    # Filter by district if not 'all'
    if district and district.lower() != "all":
        target = district.casefold()
        reports = [r for r in reports if str(r.get("district", "")).casefold() == target]

    total_reports = len(reports)
    critical_count = sum(1 for r in reports if str(r.get("severity", "")).lower() in ("critical", "high"))
    ai_dossiers_count = sum(1 for r in reports if isinstance(r.get("ai_assessment"), dict) and r["ai_assessment"])

    # Calculate estimated mitigation cost
    total_est_cost = 0.0
    for r in reports:
        assessment = r.get("ai_assessment")
        if isinstance(assessment, dict):
            boq = assessment.get("cost_estimate_boq")
            if isinstance(boq, dict):
                try:
                    total_est_cost += float(boq.get("total_cost_inr") or 0.0)
                except (ValueError, TypeError):
                    pass

    # Baseline calculation if BOQs not yet generated (~15 Lakh INR per critical/high slope stabilization)
    if total_est_cost == 0.0 and total_reports > 0:
        total_est_cost = (critical_count * 1500000.0) + ((total_reports - critical_count) * 450000.0)

    # District distribution
    district_counts: dict[str, int] = {}
    for r in reports:
        d = (r.get("district") or "Unknown").title()
        district_counts[d] = district_counts.get(d, 0) + 1

    district_dist = [
        {"district": d, "count": count, "percentage": round((count / max(total_reports, 1)) * 100, 1)}
        for d, count in sorted(district_counts.items(), key=lambda x: x[1], reverse=True)
    ]

    # Movement type distribution
    movement_counts: dict[str, int] = {}
    for r in reports:
        m = (r.get("movement_type") or "Slide").title()
        movement_counts[m] = movement_counts.get(m, 0) + 1

    movement_dist = [
        {"movement": m, "count": count, "percentage": round((count / max(total_reports, 1)) * 100, 1)}
        for m, count in sorted(movement_counts.items(), key=lambda x: x[1], reverse=True)
    ]

    return {
        "kpis": {
            "total_reports": total_reports,
            "critical_hazards": critical_count,
            "ai_dossiers_count": ai_dossiers_count,
            "ai_coverage_pct": round((ai_dossiers_count / max(total_reports, 1)) * 100, 1),
            "estimated_cost_inr": total_est_cost,
            "estimated_cost_cr": round(total_est_cost / 10000000.0, 2),
        },
        "district_distribution": district_dist,
        "movement_distribution": movement_dist,
        "recent_reports": reports[:20]
    }

