"""reports.service with the db layer faked: who may download, which sheets,
and paging through every row. The SQL is in tests/db/, the whole file
against Kotlin's in tests/contract/ (K-42)."""

import io
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from openpyxl import load_workbook

from src import db
from src.actor import Actor
from src.db.reports import EXPORT_TABLES, ExportRow, FarmExportRow
from src.exceptions import Forbidden, Invalid
from src.forms import responses
from src.forms.schemas import ReviewFieldOut, SubmissionOut
from src.reports import service, xlsx

SESSION: Any = object()


def _actor(perms: frozenset[str]) -> Actor:
    return Actor(user_id=uuid4(), roles=frozenset(), perms=perms, channel="api")


RESEARCHER = _actor(frozenset({"read:report:all"}))


def _farm(name: str) -> FarmExportRow:
    return FarmExportRow(
        farm_name=name,
        found_date=date(2020, 1, 1),
        total_area=Decimal("1"),
        province_name_en=None,
        district_name_en=None,
        subdistrict_name_en=None,
        contact_name=None,
        phone_number=None,
        line=None,
        facebook=None,
    )


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    fakes = {
        "farm_export_page": AsyncMock(return_value=[]),
        "harvest_export_page": AsyncMock(return_value=[]),
        "table_export_page": AsyncMock(return_value=[]),
    }
    for name, mock in fakes.items():
        monkeypatch.setattr(db.reports, name, mock)
    return fakes


def _sheets(content: bytes) -> dict[str, list[tuple[Any, ...]]]:
    wb = load_workbook(io.BytesIO(content), read_only=True)
    return {ws.title: list(ws.iter_rows(values_only=True)) for ws in wb.worksheets}


async def test_no_sheets_means_both_in_kotlins_order(fake_db: dict[str, AsyncMock]) -> None:
    export = await service.raw_data_xlsx(SESSION, RESEARCHER)

    assert list(_sheets(export.content)) == ["Farm Registry", "Raw Harvest Data"]
    assert export.filename.startswith("raw_data_") and export.filename.endswith(".xlsx")


@pytest.mark.parametrize(
    ("asked", "sheets"),
    [
        (["HARVEST"], ["Raw Harvest Data"]),
        (["farm"], ["Farm Registry"]),
        (["HARVEST,FARM"], ["Raw Harvest Data", "Farm Registry"]),
        (["FARM", "HARVEST", "FARM"], ["Farm Registry", "Raw Harvest Data"]),
    ],
)
async def test_sheets_asked_for_in_that_order(
    fake_db: dict[str, AsyncMock], asked: list[str], sheets: list[str]
) -> None:
    export = await service.raw_data_xlsx(SESSION, RESEARCHER, asked)
    assert list(_sheets(export.content)) == sheets


@pytest.mark.parametrize("asked", [["NOPE"], ["FARM,NOPE"], [" , "]])
async def test_unknown_sheet_is_invalid(fake_db: dict[str, AsyncMock], asked: list[str]) -> None:
    with pytest.raises(Invalid) as e:
        await service.raw_data_xlsx(SESSION, RESEARCHER, asked)
    assert "sheets" in e.value.fields
    fake_db["farm_export_page"].assert_not_awaited()


async def test_export_is_for_researchers(fake_db: dict[str, AsyncMock]) -> None:
    with pytest.raises(Forbidden):
        await service.raw_data_xlsx(SESSION, _actor(frozenset({"read:farm:own"})))
    fake_db["farm_export_page"].assert_not_awaited()


async def test_pages_until_an_empty_page(
    fake_db: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "PAGE_SIZE", 2)
    fake_db["farm_export_page"].side_effect = [[_farm("a"), _farm("b")], [_farm("c")], []]

    export = await service.raw_data_xlsx(SESSION, RESEARCHER, ["FARM"])

    rows = _sheets(export.content)["Farm Registry"]
    assert [r[0] for r in rows[1:]] == ["a", "b", "c"]
    # Each page starts after the last row of the one before (keyset paging).
    afters = [c.kwargs["after"] for c in fake_db["farm_export_page"].await_args_list]
    assert [a.farm_name if a else None for a in afters] == [None, "b", "c"]


# ---- the newer sheets and options --------------------------------------------------


def test_every_table_has_a_title_excel_accepts() -> None:
    assert set(xlsx.TABLE_SHEETS) == set(EXPORT_TABLES)
    assert all(len(title) <= 31 for title in xlsx.TABLE_SHEETS.values())


async def test_every_sheet_at_once(fake_db: dict[str, AsyncMock]) -> None:
    export = await service.raw_data_xlsx(SESSION, RESEARCHER, list(service.SHEETS))
    assert len(_sheets(export.content)) == len(service.SHEETS) == 14


