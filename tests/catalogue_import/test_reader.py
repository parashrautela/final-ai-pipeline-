"""tests/catalogue_import/test_reader.py

Phase 2 gate tests for the reader service:
Verifies parsing of all formats (.xlsx, .xls, .ods, .csv, .zip), sheet filtering,
header row detection, total row exclusion, text/code formatting, encodings,
delimiters, and size/row limits against the test fixtures.
"""

import asyncio
import time
from pathlib import Path
import pytest

from app.services.catalogue_import.reader import (
    read_source_file,
    read_html_table,
    detect_format_by_content,
    check_zip_security,
    ReaderLimitExceeded,
)

FIXTURES_DIR = Path(__file__).resolve().parents[4] / "plans" / "bulk-catalogue-import" / "test-data" / "fixtures"


def test_a1_xlsx_reader():
    """Test A1 (.xlsx): title rows above header, hidden sheet skipped, summary skipped, totals skipped."""
    file_path = FIXTURES_DIR / "A1_shree_balaji_stock_register.xlsx"
    assert file_path.exists(), f"Fixture missing: {file_path}"

    data = file_path.read_bytes()
    fmt = detect_format_by_content(data, file_path.name)
    assert fmt == "xlsx"

    res = read_source_file(data, file_path.name)
    assert res.source_kind == "xlsx"

    # Verify sheet detection
    sheet_names = [s.name for s in res.sheets]
    assert "Stock Register" in sheet_names
    assert "Summary" in sheet_names
    assert "Old 2024" in sheet_names

    # Verify Old 2024 is hidden
    old_sheet = next(s for s in res.sheets if s.name == "Old 2024")
    assert old_sheet.is_hidden is True

    # Verify Stock Register header row is row 4 (1-based)
    sr_sheet = next(s for s in res.sheets if s.name == "Stock Register")
    assert sr_sheet.is_hidden is False
    assert sr_sheet.header_row_index == 4
    assert "Design No." in sr_sheet.headers
    assert "G.Wt (gm)" in sr_sheet.headers

    # Summary sheet has only 2 columns -> not a product sheet
    sum_sheet = next(s for s in res.sheets if s.name == "Summary")
    assert sum_sheet.is_product_sheet is False

    # Stock Register product rows: 40 products + 1 identical duplicate + 1 duplicate with diff wt = 42 rows
    # The TOTAL row must be excluded!
    assert len(res.rows) == 42
    assert all(r.sheet == "Stock Register" for r in res.rows)

    # Check cell reading: code as text without trailing .0, spaces stripped
    codes = [r.raw.get("Design No.", "") for r in res.rows]
    assert any(".0" not in c and len(c) >= 5 for c in codes)
    # Total row is NOT in codes
    assert "TOTAL" not in codes
    assert all("total" not in c.lower() for c in codes)


def test_b_csv_reader():
    """Test B (.csv): UTF-8 BOM, semicolon delimiter, decimal commas."""
    file_path = FIXTURES_DIR / "B_rajesh_codes_export.csv"
    assert file_path.exists()

    data = file_path.read_bytes()
    fmt = detect_format_by_content(data, file_path.name)
    assert fmt == "csv"

    res = read_source_file(data, file_path.name)
    assert res.source_kind == "csv"
    assert res.delimiter == ";"
    assert res.encoding == "utf-8-sig"
    assert len(res.sheets) == 1

    sheet = res.sheets[0]
    assert sheet.header_row_index == 1
    assert "Design Code" in sheet.headers
    assert "Kul Vajan (gm)" in sheet.headers

    # 25 rows
    assert len(res.rows) == 25

    # Decimal commas preserved in raw
    weights = [r.raw.get("Kul Vajan (gm)", "") for r in res.rows if r.raw.get("Kul Vajan (gm)")]
    assert any("," in w for w in weights)


def test_b_ods_reader():
    """Test B (.ods): OpenDocument spreadsheet format parity."""
    file_path = FIXTURES_DIR / "B_rajesh_codes_export.ods"
    assert file_path.exists()

    data = file_path.read_bytes()
    fmt = detect_format_by_content(data, file_path.name)
    assert fmt == "ods"

    res = read_source_file(data, file_path.name)
    assert res.source_kind == "ods"
    assert len(res.rows) == 25

    sheet = res.sheets[0]
    assert "Design Code" in sheet.headers
    assert "Kul Vajan (gm)" in sheet.headers


