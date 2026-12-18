"""/api/v1/reports -- the raw-data Excel download for researchers.

Replaces web-backend's GET /reports/raw-data/download (RPT-01 in the API
migration map).
"""

from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, Response

from src.auth.dependencies import CurrentActor, SessionDep
from src.reports import service

router = APIRouter(prefix="/api/v1/reports", tags=["reports"])


def _download(export: service.Export) -> Response:
    return Response(
        content=export.content,
        media_type=service.MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename={export.filename}"},
    )


_XLSX: dict[int | str, dict[str, Any]] = {
    200: {"content": {service.MEDIA_TYPE: {}}, "description": "The .xlsx file"}
}


@router.get(
    "/raw-data",
    summary="Download the collected data as an Excel file, one sheet per kind",
    response_class=Response,
    responses=_XLSX,
)
async def raw_data_xlsx(
    actor: CurrentActor,
    session: SessionDep,
    sheets: Annotated[
        list[str] | None,
        Query(
            description=f"One or more of {', '.join(service.SHEETS)} (comma-separated or"
            " repeated); default FARM and HARVEST"
        ),
    ] = None,
    first: Annotated[
        date | None,
        Query(
            alias="from", description="First day to include. FARM, PLOT and PLOT_BREED ignore it"
        ),
    ] = None,
    last: Annotated[
        date | None, Query(alias="to", description="Last day to include, like `from`")
    ] = None,
    contacts: Annotated[
        bool, Query(description="The farm sheet's contact name, phone, LINE and Facebook")
    ] = True,
    ids: Annotated[
        bool, Query(description="Add a Farm ID column to the FARM and HARVEST sheets")
    ] = False,
) -> Response:
    options = service.Options(first=first, last=last, contacts=contacts, ids=ids)
    return _download(await service.raw_data_xlsx(session, actor, sheets, options))


@router.get(
    "/forms/{form_id}/answers",
    summary="Download one form's answers as an Excel file, one row per submission",
    response_class=Response,
    responses=_XLSX,
)
async def form_answers_xlsx(form_id: UUID, actor: CurrentActor, session: SessionDep) -> Response:
    return _download(await service.form_answers_xlsx(session, actor, form_id))
