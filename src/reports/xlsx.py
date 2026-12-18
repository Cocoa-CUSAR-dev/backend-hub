"""The raw-data workbook: sheet names, headers and cell values, as web-backend's
XlsxService wrote them, so researchers' existing files and formulas keep working.

Write-only mode streams rows to the file instead of keeping cells in memory,
like Kotlin's SXSSFWorkbook did. Pure functions: no database, no permissions.
"""

import io
import math
import re
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from src.db.reports import FarmExportRow, HarvestExportRow

FARM_SHEET = "Farm Registry"
FARM_HEADERS = [
    "Farm Name",
    "Found Date",
    "Area",
    "Province",
    "District",
    "Sub-District",
    "Contact",
    "Phone",
    "Line",
    "Facebook",
]
HARVEST_SHEET = "Raw Harvest Data"
HARVEST_HEADERS = [
    "Date",
    "Farm",
    "Grade",
    "Kg",
    "Gram/Pod",
    "Clean",
    "Size OK",
    "Sprout",
    "Dry",
    "Shriveled",
    "Cut Test",
]

MISSING = "-"
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# The farm sheet's last columns: personal details, left out unless asked for.
CONTACT_HEADERS = ("Contact", "Phone", "Line", "Facebook")

# The sheets added after Kotlin's two: their titles. Headings and SQL are in
# db/reports.py's EXPORT_TABLES, under the same names.
TABLE_SHEETS = {
    "PLOT": "Plots",
    "PLOT_BREED": "Plot Breeds",
    "ACTIVITY": "Farm Activities",
    "FERTILIZER": "Fertilizer Use",
    "CHEMICAL": "Chemical Use",
    "PEST_DISEASE": "Pests and Diseases",
    "INITIAL_COST": "Initial Costs",
    "YEARLY_COST": "Yearly Costs",
    "BATCH": "Batches",
    "FERMENTATION": "Fermentation",
    "DRYING": "Drying",
    "PROCESSING_RECORD": "Processing Records",
}
ANSWERS_SHEET = "Answers"


def java_datetime(moment: datetime | None) -> str:
    """A time as Java's LocalDateTime.toString() wrote it in Kotlin's file:
    seconds only when not zero, and a fraction only when there is one, in
    groups of three digits: milliseconds when they say it all (.500), else
    microseconds (.123456). Java's third group, nanoseconds, never comes up:
    Postgres and Python stop at microseconds."""
    if moment is None:
        return MISSING
    text = moment.strftime("%Y-%m-%dT%H:%M")
    if moment.second or moment.microsecond:
        text += moment.strftime(":%S")
    if moment.microsecond % 1000 == 0 and moment.microsecond:
        text += f".{moment.microsecond // 1000:03d}"
    elif moment.microsecond:
        text += f".{moment.microsecond:06d}"
    return text


def _number(value: Decimal | None) -> float:
    # Kotlin wrote a missing area as 0.0; the same for kg and gram/pod.
    return float(value) if value is not None else 0.0


def _yes_no(value: bool | None) -> str:
    if value is None:
        return MISSING
    return "Y" if value else "N"


def farm_row(row: FarmExportRow) -> list[object]:
    return [
        row.farm_name,
        row.found_date.isoformat() if row.found_date else MISSING,
        _number(row.total_area),
        row.province_name_en,
        row.district_name_en,
        row.subdistrict_name_en,
        row.contact_name,
        row.phone_number,
        row.line or MISSING,
        row.facebook or MISSING,
    ]


def harvest_row(row: HarvestExportRow) -> list[object]:
    return [
        java_datetime(row.harvest_date),
        row.farm_name,
        row.grade_code,
        _number(row.quantity_kg),
        _number(row.weight_gram_per_pod),
        _yes_no(row.is_clean),
        _yes_no(row.is_appropriate_size),
        _yes_no(row.is_sprout),
        _yes_no(row.is_dry),
        _yes_no(row.is_shriveled),
        row.cut_test_result or MISSING,
    ]


def table_cell(value: object) -> object:
    """A database value for the newer sheets: real numbers and dates, so Excel
    can sum and sort them, and an empty cell (not 0 or "-") for no value."""
    if isinstance(value, bool):
        return "Y" if value else "N"
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    # Excel has no dates before 1900; a mistyped year stays readable as text.
    if isinstance(value, date) and value.year < 1900:
        return value.isoformat()
    return value


