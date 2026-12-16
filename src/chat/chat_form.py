"""The form as one user's LINE conversation asks it.

Two differences from forms.detail.load_chat_form, both for the user answering:

- The station, hub, batch and harvest choices are that user's own (see
  forms.detail). Everyone's stations and hubs used to be offered (E2E P-A4-1).
- A child form (fermentation, drying, daily processing, grading, ...) has
  its parent row picked before any question (src/line/parent_picker.py), and
  that pick is sent under the parent field (src/chat/service.py builds the answer
  payload from conversation.parent_answer). The form's own question for the
  same field is left out, so the bot does not ask for the batch or harvest a
  second time (E2E P-A5-1, H-A5-1).
"""

from uuid import UUID

from src import db
from src.database import Session
from src.forms import detail
from src.forms.schemas import FormDetail
from src.line import handler_registry


async def _parent_field(session: Session, form_id: UUID) -> str | None:
    """The field this form's picked parent is sent under, or None for a
    form whose handler has no parent."""
    task_form = await db.forms.form_by_id(session, form_id)
    if task_form is None or task_form.handler is None:
        return None
    kind = await handler_registry.parent_kind_for(session, task_form.handler)
    if kind is None:
        return None
    return await handler_registry.parent_field_for(session, kind)


def _without_field(form: FormDetail, field_name: str) -> FormDetail:
    sections = [
        {
            **section,
            "questions": [
                q for q in section.get("questions", []) if q.get("field_name") != field_name
            ],
        }
        for section in form.sections
    ]
    return form.model_copy(update={"sections": sections})


async def load_chat_form(session: Session, form_id: UUID | str, user_id: UUID) -> FormDetail:
    """The form for `user_id`'s conversation. FormNotFound as in
    forms.detail.load_chat_form."""
    form = await detail.load_chat_form(session, form_id, user_id)
    parent_field = await _parent_field(session, UUID(str(form.task_form_id)))
    return _without_field(form, parent_field) if parent_field else form
