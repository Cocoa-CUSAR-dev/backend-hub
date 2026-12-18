"""src/reports/xlsx.py: cell values as web-backend wrote them, and the cases
where Kotlin threw (a missing yes/no or number)."""

import io
import zipfile
from datetime import date, datetime
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from src.db.reports import FarmExportRow, HarvestExportRow
from src.reports import xlsx


def test_java_datetime_drops_zero_seconds_like_localdatetime() -> None:
    assert xlsx.java_datetime(datetime(2026, 10, 12, 1, 0)) == "2026-10-12T01:00"
    assert xlsx.java_datetime(datetime(2026, 10, 12, 1, 0, 30)) == "2026-10-12T01:00:30"
    assert xlsx.java_datetime(None) == "-"


@pytest.mark.parametrize(
    ("micros", "java"),
    [
        (500000, ".500"),  # milliseconds: always three digits
        (1000, ".001"),
        (120000, ".120"),
        (123456, ".123456"),  # microseconds: always six
        (1, ".000001"),
        (500100, ".500100"),
    ],
)
def test_java_datetime_writes_fractions_in_groups_of_three(micros: int, java: str) -> None:
    # What java.time.LocalDateTime.toString() prints for the same nanoseconds
    # (checked against JDK 21), with and without whole seconds.
    at_30s = datetime(2026, 10, 12, 1, 0, 30, micros)
    at_0s = datetime(2026, 10, 12, 1, 0, 0, micros)
    assert xlsx.java_datetime(at_30s) == f"2026-10-12T01:00:30{java}"
    assert xlsx.java_datetime(at_0s) == f"2026-10-12T01:00:00{java}"


def _farm(**over: object) -> FarmExportRow:
    values: dict[str, object] = {
        "farm_name": "สวน",
        "found_date": date(2020, 5, 1),
        "total_area": Decimal("12.50"),
        "province_name_en": "Chumphon",
        "district_name_en": "Mueang",
        "subdistrict_name_en": "Tha Taphao",
        "contact_name": "สมชาย",
        "phone_number": "0800000001",
        "line": "somchai",
        "facebook": None,
    }
    return FarmExportRow(**(values | over))  # type: ignore[arg-type]


def test_farm_row_fills_missing_line_facebook_and_area() -> None:
    assert xlsx.farm_row(_farm()) == [
        "สวน", "2020-05-01", 12.5, "Chumphon", "Mueang", "Tha Taphao", "สมชาย", "0800000001",
        "somchai", "-",
    ]  # fmt: skip
    row = xlsx.farm_row(_farm(total_area=None, found_date=None, line=None))
    assert (row[1], row[2], row[8]) == ("-", 0.0, "-")


def test_harvest_row_writes_missing_yes_no_and_numbers_instead_of_failing() -> None:
    row = HarvestExportRow(
        harvest_date=datetime(2026, 10, 3, 1),
        farm_name="สวน",
        grade_code="A",
        quantity_kg=None,
        weight_gram_per_pod=Decimal("430"),
        is_clean=True,
        is_appropriate_size=None,
        is_sprout=False,
        is_dry=True,
        is_shriveled=None,
        cut_test_result=None,
    )
    assert xlsx.harvest_row(row) == [
        "2026-10-03T01:00", "สวน", "A", 0.0, 430.0, "Y", "-", "N", "Y", "-", "-",
    ]  # fmt: skip


def test_text_that_looks_like_a_formula_stays_text() -> None:
    farm_name = '=HYPERLINK("http://evil.example","open me")'
    writer = xlsx.Writer()
    writer.sheet(xlsx.FARM_SHEET, xlsx.FARM_HEADERS)
    writer.rows([xlsx.farm_row(_farm(farm_name=farm_name, line="+66 81", facebook="-"))])

    content = writer.finish()

    with zipfile.ZipFile(io.BytesIO(content)) as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in sheet  # no cell is a formula
    row = list(load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True))[1]
    assert (row[0], row[8], row[9]) == (farm_name, "+66 81", "-")  # the text, unchanged


def test_writer_keeps_sheet_order_and_headers() -> None:
    writer = xlsx.Writer()
    writer.sheet(xlsx.HARVEST_SHEET, xlsx.HARVEST_HEADERS)
    writer.rows([["2026-10-03T01:00", "สวน", "A", 1.0, 2.0, "Y", "Y", "N", "Y", "N", "ok"]])
    writer.sheet(xlsx.FARM_SHEET, xlsx.FARM_HEADERS)

    wb = load_workbook(io.BytesIO(writer.finish()), read_only=True)

    assert wb.sheetnames == ["Raw Harvest Data", "Farm Registry"]
    harvest = list(wb["Raw Harvest Data"].iter_rows(values_only=True))
    assert list(harvest[0]) == xlsx.HARVEST_HEADERS
    assert harvest[1][2] == "A"
    assert list(next(wb["Farm Registry"].iter_rows(values_only=True))) == xlsx.FARM_HEADERS


@pytest.mark.parametrize(
    ("kind", "text", "cell"),
    [
        ("INT", "12", 12),
        ("FLOAT", "12.50", 12.5),
        ("FLOAT", "nan", "nan"),
        ("INT", "1234567890123456789", "1234567890123456789"),  # Excel would round it
        ("INT", "สิบ", "สิบ"),
        ("VARCHAR", "0812345678", "0812345678"),  # a phone keeps its 0
        ("DATE", "2026-09-27", date(2026, 9, 27)),
        ("DATE", "0026-09-27", "0026-09-27"),  # before Excel's first year
        ("DATETIME", "2026-09-27T08:30", datetime(2026, 9, 27, 8, 30)),
        ("DATETIME", "2026-09-27T08:30:00Z", "2026-09-27T08:30:00Z"),
        ("BOOLEAN", "true", "Y"),
        ("VARCHAR", "", None),
        ("VARCHAR", None, None),
    ],
)
def test_answer_cell(kind: str, text: str | None, cell: object) -> None:
    assert xlsx.answer_cell(kind, text) == cell


def test_a_control_character_does_not_break_the_file() -> None:
    writer = xlsx.Writer()
    writer.sheet("Answers", ["q\x0b"])
    writer.rows([["a\x00b\nc"]])
    rows = list(load_workbook(io.BytesIO(writer.finish())).active.iter_rows(values_only=True))
    assert rows == [("q",), ("ab\nc",)]


def test_each_sheet_is_ready_to_read() -> None:
    writer = xlsx.Writer()
    writer.sheet("One", ["Farm ID", "Farm", "=x"])
    writer.rows([["1", "a", 2], ["2", "b", 3]])
    writer.sheet("Two", ["Recorded"])
    book = load_workbook(io.BytesIO(writer.finish()))

    one, two = book["One"], book["Two"]
    assert [c.font.b for c in one[1]] == [True] * 3
    assert not one["A2"].font.b
    assert one["C1"].data_type == "s"  # a question starting with "=" is no formula
    assert (one.freeze_panes, two.freeze_panes) == ("A2", "A2")
    assert (one.auto_filter.ref, two.auto_filter.ref) == ("A1:C3", "A1:A1")
    assert one.column_dimensions["B"].width > one.column_dimensions["A"].width


def test_a_long_question_does_not_make_an_endless_column() -> None:
    assert xlsx.column_width("ก" * 300) == 40
