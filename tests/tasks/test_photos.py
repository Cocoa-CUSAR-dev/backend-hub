"""Task-form photos (docs-and-plan#391): the upload, the check that an
answer's photo is the caller's own for this task, and the viewer links.
db and R2 are faked; the SQL is covered in tests/db/test_agriculture.py."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from src import db
from src.actor import Actor
from src.auth import tokens
from src.db.storage import StoredFile
from src.exceptions import Forbidden, Invalid, NotFound, Unavailable
from src.forms.schemas import FormOut, QuestionOut, SectionOut
from src.tasks import photos
from src.tasks.schemas import TaskPhotoOut

SESSION: Any = AsyncMock()  # transaction() commits it; nothing else touches it
JPEG = b"\xff\xd8\xff" + b"0" * 10
FARMER_PERMS = frozenset({"create:response:own", "read:form:assigned"})


def _actor(perms: frozenset[str] = FARMER_PERMS, user_id: UUID | None = None) -> Actor:
    return Actor(
        user_id=user_id or uuid4(), roles=frozenset({"farmer"}), perms=perms, channel="api"
    )


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fakes: dict[str, Any] = {
        "task_visible_to": AsyncMock(return_value=True),
        "insert_file": AsyncMock(return_value=uuid4()),
        "files_by_ids": AsyncMock(return_value={}),
        "put": AsyncMock(),
        "presigned_get": AsyncMock(side_effect=lambda key, _: f"https://r2/{key}"),
    }
    monkeypatch.setattr(db.tasks, "task_visible_to", fakes["task_visible_to"])
    monkeypatch.setattr(db.storage, "insert_file", fakes["insert_file"])
    monkeypatch.setattr(db.storage, "files_by_ids", fakes["files_by_ids"])
    monkeypatch.setattr(photos.r2, "put", fakes["put"])
    monkeypatch.setattr(photos.r2, "presigned_get", fakes["presigned_get"])
    monkeypatch.setattr(photos.r2, "configured", lambda: True)
    return fakes


# --- upload ---------------------------------------------------------------------------


async def test_upload_stores_the_photo_under_the_task_and_returns_its_id(
    fake: dict[str, Any],
) -> None:
    me, task_id = _actor(), uuid4()

    out = await photos.upload(SESSION, me, task_id, filename="C:/x/leaf.jpg", data=JPEG)

    key = fake["put"].await_args.args[0]
    assert key.startswith(f"tasks/{task_id}/") and key.endswith(".jpg")
    record = fake["insert_file"].await_args.kwargs
    assert record["table_name"] == photos.TASK_PHOTO_TABLE
    assert record["code"] == photos.TASK_PHOTO_CODE
    assert (record["ref_id"], record["uploaded_by"]) == (task_id, me.user_id)
    assert (record["original_name"], record["mime_type"]) == ("leaf.jpg", "image/jpeg")
    assert out == TaskPhotoOut(
        file_id=fake["insert_file"].return_value, image_url=f"https://r2/{key}"
    )


async def test_upload_for_a_task_i_cannot_see_is_not_found(fake: dict[str, Any]) -> None:
    fake["task_visible_to"].return_value = False

    with pytest.raises(NotFound):
        await photos.upload(SESSION, _actor(), uuid4(), filename="a.jpg", data=JPEG)
    fake["put"].assert_not_awaited()


@pytest.mark.parametrize(
    ("data", "message"),
    [(b"GIF89a....", "รองรับเฉพาะไฟล์ JPG, PNG หรือ WEBP"), (JPEG * 1, None)],
)
async def test_upload_refuses_other_formats(
    fake: dict[str, Any], data: bytes, message: str | None
) -> None:
    if message is None:
        await photos.upload(SESSION, _actor(), uuid4(), filename="a.jpg", data=data)
        return
    with pytest.raises(Invalid) as caught:
        await photos.upload(SESSION, _actor(), uuid4(), filename="a.gif", data=data)
    assert caught.value.fields == {"image": message}
    fake["put"].assert_not_awaited()


async def test_upload_refuses_a_photo_over_the_limit(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(photos, "MAX_IMAGE_BYTES", 4)

    with pytest.raises(Invalid) as caught:
        await photos.upload(SESSION, _actor(), uuid4(), filename="a.jpg", data=JPEG)
    assert caught.value.fields == {"image": "รูปต้องมีขนาดไม่เกิน 5 MB"}


async def test_upload_without_photo_storage_is_unavailable(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(photos.r2, "configured", lambda: False)

    with pytest.raises(Unavailable):
        await photos.upload(SESSION, _actor(), uuid4(), filename="a.jpg", data=JPEG)


async def test_upload_needs_create_response_permission(fake: dict[str, Any]) -> None:
    with pytest.raises(Forbidden):
        await photos.upload(
            SESSION, _actor(frozenset({"read:form:assigned"})), uuid4(), filename="a", data=JPEG
        )
    fake["task_visible_to"].assert_not_awaited()


# --- photo_errors -----------------------------------------------------------------------


def _form() -> FormOut:
    section_id = uuid4()

    def question(field: str, kind: str) -> QuestionOut:
        return QuestionOut(
            question_id=uuid4(),
            section_id=section_id,
            label=field,
            input_type=kind,
            description=None,
            field_name=field,
            default_value=None,
            is_mandatory=False,
            is_active=True,
            carry_forward=False,
            sort_order=0,
            choices=None,
            validation_rule=None,
        )

    return FormOut(
        form_id=uuid4(),
        title="F",
        description=None,
        is_multiple_submit=False,
        sections=[
            SectionOut(
                section_id=section_id,
                title=None,
                description=None,
                sort_order=0,
                is_active=True,
                questions=[question("upload", "IMAGE"), question("description", "VARCHAR")],
            )
        ],
    )


def _file(
    file_id: UUID, task_id: UUID, owner: UUID, *, code: str = "task_photo", status: str = "active"
) -> StoredFile:
    return StoredFile(
        file_id=file_id,
        table_name="form.task",
        ref_id=task_id,
        code=code,
        storage_path=f"tasks/{task_id}/{file_id}.jpg",
        uploaded_by=owner,
        status=status,
    )


async def test_my_photo_for_this_task_passes(fake: dict[str, Any]) -> None:
    me, task_id, file_id = uuid4(), uuid4(), uuid4()
    fake["files_by_ids"].return_value = {file_id: _file(file_id, task_id, me)}

    errors = await photos.photo_errors(SESSION, _form(), {"upload": str(file_id)}, me, task_id)

    assert errors == {}


@pytest.mark.parametrize("problem", ["missing", "someone_else", "other_task", "farm_photo", "gone"])
async def test_a_photo_that_is_not_mine_for_this_task_is_refused(
    fake: dict[str, Any], problem: str
) -> None:
    me, task_id, file_id = uuid4(), uuid4(), uuid4()
    files = {
        "missing": {},
        "someone_else": {file_id: _file(file_id, task_id, uuid4())},
        "other_task": {file_id: _file(file_id, uuid4(), me)},
        "farm_photo": {file_id: _file(file_id, task_id, me, code="farm_image")},
        "gone": {file_id: _file(file_id, task_id, me, status="deleted")},
    }
    fake["files_by_ids"].return_value = files[problem]

    errors = await photos.photo_errors(SESSION, _form(), {"upload": str(file_id)}, me, task_id)

    assert errors == {"upload": photos.NOT_MY_PHOTO}


async def test_no_photo_answered_means_no_lookup(fake: dict[str, Any]) -> None:
    errors = await photos.photo_errors(
        SESSION, _form(), {"upload": None, "description": str(uuid4())}, uuid4(), uuid4()
    )

    assert errors == {}
    fake["files_by_ids"].assert_not_awaited()


# --- links ------------------------------------------------------------------------------


async def test_links_sign_only_task_photos(fake: dict[str, Any]) -> None:
    task_id, photo, farm_photo = uuid4(), uuid4(), uuid4()
    fake["files_by_ids"].return_value = {
        photo: _file(photo, task_id, uuid4()),
        farm_photo: _file(farm_photo, task_id, uuid4(), code="farm_image"),
    }

    out = await photos.links(SESSION, [str(photo), str(farm_photo), "not an id", 5])

    assert out == {str(photo): f"https://r2/tasks/{task_id}/{photo}.jpg"}


async def test_links_are_empty_without_photo_storage(
    fake: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = uuid4()
    fake["files_by_ids"].return_value = {photo: _file(photo, uuid4(), uuid4())}
    monkeypatch.setattr(photos.r2, "configured", lambda: False)

    assert await photos.links(SESSION, [str(photo)]) == {}


# --- the route --------------------------------------------------------------------------


def _auth() -> dict[str, str]:
    token = tokens.issue_access_token(uuid4(), "0812345678", frozenset({"farmer"}), FARMER_PERMS)
    return {"Authorization": f"Bearer {token}"}


async def test_route_reads_the_multipart_image_field(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id, file_id = uuid4(), uuid4()
    upload = AsyncMock(return_value=TaskPhotoOut(file_id=file_id, image_url="https://r2/x"))
    monkeypatch.setattr(photos, "upload", upload)

    response = await client.post(
        f"/api/v1/tasks/{task_id}/photos",
        files={"image": ("leaf.jpg", JPEG, "image/jpeg")},
        headers=_auth(),
    )

    assert response.status_code == 201
    assert response.json() == {"file_id": str(file_id), "image_url": "https://r2/x"}
    args, kwargs = upload.await_args
    assert (args[2], kwargs) == (task_id, {"filename": "leaf.jpg", "data": JPEG})


async def test_route_without_the_image_field_is_422(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = AsyncMock()
    monkeypatch.setattr(photos, "upload", upload)

    response = await client.post(
        f"/api/v1/tasks/{uuid4()}/photos",
        files={"photo": ("a.jpg", JPEG, "image/jpeg")},
        headers=_auth(),
    )

    assert response.status_code == 422
    upload.assert_not_awaited()
