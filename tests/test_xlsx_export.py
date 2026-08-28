"""Excel export formatting.

These workbooks go to the bookkeeper and the accountant, so the sheet has to be
readable as-is: money with cents, real dates, sized columns, a frozen header.
"""

import datetime
import io

import pytest
from openpyxl import load_workbook

from app.helpers import xlsx_response


HEADERS = ["Date", "Supplier", "Amount", "Payment Type", "Invoice #", "Description"]
ROWS = [
    ("2026-07-13", "Scholtens", "20764.54", "Cash", "", ""),
    ("2026-07-06", "Scholtens", "14563.10", "Cash", "INV-1", "Monthly restock"),
    ("2026-06-30", "Bulk Barn & Co", "20043.30", "Cheque", "", ""),
]


def _load(rows=None, headers=None, **kw):
    resp = xlsx_response(iter(rows or ROWS), headers or HEADERS, "t.xlsx", **kw)
    return load_workbook(io.BytesIO(resp.get_data())).active


def test_money_keeps_cents_but_stays_numeric(app):
    """The bug: 14563.10 displayed as '14563.1'. Must be a float formatted 2dp."""
    ws = _load()
    cell = ws["C3"]
    assert cell.value == 14563.10
    assert isinstance(cell.value, float), "must stay numeric so SUM() works"
    assert cell.number_format == "#,##0.00"


def test_money_trailing_zero_column_all_formatted(app):
    ws = _load()
    for row in range(2, 5):
        assert ws.cell(row=row, column=3).number_format == "#,##0.00"


def test_dates_become_real_dates(app):
    ws = _load()
    cell = ws["A2"]
    assert cell.value == datetime.datetime(2026, 7, 13)
    assert cell.number_format == "yyyy-mm-dd"


def test_datetimes_with_time_are_preserved(app):
    ws = _load(
        rows=[("2026-07-13 04:10 PM", "9.99")],
        headers=["Created At", "Amount"],
    )
    assert ws["A2"].value == datetime.datetime(2026, 7, 13, 16, 10)
    assert "hh" in ws["A2"].number_format.lower()


def test_counts_and_ids_stay_integers_not_money(app):
    """'Sales Count' contains 'sales' but must not be formatted as currency."""
    ws = _load(
        rows=[("7", "3", "150.00")],
        headers=["ID", "Sales Count", "Total"],
    )
    assert ws["A2"].value == 7 and ws["A2"].number_format == "0"
    assert ws["B2"].value == 3 and ws["B2"].number_format == "0"
    assert ws["C2"].number_format == "#,##0.00"


def test_header_is_bold_and_frozen(app):
    ws = _load()
    assert ws["A1"].font.bold is True
    assert ws.freeze_panes == "A2", "header must stay visible while scrolling"


def test_columns_are_sized_to_content(app):
    ws = _load()
    widths = {k: v.width for k, v in ws.column_dimensions.items()}
    assert widths, "column widths must be set"
    # 'Bulk Barn & Co' is 14 chars; the column must not clip it
    assert widths["B"] >= 14
    # a mostly-empty column should not be padded out to the max
    assert widths["E"] < widths["B"]


def test_autofilter_covers_the_data(app):
    ws = _load()
    assert ws.auto_filter.ref == "A1:F4"


def test_sheet_named_from_title(app):
    ws = _load(title="Purchases")
    assert ws.title == "Purchases"


def test_formula_injection_still_neutralized(app):
    ws = _load(
        rows=[("2026-07-13", "=cmd|'/c calc'!A1", "1.00", "", "", "")],
        headers=HEADERS,
    )
    assert not str(ws["B2"].value).startswith("=")


def test_blank_and_none_cells_do_not_crash(app):
    ws = _load(rows=[(None, None, None, None, None, None)], headers=HEADERS)
    assert ws["A2"].value in (None, "")


def test_non_numeric_money_falls_back_to_text(app):
    """A dash or 'N/A' in a money column must not blow up the export."""
    ws = _load(rows=[("2026-07-13", "X", "N/A", "", "", "")], headers=HEADERS)
    assert ws["C2"].value == "N/A"


def test_streams_large_result_sets(app):
    """Widths are sampled from a bounded prefix; rows beyond it still export."""
    rows = [(f"2026-01-{(i % 28) + 1:02d}", "S", f"{i}.50", "Cash", "", "")
            for i in range(1200)]
    ws = _load(rows=rows)
    assert ws.max_row == 1201
    assert ws.cell(row=1201, column=3).value == 1199.50
    assert ws.cell(row=1201, column=3).number_format == "#,##0.00"
