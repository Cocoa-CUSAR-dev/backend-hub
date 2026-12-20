"""Read-only queries that join many schemas (analytics, Excel export).

Owns: no tables. Never writes. If a query only touches one schema, it belongs
in that schema's file instead. scripts/check_conventions.py lets this file read
any table and fails it on INSERT / UPDATE / DELETE.
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class FarmExportRow:
    """One farm for the raw-data export's farm sheet (RPT-01). farm_id is not
    written to the sheet: it is where the next page starts."""

    farm_name: str | None
    found_date: date | None
    total_area: Decimal | None
    province_name_en: str | None
    district_name_en: str | None
    subdistrict_name_en: str | None
    contact_name: str | None
    phone_number: str | None
    line: str | None
    facebook: str | None
    farm_id: UUID | None = None


# Keyset paging: each page starts after the previous page's last row instead of
# skipping OFFSET rows, so a farm or harvest added or removed mid-download can't
# shift a page (no row twice, none missed) and a late page costs what the first
# does. The conditions follow the ORDER BY, NULLs included: farm_name sorts
# NULLs last (ASC), harvest_date NULLs first (DESC).
_FARMS_AFTER_NAME = (
    "WHERE (f.farm_name > :after_name"
    " OR (f.farm_name = :after_name AND f.farm_id > :after_id)"
    " OR f.farm_name IS NULL)"
)
_FARMS_AFTER_NULL_NAME = "WHERE f.farm_name IS NULL AND f.farm_id > :after_id"


async def farm_export_page(
    session: AsyncSession, *, limit: int, after: FarmExportRow | None = None
) -> list[FarmExportRow]:
    """Farms by name (farm_id breaks ties), with their place names in English;
    the page after `after`, the first page when None."""
    where = ""
    params: dict[str, object] = {}
    if after is not None and after.farm_name is None:
        where, params = _FARMS_AFTER_NULL_NAME, {"after_id": after.farm_id}
    elif after is not None:
        where = _FARMS_AFTER_NAME
        params = {"after_name": after.farm_name, "after_id": after.farm_id}
    result = await session.execute(
        text(
            """
            SELECT f.farm_name, f.found_date, f.total_area,
                   p.province_name_en, d.district_name_en, s.subdistrict_name_en,
                   f.contact_name, f.phone_number, f.line, f.facebook, f.farm_id
            FROM agriculture.farm f
            LEFT JOIN ref.province_constant p ON p.province_id = f.province_id
            LEFT JOIN ref.district_constant d ON d.district_id = f.district_id
            LEFT JOIN ref.subdistrict_constant s ON s.subdistrict_id = f.subdistrict_id
            """
            + where
            + """
            ORDER BY f.farm_name, f.farm_id
            LIMIT :limit
            """
        ),
        {"limit": limit, **params},
    )
    return [FarmExportRow(**row._mapping) for row in result]


def _bangkok(column: str) -> str:
    """SQL for a time the database stamped (UTC) as Bangkok wall-clock, which
    is what the times people typed already are."""
    return f"({column} AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Bangkok')"


@dataclass(frozen=True, slots=True)
class HarvestExportRow:
    """One graded part of a harvest for the export's harvest sheet (RPT-01).
    harvest_id is not written to the sheet: it is where the next page starts."""

    harvest_date: datetime | None
    farm_name: str | None
    grade_code: str
    quantity_kg: Decimal | None
    weight_gram_per_pod: Decimal | None
    is_clean: bool | None
    is_appropriate_size: bool | None
    is_sprout: bool | None
    is_dry: bool | None
    is_shriveled: bool | None
    cut_test_result: str | None
    harvest_id: UUID | None = None
    farm_id: UUID | None = None


_HARVESTS_AFTER_DATE = (
    "WHERE (h.harvest_date < :after_date"
    " OR (h.harvest_date = :after_date"
    " AND (h.harvest_id, g.grade_code) > (:after_id, :after_grade)))"
)
_HARVESTS_AFTER_NULL_DATE = (
    "WHERE (h.harvest_date IS NOT NULL OR (h.harvest_id, g.grade_code) > (:after_id, :after_grade))"
)


async def harvest_export_page(
    session: AsyncSession,
    *,
    limit: int,
    after: HarvestExportRow | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[HarvestExportRow]:
    """One row per harvest and grade, newest harvest first. harvest_id and then
    the grade break ties, so a page never repeats or skips a row; the page
    after `after`, the first page when None. `start` and `end` (not included)
    keep one period; a harvest with no date counts as the day it was saved."""
    where = ""
    params: dict[str, object] = {}
    if after is not None:
        where = _HARVESTS_AFTER_NULL_DATE if after.harvest_date is None else _HARVESTS_AFTER_DATE
        params = {"after_id": after.harvest_id, "after_grade": after.grade_code}
        if after.harvest_date is not None:
            params["after_date"] = after.harvest_date
    harvested = f"COALESCE(h.harvest_date, {_bangkok('h.created_at')})"
    if start is not None:
        where += f"{' AND' if where else 'WHERE'} {harvested} >= :start"
        params["start"] = start
    if end is not None:
        where += f"{' AND' if where else 'WHERE'} {harvested} < :end"
        params["end"] = end
    result = await session.execute(
        text(
            """
            SELECT h.harvest_date, f.farm_name, g.grade_code, g.quantity_kg,
                   g.weight_gram_per_pod, g.is_clean, g.is_appropriate_size,
                   g.is_sprout, g.is_dry, g.is_shriveled, g.cut_test_result, h.harvest_id,
                   h.farm_id
            FROM collection.harvest h
            JOIN collection.harvest_grade_detail g ON g.harvest_id = h.harvest_id
            JOIN agriculture.farm f ON f.farm_id = h.farm_id
            """
            + where
            + """
            ORDER BY h.harvest_date DESC, h.harvest_id, g.grade_code
            LIMIT :limit
            """
        ),
        {"limit": limit, **params},
    )
    return [HarvestExportRow(**row._mapping) for row in result]


@dataclass(frozen=True, slots=True)
class ExportTable:
    """One data sheet of the export: its columns (heading -> SQL), the joins
    that turn ids into names, and what orders it. `key` is unique per row."""

    columns: dict[str, str]
    source: str
    key: str
    # When the row happened, as Bangkok wall-clock. Never NULL, or a date range
    # would drop the row without saying so.
    at: str
    # False for what a farm has rather than what happened there (plots,
    # breeds): those ignore the date range.
    dated: bool = True


_FARM = {"Farm ID": "f.farm_id", "Farm": "f.farm_name"}
_ACTIVITY_JOINS = """
    JOIN agriculture.farm_activity a ON a.farm_activity_id = x.farm_activity_id
    JOIN agriculture.farm f ON f.farm_id = a.farm_id
    LEFT JOIN agriculture.plot p ON p.plot_id = a.plot_id
    LEFT JOIN ref.farm_activity_type_constant t
        ON t.farm_activity_type_id = a.farm_activity_type_id