def test_c_xls_reader():
    """Test C (.xls): legacy Excel BIFF8, alphanumeric codes."""
    file_path = FIXTURES_DIR / "C_legacy_billing_export.xls"
    assert file_path.exists()

    data = file_path.read_bytes()
    fmt = detect_format_by_content(data, file_path.name)
    assert fmt == "xls"

    res = read_source_file(data, file_path.name)
    assert res.source_kind == "xls"
    assert len(res.rows) == 13

    codes = [r.raw.get("Item Code", "") for r in res.rows]
    assert "BJ-1001" in codes
    assert "bj-1013" in codes or "BJ-1013" in codes


def test_d_multiple_product_sheets():
    """Test D (.xlsx): two product tabs (Rings and Necklaces)."""
    file_path = FIXTURES_DIR / "D_google_sheet_source.xlsx"
    assert file_path.exists()

    data = file_path.read_bytes()
    res = read_source_file(data, file_path.name)
    assert res.source_kind == "xlsx"
    assert res.multiple_product_sheets is True

    # Both sheets are product sheets
    prod_sheets = [s.name for s in res.sheets if s.is_product_sheet and not s.is_hidden]
    assert "Rings" in prod_sheets
    assert "Necklaces" in prod_sheets

    # By default, reads both visible product sheets
    assert len(res.rows) == 12

    # Can select only one sheet
    rings_only = read_source_file(data, file_path.name, selected_sheets=["Rings"])
    assert len(rings_only.rows) == 6
    assert all(r.sheet == "Rings" for r in rings_only.rows)


def test_e_hostile_and_broken():
    """Test E (.csv): duplicate headers, blank rows, formula/script injection, leading zeros."""
    file_path = FIXTURES_DIR / "E_hostile_and_broken.csv"
    assert file_path.exists()

    data = file_path.read_bytes()
    res = read_source_file(data, file_path.name)

    # Check duplicate header renamed
    sheet = res.sheets[0]
    assert "Weight" in sheet.headers
    assert "Weight (2)" in sheet.headers
    assert "Weight" in res.duplicate_headers_by_sheet.get(sheet.name, [])

    # Row 000123 keeps leading zeros
    codes = [r.raw.get("Code", "") for r in res.rows]
    assert "000123" in codes

    # Injection titles stored as raw plain text
    titles = [r.raw.get("Title", "") for r in res.rows]
    assert any("HYPERLINK" in t for t in titles)
    assert any("<script>" in t for t in titles)

    # Blank row in middle skipped; exactly 10 data rows
    assert len(res.rows) == 10


def test_f_too_many_rows_refused():
    """Test F (.csv): 5,001 data rows now accepted; 20,001 data rows -> refused with 20,000 row limit message."""
    file_path = FIXTURES_DIR / "F_too_many_rows.csv"
    assert file_path.exists()

    data = file_path.read_bytes()
    res = read_source_file(data, file_path.name)
    assert len(res.rows) == 5001

    over_limit_csv = (
        "Code,Title,Gross Wt\n"
        + "".join(f"P{i},Ring {i},5.0\n" for i in range(20001))
    ).encode("utf-8")
    with pytest.raises(ReaderLimitExceeded) as exc_info:
        read_source_file(over_limit_csv, "too_many_rows.csv")

    assert "20,000 rows" in str(exc_info.value)
    assert "split the file" in str(exc_info.value).lower()


def test_zip_security():
    """Test zip security: check limits and valid archives."""
    file_path = FIXTURES_DIR / "A1_photos.zip"
    assert file_path.exists()
    data = file_path.read_bytes()

    # Valid zip passes
    check_zip_security(data)

    # Excessive size test
    fake_oversize = b"PK\x03\x04" + b"0" * (201 * 1024 * 1024)
    with pytest.raises(ReaderLimitExceeded) as exc:
        check_zip_security(fake_oversize)
    assert "exceeds maximum" in str(exc.value)