async def test_table_sheet_has_headings_real_values_and_blanks(
    fake_db: dict[str, AsyncMock],
) -> None:
    farm_id = uuid4()
    columns = list(EXPORT_TABLES["CHEMICAL"].columns)
    row = dict.fromkeys(columns) | {
        "Recorded": datetime(2031, 6, 1, 1, 30), "Farm ID": farm_id, "Amount": Decimal("2.50"),
    }  # fmt: skip
    last = ExportRow(values=list(row.values()), at=datetime(2031, 6, 1), key="k")
    fake_db["table_export_page"].side_effect = [[last], []]

    export = await service.raw_data_xlsx(SESSION, RESEARCHER, ["CHEMICAL"])

    rows = _sheets(export.content)["Chemical Use"]
    assert list(rows[0]) == columns
    got = dict(zip(columns, rows[1], strict=True))
    assert got["Recorded"] == datetime(2031, 6, 1, 1, 30)
    assert (got["Farm ID"], got["Amount"], got["Plot"]) == (str(farm_id), 2.5, None)
    assert fake_db["table_export_page"].await_args_list[1].kwargs["after"] is last


async def test_contacts_left_out_and_ids_added(fake_db: dict[str, AsyncMock]) -> None:
    fake_db["farm_export_page"].side_effect = [[_farm("a")], []]

    export = await service.raw_data_xlsx(
        SESSION, RESEARCHER, None, service.Options(contacts=False, ids=True)
    )

    sheets = _sheets(export.content)
    header = list(sheets["Farm Registry"][0])
    assert header == xlsx.FARM_HEADERS[:6] + ["Farm ID"]
    assert len(sheets["Farm Registry"][1]) == len(header)
    assert list(sheets["Raw Harvest Data"][0]) == xlsx.HARVEST_HEADERS + ["Farm ID"]


async def test_the_last_day_is_included(fake_db: dict[str, AsyncMock]) -> None:
    options = service.Options(first=date(2031, 6, 1), last=date(2031, 6, 30))
    await service.raw_data_xlsx(SESSION, RESEARCHER, ["HARVEST", "BATCH"], options)

    for name in ("harvest_export_page", "table_export_page"):
        asked = fake_db[name].await_args.kwargs
        assert (asked["start"], asked["end"]) == (datetime(2031, 6, 1), datetime(2031, 7, 1))


async def test_backwards_range_is_invalid(fake_db: dict[str, AsyncMock]) -> None:
    options = service.Options(first=date(2031, 6, 2), last=date(2031, 6, 1))
    with pytest.raises(Invalid) as e:
        await service.raw_data_xlsx(SESSION, RESEARCHER, None, options)
    assert "to" in e.value.fields


def test_the_last_day_of_the_calendar_does_not_overflow() -> None:
    assert service.Options(last=date.max).end is None


# ---- one form's answers -------------------------------------------------------------

READER = _actor(frozenset({"read:response:all"}))


def _field(label: str, kind: str, value: str | None, **more: Any) -> ReviewFieldOut:
    return ReviewFieldOut(
        field_name=label, label=label, input_type=kind, value=value, source=None, editable=True,
        **more,
    )  # fmt: skip


def _submission(name: str, *fields: ReviewFieldOut) -> SubmissionOut:
    return SubmissionOut(
        response_id=uuid4(),
        submitter=name,
        submitted_at=datetime(2031, 5, 31, 18, 30),
        fields=list(fields),
    )


@pytest.fixture
def review(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=[])
    monkeypatch.setattr(responses, "review", mock)
    return mock


async def test_answers_one_row_per_submission(review: AsyncMock) -> None:
    one = _submission(
        "สมชาย",
        _field("น้ำหนัก", "FLOAT", "12.5"),
        _field("สวน", "OPTION", str(uuid4()), value_label="สวนเหนือ"),
        _field("รูป", "IMAGE", "key", image_url="https://signed.example/x"),
        _field("หมายเหตุ", "VARCHAR", None),
    )
    review.side_effect = [[one], []]

    export = await service.form_answers_xlsx(SESSION, READER, uuid4())

    rows = _sheets(export.content)["Answers"]
    assert rows[0] == ("Submitted", "Name", "น้ำหนัก", "สวน", "รูป", "หมายเหตุ")
    # (The empty last cell is not stored, so it is not read back.)
    assert rows[1] == (
        datetime(2031, 6, 1, 1, 30), "สมชาย", 12.5, "สวนเหนือ", "Photo (see the web app)",
    )  # fmt: skip


async def test_an_answer_sent_mid_download_is_not_written_twice(review: AsyncMock) -> None:
    a, b, c = (_submission(n, _field("q", "INT", "1")) for n in "abc")
    review.side_effect = [[a, b], [b, c], []]

    export = await service.form_answers_xlsx(SESSION, READER, uuid4())

    assert [r[1] for r in _sheets(export.content)["Answers"][1:]] == ["a", "b", "c"]


async def test_a_form_nobody_answered_is_a_readable_file(review: AsyncMock) -> None:
    export = await service.form_answers_xlsx(SESSION, READER, uuid4())
    assert _sheets(export.content) == {"Answers": [("Submitted", "Name")]}


async def test_answers_need_the_response_permission(review: AsyncMock) -> None:
    with pytest.raises(Forbidden):
        await service.form_answers_xlsx(SESSION, RESEARCHER, uuid4())
    review.assert_not_awaited()