"""
_ACTIVITY = {
    "Recorded": _bangkok("a.created_at"),
    **_FARM,
    "Plot": "p.plot_name",
    "Activity ID": "a.farm_activity_id",
    "Activity": "t.farm_activity_type_name",
}
_BATCH = {
    "Batch ID": "b.batch_id",
    "Station": "s.processing_station_name",
}
_BATCH_JOINS = """
    JOIN processing.batch b ON b.batch_id = x.batch_id
    LEFT JOIN processing.processing_station s
        ON s.processing_station_id = b.processing_station_id
"""

EXPORT_TABLES: dict[str, ExportTable] = {
    "PLOT": ExportTable(
        columns={
            **_FARM,
            "Plot ID": "x.plot_id",
            "Plot": "x.plot_name",
            "Found Date": "x.found_date",
            "Area": "x.total_area",
            "Cocoa Area": "x.cocoa_planted_area",
            "Land Ownership": "x.land_ownership",
            "Uses Chemicals": "x.has_chemical_use",
            "Land Type": "lt.land_type_name",
            "Soil Type": "st.soil_type_name",
            "Water Source": "ws.water_source_name",
            "Watering System": "wy.watering_system_name",
        },
        source="""
            agriculture.plot x
            JOIN agriculture.farm f ON f.farm_id = x.farm_id
            LEFT JOIN ref.land_type_constant lt ON lt.land_type_id = x.land_type_id
            LEFT JOIN ref.soil_type_constant st ON st.soil_type_id = x.soil_type_id
            LEFT JOIN ref.water_source_constant ws ON ws.water_source_id = x.water_source_id
            LEFT JOIN ref.watering_system_constant wy
                ON wy.watering_system_id = x.watering_system_id
        """,
        key="x.plot_id",
        at=_bangkok("x.created_at"),
        dated=False,
    ),
    "PLOT_BREED": ExportTable(
        columns={
            **_FARM,
            "Plot ID": "p.plot_id",
            "Plot": "p.plot_name",
            "Breed": "br.breed_name",
            "Trees": "x.tree_count",
            "Main Breed": "x.is_primary_breed",
        },
        source="""
            agriculture.plot_breed x
            JOIN agriculture.plot p ON p.plot_id = x.plot_id
            JOIN agriculture.farm f ON f.farm_id = p.farm_id
            LEFT JOIN ref.breed_constant br ON br.breed_id = x.breed_id
        """,
        key="x.plot_breed_id",
        at=_bangkok("p.created_at"),
        dated=False,
    ),
    "ACTIVITY": ExportTable(
        columns={**_ACTIVITY, "Description": "a.description"},
        source="agriculture.farm_activity x" + _ACTIVITY_JOINS,
        key="x.farm_activity_id",
        at=_bangkok("a.created_at"),
    ),
    "FERTILIZER": ExportTable(
        columns={**_ACTIVITY, "Fertilizer": "fz.fertilizer_name", "Organic": "fz.is_organic"},
        source="agriculture.farm_activity_fertilizer x"
        + _ACTIVITY_JOINS
        + "LEFT JOIN ref.fertilizer_constant fz ON fz.fertilizer_id = x.fertilizer_id",
        key="x.farm_activity_id::text || x.fertilizer_id::text",
        at=_bangkok("a.created_at"),
    ),
    "CHEMICAL": ExportTable(
        columns={**_ACTIVITY, "Chemical": "c.chem_bio_name", "Amount": "x.amount"},
        source="agriculture.farm_activity_chemical x"
        + _ACTIVITY_JOINS
        + "LEFT JOIN ref.chem_bio_constant c ON c.chem_bio_id = x.chem_bio_id",
        key="x.farm_activity_id::text || x.chem_bio_id::text",
        at=_bangkok("a.created_at"),
    ),
    "PEST_DISEASE": ExportTable(
        columns={
            "Recorded": _bangkok("x.created_at"),
            **_FARM,
            "Plot": "p.plot_name",
            "Pest or Disease": "pd.pest_disease_name",
            "Type": "pd.type",
            "Management": "x.management_method",
            "Damaged Quality": "x.is_quality_damage",
        },
        source="""
            agriculture.farm_pest_disease_record x
            JOIN agriculture.farm f ON f.farm_id = x.farm_id
            LEFT JOIN agriculture.plot p ON p.plot_id = x.plot_id
            LEFT JOIN ref.pest_disease_constant pd ON pd.pest_disease_id = x.pest_disease_id
        """,
        key="x.pest_disease_record_id",
        at=_bangkok("x.created_at"),
    ),
    "INITIAL_COST": ExportTable(
        columns={
            "Recorded": _bangkok("x.created_at"),
            **_FARM,
            "Plant Cost per Tree": "x.plant_cost_per_tree",
            "Hole Filler": "hf.hole_filler_material_name",
            "Hole Filler (g)": "x.hole_filler_amount_g",
            "Hole Filler Cost": "x.hole_filler_cost",
            "Prepared Area Themselves": "x.prep_area_by_self",
            "Area Preparation Labor Cost": "x.prep_area_labor_cost",
            "Dug Holes Themselves": "x.dig_hole_by_self",
            "Digging Labor Cost": "x.dig_hole_labor_cost",
            "Planted Themselves": "x.planting_by_self",
            "Planting Labor Cost": "x.planting_labor_cost",
            "Watering System Cost": "x.watering_system_cost",
        },
        source="""
            agriculture.farm_initial_cost x
            JOIN agriculture.farm f ON f.farm_id = x.farm_id
            LEFT JOIN ref.hole_filler_material_constant hf
                ON hf.hole_filler_material_id = x.hole_filler_material_id
        """,
        key="x.farm_initial_cost_id",
        at=_bangkok("x.created_at"),
    ),
    "YEARLY_COST": ExportTable(
        columns={
            "Recorded": _bangkok("x.created_at"),
            **_FARM,
            "New to Planting": "x.is_naive_planter",
            "Fertilizer Times/Year": "x.fertilizer_use_times_per_year",
            "Fertilizer Cost": "x.fertilizer_cost",
            "Chemical Times/Year": "x.chem_bio_use_times_per_year",
            "Chemical Cost": "x.chem_bio_cost",
            "Weeding Times/Year": "x.weeding_times_per_year",
            "Weeded Themselves": "x.weeding_by_self",
            "Weeding Labor Cost": "x.weeding_labor_cost",
            "Pruning Times/Year": "x.pruning_times_per_year",
            "Pruned Themselves": "x.pruning_by_self",
            "Pruning Labor Cost": "x.pruning_labor_cost",
            "Harvest Times/Month": "x.harvest_times_per_month",
            "Harvested Themselves": "x.harvest_by_self",
            "Harvest Labor Cost": "x.harvest_labor_cost",
            "Harvest Kg/Time": "x.harvest_volume_kg_per_time",
            "Cocoa Price": "x.cocoa_price",
            "Electricity Cost": "x.electricity_cost",
            "Fuel Cost": "x.fuel_cost",
            "Other Costs": "x.other_expenses_cost",
        },
        # LEFT JOIN: this table's farm_id may be empty.
        source="""
            agriculture.farm_economic_eval x
            LEFT JOIN agriculture.farm f ON f.farm_id = x.farm_id
        """,
        key="x.eval_id",
        at=_bangkok("x.created_at"),
    ),
    "BATCH": ExportTable(
        columns={
            "Recorded": _bangkok("b.created_at"),
            **_BATCH,
            "Origin": "b.origin",
            "Kg": "b.quantity_kg",
            "Notes": "b.notes",
        },
        source="processing.batch x" + _BATCH_JOINS,
        key="x.batch_id",
        at=_bangkok("b.created_at"),
    ),
    "FERMENTATION": ExportTable(
        columns={
            **_BATCH,
            "Started": "x.started_at",
            "Ended": "x.ends_at",
            "Air Exposure": "ae.air_exposure_type_name",
            "Tank Material": "tm.tank_material_name",
            "Tank Liters": "x.tank_volume_liter",
            "Notes": "x.notes",
        },
        source="processing.fermentation_batch x"
        + _BATCH_JOINS
        + """
            LEFT JOIN ref.air_exposure_type_constant ae
                ON ae.air_exposure_type_id = x.air_exposure_type_id
            LEFT JOIN ref.tank_material_constant tm ON tm.tank_material_id = x.tank_material_id
        """,
        key="x.batch_id",
        at="x.started_at",
    ),
    "DRYING": ExportTable(
        columns={
            **_BATCH,
            "Started": "x.started_at",
            "Ended": "x.ends_at",
            "Facility": "df.drying_facility_type_name",
            "Air Flow": "x.has_air_flow",
            "Fans": "x.fan_count",
            "Fan Power": "x.fan_power",
            "Notes": "x.notes",
        },
        source="processing.drying_batch x"
        + _BATCH_JOINS
        + """
            LEFT JOIN ref.drying_facility_constant df
                ON df.drying_facility_type_id = x.drying_facility_type_id
        """,
        key="x.batch_id",
        at=f"COALESCE(x.started_at, {_bangkok('b.created_at')})",
    ),
    "PROCESSING_RECORD": ExportTable(
        columns={
            "Recorded": "x.recorded_at",
            **_BATCH,
            "Activity": "pa.processing_activity_type_name",
            "Temp Outside": "x.temp_outside",
            "Temp Inside": "x.temp_inside",
            "Humidity": "x.humi",
            "Weather": "wc.weather_condition_name",
            "Bean Color Outside": "x.bean_color_outside",
            "Bean Color Inside": "x.bean_color_inside",
            "Smell": "x.smell",
        },
        # LEFT JOIN: this table's batch_id may be empty.
        source="processing.processing_record x"
        + _BATCH_JOINS.replace("JOIN processing.batch", "LEFT JOIN processing.batch")
        + """
            LEFT JOIN ref.processing_activity_type_constant pa
                ON pa.processing_activity_type_id = x.processing_activity_type_id
            LEFT JOIN ref.weather_condition_constant wc
                ON wc.weather_condition_id = x.weather_condition_id
        """,
        key="x.processing_record_id",
        at=f"COALESCE(x.recorded_at, {_bangkok('b.created_at')}, TIMESTAMP '1900-01-01')",
    ),
}


@dataclass(frozen=True, slots=True)
class ExportRow:
    values: list[Any]
    at: datetime
    key: str


async def table_export_page(
    session: AsyncSession,
    table: str,
    *,
    limit: int,
    after: ExportRow | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[ExportRow]:
    """A page of one EXPORT_TABLES sheet, newest first, from `start` up to
    (not including) `end`; the page after `after`, the first when None."""
    spec = EXPORT_TABLES[table]
    columns = ", ".join(f"{sql} AS c{i}" for i, sql in enumerate(spec.columns.values()))
    where = ["TRUE"]
    params: dict[str, object] = {"limit": limit}
    if spec.dated and start is not None:
        where.append("row_at >= :start")
        params["start"] = start
    if spec.dated and end is not None:
        where.append("row_at < :end")
        params["end"] = end
    if after is not None:
        where.append("(row_at, row_key) < (:after_at, :after_key)")
        params |= {"after_at": after.at, "after_key": after.key}
    result = await session.execute(
        text(
            f"""
            SELECT * FROM (
                SELECT {columns}, {spec.at} AS row_at, ({spec.key})::text AS row_key
                FROM {spec.source}
            ) rows
            WHERE {" AND ".join(where)}
            ORDER BY row_at DESC, row_key DESC
            LIMIT :limit
            """
        ),
        params,
    )
    return [ExportRow(values=list(row[:-2]), at=row[-2], key=row[-1]) for row in result]


# ---- analytics (ANL-01..06) ---------------------------------------------------------

# Only these aggregates, so the metric never comes from a caller as SQL.
_METRICS = {
    "sum": "SUM(g.quantity_kg)",
    "avg": "AVG(g.quantity_kg)",
    # One per graded part of a harvest, as web-backend counted "harvests".
    "count": "COUNT(*)",
}


@dataclass(frozen=True, slots=True)
class HarvestFilter:
    """Which harvests count. Harvest times at or after `start`, before `end`.

    `spatial` only keeps farms that have a location (storage.geo), and with
    `area` (a GeoJSON geometry) only those inside it, as web-backend's map
    dashboard did; the place filters are not used with it.
    """

    start: datetime
    end: datetime
    province_id: UUID | None = None
    district_id: UUID | None = None
    subdistrict_id: UUID | None = None
    farm_id: UUID | None = None
    grade_code: str | None = None
    spatial: bool = False
    area: str | None = None


@dataclass(frozen=True, slots=True)
class MonthGradeValue:
    month: date
    grade_code: str
    value: float


def _harvest_where(f: HarvestFilter) -> tuple[str, str, dict[str, Any]]:
    """(extra JOIN, WHERE clause, params) for a filter."""
    params: dict[str, Any] = {"start": f.start, "end": f.end}
    where = ["h.harvest_date >= :start", "h.harvest_date < :end"]
    for column, value in (
        ("f.province_id", f.province_id),
        ("f.district_id", f.district_id),
        ("f.subdistrict_id", f.subdistrict_id),
        ("h.farm_id", f.farm_id),
        ("g.grade_code", f.grade_code),
    ):
        if value is not None:
            name = column.split(".")[1]
            where.append(f"{column} = :{name}")
            params[name] = value
    join = ""
    if f.spatial:
        join = "JOIN storage.geo geo ON geo.geo_id = f.geo_id"
        if f.area is not None:
            where.append("ST_Intersects(geo.geom, ST_SetSRID(ST_GeomFromGeoJSON(:area), 4326))")
            params["area"] = f.area
    return join, " AND ".join(where), params


async def harvest_by_month(
    session: AsyncSession, metric: str, f: HarvestFilter
) -> list[MonthGradeValue]:
    """The metric per month and grade, months with nothing left out."""
    join, where, params = _harvest_where(f)
    result = await session.execute(
        text(
            f"""
            SELECT date_trunc('month', h.harvest_date)::date AS month, g.grade_code,
                   {_METRICS[metric]} AS value
            FROM collection.harvest h
            JOIN collection.harvest_grade_detail g ON g.harvest_id = h.harvest_id
            JOIN agriculture.farm f ON f.farm_id = h.farm_id
            {join}
            WHERE {where}
            GROUP BY 1, 2
            ORDER BY 1, 2
            """
        ),
        params,
    )
    return [
        MonthGradeValue(month=row.month, grade_code=row.grade_code, value=float(row.value or 0))
        for row in result
    ]


async def harvest_total(session: AsyncSession, metric: str, f: HarvestFilter) -> float:
    """The metric over the whole range; 0 when nothing matches."""
    join, where, params = _harvest_where(f)
    result = await session.execute(
        text(
            f"""
            SELECT {_METRICS[metric]}
            FROM collection.harvest h
            JOIN collection.harvest_grade_detail g ON g.harvest_id = h.harvest_id
            JOIN agriculture.farm f ON f.farm_id = h.farm_id
            {join}
            WHERE {where}
            """
        ),
        params,
    )
    return float(result.scalar() or 0)


@dataclass(frozen=True, slots=True)
class MonthCount:
    month: date
    count: int


_USERS = """
    FROM auth.user_account u
    JOIN auth.user_role ur ON ur.user_id = u.user_id
    JOIN auth.role r ON r.role_id = ur.role_id
    WHERE u.created_at >= :start AND u.created_at < :end
      AND (CAST(:role_name AS text) IS NULL OR r.role_name = :role_name)
"""


async def users_by_month(
    session: AsyncSession, *, start: datetime, end: datetime, role_name: str | None
) -> list[MonthCount]:
    """Accounts created per month. Like web-backend, an account counts once per
    role it holds, and an account with no role doesn't count."""
    result = await session.execute(
        text(
            f"SELECT date_trunc('month', u.created_at)::date AS month, COUNT(*) AS n {_USERS}"
            " GROUP BY 1 ORDER BY 1"
        ),
        {"start": start, "end": end, "role_name": role_name},
    )
    return [MonthCount(month=row.month, count=int(row.n)) for row in result]


async def users_total(
    session: AsyncSession, *, start: datetime, end: datetime, role_name: str | None
) -> int:
    result = await session.execute(
        text(f"SELECT COUNT(*) {_USERS}"),
        {"start": start, "end": end, "role_name": role_name},
    )
    return int(result.scalar() or 0)
