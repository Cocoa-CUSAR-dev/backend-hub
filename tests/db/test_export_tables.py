"""src/db/reports.py's EXPORT_TABLES: every sheet's SQL runs on the real schema
and shows names for ids; paging and the date range lose no row."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src import db
from src.db.reports import EXPORT_TABLES, ExportRow
from tests.db.conftest import insert
from tests.db.test_reports import _farm, _place

# 2031-05-31 18:30 UTC is already June 1 in Bangkok.
STAMPED = datetime(2031, 5, 31, 18, 30)
TYPED = datetime(2031, 6, 1, 9, 0)


async def _named(session: AsyncSession, what: str, name: str, **more: Any) -> UUID:
    made = await insert(session, f"ref.{what}_constant", **{f"{what}_name": name}, **more)
    assert made is not None
    return made


async def _everything(session: AsyncSession) -> UUID:
    """One row for every sheet, all on one farm and one batch."""
    place = await _place(session)
    farm = await _farm(session, "สวน export", place)
    plot = await insert(
        session, "agriculture.plot", farm_id=farm, plot_name="แปลง 1", created_at=STAMPED,
        land_type_id=await _named(session, "land_type", "ที่ราบ"),
    )  # fmt: skip
    breed = await _named(session, "breed", f"breed {uuid4()}")
    await insert(
        session, "agriculture.plot_breed", plot_id=plot, breed_id=breed, tree_count=40,
        is_primary_breed=True,
    )  # fmt: skip
    activity = await insert(
        session, "agriculture.farm_activity", farm_id=farm, plot_id=plot, created_at=STAMPED,
        farm_activity_type_id=await _named(session, "farm_activity_type", "ใส่ปุ๋ย"),
        description="รอบแรก",
    )  # fmt: skip
    await insert(
        session, "agriculture.farm_activity_fertilizer", farm_activity_id=activity,
        fertilizer_id=await _named(session, "fertilizer", "ปุ๋ยคอก", is_organic=True),
    )  # fmt: skip
    await insert(
        session, "agriculture.farm_activity_chemical", farm_activity_id=activity,
        chem_bio_id=await _named(session, "chem_bio", "สารชีวภัณฑ์"), amount=2,
    )  # fmt: skip
    await insert(
        session, "agriculture.farm_pest_disease_record", farm_id=farm, created_at=STAMPED,
        pest_disease_id=await _named(session, "pest_disease", "ผลเน่าดำ"),
    )  # fmt: skip
    await insert(session, "agriculture.farm_initial_cost", farm_id=farm, created_at=STAMPED)
    await insert(session, "agriculture.farm_economic_eval", farm_id=farm, created_at=STAMPED)
    station = await insert(
        session, "processing.processing_station", processing_station_name="โรงหมัก", **place
    )
    batch = await insert(
        session, "processing.batch", processing_station_id=station, quantity_kg=100,
        created_at=STAMPED,
    )  # fmt: skip
    await insert(
        session, "processing.fermentation_batch", batch_id=batch, started_at=TYPED, ends_at=TYPED,
        air_exposure_type_id=await _named(session, "air_exposure_type", "เปิด"),
        tank_material_id=await _named(session, "tank_material", "ไม้"),
    )  # fmt: skip
    facility = await insert(
        session, "ref.drying_facility_constant", drying_facility_type_name="ลานตาก"
    )
    # Not started yet: it must still be found by the batch's day.
    await insert(
        session, "processing.drying_batch", batch_id=batch, drying_facility_type_id=facility
    )
    await insert(
        session, "processing.processing_record", batch_id=batch, recorded_at=TYPED,
        processing_activity_type_id=await _named(session, "processing_activity_type", "กลับกอง"),
        weather_condition_id=await _named(session, "weather_condition", "แดดจัด"),
    )  # fmt: skip
    return farm


async def _read(session: AsyncSession, table: str, **options: Any) -> list[dict[str, Any]]:
    rows = await db.reports.table_export_page(session, table, limit=10_000, **options)
    return [dict(zip(EXPORT_TABLES[table].columns, r.values, strict=True)) for r in rows]


# A column that is an id in the table, and the name its sheet must show.
NAMES = {
    "PLOT": ("Land Type", "ที่ราบ"),
    "PLOT_BREED": ("Trees", 40),
    "ACTIVITY": ("Activity", "ใส่ปุ๋ย"),
    "FERTILIZER": ("Fertilizer", "ปุ๋ยคอก"),
    "CHEMICAL": ("Chemical", "สารชีวภัณฑ์"),
    "PEST_DISEASE": ("Pest or Disease", "ผลเน่าดำ"),
    "INITIAL_COST": ("Farm", "สวน export"),
    "YEARLY_COST": ("Farm", "สวน export"),
    "BATCH": ("Station", "โรงหมัก"),
    "FERMENTATION": ("Tank Material", "ไม้"),
    "DRYING": ("Facility", "ลานตาก"),
    "PROCESSING_RECORD": ("Weather", "แดดจัด"),
}


def test_every_sheet_is_covered_here() -> None:
    assert set(NAMES) == set(EXPORT_TABLES)


@pytest.mark.parametrize("table", list(EXPORT_TABLES))
async def test_each_sheet_shows_names_and_keeps_its_bangkok_day(
    db_session: AsyncSession, table: str
) -> None:
    await _everything(db_session)
    column, name = NAMES[table]
    june_1 = datetime(2031, 6, 1)

    that_day = await _read(db_session, table, start=june_1, end=june_1 + timedelta(days=1))
    day_before = await _read(db_session, table, start=june_1 - timedelta(days=1), end=june_1)

    assert name in [row[column] for row in that_day]
    if EXPORT_TABLES[table].dated:
        assert len(that_day) == 1
        assert day_before == []
    else:  # what a farm has: in the file whatever the dates
        assert day_before == that_day


async def test_times_the_database_stamped_are_shown_in_bangkok(db_session: AsyncSession) -> None:
    farm = await _everything(db_session)
    rows = [r for r in await _read(db_session, "ACTIVITY") if r["Farm ID"] == farm]
    assert [r["Recorded"] for r in rows] == [datetime(2031, 6, 1, 1, 30)]


async def test_pages_neither_repeat_nor_skip_rows_of_the_same_moment(
    db_session: AsyncSession,
) -> None:
    farm = await _farm(db_session, "สวน pages", await _place(db_session))
    kind = await _named(db_session, "farm_activity_type", f"type {uuid4()}")
    made = {
        await insert(
            db_session, "agriculture.farm_activity", farm_id=farm, farm_activity_type_id=kind,
            created_at=STAMPED,
        )
        for _ in range(5)
    }  # fmt: skip

    rows: list[ExportRow] = []
    while page := await db.reports.table_export_page(
        db_session, "ACTIVITY", limit=2, after=rows[-1] if rows else None
    ):
        rows += page

    at = list(EXPORT_TABLES["ACTIVITY"].columns).index("Activity ID")
    ids = [r.values[at] for r in rows]
    assert len(ids) == len(set(ids)) and made <= set(ids)


async def test_rows_without_their_parent_are_kept(db_session: AsyncSession) -> None:
    # These two tables allow no farm / no batch and no date.
    await insert(db_session, "agriculture.farm_economic_eval", cocoa_price=77)
    await insert(db_session, "processing.processing_record", smell="หอมมาก")

    assert 77 in [r["Cocoa Price"] for r in await _read(db_session, "YEARLY_COST")]
    assert "หอมมาก" in [r["Smell"] for r in await _read(db_session, "PROCESSING_RECORD")]


async def test_harvests_of_a_period_page_by_page(db_session: AsyncSession) -> None:
    place = await _place(db_session)
    farm = await _farm(db_session, "สวน harvest", place)
    hub = await insert(db_session, "processing.hub", hub_name="ฮับ", **place)
    grade = f"grade {uuid4()}"
    await insert(db_session, "ref.grade_constant", grade_name=grade)
    dates = [datetime(2031, 6, 1), datetime(2031, 6, 30, 23), datetime(2031, 7, 1), None]
    for day in dates:
        harvest = await insert(
            db_session, "collection.harvest", hub_id=hub, farm_id=farm, harvest_date=day,
            created_at=STAMPED,
        )  # fmt: skip
        await insert(
            db_session, "collection.harvest_grade_detail", harvest_id=harvest, grade_code=grade
        )

    found: list[db.reports.HarvestExportRow] = []
    while page := await db.reports.harvest_export_page(
        db_session, limit=1, after=found[-1] if found else None,
        start=datetime(2031, 6, 1), end=datetime(2031, 7, 1),
    ):  # fmt: skip
        found += page

    # The one with no date counts as the day it was saved (June 1 in Bangkok).
    assert [h.harvest_date for h in found] == [None, dates[1], dates[0]]
    assert {h.farm_id for h in found} == {farm}
