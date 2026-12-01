"""app/services/catalogue_import/db.py

Shared Supabase helpers for bulk catalogue import scale:
- Paged product fetching to avoid PostgREST's 1,000-row response cap.
- Bounded concurrent row updates for analyzed import rows.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

PRODUCTS_PAGE_SIZE = 1000
ROW_UPDATE_WORKERS = 8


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


def _update_single_row(sb: Any, job_id: str, r: Any) -> None:
    sb.table("catalogue_import_rows").update({
        "normalized": r.to_normalized_dict(),
        "product_code": r.product_code,
        "action": r.action,
        "changes": r.changes,
        "messages": r.messages,
        "photo_refs": [p.filename for p in ([r.photo_file] if r.photo_file else []) + r.extra_photos],
    }).eq("job_id", job_id).eq("sheet", r.sheet).eq("row_number", r.row_number).execute()


def update_analysis_rows_sync(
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


async def update_analysis_rows(
    sb: Any,
    job_id: str,
    norm_rows: list[Any],
    max_workers: int = ROW_UPDATE_WORKERS,
) -> None:
    """Update analyzed catalogue_import_rows off the event loop with bounded concurrency."""
    if not norm_rows:
        return
    await asyncio.to_thread(update_analysis_rows_sync, sb, job_id, norm_rows, max_workers)
