"""The researcher's Excel downloads.

raw_data_xlsx (RPT-01), ported from web-backend's
ReportController.downloadRawData and XlsxService: one sheet per kind of data.
FARM (farm registry) and HARVEST (one row per harvest and grade) are Kotlin's;
no `sheets` means those two, in that order, exactly as Kotlin wrote them. The
other sheets are db/reports.py's EXPORT_TABLES. Rows are read a page at a time
(keyset paging, see db/reports.py) and streamed into a write-only workbook, as
Kotlin meant to: its export answered
400 for every request (it paged 1000 rows where its PageRequest allows 500),
and its harvest sheet threw on a missing yes/no or number.

form_answers_xlsx: one form's answers, a row per submission and a column per
question.
"""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from uuid import UUID

from src import clock, db
from src.actor import Actor, require
from src.database import Session
from src.db.reports import EXPORT_TABLES, ExportRow, FarmExportRow, HarvestExportRow
from src.exceptions import Invalid
from src.forms import responses
from src.forms.schemas import ReviewFieldOut
from src.reports import xlsx
from src.system_log import events

DEFAULT_SHEETS = ("FARM", "HARVEST")
SHEETS = (*DEFAULT_SHEETS, *EXPORT_TABLES)
PAGE_SIZE = 500
MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@dataclass(frozen=True, slots=True)
class Export:
    content: bytes
    filename: str


@dataclass(frozen=True, slots=True)
class Options:
    """first..last: the days to keep, both included (Bangkok). contacts: the
    farm sheet's personal details. ids: a Farm ID column on Kotlin's two
    sheets, to match rows with the other sheets (farm names repeat)."""

    first: date | None = None
    last: date | None = None
    contacts: bool = True
    ids: bool = False

    @property
    def start(self) -> datetime | None:
        return datetime.combine(self.first, time()) if self.first else None

    @property
    def end(self) -> datetime | None:
        """The first moment after the last day."""
        # The calendar ends on 9999-12-31: nothing comes after it to leave out.
        if self.last is None or self.last == date.max:
            return None
        return datetime.combine(self.last + timedelta(days=1), time())


DEFAULTS = Options()


def _sheets(requested: list[str] | None) -> list[str]:
    """The sheets asked for, upper-cased, in the order asked; Kotlin's two when
    none. `sheets=FARM,HARVEST` and `sheets=FARM&sheets=HARVEST` both work."""
    if not requested:
        return list(DEFAULT_SHEETS)
    names = [n.strip().upper() for value in requested for n in value.split(",") if n.strip()]
    unknown = [n for n in names if n not in SHEETS]
    if unknown or not names:
        raise Invalid(fields={"sheets": f"Use one or more of {', '.join(SHEETS)}"})
    return list(dict.fromkeys(names))


# Building the workbook is CPU work (openpyxl is synchronous), so each sheet
# below runs it in a worker thread, a page at a time, while the event loop
# keeps serving other requests between the database reads.


async def _farm_sheet(session: Session, writer: xlsx.Writer, options: Options) -> None:
    keep = [
        i
        for i, header in enumerate(xlsx.FARM_HEADERS)
        if options.contacts or header not in xlsx.CONTACT_HEADERS
    ]

    def cells(farm: FarmExportRow) -> list[object]:
        row = xlsx.farm_row(farm)
        return [row[i] for i in keep] + ([str(farm.farm_id)] if options.ids else [])

    headers = [xlsx.FARM_HEADERS[i] for i in keep] + (["Farm ID"] if options.ids else [])
    await asyncio.to_thread(writer.sheet, xlsx.FARM_SHEET, headers)
    after = None
    while farms := await db.reports.farm_export_page(session, limit=PAGE_SIZE, after=after):
        await asyncio.to_thread(writer.rows, [cells(f) for f in farms])
        after = farms[-1]


