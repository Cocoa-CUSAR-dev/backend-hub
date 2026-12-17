import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

Severity = Literal["error", "warn", "info", "debug"]
Category = Literal["auth", "account", "flow", "farm", "research", "system"]
Flow = Literal["register", "login", "fill_form", "create_form", "review_correct", "export_report"]
Status = Literal["stuck", "lost", "working", "away", "done", "idle"]

#: A single event's props, as JSON. Field values are never sent (only
#: their length or whether they were valid), so this is generous.
MAX_PROPS_BYTES = 4000
MAX_BATCH = 100


class EventIn(BaseModel):
    """One event from an app (tracking-plan.md §3, §6)."""

    event_uuid: UUID
    client_ts: datetime | None = None
    severity: Severity = "info"
    category: Category
    event: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")
    channel: Literal["mobile", "web"]
    flow: Flow | None = None
    flow_id: UUID | None = None
    step: str | None = Field(default=None, max_length=128)
    seq: int | None = Field(default=None, ge=0)
    form_id: UUID | None = None
    session_id: str | None = Field(default=None, max_length=128)
    app_version: str | None = Field(default=None, max_length=32)
    props: dict[str, Any] = Field(default_factory=dict)

    @field_validator("props")
    @classmethod
    def _small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, default=str)) > MAX_PROPS_BYTES:
            raise ValueError(f"props is larger than {MAX_PROPS_BYTES} bytes")
        return value

    @model_validator(mode="after")
    def _flow_pair(self) -> "EventIn":
        if (self.flow is None) != (self.flow_id is None):
            raise ValueError("flow and flow_id are sent together, or neither")
        return self


class EventsIn(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=MAX_BATCH)
    queued: int = Field(default=0, ge=0, description="Events still waiting on the device")
    visitor_id: UUID | None = Field(
        default=None,
        description="Before sign-in, from LINE: the id POST /auth/line/login's 403 gave",
    )


class EventsAcceptedOut(BaseModel):
    accepted: int = Field(description="Events in the batch that the settings allowed")
    config_version: int = Field(description="Reload GET /system-log/config when this changes")


class FlowTickOut(BaseModel):
    on: bool
    detail: bool
    until: datetime | None
    forms: list[UUID] | None


class PublicConfigOut(BaseModel):
    """What the apps need to decide what to record and send."""

    config_version: int
    log_level: Severity
    flows: dict[str, FlowTickOut]
    posthog_replay: bool


class ConfigValueIn(BaseModel):
    value: Any


class ConfigOut(BaseModel):
    config_version: int
    values: dict[str, Any]


class LivePersonOut(BaseModel):
    user_id: UUID
    username: str | None
    line_name: str | None = Field(description="Their LINE name, while they have no account")
    test_group: str | None
    status: Status
    channel: str
    flow: str | None
    flow_id: UUID | None
    step: str | None
    seconds_on_step: int | None
    seconds_since_heard: int
    trouble_on_step: int
    last_event: str


class LiveOut(BaseModel):
    counts: dict[str, int]
    people: list[LivePersonOut]


class EventOut(BaseModel):
    event_id: int
    ts: datetime
    client_ts: datetime | None
    severity: str
    category: str
    event: str
    channel: str
    flow: str | None
    flow_id: UUID | None
    step: str | None
    form_id: UUID | None
    session_id: str | None
    props: dict[str, Any]


class FlowRunOut(BaseModel):
    flow_id: UUID
    flow: str
    user_id: UUID | None
    username: str | None
    line_name: str | None
    test_group: str | None
    channel: str
    form_id: UUID | None
    started_at: datetime
    last_event_at: datetime
    outcome: Literal["completed", "abandoned", "open"]
    health: Literal["red", "amber", "green"]
    last_step: str | None
    active_seconds: float
    invalid_count: int
    back_count: int
    error_count: int
    paused_count: int


class HealthOut(BaseModel):
    last_event_by_channel: dict[str, datetime]
    events_per_minute: list[int] = Field(description="Last 15 minutes, oldest first")
    app_errors_last_hour: int
    app_warnings_last_hour: int
    devices_waiting: int
    collecting: list[str] = Field(description="Flows switched on right now")


class AppLogOut(BaseModel):
    app_log_id: int
    ts: datetime
    severity: str
    source: str
    module: str | None
    message: str
    request_id: str | None
    user_id: UUID | None
    sentry_event_id: str | None
    props: dict[str, Any]
    flow_ids: list[UUID] = Field(
        default_factory=list, description="Attempts that were in the same request"
    )


class CronResultOut(BaseModel):
    status: Literal["ok"] = "ok"
    count: int