@pytest.mark.asyncio
async def test_read_endpoint_marks_job_failed_on_row_limit():
    """Item 4: Over-limit file marks job status='failed' with 20,000-row message in error."""
    from unittest.mock import MagicMock, patch
    from fastapi import HTTPException
    from app.routers.catalogue_import import read_job

    job_id = "a98a6c52-edd7-4793-98b1-09150d660232"
    user_id = "fb20d512-d17b-4a3d-a793-9cce8a1eed5b"

    mock_job = {
        "id": job_id,
        "wholesaler_id": user_id,
        "status": "uploaded",
        "source_kind": "file",
        "source_files": [{"name": "too_many_rows.csv", "path": f"{user_id}/too_many_rows.csv"}],
    }

    mock_sb = MagicMock()
    mock_sb.table().select().eq().execute.return_value = MagicMock(data=[mock_job])

    f_bytes = (
        "Code,Title,Gross Wt\n"
        + "".join(f"P{i},Ring {i},5.0\n" for i in range(20001))
    ).encode("utf-8")

    with patch("app.routers.catalogue_import.get_owned_job", return_value=mock_job), \
         patch("app.routers.catalogue_import.get_supabase", return_value=mock_sb), \
         patch("app.routers.catalogue_import.download_from_storage", return_value=f_bytes):

        with pytest.raises(HTTPException) as exc_info:
            await read_job(job_id=job_id, user_id=user_id)

        assert exc_info.value.status_code == 400
        assert "20,000 rows" in exc_info.value.detail

        # Check job updated to status='failed' with error and summary={'create': 0}
        update_calls = mock_sb.table("catalogue_import_jobs").update.call_args_list
        failed_update = next((c[0][0] for c in update_calls if c[0][0].get("status") == "failed"), None)
        assert failed_update is not None, "catalogue_import_jobs was not updated with status='failed'"
        assert "20,000 rows" in failed_update["error"]
        assert failed_update["summary"] == {"create": 0}


@pytest.mark.asyncio
async def test_read_endpoint_clears_prior_rows_and_blocks_done_job():
    """Item 5: /read clears rows from earlier read and refuses committing/done jobs."""
    from unittest.mock import MagicMock, patch
    from fastapi import HTTPException
    from app.routers.catalogue_import import read_job

    job_id = "11111111-1111-1111-1111-111111111111"
    user_id = "fb20d512-d17b-4a3d-a793-9cce8a1eed5b"

    # 1. Calling read on a done job is rejected
    done_job = {"id": job_id, "wholesaler_id": user_id, "status": "done"}
    with patch("app.routers.catalogue_import.get_owned_job", return_value=done_job):
        with pytest.raises(HTTPException) as exc_info:
            await read_job(job_id=job_id, user_id=user_id)
        assert exc_info.value.status_code == 400
        assert "Cannot re-read a job that is already committing or completed" in exc_info.value.detail

    # 2. Re-reading an uploaded/failed job deletes prior rows
    active_job = {
        "id": job_id,
        "wholesaler_id": user_id,
        "status": "uploaded",
        "source_kind": "file",
        "source_files": [{"name": "small.csv", "path": f"{user_id}/small.csv"}],
    }
    mock_sb = MagicMock()
    mock_sb.table().select().eq().execute.return_value = MagicMock(data=[active_job])
    mock_sb.table().update().eq().in_().execute.return_value = MagicMock(data=[active_job])

    small_csv = b"Code,Title,Gross Wt\n101,Ring,5.0\n"
    with patch("app.routers.catalogue_import.get_owned_job", return_value=active_job), \
         patch("app.routers.catalogue_import.get_supabase", return_value=mock_sb), \
         patch("app.routers.catalogue_import.download_from_storage", return_value=small_csv):

        await read_job(job_id=job_id, user_id=user_id)

        # Check delete was called on catalogue_import_rows for job_id
        mock_sb.table.assert_any_call("catalogue_import_rows")
        mock_sb.table("catalogue_import_rows").delete.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_read_calls_atomic_claim():
    """Item 13: Concurrent /read calls on same job -> atomic claim prevents duplicate row inserts."""
    from unittest.mock import MagicMock, patch
    from app.routers.catalogue_import import read_job, analyze_job_endpoint

    job_id = "22222222-2222-2222-2222-222222222222"
    user_id = "fb20d512-d17b-4a3d-a793-9cce8a1eed5b"

    csv_data = b"Code,Title,Gross Wt\n101,Ring,5.0\n102,Bangle,12.0\n"

    # Simulate database state
    job_record = {
        "id": job_id,
        "wholesaler_id": user_id,
        "status": "uploaded",
        "source_kind": "file",
        "source_files": [{"name": "stock.csv", "path": f"{user_id}/stock.csv"}],
        "answers": {},
        "summary": {},
    }

    inserted_rows = []
    claimed = False

    def mock_table(table_name):
        mock_tbl = MagicMock()
        if table_name == "catalogue_import_jobs":
            def mock_update(payload):
                chain = MagicMock()
                def mock_in_(field, vals):
                    nonlocal claimed
                    inner_chain = MagicMock()
                    def mock_execute():
                        nonlocal claimed
                        if "status" in payload and payload["status"] == "reading":
                            if not claimed and job_record["status"] in vals:
                                claimed = True
                                job_record["status"] = "reading"
                                return MagicMock(data=[dict(job_record)])
                            else:
                                return MagicMock(data=[])
                        return MagicMock(data=[dict(job_record)])
                    inner_chain.execute = mock_execute
                    return inner_chain
                chain.eq.return_value.in_ = mock_in_
                def direct_execute():
                    job_record.update(payload)
                    return MagicMock(data=[dict(job_record)])
                chain.eq.return_value.execute = direct_execute
                return chain
            mock_tbl.update = mock_update

            def mock_select(*args, **kwargs):
                chain = MagicMock()
                chain.eq.return_value.execute.return_value = MagicMock(data=[dict(job_record)])
                return chain
            mock_tbl.select = mock_select

        elif table_name == "catalogue_import_rows":
            mock_tbl.delete.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
            def mock_insert(batch):
                inserted_rows.extend(batch)
                return MagicMock(execute=MagicMock(return_value=MagicMock(data=batch)))
            mock_tbl.insert = mock_insert
            mock_tbl.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
            mock_tbl.select.return_value.eq.return_value.execute.return_value = MagicMock(data=inserted_rows, count=len(inserted_rows))

        elif table_name == "catalogue_import_profiles":
            mock_tbl.select.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
            mock_tbl.insert.return_value.execute.return_value = MagicMock(data=[{"id": "mock-prof"}])

        elif table_name == "products":
            mock_tbl.select.return_value.eq.return_value.execute.return_value = MagicMock(data=[])

        return mock_tbl

    mock_sb = MagicMock()
    mock_sb.table.side_effect = mock_table
    mock_sb.rpc.side_effect = lambda fn, params: MagicMock(
        execute=MagicMock(return_value=MagicMock(data=len(params["p_rows"])))
    )

    with patch("app.routers.catalogue_import.get_owned_job", side_effect=lambda j, u: dict(job_record)), \
         patch("app.routers.catalogue_import.get_supabase", return_value=mock_sb), \
         patch("app.routers.catalogue_import.download_from_storage", return_value=csv_data):

        # Run two read calls concurrently
        res1, res2 = await asyncio.gather(
            read_job(job_id=job_id, user_id=user_id),
            read_job(job_id=job_id, user_id=user_id),
        )

        # One caller did the work, the other returned status
        statuses = [res1["status"], res2["status"]]
        assert "read" in statuses
        assert any(r.get("already_claimed") for r in [res1, res2])

        # Exactly 2 data rows inserted (no duplicates from double read!)
        assert len(inserted_rows) == 2

        # Advance to analyze -> job reaches 'ready'
        analyze_res = await analyze_job_endpoint(job_id=job_id, user_id=user_id)
        assert analyze_res["status"] == "ready"
        assert job_record["status"] == "ready"


