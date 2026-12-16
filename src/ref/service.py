"""Dropdown choices for the mobile app's forms, by key.

Ported from mobile-backend's RefHandler.GetConstants (GET /constants/:key).
The app asks for the form field's name minus "_id" (plot_id -> "plot"), so
every key Go answered is answered here, with Go's JSON field names. A NULL
comes back as "" (false for a flag), as Go's structs wrote it.

- Reference tables (ref.*_constant) and the address lists are open to any
  signed-in user: a brand-new account picks its province while registering
  a role (CONVENTIONS.md §5).
- The caller's own farms/plots, hubs/harvests and stations/batches need
  read:farm:own, read:hub:own and read:station:own. Go listed them for any
  signed-in user, filtered to the caller.

Two Go bugs are not carried over: pest_disease's "name" was always empty
(Go read a column that doesn't exist, the real one is pest_disease_name),
and "location" always failed (Go read sd.zip_code; the column is zipcode).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from src import db
from src.actor import Actor, require
from src.database import Session
from src.db.ref import Choice
from src.exceptions import Forbidden, Invalid, NotFound

UNKNOWN_KEY = "Constant key not found"
_NO_PLACE = "กรุณาระบุ zip_code หรือ subdistrict_id"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True, slots=True)
class _Table:
    table: str
    # (column, JSON field) pairs, in Go's field order.
    fields: tuple[tuple[str, str], ...]
    flags: frozenset[str] = frozenset()
    # The query parameter that filters this table by the column of the same
    # name. Every such column is a uuid, so the value is parsed as one.
    filter_by: str | None = None
    # The column the list is sorted by, in Thai dictionary order (thai_order).
    # None keeps the table's own order (by id).
    sort_by: str | None = None


def _plain(table: str, *columns: str, flags: frozenset[str] = frozenset()) -> _Table:
    return _Table(table, tuple((c, c) for c in columns), flags)


_TABLES: dict[str, _Table] = {
    "air_exposure_type": _plain(
        "air_exposure_type_constant", "air_exposure_type_id", "air_exposure_type_name"
    ),
    "breed": _plain("breed_constant", "breed_id", "breed_name"),
    "chem_bio": _plain("chem_bio_constant", "chem_bio_id", "chem_bio_name", "description"),
    "drying_facility": _plain(
        "drying_facility_constant", "drying_facility_type_id", "drying_facility_type_name"
    ),
    "farm_activity_type": _plain(
        "farm_activity_type_constant", "farm_activity_type_id", "farm_activity_type_name"
    ),
    "fertilizer_stage": _plain(
        "fertilizer_application_stage_constant",
        "fertilizer_application_stage_id",
        "fertilizer_application_stage_name_th",
        "fertilizer_application_stage_name_en",
        "fertilizer_application_stage_description",
    ),
    "fertilizer": _plain(
        "fertilizer_constant",
        "fertilizer_id",
        "fertilizer_name",
        "description",
        "is_organic",
        flags=frozenset({"is_organic"}),
    ),
    "grade": _plain(
        "grade_constant", "grade_id", "grade_name", "is_fail", flags=frozenset({"is_fail"})
    ),
    "hole_filler": _plain(
        "hole_filler_material_constant", "hole_filler_material_id", "hole_filler_material_name"
    ),
    "land_type": _plain("land_type_constant", "land_type_id", "land_type_name"),
    "location_type": _plain("location_type_constant", "location_type_id", "location_type_name"),
    "pest_disease": _Table(
        "pest_disease_constant",
        (
            ("pest_disease_id", "pest_disease_id"),
            ("pest_disease_name", "name"),
            ("type", "type"),
            ("description", "description"),
        ),
    ),
    "processing_activity_type": _plain(
        "processing_activity_type_constant",
        "processing_activity_type_id",
        "processing_activity_type_name",
    ),
    "processing_defect": _plain(
        "processing_defect_constant", "processing_defect_id", "processing_defect_name"
    ),
    "soil_type": _plain("soil_type_constant", "soil_type_id", "soil_type_name"),
    "tank_material": _plain("tank_material_constant", "tank_material_id", "tank_material_name"),
    "water_source": _plain("water_source_constant", "water_source_id", "water_source_name"),
    "watering_system": _plain(
        "watering_system_constant", "watering_system_id", "watering_system_name"
    ),
    "weather_condition": _plain(
        "weather_condition_constant", "weather_condition_id", "weather_condition_name"
    ),
    "province": _Table(
        "province_constant",
        tuple(
            (c, c) for c in ("province_id", "province_name_th", "province_name_en", "description")
        ),
        sort_by="province_name_th",
    ),
    "district": _Table(
        "district_constant",
        tuple(
            (c, c)
            for c in (
                "district_id",
                "district_name_th",
                "district_name_en",
                "province_id",
                "description",
            )
        ),
        filter_by="province_id",
        sort_by="district_name_th",
    ),
    "subdistrict": _Table(
        "subdistrict_constant",
        tuple(
            (c, c)
            for c in (
                "subdistrict_id",
                "subdistrict_name_th",
                "subdistrict_name_en",
                "district_id",
                "description",
            )
        )
        # Not in Go's shape: lets the app fill the postcode without asking for "location".
        + (("zipcode", "zip_code"),),
        filter_by="district_id",
        sort_by="subdistrict_name_th",
    ),
}

_LOCATION_FIELDS = (
    "subdistrict_id",
    "subdistrict_name",
    "district_name",
    "province_name",
    "zip_code",
    "full_name",
)


@dataclass(frozen=True, slots=True)
class Filters:
    """The optional query parameters; an empty string counts as not given, as in Go."""

    province_id: str | None = None
    district_id: str | None = None
    farm_id: str | None = None
    hub_id: str | None = None
    station_id: str | None = None
    zip_code: str | None = None
    subdistrict_id: str | None = None

    def get(self, name: str) -> str | None:
        value: str | None = getattr(self, name)
        return value or None


def _uuid(value: str) -> UUID | None:
    """`value` as a UUID, or None when it isn't one."""
    try:
        return UUID(value)
    except ValueError:
        return None


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _row(
    row: dict[str, Any], fields: tuple[tuple[str, str], ...], flags: frozenset[str]
) -> dict[str, Any]:
    return {
        out: bool(row[column]) if column in flags else _text(row[column]) for column, out in fields
    }


