"""Multiple catalogues support: job creation ownership, product payloads, and sheet sync."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.routers import catalogue_import as ci
from app.services.catalogue_import import sheet_sync
from app.services.catalogue_import.commit import _build_product_payload, _build_update_payload


@pytest.mark.asyncio
async def test_create_job_with_unowned_catalogue_returns_403():
    sb = MagicMock()
    sb.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []

    req = ci.CreateJobRequest(
        source_kind="gsheet",
        gsheet_url="https://docs.google.com/spreadsheets/d/abc/edit",
        catalogue_id="cat-other",
    )
    with patch.object(ci, "get_supabase", return_value=sb):
        with pytest.raises(HTTPException) as exc_info:
            await ci.create_import_job(req, user_id="user-1")

    assert exc_info.value.status_code == 403
    assert "Catalogue not found" in exc_info.value.detail
    sb.table.return_value.insert.assert_not_called()


@pytest.mark.asyncio
async def test_create_job_with_owned_catalogue_stores_catalogue_id():
    sb = MagicMock()
    sb.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
        {"id": "cat-1"}
    ]
    sb.table.return_value.insert.return_value.execute.return_value.data = [
        {"id": "job-1", "status": "uploaded"}
    ]

    req = ci.CreateJobRequest(
        source_kind="gsheet",
        gsheet_url="https://docs.google.com/spreadsheets/d/abc/edit",
        catalogue_id="cat-1",
    )
    with patch.object(ci, "get_supabase", return_value=sb):
        res = await ci.create_import_job(req, user_id="user-1")

    assert res == {"job_id": "job-1", "status": "uploaded"}
    inserted = sb.table.return_value.insert.call_args.args[0]
    assert inserted["catalogue_id"] == "cat-1"


def test_build_product_payload_includes_catalogue_id_only_when_given():
    norm = {"title": "Gold Ring", "jewellery_type": "Rings", "gross_weight": 5.2}

    with_cat = _build_product_payload(
        wholesaler_id="user-1",
        job_id="job-1",
        code="R101",
        norm=norm,
        catalogue_id="cat-1",
    )
    assert with_cat["catalogue_id"] == "cat-1"

    without_cat = _build_product_payload(
        wholesaler_id="user-1",
        job_id="job-1",
        code="R102",
        norm=norm,
    )
    assert "catalogue_id" not in without_cat


def test_build_update_payload_never_contains_catalogue_id():
    norm = {"title": "Gold Ring Updated", "jewellery_type": "Rings", "gross_weight": 5.5}
    existing = {"id": "prod-1", "catalogue_id": "cat-existing", "extra_attributes": {"purity": "22k"}}

    upd = _build_update_payload(job_id="job-2", norm=norm, existing=existing)
    assert "catalogue_id" not in upd


@pytest.mark.asyncio
async def test_sheet_sync_check_job_insert_carries_profile_catalogue_id():
    csv_bytes = b"Product Code,Product Name,Type,Metal,Gross Weight (g)\n110801,Ring A,Rings,Gold,6.42\n"
    profile = {
        "id": "prof-1",
        "wholesaler_id": "user-1",
        "name": "Stock Sheet",
        "gsheet_url": "https://docs.google.com/spreadsheets/d/abc/edit",
        "sync_schedule": "daily",
        "last_content_hash": "old",
        "pending_job_id": None,
        "last_check_error": None,
        "catalogue_id": "cat-9",
    }
    sb = MagicMock()
    sb.table.return_value.update.return_value.eq.return_value.execute.return_value.data = [dict(profile)]
    sb.table.return_value.insert.return_value.execute.return_value.data = [{"id": "job-9"}]

    with patch.object(sheet_sync, "get_supabase", return_value=sb), \
         patch.object(sheet_sync, "fetch_google_sheet_xlsx", new=AsyncMock(return_value=(csv_bytes, "sheet.csv"))), \
         patch("app.routers.catalogue_import.read_job", new=AsyncMock()), \
         patch("app.routers.catalogue_import.analyze_job_endpoint", new=AsyncMock(
             return_value={"status": "ready", "summary": {"create": 1}})):
        await sheet_sync.check_linked_sheet(profile, notify=False)

    inserted = sb.table.return_value.insert.call_args.args[0]
    assert inserted["catalogue_id"] == "cat-9"