def _build_synthetic_html_export(num_data_rows: int = 12) -> bytes:
    headers = [
        "S.No", "Barcode", "Product", "Type", "Metal", "Purity",
        "Gross Weight(g)", "Stone Weight(g)", "Net Weight(g)", "In Stock", "Sold To",
    ]
    header_cells = "".join(f"<td>{h}</td>" for h in headers)
    rows_html = [
        "<tr><td>&nbsp;</td></tr>",
        "<tr><td>SUMMARY REPORT FROM 01/01/2026 TO 31/01/2026</td></tr>",
        f"<tr>{header_cells}</tr>",
    ]
    for i in range(1, num_data_rows + 1):
        product = f"<b>Gold&nbsp;Ring</b> {i}" if i % 2 == 1 else f"<span>Chain &amp; Pendant</span><br>Design {i}"
        rows_html.append(
            "<tr>"
            f"<td>{i}</td>"
            f"<td>BR-{1000 + i}</td>"
            f"<td>{product}</td>"
            f"<td>Ring&nbsp;</td>"
            f"<td>Gold</td>"
            f"<td>22K</td>"
            f"<td>{10.0 + i:.2f}</td>"
            f"<td>1.5</td>"
            f"<td>{8.5 + i:.2f}</td>"
            f"<td><b>Yes</b></td>"
            f"<td>&nbsp;</td>"
            "</tr>"
        )
    rows_html.append("<tr><td>&nbsp;</td><td></td><td></td></tr>")
    rows_html.append(
        "<tr><td>Total</td><td></td><td></td><td></td><td></td><td></td>"
        "<td>198.00</td><td>18.0</td><td>180.00</td><td>12</td><td></td></tr>"
    )
    html = (
        "\ufeff"
        "<html xmlns:o='urn:schemas-microsoft-com:office:office' "
        "xmlns:x='urn:schemas-microsoft-com:office:excel'>"
        "<head><style>td { color: black; }</style><script>var ignoreMe = 1;</script></head>"
        "<body><table>"
        + "".join(rows_html)
        + "</table></body></html>"
    )
    return html.encode("utf-8")