# Thai vowels written before the consonant they follow in speech.
_LEADING_VOWELS = frozenset("เแโใไ")
# Tone marks and other signs that only break a tie between otherwise equal names.
_TIE_MARKS = str.maketrans("", "", "\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d")


def thai_order(name: str | None) -> tuple[str, str]:
    """A sort key that puts Thai names in dictionary order: a leading vowel
    (เ แ โ ใ ไ) counts after its consonant, so เชียงใหม่ sorts under ช, and
    tone marks only decide between names that are otherwise the same.

    Thai letters are in dictionary order in Unicode, apart from those two
    rules. Sorted here rather than with a Postgres ICU collation, which the
    database is not known to have."""
    chars = list(name or "")
    i = 0
    while i < len(chars) - 1:
        if chars[i] in _LEADING_VOWELS:
            chars[i], chars[i + 1] = chars[i + 1], chars[i]
            i += 1
        i += 1
    swapped = "".join(chars)
    return swapped.translate(_TIE_MARKS), swapped


def buddhist_label(moment: datetime | None) -> str | None:
    """Go's TO_CHAR(t + 543 years, 'DD Mon ') || year + 543: "05 Apr 2569"."""
    if moment is None:
        return None
    year = moment.year + 543
    try:
        shifted = moment.replace(year=year)
    except ValueError:  # 29 Feb in a year that has none: Postgres gives the 28th
        shifted = moment.replace(year=year, day=28)
    return f"{shifted.day:02d} {_MONTHS[shifted.month - 1]} {year}"


def _named(first: str | None, moment: datetime | None) -> str:
    """'<first> (<label>)', or "" when either part is missing (Go's NULL)."""
    label = buddhist_label(moment)
    return "" if first is None or label is None else f"{first} ({label})"


def _caller(actor: Actor) -> UUID:
    if actor.user_id is None:
        raise Forbidden("A user is required")
    return actor.user_id


async def _hub_rows(session: Session, user_id: UUID) -> list[tuple[str, str]]:
    """(hub_id, name) of the hubs this user collects for."""
    return [(str(i), _text(n)) for i, n in await db.processing.hub_choices(session, user_id)]


async def _harvest_rows(
    session: Session, user_id: UUID, hub_id: str | None = None
) -> list[tuple[str, str]]:
    """(harvest_id, "<farm name> (<date>)") of the harvests at this user's hubs."""
    hub_ids = await db.processing.hub_ids_of_collector(session, user_id)
    harvests = await db.collection.harvest_choices(session, hub_ids, hub_id)
    names = await db.agriculture.farm_names(
        session, list({farm for _, farm, _ in harvests if farm is not None})
    )
    return [
        (str(i), _named(names.get(farm) if farm else None, when))
        for i, farm, when in harvests
        if farm in names  # Go joined the farm: a harvest with no farm row is left out
    ]


