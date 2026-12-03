"""tests/catalogue_import/test_import_scale.py

Scale tests for bulk catalogue import:
- 20,000 row limit boundary (20,000 passes, 20,001 raises ReaderLimitExceeded).
- Paged product fetch returns all 2,500 rows in order across 1,000-row pages.
- Concurrent per-row update helper runs all N updates and re-raises on failure.
- Bulk analysis RPC chunking, count verification, fallback flag, error propagation, and payload shape.
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

import app.services.catalogue_import.db as db_mod
from app.services.catalogue_import.db import (
    ANALYSIS_RPC_CHUNK,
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


@pytest.fixture(autouse=True)
def _reset_analysis_rpc_flag():
    db_mod._analysis_rpc_unavailable = False
    yield
    db_mod._analysis_rpc_unavailable = False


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


class _FakeRpcCall:
    def __init__(self, tracker: _FakeUpdateSupabase, fn_name: str, params: dict[str, Any]) -> None:
        self._tracker = tracker
        self._fn_name = fn_name
        self._params = params

    def execute(self) -> SimpleNamespace:
        call_idx = len(self._tracker.rpc_calls) + 1
        self._tracker.rpc_calls.append((self._fn_name, dict(self._params)))
        if self._tracker.rpc_error is not None and (
            self._tracker.rpc_error_on_call is None or call_idx == self._tracker.rpc_error_on_call
        ):
            raise self._tracker.rpc_error
        rows = self._params["p_rows"]
        if self._tracker.rpc_matched_override is not None:
            matched = self._tracker.rpc_matched_override(rows)
        else:
            matched = len(rows)
        return SimpleNamespace(data=matched)


class _FakeUpdateSupabase:
    def __init__(
        self,
        fail_on_row: int | None = None,
        delay_seconds: float = 0.0,
        rpc_error: Exception | None = None,
        rpc_error_on_call: int | None = None,
        rpc_matched_override: Any = None,
    ) -> None:
        self.fail_on_row = fail_on_row
        self.delay_seconds = delay_seconds
        self.rpc_error = rpc_error
        self.rpc_error_on_call = rpc_error_on_call
        self.rpc_matched_override = rpc_matched_override
        self.lock = threading.Lock()
        self.recorded: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []

    def table(self, name: str) -> _FakeUpdateTable:
        assert name == "catalogue_import_rows"
        return _FakeUpdateTable(self)

    def rpc(self, fn_name: str, params: dict[str, Any]) -> _FakeRpcCall:
        return _FakeRpcCall(self, fn_name, params)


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
async def test_update_analysis_rows_runs_all_and_reraises_on_failure(monkeypatch):
    """Concurrent per-row fallback helper runs all N updates and re-raises when one fails."""
    monkeypatch.setattr(db_mod, "_analysis_rpc_unavailable", True)
    rows = _make_norm_rows(40)

    ok_sb = _FakeUpdateSupabase(delay_seconds=0.005)
    await update_analysis_rows(ok_sb, "job-1", rows)

    assert ok_sb.rpc_calls == []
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


@pytest.mark.asyncio
async def test_update_analysis_rows_bulk_rpc_chunks_1201_rows():
    """(a) 1,201 rows produce 3 rpc calls of 500, 500, 201 and no per-row updates."""
    assert ANALYSIS_RPC_CHUNK == 500
    rows = _make_norm_rows(1201)
    fake_sb = _FakeUpdateSupabase()

    await update_analysis_rows(fake_sb, "job-bulk", rows)

    assert len(fake_sb.rpc_calls) == 3
    assert [len(params["p_rows"]) for _, params in fake_sb.rpc_calls] == [500, 500, 201]
    assert all(
        fn == "catalogue_import_apply_analysis" and params["p_job_id"] == "job-bulk"
        for fn, params in fake_sb.rpc_calls
    )
    assert fake_sb.recorded == []


@pytest.mark.asyncio
async def test_update_analysis_rows_raises_on_matched_count_mismatch():
    """(b) A returned count lower than the chunk size raises RuntimeError."""
    rows = _make_norm_rows(10)
    fake_sb = _FakeUpdateSupabase(rpc_matched_override=lambda chunk: len(chunk) - 1)

    with pytest.raises(RuntimeError, match="9 of 10"):
        await update_analysis_rows(fake_sb, "job-mismatch", rows)

    assert fake_sb.recorded == []
    assert db_mod._analysis_rpc_unavailable is False


@pytest.mark.asyncio
async def test_update_analysis_rows_missing_rpc_falls_back_and_sets_flag(caplog):
    """(c) Missing RPC error falls back to per-row updates for all rows and skips RPC on later calls."""
    rows = _make_norm_rows(510)
    missing_err = RuntimeError(
        "PGRST202: Could not find the function public.catalogue_import_apply_analysis(p_job_id, p_rows) in the schema cache"
    )
    # Fail on chunk 2 so we also verify ALL 510 rows are written via per-row fallback
    fake_sb1 = _FakeUpdateSupabase(rpc_error=missing_err, rpc_error_on_call=2)

    with caplog.at_level(logging.WARNING, logger=db_mod.__name__):
        await update_analysis_rows(fake_sb1, "job-fb-1", rows)

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert len(fake_sb1.rpc_calls) == 2
    assert len(fake_sb1.recorded) == 510
    assert {f["row_number"] for f, _ in fake_sb1.recorded} == set(range(1, 511))
    assert db_mod._analysis_rpc_unavailable is True

    # Second call skips RPC completely and logs no additional warning
    fake_sb2 = _FakeUpdateSupabase()
    with caplog.at_level(logging.WARNING, logger=db_mod.__name__):
        await update_analysis_rows(fake_sb2, "job-fb-2", rows[:20])

    assert fake_sb2.rpc_calls == []
    assert len(fake_sb2.recorded) == 20
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


@pytest.mark.asyncio
async def test_update_analysis_rows_unrelated_rpc_error_propagates():
    """(d) An unrelated RPC error propagates unchanged and does not set the fallback flag."""
    rows = _make_norm_rows(5)
    fake_sb = _FakeUpdateSupabase(rpc_error=ValueError("connection reset by peer"))

    with pytest.raises(ValueError, match="connection reset by peer"):
        await update_analysis_rows(fake_sb, "job-err", rows)

    assert len(fake_sb.rpc_calls) == 1
    assert fake_sb.recorded == []
    assert db_mod._analysis_rpc_unavailable is False


@pytest.mark.asyncio
async def test_update_analysis_rows_rpc_payload_has_exact_8_keys():
    """(e) Payload elements contain exactly the 8 expected keys matching _update_single_row."""
    expected_keys = {
        "sheet",
        "row_number",
        "normalized",
        "product_code",
        "action",
        "changes",
        "messages",
        "photo_refs",
    }
    row_with_photos = NormalizedRow(
        sheet="Stock",
        row_number=1,
        raw={"Code": "A1"},
        product_code="A1",
        title="Gold Ring",
        action="update",
        changes={"gross_weight": {"old": 4.0, "new": 5.0}},
        messages=[{"level": "warning", "text": "check weight"}],
        photo_file=SimpleNamespace(filename="main.jpg"),
        extra_photos=[SimpleNamespace(filename="side.jpg")],
    )
    row_with_nulls = NormalizedRow(
        sheet=None,  # type: ignore[arg-type]
        row_number=2,
        raw={},
        product_code=None,
        action="error",
        changes=None,
        messages=[],
    )

    fake_sb = _FakeUpdateSupabase()
    await update_analysis_rows(fake_sb, "job-keys", [row_with_photos, row_with_nulls])

    assert len(fake_sb.rpc_calls) == 1
    fn_name, params = fake_sb.rpc_calls[0]
    assert fn_name == "catalogue_import_apply_analysis"
    assert params["p_job_id"] == "job-keys"
    p_rows = params["p_rows"]
    assert len(p_rows) == 2

    for elem in p_rows:
        assert set(elem.keys()) == expected_keys

    assert p_rows[0] == {
        "sheet": "Stock",
        "row_number": 1,
        "normalized": row_with_photos.to_normalized_dict(),
        "product_code": "A1",
        "action": "update",
        "changes": {"gross_weight": {"old": 4.0, "new": 5.0}},
        "messages": [{"level": "warning", "text": "check weight"}],
        "photo_refs": ["main.jpg", "side.jpg"],
    }
    assert p_rows[1] == {
        "sheet": None,
        "row_number": 2,
        "normalized": row_with_nulls.to_normalized_dict(),
        "product_code": None,
        "action": "error",
        "changes": None,
        "messages": [],
        "photo_refs": [],
    }
