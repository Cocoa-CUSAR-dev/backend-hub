"""chat.chat_form: the form a user's LINE conversation asks.

A child form's parent (batch, harvest, ...) is picked before any question, so
the form's own question for that field is left out; before this the bot asked
for the batch again with no choice to tap (E2E P-A5-1, H-A5-1).
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from src import db
from src.chat import chat_form
from src.forms import detail
from src.forms.schemas import FormDetail
from src.line import handler_registry

FORM_ID = uuid4()
USER_ID = uuid4()


def _form() -> FormDetail:
    return FormDetail(
        task_form_id=str(FORM_ID),
        sections=[
            {
                "questions": [
                    {"question_id": "q1", "field_name": "batch_id", "input_type": "OPTION"},
                    {"question_id": "q2", "field_name": "tank_material_id", "input_type": "OPTION"},
                ]
            }
        ],
    )


async def _load(handler: str | None, kind: str | None, field: str | None) -> FormDetail:
    with (
        patch.object(detail, "load_chat_form", new=AsyncMock(return_value=_form())) as load,
        patch.object(
            db.forms, "form_by_id", new=AsyncMock(return_value=MagicMock(handler=handler))
        ),
        patch.object(handler_registry, "parent_kind_for", new=AsyncMock(return_value=kind)),
        patch.object(handler_registry, "parent_field_for", new=AsyncMock(return_value=field)),
    ):
        form = await chat_form.load_chat_form(MagicMock(), str(FORM_ID), USER_ID)
    # Choices are the user's own: the user goes through to forms.detail.
    assert load.await_args is not None and load.await_args.args[2] == USER_ID
    return form


def _fields(form: FormDetail) -> list[str]:
    return [q["field_name"] for s in form.sections for q in s["questions"]]


async def test_a_child_forms_parent_question_is_left_out() -> None:
    form = await _load("processing_fermentation", "processing_batch", "batch_id")
    assert _fields(form) == ["tank_material_id"]
    assert UUID(form.task_form_id) == FORM_ID


async def test_a_form_with_no_parent_keeps_every_question() -> None:
    form = await _load("processing_batch", None, None)
    assert _fields(form) == ["batch_id", "tank_material_id"]
