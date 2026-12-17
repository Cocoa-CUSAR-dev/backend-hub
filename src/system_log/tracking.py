"""What is switched on: system.config read into one object, cached briefly.

Every flow is off until someone ticks it (tracking-plan.md §4), so a fresh
database logs no flow events at all. Business events and the app log follow
`tracking.business_events` and `log.level`.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from src import clock, db
from src.database import Session

LEVELS = {"debug": 0, "info": 1, "warn": 2, "error": 3}

#: Only recorded when the flow's "detail" tick is on.
DETAIL_EVENTS = frozenset({"field_focused", "field_changed", "screen_viewed", "button_clicked"})

#: How long a read of system.config is reused. A changed tick reaches the
#: apps within this time plus their next send.
CACHE_FOR = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class FlowTick:
    on: bool = False
    detail: bool = False
    until: datetime | None = None
    forms: frozenset[UUID] | None = None  # None = every form

    def active(self, now: datetime) -> bool:
        return self.on and (self.until is None or now < self.until)


@dataclass(frozen=True, slots=True)
class Tracking:
    version: int = 0
    log_level: str = "info"
    audience: str | frozenset[str] = "all"
    flows: dict[str, FlowTick] = field(default_factory=dict)
    business_events: bool = True
    stuck_after_sec: int = 90
    lost_after_sec: int = 90
    abandon_after_min: int = 30
    retention: dict[str, int] = field(default_factory=dict)
    posthog_replay: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    def level_ok(self, severity: str) -> bool:
        return LEVELS.get(severity, 1) >= LEVELS.get(self.log_level, 1)

    def wants_groups(self) -> bool:
        """True when only some test groups are tracked, so the caller has to
        look up each person's group before calling allows()."""
        return self.audience != "all"

    def allows(self, row: dict[str, Any], group: str | None, now: datetime) -> bool:
        """Whether this event row should be stored."""
        if not self.level_ok(row.get("severity", "info")):
            return False
        flow = row.get("flow")
        if flow is None:
            return self.business_events
        tick = self.flows.get(flow)
        if tick is None or not tick.active(now):
            return False
        if row.get("event") in DETAIL_EVENTS and not tick.detail:
            return False
        form_id = row.get("form_id")
        if tick.forms is not None and form_id is not None and form_id not in tick.forms:
            return False
        # Before login there is no group to check; register and login
        # attempts are kept so a tester's first steps are not lost.
        return not (
            flow != "line_join"
            and isinstance(self.audience, frozenset)
            and row.get("user_id") is not None
            and (group or "NONE") not in self.audience
        )


def _datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=clock.BANGKOK)


def _forms(value: Any) -> frozenset[UUID] | None:
    if not value:
        return None
    try:
        return frozenset(UUID(str(item)) for item in value)
    except ValueError:
        return None


def parse(values: dict[str, Any], version: int) -> Tracking:
    """Build Tracking from the config rows. A setting that is missing or
    malformed falls back to the safe default (off), never an error."""
    flows_raw = values.get("tracking.flows") or {}
    flows = {
        name: FlowTick(
            on=bool(tick.get("on")),
            detail=bool(tick.get("detail")),
            until=_datetime(tick.get("until")),
            forms=_forms(tick.get("forms")),
        )
        for name, tick in flows_raw.items()
        if isinstance(tick, dict)
    }
    audience_raw = values.get("tracking.audience", "all")
    audience: str | frozenset[str] = (
        frozenset(str(g).upper() for g in audience_raw) if isinstance(audience_raw, list) else "all"
    )
    retention = values.get("log.retention_days") or {}
    return Tracking(
        version=version,
        log_level=str(values.get("log.level", "info")),
        audience=audience,
        flows=flows,
        business_events=bool(values.get("tracking.business_events", True)),
        stuck_after_sec=int(values.get("live.stuck_after_sec", 90)),
        lost_after_sec=int(values.get("live.lost_after_sec", 90)),
        abandon_after_min=int(values.get("tracking.abandon_after_min", 30)),
        retention={k: int(v) for k, v in retention.items()} if isinstance(retention, dict) else {},
        posthog_replay=bool(values.get("posthog.replay_enabled", False)),
        raw=values,
    )


_cache: tuple[datetime, Tracking] | None = None


async def current(session: Session) -> Tracking:
    """The settings, re-read from the database at most once a minute."""
    global _cache
    now = clock.utc_now()
    if _cache is not None and now - _cache[0] < CACHE_FOR:
        return _cache[1]
    values, version = await db.system.config(session)
    tracking = parse(values, version)
    _cache = (now, tracking)
    return tracking


def forget() -> None:
    """Drop the cached settings, e.g. right after an admin changes one."""
    global _cache
    _cache = None