async def _station_rows(session: Session, user_id: UUID) -> list[tuple[str, str]]:
    """(processing_station_id, name) of this processor's stations."""
    return [(str(i), _text(n)) for i, n in await db.processing.station_choices(session, user_id)]


async def _batch_rows(
    session: Session, user_id: UUID, station_id: str | None = None
) -> list[tuple[str, str]]:
    """(batch_id, "<origin> (<date>)") of the batches at this processor's stations."""
    batches = await db.processing.batch_choices(session, user_id, station_id)
    return [(str(i), _named(o, when)) for i, o, when in batches]


# A form field whose choices are the answering user's own rows, not a ref
# table: everyone's stations and hubs used to be offered, and batch/harvest
# have no ref table at all, so their dropdowns were empty (E2E P-A4-1, P-A5-1).
_OWNED_BY_FIELD = {
    "hub_id": _hub_rows,
    "harvest_id": _harvest_rows,
    "processing_station_id": _station_rows,
    "batch_id": _batch_rows,
}
OWNED_FIELDS = frozenset(_OWNED_BY_FIELD)


async def owned_choices(session: Session, user_id: UUID, field_name: str) -> list[Choice] | None:
    """`field_name`'s choices for this user: only their own hubs, harvests,
    stations or batches. None when the field is not one of those."""
    rows = _OWNED_BY_FIELD.get(field_name)
    if rows is None:
        return None
    return [Choice(id=i, name=n) for i, n in await rows(session, user_id)]


async def _own_rows(
    session: Session, actor: Actor, key: str, filters: Filters
) -> list[dict[str, Any]] | None:
    """The caller's own farms/plots/hubs/harvests/stations/batches, or None
    when `key` is not one of those."""
    if key in ("farm", "plot"):
        require(actor, "read:farm:own")
        if key == "farm":
            farms = await db.agriculture.farm_choices(session, _caller(actor))
            return [{"farm_id": str(i), "farm_name": _text(n)} for i, n in farms]
        plots = await db.agriculture.plot_choices(session, _caller(actor), filters.get("farm_id"))
        return [{"plot_id": str(i), "plot_name": _text(n)} for i, n in plots]
    if key in ("hub", "harvest"):
        require(actor, "read:hub:own")
        if key == "hub":
            hubs = await _hub_rows(session, _caller(actor))
            return [{"hub_id": i, "hub_name": n} for i, n in hubs]
        harvests = await _harvest_rows(session, _caller(actor), filters.get("hub_id"))
        return [{"harvest_id": i, "name": n} for i, n in harvests]
    if key in ("processing_station", "batch"):
        require(actor, "read:station:own")
        if key == "processing_station":
            stations = await _station_rows(session, _caller(actor))
            return [{"processing_station_id": i, "processing_station_name": n} for i, n in stations]
        batches = await _batch_rows(session, _caller(actor), filters.get("station_id"))
        return [{"batch_id": i, "name": n} for i, n in batches]
    return None


async def constants(
    session: Session, actor: Actor, key: str, filters: Filters | None = None
) -> list[dict[str, Any]]:
    """The choices for one dropdown key, in Go's shape. NotFound for an unknown key."""
    _caller(actor)  # any signed-in user; the own-row keys check their permission below
    filters = filters or Filters()
    table = _TABLES.get(key)
    if table is not None:
        value = filters.get(table.filter_by) if table.filter_by else None
        parent = _uuid(value) if value else None
        if value and parent is None:
            return []  # not a uuid, so no row can have it as its parent
        rows = await db.ref.constant_rows(
            session,
            table.table,
            [column for column, _ in table.fields],
            where=(table.filter_by, parent) if table.filter_by and parent else None,
        )
        if table.sort_by:
            sort_by = table.sort_by
            rows.sort(key=lambda row: thai_order(row[sort_by]))
        return [_row(row, table.fields, table.flags) for row in rows]
    if key == "location":
        zip_code, subdistrict_id = filters.get("zip_code"), filters.get("subdistrict_id")
        if zip_code is None and subdistrict_id is None:
            raise Invalid(_NO_PLACE, fields={"zip_code": _NO_PLACE})
        sub_id = _uuid(subdistrict_id) if subdistrict_id else None
        if subdistrict_id and sub_id is None:
            return []  # not a uuid, so no subdistrict has it
        rows = await db.ref.locations(session, zip_code=zip_code, subdistrict_id=sub_id)
        return [{field: _text(row[field]) for field in _LOCATION_FIELDS} for row in rows]
    own = await _own_rows(session, actor, key, filters)
    if own is None:
        raise NotFound(UNKNOWN_KEY)
    return own
