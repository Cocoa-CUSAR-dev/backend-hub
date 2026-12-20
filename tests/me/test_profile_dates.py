"""A birth date or a start-of-farming date cannot be a day that has not come.
"Today" is the Bangkok day, read through src/clock.py."""

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src.me.schemas import (
    FarmerProfile,
    FarmerProfileCreate,
    HubCollectorProfile,
    ProcessorProfile,
)

TODAY = date(2026, 12, 20)
_PLACES = {
    "subdistrict_id": "00000000-0000-0000-0000-000000000001",
    "district_id": "00000000-0000-0000-0000-000000000002",
    "province_id": "00000000-0000-0000-0000-000000000003",
}


@pytest.fixture(autouse=True)
def _today():
    with patch("src.clock.bangkok_today", return_value=TODAY):
        yield


@pytest.mark.parametrize(
    ("model", "field"),
    [
        (FarmerProfile, "birth_date"),
        (FarmerProfile, "agri_experience"),
        (ProcessorProfile, "birth_date"),
        (HubCollectorProfile, "birthdate"),
    ],
)
def test_tomorrow_is_refused_and_today_and_the_past_are_accepted(model, field):
    with pytest.raises(ValidationError, match="must not be in the future"):
        model(**{field: TODAY + timedelta(days=1)})
    assert model(**{field: TODAY}).values() == {field: TODAY}
    assert model(**{field: date(1980, 3, 12)}).values() == {field: date(1980, 3, 12)}


def test_a_date_left_out_stays_out():
    # PATCH sends only what changed; an absent or null date is not checked.
    assert FarmerProfile(first_name="A").values() == {"first_name": "A"}
    assert FarmerProfile(birth_date=None).values() == {"birth_date": None}


def test_registration_body_is_refused_for_a_future_birth_date():
    with pytest.raises(ValidationError):
        FarmerProfileCreate(
            first_name="A", last_name="B", birth_date=TODAY + timedelta(days=400), **_PLACES
        )
