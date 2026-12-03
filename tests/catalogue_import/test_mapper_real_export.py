"""Billing-software export: Barcode + Product name + constant Type 'Ornament' (real customer file, Dec 2026)."""
import os

os.environ.setdefault("CATALOGUE_IMPORT_LLM_ENABLED", "false")

from app.services.catalogue_import.mapper import analyze_import
from app.services.catalogue_import.normalize import normalize_row
from app.services.catalogue_import.reader import read_source_file

HEADERS = ["S.No", "Barcode", "Product", "Type", "Metal", "Purity", "Gross Weight(g)",
           "Stone Weight(g)", "Net Weight(g)", "In Stock"]
KINDS = ["ANT NECK"] * 5 + ["JUMKY"] * 4 + ["NECKLACE"] * 3 + ["KAMAL"] * 2 + ["HARAM", "BELT"]


def _read(rows):
    lines = [",".join(HEADERS)] + [",".join(r) for r in rows]
    return read_source_file("\n".join(lines).encode(), "export.csv")


def _export_rows():
    return [[str(i + 1), f"{i + 1:08d}", kind, "Ornament", "gold", "", "10.5", "0.5", "10.0",
             "YES" if i % 2 else "NO"] for i, kind in enumerate(KINDS)]


def test_barcode_is_code_product_is_title_constant_type_ignored():
    m = analyze_import(_read(_export_rows()))
    assert m.column_map["Barcode"] == "product_code"
    assert m.column_map["Product"] == "title"
    assert m.column_map["Type"] == "ignore"
    # unrecognised kinds only, most common first; NECKLACE / ANT NECK / HARAM are recognised
    assert [q.id for q in m.questions] == ["q_val_type_jumky", "q_val_type_kamal", "q_val_type_belt"]


def test_answers_clear_every_error_and_keep_leading_zeros():
    read = _read(_export_rows())
    m = analyze_import(read, answers={"q_val_type_jumky": "earrings", "q_val_type_kamal": "necklace",
                                      "q_val_type_belt": "Skip rows with this type"})
    assert m.is_ready
    rows = [normalize_row(r, m.column_map, m.value_maps) for r in read.rows]
    assert not [msg for r in rows for msg in r.messages if msg.get("level") == "error"]
    by_title = {r.title: r for r in rows}
    assert by_title["JUMKY"].jewellery_type == "earrings"
    assert by_title["BELT"].action == "skipped"
    assert rows[0].product_code == "00000001"


def test_normal_type_column_is_unchanged():
    rows = [[str(i), f"R{i}", "Lakshmi ring", t, "gold", "22K", "5", "0", "5", "YES"]
            for i, t in enumerate(["Rings", "Necklace", "Rings"])]
    m = analyze_import(_read(rows))
    assert m.column_map["Type"] == "jewellery_type"
    assert m.questions == []
