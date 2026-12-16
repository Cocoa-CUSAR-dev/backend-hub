"""src/db/handler_rows.py against real Postgres, on a probe table created
inside the test's transaction (rolled back with it)."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src import db
from tests.db.conftest import insert

PROBE = "agriculture.probe_rows"


@pytest.fixture
async def probe(db_session: AsyncSession) -> AsyncSession:
    await db_session.execute(
        text(
            "CREATE TABLE agriculture.probe_rows ("
            " probe_id uuid DEFAULT gen_random_uuid() PRIMARY KEY,"
            " farm_id uuid NOT NULL, amount numeric, done_on date, is_organic boolean,"
            " visits integer, extra jsonb, note varchar(20))"
        )
    )
    return db_session


async def test_column_types_come_from_the_catalog(probe: AsyncSession) -> None:
    types = await db.handler_rows.column_types(probe, PROBE)

    assert types["farm_id"] == "uuid"
    assert types["amount"] == "numeric"
    assert types["note"] == "character varying(20)"
    assert await db.handler_rows.column_types(probe, "agriculture.no_such_table") == {}


async def test_insert_row_casts_json_answers_to_the_column_types(probe: AsyncSession) -> None:
    types = await db.handler_rows.column_types(probe, PROBE)
    farm_id = uuid4()

    await db.handler_rows.insert_row(
        probe,
        PROBE,
        {
            "farm_id": str(farm_id),
            "amount": 12.5,
            "done_on": "2026-10-23",
            "is_organic": True,
            "visits": 3,
            "extra": {"by": "LINE"},
            "note": None,
        },
        types,
    )

    row = (
        await probe.execute(
            text(
                "SELECT farm_id, amount, done_on, is_organic, visits, extra, note"
                " FROM agriculture.probe_rows"
            )
        )
    ).one()
    assert row.farm_id == farm_id
    assert (float(row.amount), str(row.done_on), row.is_organic, row.visits) == (
        12.5,
        "2026-10-23",
        True,
        3,
    )
    assert row.extra == {"by": "LINE"}
    assert row.note is None


async def test_primary_key_and_insert_returning_it(probe: AsyncSession) -> None:
    key = await db.handler_rows.primary_key(probe, PROBE)
    types = await db.handler_rows.column_types(probe, PROBE)

    returned = await db.handler_rows.insert_row(
        probe, PROBE, {"farm_id": str(uuid4()), "amount": 1}, types, key
    )
    no_key = await db.handler_rows.insert_row(probe, PROBE, {"farm_id": str(uuid4())}, types)

    probe_id = (
        await probe.execute(text("SELECT probe_id FROM agriculture.probe_rows WHERE amount = 1"))
    ).scalar()
    assert key == ["probe_id"]
    assert returned == {"probe_id": str(probe_id)}
    assert no_key is None
    assert await db.handler_rows.primary_key(probe, "agriculture.no_such_table") == []


async def test_update_row_rewrites_only_that_row(probe: AsyncSession) -> None:
    types = await db.handler_rows.column_types(probe, PROBE)
    key = await db.handler_rows.primary_key(probe, PROBE)
    mine = await db.handler_rows.insert_row(
        probe, PROBE, {"farm_id": str(uuid4()), "amount": 1, "note": "a"}, types, key
    )
    await db.handler_rows.insert_row(probe, PROBE, {"farm_id": str(uuid4()), "amount": 2}, types)
    assert mine is not None

    assert await db.handler_rows.update_row(
        probe, PROBE, mine, {"amount": "5.5", "note": None}, types
    )
    assert not await db.handler_rows.update_row(
        probe, PROBE, {"probe_id": str(uuid4())}, {"amount": 9}, types
    )
    assert not await db.handler_rows.update_row(probe, PROBE, mine, {}, types)

    rows = (
        await probe.execute(text("SELECT amount, note FROM agriculture.probe_rows ORDER BY amount"))
    ).all()
    assert [(float(r.amount), r.note) for r in rows] == [(2.0, None), (5.5, None)]


async def test_names_are_checked_before_they_reach_sql(probe: AsyncSession) -> None:
    with pytest.raises(ValueError, match="identifier"):
        await db.handler_rows.column_types(probe, "agriculture.probe_rows; DROP")
    with pytest.raises(ValueError, match="identifier"):
        await db.handler_rows.insert_row(
            probe, PROBE, {"farm_id; --": "x"}, {"farm_id; --": "uuid"}
        )


async def test_link_exists(db_session: AsyncSession) -> None:
    farm = await insert(db_session, "agriculture.farm", farm_name="F")
    other_farm = await insert(db_session, "agriculture.farm", farm_name="G")
    plot = await insert(db_session, "agriculture.plot", farm_id=farm, plot_name="P")

    async def linked(plot_id: object, farm_id: object) -> bool:
        return await db.handler_rows.link_exists(
            db_session,
            "agriculture.plot",
            child_column="plot_id",
            child_value=str(plot_id),
            parent_column="farm_id",
            parent_value=str(farm_id),
        )

    assert await linked(plot, farm) is True
    assert await linked(plot, other_farm) is False
    assert await linked(uuid4(), farm) is False


async def test_constraint_errors_become_field_errors(db_session: AsyncSession) -> None:
    from src.exceptions import AnswerRejectedByDatabase

    await db_session.execute(
        text(
            "CREATE TABLE agriculture.probe_strict ("
            " farm_id uuid NOT NULL REFERENCES agriculture.farm (farm_id), note text)"
        )
    )
    table = "agriculture.probe_strict"
    types = await db.handler_rows.column_types(db_session, table)

    async def rejected(values: dict[str, object]) -> AnswerRejectedByDatabase:
        # Each failing INSERT aborts the transaction, so run it in a savepoint.
        nested = await db_session.begin_nested()
        with pytest.raises(AnswerRejectedByDatabase) as caught:
            await db.handler_rows.insert_row(db_session, table, values, types)
        await nested.rollback()
        return caught.value

    missing = await rejected({"note": "no farm"})
    gone = await rejected({"farm_id": str(uuid4())})
    garbled = await rejected({"farm_id": "not-a-uuid"})

    assert (missing.reason, missing.column) == ("missing", "farm_id")
    assert missing.fields == {"farm_id": "จำเป็นต้องกรอก แต่ไม่ได้รับคำตอบ"}
    assert (gone.reason, gone.column) == ("gone", "farm_id")
    assert (garbled.reason, garbled.column) == ("format", None)
    assert garbled.fields == {"answer": "มีคำตอบบางข้อที่รูปแบบไม่ถูกต้อง"}
