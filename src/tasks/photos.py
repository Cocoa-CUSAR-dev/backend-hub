"""Photos attached to a task answer (docs-and-plan#391).

A task form's photo question has input_type IMAGE (database V42). The app
uploads the photo first, here, and puts the returned file_id in the answer
as that question's value; submit then checks the id is a photo this person
uploaded for this task. The photo itself is private in R2 and remembered in
storage.file (table form.task, ref_id = the task); readers get short-lived
signed links.

LINE chat has no photo flow yet and keeps skipping IMAGE questions.
"""

import hashlib
import logging
import os
from typing import Any
from uuid import UUID, uuid4

from src import clock, db
from src.actor import Actor, require
from src.database import Session, transaction
from src.exceptions import Forbidden, Invalid, NotFound, Unavailable
from src.forms.schemas import FormOut
from src.photos import IMAGE_URL_SECONDS, MAX_IMAGE_BYTES, TOO_BIG, WRONG_TYPE, image_type
from src.r2 import client as r2
from src.tasks.schemas import TaskPhotoOut

logger = logging.getLogger(__name__)

IMAGE = "IMAGE"
# storage.file rows for task photos: which table and kind they belong to.
TASK_PHOTO_TABLE = "form.task"
TASK_PHOTO_CODE = "task_photo"
NOT_MY_PHOTO = "ไม่พบรูปที่อัปโหลด กรุณาเลือกรูปใหม่"
_NO_TASK = "ไม่พบงานที่ระบุ"


def _caller(actor: Actor) -> UUID:
    if actor.user_id is None:
        raise Forbidden("A user is required")
    return actor.user_id


async def upload(
    session: Session, actor: Actor, task_id: UUID, *, filename: str, data: bytes
) -> TaskPhotoOut:
    """Store a photo for the caller's answer to this task and return its id
    (to put in the answer) and a link to show it.

    JPG, PNG or WEBP up to 5 MB, judged by the bytes, as for farm photos.
    """
    require(actor, "create:response:own")
    user_id = _caller(actor)
    if not await db.tasks.task_visible_to(session, user_id, task_id):
        raise NotFound(_NO_TASK)
    if not r2.configured():
        raise Unavailable("Photo storage is not configured")
    if len(data) > MAX_IMAGE_BYTES:
        raise Invalid(fields={"image": TOO_BIG})
    kind = image_type(data)
    if kind is None:
        raise Invalid(fields={"image": WRONG_TYPE})
    mime_type, extension = kind

    object_name = f"{uuid4()}.{extension}"
    key = f"tasks/{task_id}/{object_name}"
    # Uploaded before the record is written, as for farm photos: a failed
    # insert leaves a private orphan object rather than a record pointing at
    # nothing. A photo picked but never submitted is an orphan record too.
    await r2.put(key, data, mime_type)
    async with transaction(session):
        file_id = await db.storage.insert_file(
            session,
            file_name=object_name,
            table_name=TASK_PHOTO_TABLE,
            ref_id=task_id,
            code=TASK_PHOTO_CODE,
            original_name=os.path.basename(filename)[:255],
            file_extension=extension,
            mime_type=mime_type,
            file_size=len(data),
            storage_path=key,
            checksum=hashlib.sha256(data).hexdigest(),
            uploaded_by=user_id,
            created_at=clock.utc_now_naive(),
        )
    return TaskPhotoOut(file_id=file_id, image_url=await _sign(key))


def _photo_fields(form: FormOut) -> list[str]:
    return [
        q.field_name
        for section in form.sections
        for q in section.questions
        if q.field_name and (q.input_type or "").upper() == IMAGE
    ]


def _file_id(value: Any) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value.strip())
    except ValueError:
        return None


async def photo_errors(
    session: Session, form: FormOut, answer: dict[str, Any], user_id: UUID, task_id: UUID
) -> dict[str, str]:
    """Each answered photo question whose value is not a photo this person
    uploaded for this task. Empty answers are left to the form's own
    mandatory check; a value that isn't an id at all to its type check."""
    wanted: dict[str, UUID] = {}
    for field in _photo_fields(form):
        file_id = _file_id(answer.get(field))
        if file_id is not None:
            wanted[field] = file_id
    if not wanted:
        return {}
    files = await db.storage.files_by_ids(session, list(set(wanted.values())))
    errors: dict[str, str] = {}
    for field, file_id in wanted.items():
        found = files.get(file_id)
        if (
            found is None
            or found.table_name != TASK_PHOTO_TABLE
            or found.code != TASK_PHOTO_CODE
            or found.ref_id != task_id
            or found.uploaded_by != user_id
            or found.status != "active"
        ):
            errors[field] = NOT_MY_PHOTO
    return errors


async def links(session: Session, values: list[Any]) -> dict[str, str]:
    """Stored answer value -> a signed link, for the task photos among
    `values`. Values that are not a task photo's id are left out."""
    ids = {v: fid for v in values if (fid := _file_id(v)) is not None}
    if not ids:
        return {}
    files = await db.storage.files_by_ids(session, list(set(ids.values())))
    out: dict[str, str] = {}
    for value, file_id in ids.items():
        found = files.get(file_id)
        if found is None or found.code != TASK_PHOTO_CODE or not found.storage_path:
            continue
        url = await _sign(found.storage_path)
        if url:
            out[value] = url
    return out


async def _sign(key: str) -> str | None:
    if not r2.configured():
        return None
    try:
        return await r2.presigned_get(key, IMAGE_URL_SECONDS)
    except Exception:
        logger.exception("could not sign a task photo link", extra={"key": key})
        return None