async def _harvest_sheet(session: Session, writer: xlsx.Writer, options: Options) -> None:
    def cells(harvest: HarvestExportRow) -> list[object]:
        return xlsx.harvest_row(harvest) + ([str(harvest.farm_id)] if options.ids else [])

    headers = xlsx.HARVEST_HEADERS + (["Farm ID"] if options.ids else [])
    await asyncio.to_thread(writer.sheet, xlsx.HARVEST_SHEET, headers)
    after = None
    while harvests := await db.reports.harvest_export_page(
        session, limit=PAGE_SIZE, after=after, start=options.start, end=options.end
    ):
        await asyncio.to_thread(writer.rows, [cells(h) for h in harvests])
        after = harvests[-1]


async def _table_sheet(session: Session, writer: xlsx.Writer, name: str, options: Options) -> None:
    await asyncio.to_thread(
        writer.sheet, xlsx.TABLE_SHEETS[name], list(EXPORT_TABLES[name].columns)
    )
    after: ExportRow | None = None
    while page := await db.reports.table_export_page(
        session, name, limit=PAGE_SIZE, after=after, start=options.start, end=options.end
    ):
        await asyncio.to_thread(
            writer.rows, [[xlsx.table_cell(v) for v in row.values] for row in page]
        )
        after = page[-1]


async def raw_data_xlsx(
    session: Session,
    actor: Actor,
    sheets: list[str] | None = None,
    options: Options = DEFAULTS,
) -> Export:
    require(actor, "read:report:all")
    chosen = _sheets(sheets)
    if options.first and options.last and options.first > options.last:
        raise Invalid(fields={"to": "The last day is before the first day"})
    writer = xlsx.Writer()
    for name in chosen:
        if name == "FARM":
            await _farm_sheet(session, writer, options)
        elif name == "HARVEST":
            await _harvest_sheet(session, writer, options)
        else:
            await _table_sheet(session, writer, name, options)
    content = await asyncio.to_thread(writer.finish)
    events.complete_flow(
        "export_report",
        user_id=actor.user_id,
        roles=actor.roles,
        props={"sheets": chosen, "bytes": len(content)},
    )
    return Export(content=content, filename=f"raw_data_{_stamp()}.xlsx")


def _stamp() -> str:
    return clock.bangkok_now().strftime("%Y%m%d_%H%M")


# ---- one form's answers -------------------------------------------------------------


def _answer(field: ReviewFieldOut) -> object:
    if field.image_url is not None:
        # The photo's link stops working after a while, so the file doesn't carry it.
        return "Photo (see the web app)"
    if field.value_label is not None:
        return field.value_label
    return xlsx.answer_cell(field.input_type, field.value)


async def form_answers_xlsx(session: Session, actor: Actor, form_id: UUID) -> Export:
    """Every submission of one form, newest first, the questions in form order."""
    require(actor, "read:response:all")
    writer = xlsx.Writer()
    # An answer sent mid-download moves the later pages down one, so a row can
    # come back on the next page: write each once.
    written: set[UUID] = set()
    page = 0
    while submissions := await responses.review(
        session, actor, form_id, page=page, size=responses.MAX_PAGE_SIZE
    ):
        if page == 0:
            headers = ["Submitted", "Name", *(f.label for f in submissions[0].fields)]
            await asyncio.to_thread(writer.sheet, xlsx.ANSWERS_SHEET, headers)
        rows = [
            [
                clock.to_bangkok(s.submitted_at).replace(tzinfo=None) if s.submitted_at else None,
                s.submitter,
                *(_answer(f) for f in s.fields),
            ]
            for s in submissions
            if s.response_id not in written
        ]
        await asyncio.to_thread(writer.rows, rows)
        written |= {s.response_id for s in submissions}
        page += 1
    if page == 0:
        # A workbook needs a sheet, also when nobody has answered yet.
        await asyncio.to_thread(writer.sheet, xlsx.ANSWERS_SHEET, ["Submitted", "Name"])
    content = await asyncio.to_thread(writer.finish)
    events.complete_flow(
        "export_report",
        user_id=actor.user_id,
        roles=actor.roles,
        form_id=form_id,
        props={"sheets": ["ANSWERS"], "bytes": len(content)},
    )
    return Export(content=content, filename=f"form_answers_{_stamp()}.xlsx")