def _number_or_text(text: str, number: float) -> object:
    # Excel keeps 15 digits: past that it would change the answer.
    return number if math.isfinite(number) and abs(number) < 1e15 else text


def answer_cell(input_type: str, text: str | None) -> object:
    """One form answer (already text) as a number, date or yes/no where the
    question asked for one; as it was typed when it doesn't read as that."""
    if text is None or text == "":
        return None
    kind = input_type.upper()
    try:
        if kind == "INT":
            return _number_or_text(text, int(text))
        if kind == "FLOAT":
            return _number_or_text(text, float(text))
        if kind == "DATE":
            return table_cell(date.fromisoformat(text))
        if kind == "DATETIME":
            moment = datetime.fromisoformat(text)
            return text if moment.tzinfo else table_cell(moment)
    except ValueError:
        return text
    if kind == "BOOLEAN" and text in ("true", "false"):
        return "Y" if text == "true" else "N"
    return text


# Column widths, in characters. Ids are cut short on purpose: they are there to
# match rows, not to be read.
_ID_WIDTH = 14
_TIME_WIDTH = 20
_TEXT_WIDTH = 30
_TIME_HEADERS = {"Recorded", "Started", "Ended", "Submitted"}
_TEXT_HEADERS = {"Farm Name", "Farm", "Name", "Station", "Description", "Notes", "Management"}


def column_width(header: str) -> int:
    if header.endswith(" ID"):
        return _ID_WIDTH
    if header in _TIME_HEADERS:
        return _TIME_WIDTH
    if header in _TEXT_HEADERS:
        return _TEXT_WIDTH
    # Room for the filter button; a long form question is cut, not endless.
    return min(max(len(header) + 5, 14), 40)


class Writer:
    """Builds the workbook a page of rows at a time, so the service can append
    each page as it reads it instead of holding every row first."""

    def __init__(self) -> None:
        # openpyxl is imported here, not with the module: only the export uses
        # it, and every route paid for it on a cold start (docs-and-plan#326).
        from openpyxl import Workbook  # noqa: PLC0415

        self._wb = Workbook(write_only=True)
        self._ws: Any = None
        self._columns = 0
        self._rows = 0

    def sheet(self, title: str, headers: list[str]) -> None:
        """Start a sheet: bold headings that stay in view when scrolling."""
        from openpyxl.styles import Font  # noqa: PLC0415
        from openpyxl.utils import get_column_letter  # noqa: PLC0415

        self._filter_last_sheet()
        self._ws = self._wb.create_sheet(title)
        self._columns, self._rows = len(headers), 0
        # A write-only sheet takes these only before its first row.
        self._ws.freeze_panes = "A2"
        for i, header in enumerate(headers, start=1):
            self._ws.column_dimensions[get_column_letter(i)].width = column_width(header)
        cells = [self._text_cell(_CONTROL.sub("", header)) for header in headers]
        for cell in cells:
            cell.font = Font(bold=True)
        self._ws.append(cells)
        self._rows = 1

    def _filter_last_sheet(self) -> None:
        """Filter buttons over the sheet just written, now its length is known."""
        from openpyxl.utils import get_column_letter  # noqa: PLC0415

        if self._ws is not None:
            last = get_column_letter(self._columns)
            self._ws.auto_filter.ref = f"A1:{last}{self._rows}"

    def rows(self, rows: Iterable[list[object]]) -> None:
        for row in rows:
            self._ws.append([self._cell(value) for value in row])
            self._rows += 1

    def _text_cell(self, text: str) -> Any:
        """A cell that stays text, also when it starts with "="."""
        from openpyxl.cell import WriteOnlyCell  # noqa: PLC0415

        cell = WriteOnlyCell(self._ws, value=text)
        cell.data_type = "s"
        return cell

    def _cell(self, value: object) -> object:
        # Excel can't hold control characters (openpyxl refuses the whole file),
        # and a pasted answer may carry one.
        if isinstance(value, str):
            value = _CONTROL.sub("", value)
        # openpyxl stores any text starting with "=" as a formula, so a farm
        # named =HYPERLINK(...) would run when a researcher opens the file.
        # Kotlin (POI setCellValue(String)) always wrote text as text; so do we.
        if isinstance(value, str) and value.startswith("="):
            return self._text_cell(value)
        return value

    def finish(self) -> bytes:
        self._filter_last_sheet()
        out = io.BytesIO()
        self._wb.save(out)
        return out.getvalue()
