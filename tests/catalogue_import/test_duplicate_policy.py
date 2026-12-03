"""Repeated codes with different values: the wholesaler's q_dup_codes answer decides."""
from app.services.catalogue_import.merge import detect_intra_job_duplicates, merge_rows_with_existing
from app.services.catalogue_import.normalize import NormalizedRow


def _rows():
    # 0015 twice with different weights, X1 identical twice, U1 unique
    return [
        NormalizedRow(sheet="S", row_number=2, raw={}, product_code="0015", title="A", jewellery_type="rings", gross_weight=5.0),
        NormalizedRow(sheet="S", row_number=3, raw={}, product_code="X1", title="B", jewellery_type="rings", gross_weight=1.0),
        NormalizedRow(sheet="S", row_number=4, raw={}, product_code="0015", title="A", jewellery_type="rings", gross_weight=6.0),
        NormalizedRow(sheet="S", row_number=5, raw={}, product_code="X1", title="B", jewellery_type="rings", gross_weight=1.0),
        NormalizedRow(sheet="S", row_number=6, raw={}, product_code="U1", title="C", jewellery_type="rings", gross_weight=2.0),
    ]


def test_unanswered_is_unchanged_both_copies_error():
    rows = _rows()
    stats = detect_intra_job_duplicates(rows)
    assert stats == {"duplicate_codes": 1, "duplicate_rows": 2, "duplicate_examples": ["0015"]}
    assert rows[0].is_error and rows[2].is_error
    assert rows[3].action == "duplicate_skipped"  # identical copies still auto-skipped


def test_keep_first_and_keep_last():
    rows = _rows()
    detect_intra_job_duplicates(rows, policy="keep_first")
    assert not rows[0].is_error and rows[0].action is None and rows[2].action == "duplicate_skipped"
    rows = _rows()
    detect_intra_job_duplicates(rows, policy="keep_last")
    assert rows[0].action == "duplicate_skipped" and rows[2].action is None and not rows[2].is_error


def test_keep_all_suffixes_and_avoids_taken_codes():
    rows = _rows()
    detect_intra_job_duplicates(rows, policy="keep_all", taken_codes={"0015-2"})
    assert rows[0].product_code == "0015"
    assert rows[2].product_code == "0015-3"  # 0015-2 already exists, leading zeros kept
    assert not rows[2].is_error


def test_skip_all():
    rows = _rows()
    detect_intra_job_duplicates(rows, policy="skip_all")
    assert rows[0].action == "skipped" and rows[2].action == "skipped"


def test_policy_survives_second_pass_in_merge():
    rows = _rows()
    detect_intra_job_duplicates(rows, policy="keep_first")
    summary = merge_rows_with_existing(rows, [])
    assert summary["error"] == 0
    assert summary["create"] == 3  # 0015 (first), X1, U1
    assert summary["duplicate_skipped"] == 2
