"""tests/catalogue_import/test_import_scale.py

Scale tests for bulk catalogue import:
(a) 20,000 row limit boundary (20,000 passes, 20,001 raises ReaderLimitExceeded).
(b) Paged product fetch returns all 2,500 rows in order across 1,000-row pages.
(c) Concurrent row update helper runs all N updates and re-raises on failure.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.catalogue_import.db import (
    PRODUCTS_PAGE_SIZE,
    fetch_all_products,
    update_analysis_rows,
)
from app.services.catalogue_import.normalize import NormalizedRow
from app.services.catalogue_import.reader import (
    MAX_DATA_ROWS,
    ReaderLimitExceeded,
    read_source_file,
)


def _make_csv_bytes(num_rows: int) -> bytes:
    header = "Code,Title,Gross Wt\n"
    body = "".join(f"C{i:05d},Ring {i},5.0\n" for i in range(1, num_rows + 1))
    return (header + body).encode("utf-8")


def test_row_limit_20000_passes_and_20001_raises():
    """(a) 20,000 data rows succeeds; 20,001 raises ReaderLimitExceeded."""
    assert MAX_DATA_ROWS == 20000

    ok_res = read_source_file(_make_csv_bytes(20000), "exact_20000.csv")
    assert len(ok_res.rows) == 20000

    with pytest.raises(ReaderLimitExceeded) as exc_info:
        read_source_file(_make_csv_bytes(20001), "over_20001.csv")
    assert "20,000 rows" in str(exc_info.value)
    assert "Please split the file into smaller batches." in str(exc_info.value)


class _FakePagedProductsTable:
    def __init__(self, rows: list[dict[str, Any]], expected_wid: str, expected_cols: str) -> None:
        self._rows = rows
        self._expected_wid = expected_wid
        self._expected_cols = expected_cols
        self.range_calls: list[tuple[int, int]] = []
        self._cols: str | None = None
        self._wid: str | None = None
        self._order_col: str | None = None
        self._start = 0
        self._end = 999

    def select(self, columns: str) -> _FakePagedProductsTable:
        self._cols = columns
        return self

    def eq(self, col: str, val: str) -> _FakePagedProductsTable:
        assert col == "wholesaler_id"
        self._wid = val
        return self

    def order(self, col: str) -> _FakePagedProductsTable:
        self._order_col = col
        return self

    def range(self, start: int, end: int) -> _FakePagedProductsTable:
        self._start = start
        self._end = end
        self.range_calls.append((start, end))
        return self

    def execute(self) -> SimpleNamespace:
        assert self._cols == self._expected_cols
        assert self._wid == self._expected_wid
        assert self._order_col == "id"
        assert self._end - self._start + 1 == PRODUCTS_PAGE_SIZE
        page = self._rows[self._start : min(self._end + 1, self._start + PRODUCTS_PAGE_SIZE)]
        return SimpleNamespace(data=page)


class _FakePagedSupabase:
    def __init__(self, rows: list[dict[str, Any]], expected_wid: str, expected_cols: str) -> None:
        self.products_table = _FakePagedProductsTable(rows, expected_wid, expected_cols)

    def table(self, name: str) -> _FakePagedProductsTable:
        assert name == "products"
        return self.products_table


def test_fetch_all_products_pages_2500_rows_in_order():
    """(b) Paging helper fetches 2,500 rows in pages of 1,000 and returns all in order."""
    all_rows = [{"id": f"prod-{i:04d}", "product_code": f"CODE-{i:04d}"} for i in range(2500)]
    cols = "id, product_code"
    fake_sb = _FakePagedSupabase(all_rows, expected_wid="wid-1", expected_cols=cols)

    result = fetch_all_products(fake_sb, "wid-1", cols)

    assert len(result) == 2500
    assert result == all_rows
    assert fake_sb.products_table.range_calls == [(0, 999), (1000, 1999), (2000, 2999)]


class _FakeRowUpdateQuery:
    def __init__(self, tracker: _FakeUpdateSupabase, payload: dict[str, Any]) -> None:
        self._tracker = tracker
        self._payload = payload
        self._filters: dict[str, Any] = {}

    def eq(self, col: str, val: Any) -> _FakeRowUpdateQuery:
        self._filters[col] = val
        return self

    def execute(self) -> SimpleNamespace:
        row_num = self._filters.get("row_number")
        if self._tracker.fail_on_row is not None and row_num == self._tracker.fail_on_row:
            raise RuntimeError(f"Simulated DB failure on row {row_num}")
        if self._tracker.delay_seconds:
            time.sleep(self._tracker.delay_seconds)
        with self._tracker.lock:
            self._tracker.recorded.append((dict(self._filters), dict(self._payload)))
        return SimpleNamespace(data=[])


class _FakeUpdateTable:
    def __init__(self, tracker: _FakeUpdateSupabase) -> None:
        self._tracker = tracker

    def update(self, payload: dict[str, Any]) -> _FakeRowUpdateQuery:
        return _FakeRowUpdateQuery(self._tracker, payload)


class _FakeUpdateSupabase:
    def __init__(self, fail_on_row: int | None = None, delay_seconds: float = 0.0) -> None:
        self.fail_on_row = fail_on_row
        self.delay_seconds = delay_seconds
        self.lock = threading.Lock()
        self.recorded: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def table(self, name: str) -> _FakeUpdateTable:
        assert name == "catalogue_import_rows"
        return _FakeUpdateTable(self)


def _make_norm_rows(count: int) -> list[NormalizedRow]:
    return [
        NormalizedRow(
            sheet="Sheet1",
            row_number=i,
            raw={"Code": f"P{i}"},
            product_code=f"P{i}",
            title=f"Item {i}",
            action="create",
            changes={"gross_weight": 5.0},
            messages=[],
        )
        for i in range(1, count + 1)
    ]


@pytest.mark.asyncio
async def test_update_analysis_rows_runs_all_and_reraises_on_failure():
    """(c) Concurrent update helper runs all N updates and re-raises when one fails."""
    rows = _make_norm_rows(40)

    ok_sb = _FakeUpdateSupabase(delay_seconds=0.005)
    await update_analysis_rows(ok_sb, "job-1", rows)

    assert len(ok_sb.recorded) == 40
    recorded_row_numbers = {filters["row_number"] for filters, _ in ok_sb.recorded}
    assert recorded_row_numbers == set(range(1, 41))
    for filters, payload in ok_sb.recorded:
        assert filters["job_id"] == "job-1"
        assert filters["sheet"] == "Sheet1"
        assert payload["product_code"] == f"P{filters['row_number']}"
        assert payload["action"] == "create"

    failing_sb = _FakeUpdateSupabase(fail_on_row=17)
    with pytest.raises(RuntimeError, match="Simulated DB failure on row 17"):
        await update_analysis_rows(failing_sb, "job-2", rows)

    # All other 39 rows still completed before exception propagated
    assert len(failing_sb.recorded) == 39
    assert 17 not in {filters["row_number"] for filters, _ in failing_sb.recorded}
