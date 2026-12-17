"""ref.service pieces that need no database."""

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from src import db
from src.ref import service
from src.ref.service import Filters, buddhist_label

SESSION: Any = object()  # never touched: every db call is faked


def test_buddhist_label_matches_gos_to_char() -> None:
    assert buddhist_label(datetime(2026, 4, 30, 10)) == "30 Apr 2569"
    assert buddhist_label(datetime(2026, 1, 5)) == "05 Jan 2569"
    assert buddhist_label(None) is None


def test_29_february_becomes_the_28th_as_in_postgres() -> None:
    # 2024 + 543 = 2567, not a leap year: Postgres' + interval '543 years' gives 28 Feb.
    assert buddhist_label(datetime(2024, 2, 29)) == "28 Feb 2567"


def test_an_empty_filter_counts_as_not_given() -> None:
    assert Filters(province_id="").get("province_id") is None
    assert Filters(province_id="p").get("province_id") == "p"


# --- owned_choices (form fields that offer the user's own rows) ------------


async def test_owned_choices_are_the_users_own_rows_for_the_four_fields() -> None:
    user_id, station = uuid4(), uuid4()
    with patch.object(
        db.processing, "station_choices", new=AsyncMock(return_value=[(station, "สถานี 1")])
    ) as stations:
        found = await service.owned_choices(SESSION, user_id, "processing_station_id")
    assert stations.await_args is not None and stations.await_args.args[1] == user_id
    assert [(c.id, c.name) for c in found or []] == [(str(station), "สถานี 1")]
    expected = {"processing_station_id", "batch_id", "hub_id", "harvest_id"}
    assert expected == service.OWNED_FIELDS


async def test_owned_choices_leave_other_fields_to_the_ref_tables() -> None:
    assert await service.owned_choices(SESSION, uuid4(), "farm_id") is None
