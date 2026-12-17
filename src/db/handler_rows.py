"""Generic SQL for the handler tables that form answers are written to.

Which table a form writes to comes from the handler registry at run time
(agriculture.*, collection.*, processing.* ...), so these functions take the
table and column names as arguments, like _profiles.py does for the role
profile tables. Every name is checked against a strict identifier pattern
and double-quoted before it is put in SQL; values are always bind
parameters.
"""

import json
import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from src.exceptions import AnswerRejectedByDatabase

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def _quoted(name: str) -> str:
    if not _IDENTIFIER.match(name):
        raise ValueError(f"not a safe SQL identifier: {name!r}")
    return f'"{name}"'


def _qualified(table: str) -> str:
    schema, _, name = table.partition(".")
    return f"{_quoted(schema)}.{_quoted(name)}"


async def column_types(session: AsyncSession, table: str) -> dict[str, str]:
    """column name -> its SQL type ("uuid", "numeric", "date", ...) for one
    "schema.table"; empty if the table does not exist."""
    result = await session.execute(
        text(
            """
            SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type
            FROM pg_attribute a
            WHERE a.attrelid = to_regclass(:table) AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
            """
        ),
        {"table": _qualified(table)},
    )
    return {row.name: row.type for row in result}


async def primary_key(session: AsyncSession, table: str) -> list[str]:
    """The primary key columns of one "schema.table", in column order; empty
    if it has none (or does not exist)."""
    result = await session.execute(
        text(
            """
            SELECT a.attname AS name
            FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
            WHERE i.indrelid = to_regclass(:table) AND i.indisprimary
            ORDER BY a.attnum
            """
        ),
        {"table": _qualified(table)},
    )
    return [row.name for row in result]


def _as_text(value: Any) -> str | None:
    """Answers arrive as JSON values; each is sent as text and cast by
    Postgres to the column's own type, as Go's untyped INSERT relied on."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _cast(i: int, column: str, types: dict[str, str]) -> str:
    # Each value goes in as text, then Postgres casts it to the column's type
    # (asyncpg would otherwise expect a matching Python type per column). The
    # types come from the catalog, never from the caller's input.
    return f"CAST(CAST(:p{i} AS text) AS {types[column]})"


async def insert_row(
    session: AsyncSession,
    table: str,
    values: dict[str, Any],
    types: dict[str, str],
    key: Sequence[str] = (),
) -> dict[str, str] | None:
    """INSERT one row into a handler table. `types` comes from column_types:
    every key of `values` must be one of its columns. Returns the new row's
    `key` columns (column -> value as text), or None when `key` is empty."""
    columns = list(values)
    names = ", ".join(_quoted(column) for column in columns)
    params = ", ".join(_cast(i, column, types) for i, column in enumerate(columns))
    returning = ""
    if key:
        # Names passed _quoted, so they are safe as string literals too.
        pairs = ", ".join(f"'{name}', {_quoted(name)}::text" for name in key)
        returning = f" RETURNING jsonb_build_object({pairs}) AS key"
    try:
        result = await session.execute(
            text(f"INSERT INTO {_qualified(table)} ({names}) VALUES ({params}){returning}"),
            {f"p{i}": _as_text(values[column]) for i, column in enumerate(columns)},
        )
    except DBAPIError as exc:
        rejected = _rejected(exc)
        if rejected is None:
            raise
        raise rejected from exc
    if not key:
        return None
    found = result.scalar()
    return dict(found) if isinstance(found, dict) else None


async def update_row(
    session: AsyncSession,
    table: str,
    key: dict[str, str],
    values: dict[str, Any],
    types: dict[str, str],
) -> bool:
    """UPDATE the handler-table row whose `key` columns equal these values
    (compared as text), setting `values` as insert_row would. False if no
    such row is left (or `key` or `values` is empty)."""
    if not key or not values:
        return False
    columns = list(values)
    sets = ", ".join(
        f"{_quoted(column)} = {_cast(i, column, types)}" for i, column in enumerate(columns)
    )
    where = " AND ".join(f"{_quoted(name)}::text = :k{i}" for i, name in enumerate(key))
    params: dict[str, Any] = {f"p{i}": _as_text(values[column]) for i, column in enumerate(columns)}
    params.update({f"k{i}": str(value) for i, value in enumerate(key.values())})
    try:
        result = await session.execute(
            text(f"UPDATE {_qualified(table)} SET {sets} WHERE {where}"), params
        )
    except DBAPIError as exc:
        rejected = _rejected(exc)
        if rejected is None:
            raise
        raise rejected from exc
    return bool(getattr(result, "rowcount", 0))


# Postgres' FK violation detail: `Key (farm_id)=(...) is not present in table "farm".`
_FK_COLUMN = re.compile(r"Key \(([a-z_][a-z0-9_]*)\)=")


def _rejected(exc: DBAPIError) -> AnswerRejectedByDatabase | None:
    """The farmer-caused constraint errors as AnswerRejectedByDatabase; None
    for anything else (which stays a 500)."""
    pg = exc.orig.__cause__ if exc.orig is not None else None
    state = getattr(pg, "sqlstate", None)
    if state == "23502":  # not_null_violation
        return AnswerRejectedByDatabase("missing", getattr(pg, "column_name", None))
    if state == "23503":  # foreign_key_violation
        found = _FK_COLUMN.search(getattr(pg, "detail", None) or "")
        return AnswerRejectedByDatabase("gone", found.group(1) if found else None)
    if state in ("22P02", "22007", "22008", "22003"):  # bad text / date / range
        return AnswerRejectedByDatabase("format")
    return None


async def link_exists(
    session: AsyncSession,
    table: str,
    *,
    child_column: str,
    child_value: str,
    parent_column: str,
    parent_value: str,
) -> bool:
    """Whether `table` has a row linking this child to this parent, compared
    as text (e.g. a plot of that farm in agriculture.plot)."""
    found = await session.execute(
        text(
            f"SELECT EXISTS (SELECT 1 FROM {_qualified(table)}"
            f" WHERE {_quoted(child_column)}::text = :child"
            f" AND {_quoted(parent_column)}::text = :parent)"
        ),
        {"child": child_value, "parent": parent_value},
    )
    return bool(found.scalar())
