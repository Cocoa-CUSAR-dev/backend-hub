from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from src.auth.dependencies import CurrentActor, OptionalActor, SessionDep
from src.system_log import service
from src.system_log.schemas import (
    AppLogOut,
    ConfigOut,
    ConfigValueIn,
    EventOut,
    EventsAcceptedOut,
    EventsIn,
    Flow,
    FlowRunOut,
    HealthOut,
    LiveOut,
    PublicConfigOut,
    Severity,
)

router = APIRouter(prefix="/api/v1/system-log", tags=["system-log"])

Groups = Annotated[list[str] | None, Query(description="Test groups; NONE = no group yet")]


@router.post(
    "/events",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Send a batch of events from an app",
)
async def ingest(body: EventsIn, actor: OptionalActor, session: SessionDep) -> EventsAcceptedOut:
    return await service.ingest(session, actor, body)


@router.get("/config", summary="What the apps should record right now")
async def public_config(session: SessionDep) -> PublicConfigOut:
    return await service.public_config(session)


@router.get("/settings", summary="Every system-log setting (admin)")
async def get_config(actor: CurrentActor, session: SessionDep) -> ConfigOut:
    return await service.get_config(session, actor)


@router.put("/settings/{key}", summary="Change one system-log setting (admin)")
async def set_config(
    key: str, body: ConfigValueIn, actor: CurrentActor, session: SessionDep
) -> ConfigOut:
    return await service.set_config(session, actor, key, body.value)


@router.get("/live", summary="Who is doing what in the last 30 minutes")
async def live(actor: CurrentActor, session: SessionDep, group: Groups = None) -> LiveOut:
    return await service.live(session, actor, group)


@router.get("/live/{user_id}/events", summary="One person's entries today, newest first")
async def person_events_today(
    user_id: UUID, actor: CurrentActor, session: SessionDep
) -> list[EventOut]:
    return await service.person_events_today(session, actor, user_id)


@router.get("/health", summary="Is logging working")
async def health(actor: CurrentActor, session: SessionDep) -> HealthOut:
    return await service.health(session, actor)


@router.get("/app-log", summary="Warnings and errors, newest first (admin)")
async def app_log(
    actor: CurrentActor,
    session: SessionDep,
    since: datetime | None = None,
    severity: Severity = "warn",
    request_id: str | None = None,
) -> list[AppLogOut]:
    return await service.app_log(
        session, actor, since=since, severity=severity, request_id=request_id
    )


@router.get("/flow-runs", summary="Attempts in a time range (default: last 7 days)")
async def flow_runs(
    actor: CurrentActor,
    session: SessionDep,
    flow: Flow | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    user_id: UUID | None = None,
    group: Groups = None,
) -> list[FlowRunOut]:
    return await service.flow_runs(
        session, actor, flow=flow, since=since, until=until, user_id=user_id, groups=group
    )


@router.get("/flow-runs/{flow_id}/events", summary="One attempt, start to finish")
async def flow_run_events(
    flow_id: UUID, actor: CurrentActor, session: SessionDep
) -> list[EventOut]:
    return await service.flow_run_events(session, actor, flow_id)
