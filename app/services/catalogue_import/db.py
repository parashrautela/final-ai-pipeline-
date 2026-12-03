"""app/services/catalogue_import/db.py

Shared Supabase helpers for bulk catalogue import scale:
- Paged product fetching to avoid PostgREST's 1,000-row response cap.
- Bulk RPC analysis row updates with bounded concurrent per-row fallback.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

logger = logging.getLogger(__name__)

PRODUCTS_PAGE_SIZE = 1000
ROW_UPDATE_WORKERS = 8
ANALYSIS_RPC_CHUNK = 500

# Set to True if catalogue_import_apply_analysis is not deployed in Postgres yet
# so subsequent calls skip the RPC and use the concurrent per-row path directly.
_analysis_rpc_unavailable = False


def fetch_all_products(sb: Any, wholesaler_id: str, columns: str) -> list[dict[str, Any]]:
    """Fetch all products for a wholesaler, paging around PostgREST's 1,000-row cap."""
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        res = (
            sb.table("products")
            .select(columns)
            .eq("wholesaler_id", wholesaler_id)
            .order("id")
            .range(start, start + PRODUCTS_PAGE_SIZE - 1)
            .execute()
        )
        page = res.data or []
        rows.extend(page)
        if len(page) < PRODUCTS_PAGE_SIZE:
            break
        start += PRODUCTS_PAGE_SIZE
    return rows


def _row_update_fields(r: Any) -> dict[str, Any]:
    """Build the shared mutable column payload for a single analyzed row."""
    return {
        "normalized": r.to_normalized_dict(),
        "product_code": r.product_code,
        "action": r.action,
        "changes": r.changes,
        "messages": r.messages,
        "photo_refs": [p.filename for p in ([r.photo_file] if r.photo_file else []) + r.extra_photos],
    }


def _row_rpc_payload(r: Any) -> dict[str, Any]:
    """Build one element of p_rows for public.catalogue_import_apply_analysis."""
    return {
        "sheet": r.sheet,
        "row_number": r.row_number,
        **_row_update_fields(r),
    }


def _is_missing_rpc_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    text = " ".join(part for part in (str(code or ""), str(message or ""), str(exc)) if part)
    return (
        "PGRST202" in text
        or "Could not find the function" in text
        or "catalogue_import_apply_analysis" in text
    )


def _update_single_row(sb: Any, job_id: str, r: Any) -> None:
    (
        sb.table("catalogue_import_rows")
        .update(_row_update_fields(r))
        .eq("job_id", job_id)
        .eq("sheet", r.sheet)
        .eq("row_number", r.row_number)
        .execute()
    )


def _update_analysis_rows_per_row_sync(
    sb: Any,
    job_id: str,
    norm_rows: list[Any],
    max_workers: int = ROW_UPDATE_WORKERS,
) -> None:
    """Run per-row catalogue_import_rows updates concurrently with a bounded thread pool."""
    if not norm_rows:
        return
    first_exc: Optional[Exception] = None
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_update_single_row, sb, job_id, r) for r in norm_rows]
        for fut in futures:
            try:
                fut.result()
            except Exception as exc:
                if first_exc is None:
                    first_exc = exc
    if first_exc is not None:
        raise first_exc


def update_analysis_rows_sync(
    sb: Any,
    job_id: str,
    norm_rows: list[Any],
    max_workers: int = ROW_UPDATE_WORKERS,
) -> None:
    """Write analyzed catalogue_import_rows in bulk via RPC, falling back to per-row updates."""
    global _analysis_rpc_unavailable
    if not norm_rows:
        return
    if _analysis_rpc_unavailable:
        _update_analysis_rows_per_row_sync(sb, job_id, norm_rows, max_workers=max_workers)
        return

    for start in range(0, len(norm_rows), ANALYSIS_RPC_CHUNK):
        chunk = norm_rows[start : start + ANALYSIS_RPC_CHUNK]
        payload = [_row_rpc_payload(r) for r in chunk]
        try:
            res = sb.rpc(
                "catalogue_import_apply_analysis",
                {"p_job_id": job_id, "p_rows": payload},
            ).execute()
        except Exception as exc:
            if _is_missing_rpc_error(exc):
                logger.warning(
                    "RPC catalogue_import_apply_analysis unavailable (%s); falling back to per-row updates",
                    exc,
                )
                _analysis_rpc_unavailable = True
                _update_analysis_rows_per_row_sync(sb, job_id, norm_rows, max_workers=max_workers)
                return
            raise

        matched = res.data
        if isinstance(matched, bool) or not isinstance(matched, int) or matched != len(chunk):
            raise RuntimeError(
                f"catalogue_import_apply_analysis matched {matched} of {len(chunk)} rows for job {job_id}"
            )


async def update_analysis_rows(
    sb: Any,
    job_id: str,
    norm_rows: list[Any],
    max_workers: int = ROW_UPDATE_WORKERS,
) -> None:
    """Update analyzed catalogue_import_rows off the event loop (bulk RPC with per-row fallback)."""
    if not norm_rows:
        return
    await asyncio.to_thread(update_analysis_rows_sync, sb, job_id, norm_rows, max_workers)