def test_html_table_saved_as_xls():
    """HTML table export saved with .xls extension is detected as html and parsed cleanly."""
    data = _build_synthetic_html_export(num_data_rows=12)

    assert detect_format_by_content(data, "exportData.xls") == "html"
    assert detect_format_by_content(b"  \n<!DOCTYPE html><table></table>", "x.xls") == "html"
    assert detect_format_by_content(b"\xef\xbb\xbf\t<table><tr><td>a</td></tr></table>", "x.xls") == "html"

    res = read_source_file(data, "exportData.xls")
    assert res.source_kind == "html"
    assert res.encoding == "utf-8"
    assert res.delimiter is None
    assert len(res.sheets) == 1

    sheet = res.sheets[0]
    assert sheet.name == "exportData"
    assert sheet.header_row_index == 3
    assert sheet.headers == [
        "S.No", "Barcode", "Product", "Type", "Metal", "Purity",
        "Gross Weight(g)", "Stone Weight(g)", "Net Weight(g)", "In Stock", "Sold To",
    ]
    assert len(sheet.headers) == 11
    assert sheet.row_count == 12
    assert len(res.rows) == 12

    first = res.rows[0]
    assert first.row_number == 4
    assert first.raw["S.No"] == "1"
    assert first.raw["Barcode"] == "BR-1001"
    assert first.raw["Product"] == "Gold Ring 1"
    assert first.raw["Type"] == "Ring"
    assert first.raw["In Stock"] == "Yes"
    assert first.raw["Sold To"] == ""

    second = res.rows[1]
    assert second.raw["Product"] == "Chain & Pendant Design 2"

    # Total and blank rows skipped
    assert all(r.raw["S.No"] != "Total" for r in res.rows)
    assert all(r.raw["S.No"] != "" for r in res.rows)


def test_html_table_10000_rows_performance():
    """10,000-row HTML table export reads well under 5 seconds."""
    data = _build_synthetic_html_export(num_data_rows=10000)

    t0 = time.monotonic()
    res = read_source_file(data, "exportData.xls")
    elapsed = time.monotonic() - t0

    assert len(res.rows) == 10000
    assert elapsed < 5.0, f"10,000-row HTML table took {elapsed:.2f}s (expected < 5s)"


def test_html_table_picks_largest_table_and_handles_colspan():
    """Skips 1-row banner table, picks largest table, ignores scripts/styles, keeps 1 cell for colspan."""
    html = (
        "<html><head><title>Ignored</title></head><body>"
        "<table><tr><td>Banner</td></tr></table>"
        "<table>"
        "<tr><td>Code</td><td>Name</td><td>Weight</td></tr>"
        "<tr><td colspan='2'>A1<script>bad()</script></td><td>Ring</td><td>5.0</td></tr>"
        "<tr><td>A2</td><td>Bangle<style>.x{}</style></td><td>10.0</td></tr>"
        "</table>"
        "</body></html>"
    ).encode("utf-8")
    sheets, rows, _ = read_html_table(html, "report.xls")
    assert len(sheets) == 1
    assert len(rows) == 2
    assert rows[0].raw == {"Code": "A1", "Name": "Ring", "Weight": "5"}
    assert rows[1].raw == {"Code": "A2", "Name": "Bangle", "Weight": "10"}


def test_csv_field_limit_exceeded_raises_friendly_error():
    """Unterminated quote CSV with >131,072 char field raises ReaderLimitExceeded with friendly message."""
    bad_csv = b'Code,Title,Weight\n1,"' + (b"X" * 200_005)
    with pytest.raises(ReaderLimitExceeded) as exc_info:
        read_source_file(bad_csv, "broken.csv")

    assert str(exc_info.value) == (
        "This file could not be read as a spreadsheet. "
        "Open it in Excel or Google Sheets and save it again as .xlsx or .csv."
    )



