"""forms.responses against real Postgres: the per-question view, the review
table (names, sources, AI-only), one answer, and a correction with its audit
row. Rolled back after each test. The answers against Kotlin's are in
tests/contract/ (K-23..K-26)."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.actor import Actor
from src.exceptions import Forbidden, FormNotFound, Invalid, ResponseNotFound
from src.forms import detail, registry, responses
from src.forms.schemas import CorrectionIn, ReviewFieldOut
from tests.db.conftest import db_session, insert  # noqa: F401 -- the fixture

RESEARCHER_PERMS = frozenset({"read:response:all", "update:response:all"})


@dataclass
class World:
    form_id: UUID
    task_id: UUID
    questions: dict[str, UUID]
    farmer: UUID
    processor: UUID
    nameless: UUID
    responses: dict[str, UUID]


async def _user(session: AsyncSession, name: str) -> UUID:
    user_id = await insert(session, "auth.user_account", username=f"{name}-{uuid4().hex[:6]}")
    assert user_id is not None
    return user_id


async def _response(
    session: AsyncSession, w: World, user: UUID, at: datetime | None, answer: dict[str, Any]
) -> UUID:
    response_id = await insert(
        session, "form.response", task_log_id=w.task_id, task_form_id=w.form_id, user_id=user,
        submitted_at=at, answer=json.dumps(answer, ensure_ascii=False), status="COMPLETED",
    )  # fmt: skip
    assert response_id is not None
    return response_id


@pytest.fixture
async def world(db_session: AsyncSession) -> World:  # noqa: F811
    s = db_session
    task = await insert(s, "form.task", title="ส่งโกโก้")
    form = await insert(s, "form.task_form", task_id=task, handler="harvest", version=1)
    first = await insert(s, "form.section", form_id=form, title="a", sort_order=0)
    later = await insert(s, "form.section", form_id=form, title="b", sort_order=1)
    questions: dict[str, UUID] = {}
    for section, field, label, kind, order in (
        (later, "note", "หมายเหตุ", "VARCHAR", 0),
        (first, "farm_id", "ฟาร์ม", "OPTION", 0),
        (first, "kg", "น้ำหนัก", "FLOAT", 1),
        (first, None, "ข้อความ", "VARCHAR", 2),
    ):
        q = await insert(
            s, "form.question", section_id=section, field_name=field, label=label,
            input_type=kind, sort_order=order,
        )  # fmt: skip
        assert q is not None
        questions[field or "none"] = q
    farmer = await _user(s, "f")
    processor = await _user(s, "p")
    nameless = await _user(s, "x")
    province = await insert(s, "ref.province_constant", province_name_th="ชุมพร")
    district = await insert(s, "ref.district_constant", province_id=province)
    subdistrict = await insert(s, "ref.subdistrict_constant", district_id=district)
    place = {"province_id": province, "district_id": district, "subdistrict_id": subdistrict}
    await insert(
        s, "agriculture.farmer", user_id=farmer, first_name="สมชาย", last_name="ใจดี", **place
    )
    await insert(s, "processing.processor", user_id=processor, first_name="แปร", last_name="รูป")
    await insert(s, "processing.processor", user_id=farmer, first_name="ไม่", last_name="ใช้")
    assert form and task
    w = World(form, task, questions, farmer, processor, nameless, {})
    w.responses["farmer"] = await _response(
        s, w, farmer, datetime(2026, 10, 5, 2), {"farm_id": "f-1", "kg": 12.5, "note": "เช้า"}
    )
    w.responses["processor"] = await _response(
        s, w, processor, datetime(2026, 10, 6, 2), {"farm_id": "f-2", "kg": "3", "note": None}
    )
    w.responses["nameless"] = await _response(s, w, nameless, None, {"kg": 1})
    return w


def _actor(perms: frozenset[str] = RESEARCHER_PERMS, user_id: UUID | None = None) -> Actor:
    return Actor(user_id=user_id or uuid4(), roles=frozenset(), perms=perms, channel="api")


# ---- by question --------------------------------------------------------------------


async def test_answers_by_question_in_question_order_with_names(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    collector = await _user(db_session, "c")
    await insert(
        db_session, "processing.hub_collector", user_id=collector, first_name="รวบ", last_name="รวม"
    )
    await _response(db_session, world, collector, datetime(2026, 10, 7), {"kg": 4})

    rows = await responses.answers_by_question(db_session, _actor(), world.form_id)

    by_title = {r.question_title: [(a.full_name, a.answer) for a in r.answers] for r in rows}
    assert [r.question_title for r in rows] == ["ฟาร์ม", "น้ำหนัก", "ข้อความ", "หมายเหตุ"]
    # A farmer's name first, then processor, then hub collector, then the
    # username: everyone's answer shows (Kotlin dropped the last two). A null
    # answer is left out; a number reads as Jackson's asText. (Ordered by
    # response id, as Kotlin paged them.)
    assert sorted(by_title["ฟาร์ม"]) == sorted([("สมชาย ใจดี", "f-1"), ("แปร รูป", "f-2")])
    weights = dict(by_title["น้ำหนัก"])
    nameless = next(name for name in weights if name.startswith("x-"))  # no profile: username
    assert weights == {"สมชาย ใจดี": "12.5", "แปร รูป": "3", "รวบ รวม": "4", nameless: "1"}
    assert by_title["หมายเหตุ"] == [("สมชาย ใจดี", "เช้า")]
    assert by_title["ข้อความ"] == []  # a question with no field holds no answers


async def test_answers_by_question_are_paged_by_response(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    one = await responses.answers_by_question(db_session, _actor(), world.form_id, size=1)
    assert sum(len(r.answers) for r in one) <= 3  # one response's answers at most
    with pytest.raises(Invalid):
        await responses.answers_by_question(db_session, _actor(), world.form_id, size=0)


async def test_unknown_form_and_no_permission(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    with pytest.raises(FormNotFound):
        await responses.answers_by_question(db_session, _actor(), uuid4())
    with pytest.raises(FormNotFound):
        await responses.review(db_session, _actor(), uuid4())
    with pytest.raises(Forbidden):
        await responses.review(db_session, _actor(frozenset({"read:response:own"})), world.form_id)


# ---- review ---------------------------------------------------------------------------


async def test_review_is_newest_first_field_by_field(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    rows = await responses.review(db_session, _actor(), world.form_id)

    assert [r.response_id for r in rows] == [
        world.responses["processor"],
        world.responses["farmer"],
        world.responses["nameless"],  # never sent: last
    ]
    assert [r.submitter for r in rows][2].startswith("x-")  # no profile: the username
    fields = {f.field_name: f for f in rows[1].fields}
    assert list(fields) == ["farm_id", "kg", "note"]  # each field once, question order
    assert (fields["kg"].value, fields["kg"].editable, fields["kg"].source) == ("12.5", True, None)
    # A choice can be corrected by picking another one (docs-and-plan#347).
    assert (fields["farm_id"].editable, rows[0].fields[2].value) == (True, None)


async def test_review_says_where_the_chatbot_got_each_value(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    # Two finished conversations; the one that last changed closest to when
    # the answer was sent is the one that sent it.
    for updated, source in (
        (datetime(2026, 10, 5, 2, 1), "llm_extracted"),
        (datetime(2026, 10, 1), "guided_flow"),
    ):
        conversation = await insert(
            db_session, "chat.conversation", user_id=world.farmer, task_id=world.task_id,
            task_form_id=world.form_id, status="completed", updated_at=updated,
        )  # fmt: skip
        await insert(
            db_session, "chat.conversation_answer", conversation_id=conversation,
            question_id=world.questions["kg"], source=source,
        )  # fmt: skip

    rows = await responses.review(db_session, _actor(), world.form_id)
    only_ai = await responses.review(db_session, _actor(), world.form_id, ai_only=True)

    farmer_row = next(r for r in rows if r.response_id == world.responses["farmer"])
    assert {f.field_name: f.source for f in farmer_row.fields} == {
        "farm_id": None,
        "kg": "llm_extracted",
        "note": None,
    }
    assert [r.response_id for r in only_ai] == [world.responses["farmer"]]


# ---- the names behind choice answers (docs-and-plan#346) ------------------------------


async def test_choice_answers_carry_their_names_and_keep_their_ids(
    db_session: AsyncSession,  # noqa: F811
) -> None:
    s = db_session
    task = await insert(s, "form.task", title="จดกิจกรรม")
    form = await insert(s, "form.task_form", task_id=task, handler="farm_activity", version=1)
    section = await insert(s, "form.section", form_id=form, title="a", sort_order=0)
    for field, kind, order in (
        ("farm_activity_type_id", "OPTION", 0),
        ("description", "VARCHAR", 1),
    ):
        await insert(
            s, "form.question", section_id=section, field_name=field, label=field,
            input_type=kind, sort_order=order,
        )  # fmt: skip
    fertilize = await insert(s, "ref.farm_activity_type_constant", farm_activity_type_name="ใส่ปุ๋ย")
    prune = await insert(s, "ref.farm_activity_type_constant", farm_activity_type_name="ตัดแต่งกิ่ง")
    assert task and form and fertilize and prune
    w = World(form, task, {}, uuid4(), uuid4(), uuid4(), {})
    one = await _user(s, "one")
    many = await _user(s, "many")
    gone = await _user(s, "gone")
    await _response(s, w, one, datetime(2026, 11, 1), {"farm_activity_type_id": str(fertilize),
                                                      "description": str(prune)})  # fmt: skip
    await _response(s, w, many, datetime(2026, 11, 2),
                    {"farm_activity_type_id": [str(fertilize), str(prune)]})  # fmt: skip
    await _response(s, w, gone, datetime(2026, 11, 3), {"farm_activity_type_id": str(uuid4())})

    rows = await responses.answers_by_question(s, _actor(), form)
    by_field = {r.question_title: r.answers for r in rows}
    labels = {(a.answer, a.answer_label) for a in by_field["farm_activity_type_id"]}
    # One choice: its name, the id kept. A multi-choice's `answer` is "" (as
    # Jackson's asText), but its names are joined. An id with no choice
    # behind it (deleted since) has no label, so the id still shows.
    assert (str(fertilize), "ใส่ปุ๋ย") in labels
    assert ("", "ใส่ปุ๋ย, ตัดแต่งกิ่ง") in labels
    assert any(label is None and answer not in ("", str(fertilize)) for answer, label in labels)
    # A text question is never looked up, even when its text happens to be an id.
    assert [a.answer_label for a in by_field["description"]] == [None]

    review = await responses.review(s, _actor(), form)
    fields = {r.submitter.split("-")[0]: {f.field_name: f for f in r.fields} for r in review}
    choice = fields["one"]["farm_activity_type_id"]
    assert (choice.value, choice.value_label) == (str(fertilize), "ใส่ปุ๋ย")
    assert fields["many"]["farm_activity_type_id"].value_label == "ใส่ปุ๋ย, ตัดแต่งกิ่ง"
    assert fields["gone"]["farm_activity_type_id"].value_label is None
    assert fields["one"]["description"].value_label is None


# ---- one answer ---------------------------------------------------------------------


async def test_one_answer_of_this_form_only(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    found = await responses.one_response(
        db_session, _actor(), world.form_id, world.responses["farmer"]
    )
    assert (found.form_id, found.user_id, found.answer["kg"]) == (world.form_id, world.farmer, 12.5)
    with pytest.raises(ResponseNotFound):
        await responses.one_response(db_session, _actor(), world.form_id, uuid4())


# ---- corrections --------------------------------------------------------------------


async def test_a_correction_rewrites_one_field_and_logs_it(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    researcher = await _user(db_session, "r")
    out = await responses.correct(
        db_session,
        _actor(user_id=researcher),
        world.form_id,
        world.responses["farmer"],
        "kg",
        CorrectionIn(value="13", reason="  "),
    )

    assert (out.field_name, out.value, out.editable) == ("kg", "13.0", True)
    answer = (
        await db_session.execute(
            text("SELECT answer FROM form.response WHERE response_id = :r"),
            {"r": world.responses["farmer"]},
        )
    ).scalar()
    assert answer == {"farm_id": "f-1", "kg": 13.0, "note": "เช้า"}  # a number stays a number
    log = (
        await db_session.execute(
            text(
                "SELECT field_name, old_value, new_value, corrected_by, reason"
                " FROM form.response_correction_log WHERE response_id = :r"
            ),
            {"r": world.responses["farmer"]},
        )
    ).one()
    assert tuple(log) == ("kg", "12.5", "13.0", researcher, None)  # a blank reason is none


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("nope", "x", "fieldName"),
        ("farm_id", "f-9", "value"),  # no farm list in this schema: nothing to pick from
        ("kg", "heavy", "value"),
    ],
)
async def test_a_correction_that_cant_apply_is_invalid(
    db_session: AsyncSession,  # noqa: F811
    world: World,
    field: str,
    value: str,
    error: str,
) -> None:
    with pytest.raises(Invalid) as e:
        await responses.correct(
            db_session, _actor(), world.form_id, world.responses["farmer"], field,
            CorrectionIn(value=value),
        )  # fmt: skip
    assert error in e.value.fields


async def test_a_correction_needs_update_permission_and_a_real_answer(
    db_session: AsyncSession,  # noqa: F811
    world: World,
) -> None:
    with pytest.raises(Forbidden):
        await responses.correct(
            db_session, _actor(frozenset({"read:response:all"})), world.form_id,
            world.responses["farmer"], "kg", CorrectionIn(value="1"),
        )  # fmt: skip
    with pytest.raises(ResponseNotFound):
        await responses.correct(
            db_session, _actor(), world.form_id, uuid4(), "kg", CorrectionIn(value="1")
        )


# ---- correcting a choice (docs-and-plan#347) ------------------------------------------


@dataclass
class Places:
    form_id: UUID
    response_id: UUID
    chumphon: str
    bangkok: str
    mueang: str  # in Chumphon
    pathum_wan: str  # in Bangkok
    researcher: UUID


@pytest.fixture
async def places(db_session: AsyncSession) -> Places:  # noqa: F811
    """A form asking province then district, district's choices filtered by
    province (as plot_id is by farm_id), and one answer: Chumphon, Mueang."""
    s = db_session
    registry.reset_cache()
    detail.reset_cache()
    chumphon = await insert(s, "ref.province_constant", province_name_th="ชุมพร")
    bangkok = await insert(s, "ref.province_constant", province_name_th="กรุงเทพมหานคร")
    mueang = await insert(
        s, "ref.district_constant", province_id=chumphon, district_name_th="เมืองชุมพร"
    )
    pathum_wan = await insert(
        s, "ref.district_constant", province_id=bangkok, district_name_th="ปทุมวัน"
    )
    await insert(
        s, "form.field_dependency", child_field="district_id", parent_field="province_id",
        link_table="ref.district_constant", link_column="province_id", label_th="อำเภอ",
    )  # fmt: skip
    task = await insert(s, "form.task", title="ที่อยู่")
    form = await insert(s, "form.task_form", task_id=task, handler="farm", version=1)
    section = await insert(s, "form.section", form_id=form, title="a", sort_order=0)
    for order, field in enumerate(("province_id", "district_id")):
        await insert(
            s, "form.question", section_id=section, field_name=field, label=field,
            input_type="OPTION", sort_order=order,
        )  # fmt: skip
    farmer = await _user(s, "f")
    assert task and form and chumphon and bangkok and mueang and pathum_wan
    w = World(form, task, {}, farmer, uuid4(), uuid4(), {})
    response = await _response(
        s, w, farmer, datetime(2026, 11, 1),
        {"province_id": str(chumphon), "district_id": str(mueang)},
    )  # fmt: skip
    researcher = await _user(s, "r")  # corrected_by must be a real account
    # Saved now, so a refused correction (which rolls back) doesn't take the
    # setup with it; the test's outer transaction still undoes it all.
    await s.commit()
    return Places(
        form, response, str(chumphon), str(bangkok), str(mueang), str(pathum_wan), researcher
    )


async def _fix(
    s: AsyncSession, p: Places, field: str, value: str, reason: str | None = None
) -> ReviewFieldOut:
    return await responses.correct(
        s, _actor(user_id=p.researcher), p.form_id, p.response_id, field,
        CorrectionIn(value=value, reason=reason),
    )  # fmt: skip


async def _answer(s: AsyncSession, p: Places) -> dict[str, Any]:
    raw = (
        await s.execute(
            text("SELECT answer FROM form.response WHERE response_id = :r"), {"r": p.response_id}
        )
    ).scalar_one()
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


async def _log(s: AsyncSession, p: Places) -> list[tuple[Any, ...]]:
    rows = await s.execute(
        text(
            "SELECT field_name, old_value, new_value, reason FROM form.response_correction_log"
            " WHERE response_id = :r ORDER BY field_name"
        ),
        {"r": p.response_id},
    )
    return [tuple(r) for r in rows]


async def test_a_choice_is_corrected_to_another_choice_with_its_name(
    db_session: AsyncSession,  # noqa: F811
    places: Places,
) -> None:
    other = await insert(
        db_session, "ref.district_constant", province_id=places.chumphon, district_name_th="ท่าแซะ"
    )

    out = await _fix(db_session, places, "district_id", str(other), "ผิดอำเภอ")

    assert (out.value, out.value_label, out.editable) == (str(other), "ท่าแซะ", True)
    assert (await _answer(db_session, places))["district_id"] == str(other)
    assert await _log(db_session, places) == [("district_id", places.mueang, str(other), "ผิดอำเภอ")]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("not-a-district", "Pick one of this question's choices"),
        ("  ", "must not be blank"),
        # Pathum Wan is in Bangkok, and this answer's province is Chumphon.
        ("PATHUM_WAN", "doesn't belong to the province_id"),
    ],
)
async def test_a_choice_correction_must_be_a_valid_choice(
    db_session: AsyncSession,  # noqa: F811
    places: Places,
    value: str,
    message: str,
) -> None:
    value = places.pathum_wan if value == "PATHUM_WAN" else value
    with pytest.raises(Invalid) as e:
        await _fix(db_session, places, "district_id", value)
    assert message in e.value.fields["value"]
    assert (await _answer(db_session, places))["district_id"] == places.mueang  # unchanged
    assert await _log(db_session, places) == []


async def test_changing_the_parent_clears_a_child_that_no_longer_fits_and_logs_it(
    db_session: AsyncSession,  # noqa: F811
    places: Places,
) -> None:
    # Moving the answer to Bangkok: Mueang Chumphon can't stay, so it is
    # cleared (and logged) instead of blocking the move; the district can
    # then be set to one in Bangkok.
    out = await _fix(db_session, places, "province_id", places.bangkok)

    assert out.value_label == "กรุงเทพมหานคร"
    assert await _answer(db_session, places) == {
        "province_id": places.bangkok,
        "district_id": None,
    }
    log = await _log(db_session, places)
    assert log[0][:3] == ("district_id", places.mueang, None)
    assert "province_id changed" in log[0][3]
    assert log[1] == ("province_id", places.chumphon, places.bangkok, None)

    await _fix(db_session, places, "district_id", places.pathum_wan)
    assert (await _answer(db_session, places))["district_id"] == places.pathum_wan


async def test_changing_the_parent_clears_the_grandchild_too(
    db_session: AsyncSession,  # noqa: F811
    places: Places,
) -> None:
    # village depends on district, which depends on province. Only the field
    # names matter here: a grandchild of a cleared field goes without a lookup.
    await insert(
        db_session, "form.field_dependency", child_field="village_id",
        parent_field="district_id", link_table="ref.district_constant",
        link_column="province_id", label_th="หมู่บ้าน",
    )  # fmt: skip
    detail.reset_cache()
    registry.reset_cache()
    answer = {**await _answer(db_session, places), "village_id": "v-1"}
    await db_session.execute(
        text("UPDATE form.response SET answer = CAST(:a AS jsonb) WHERE response_id = :r"),
        {"a": json.dumps(answer), "r": places.response_id},
    )

    await _fix(db_session, places, "province_id", places.bangkok)

    assert await _answer(db_session, places) == {
        "province_id": places.bangkok,
        "district_id": None,
        "village_id": None,
    }
    assert [row[0] for row in await _log(db_session, places)] == [
        "district_id",
        "province_id",
        "village_id",
    ]


async def test_changing_the_parent_keeps_a_child_that_still_fits(
    db_session: AsyncSession,  # noqa: F811
    places: Places,
) -> None:
    # Same province again: the district still belongs to it, nothing cleared.
    await _fix(db_session, places, "province_id", places.chumphon)
    assert (await _answer(db_session, places))["district_id"] == places.mueang
    assert [row[0] for row in await _log(db_session, places)] == ["province_id"]


async def test_a_multi_choice_answer_cant_be_corrected_yet(
    db_session: AsyncSession,  # noqa: F811
    places: Places,
) -> None:
    await db_session.execute(
        text("UPDATE form.response SET answer = CAST(:a AS jsonb) WHERE response_id = :r"),
        {"a": json.dumps({"district_id": [places.mueang]}), "r": places.response_id},
    )
    review = await responses.review(db_session, _actor(), places.form_id)
    district = next(f for f in review[0].fields if f.field_name == "district_id")
    assert district.editable is False
    with pytest.raises(Invalid) as e:
        await _fix(db_session, places, "district_id", places.mueang)
    assert "multi-choice" in e.value.fields["value"]


# ---- photos (docs-and-plan#391) -------------------------------------------------------


async def test_photo_answers_come_with_a_signed_link(
    db_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.tasks import photos

    s = db_session
    task = await insert(s, "form.task", title="กิจกรรม")
    form = await insert(s, "form.task_form", task_id=task, handler="farm_activity", version=1)
    section = await insert(s, "form.section", form_id=form, title="a", sort_order=0)
    await insert(
        s, "form.question", section_id=section, field_name="upload", label="แนบภาพประกอบ",
        input_type="IMAGE", sort_order=0,
    )  # fmt: skip
    farmer = await _user(s, "f")
    assert task and form
    file_id = await insert(
        s, "storage.file", table_name="form.task", ref_id=task, code="task_photo",
        storage_path=f"tasks/{task}/a.jpg", uploaded_by=farmer,
    )  # fmt: skip
    w = World(form, task, {}, farmer, farmer, farmer, {})
    await _response(s, w, farmer, datetime(2026, 12, 15), {"upload": str(file_id)})
    monkeypatch.setattr(photos.r2, "configured", lambda: True)

    async def sign(key: str, _seconds: int) -> str:
        return f"https://r2/{key}"

    monkeypatch.setattr(photos.r2, "presigned_get", sign)

    by_question = await responses.answers_by_question(s, _actor(), form)
    review = await responses.review(s, _actor(), form)

    link = f"https://r2/tasks/{task}/a.jpg"
    assert [a.image_url for a in by_question[0].answers] == [link]
    field = review[0].fields[0]
    assert (field.input_type, field.value, field.image_url) == ("IMAGE", str(file_id), link)
    assert field.editable is False  # a photo is not corrected by typing
