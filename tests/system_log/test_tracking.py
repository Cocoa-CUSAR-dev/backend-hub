"""Which events the settings let through (tracking-plan.md §4)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from src.system_log.tracking import parse

NOW = datetime(2026, 12, 13, 5, 0, tzinfo=UTC)
FORM = uuid4()
OTHER_FORM = uuid4()


def _row(**values: Any) -> dict[str, Any]:
    return {"severity": "info", "event": "step_entered", "flow": "fill_form", **values}


def _settings(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "tracking.flows": {"fill_form": {"on": True, "detail": False, "until": None}},
        **overrides,
    }
    return parse(values, version=7)


def test_an_empty_config_records_no_flow_events() -> None:
    settings = parse({}, version=0)

    assert not settings.allows(_row(), None, NOW)
    assert settings.allows(_row(flow=None, event="role_added"), None, NOW)


def test_a_flow_that_is_off_is_dropped_and_one_that_is_on_is_kept() -> None:
    settings = _settings()

    assert settings.allows(_row(), None, NOW)
    assert not settings.allows(_row(flow="login"), None, NOW)


def test_field_level_events_need_the_detail_tick() -> None:
    plain = _settings()
    detailed = _settings(**{"tracking.flows": {"fill_form": {"on": True, "detail": True}}})

    assert not plain.allows(_row(event="field_changed"), None, NOW)
    assert detailed.allows(_row(event="field_changed"), None, NOW)


def test_a_flow_switches_itself_off_at_its_until_time() -> None:
    until = (NOW + timedelta(hours=1)).isoformat()
    settings = _settings(**{"tracking.flows": {"fill_form": {"on": True, "until": until}}})

    assert settings.allows(_row(), None, NOW)
    assert not settings.allows(_row(), None, NOW + timedelta(hours=2))


def test_fill_form_can_be_limited_to_some_forms() -> None:
    settings = _settings(**{"tracking.flows": {"fill_form": {"on": True, "forms": [str(FORM)]}}})

    assert settings.allows(_row(form_id=FORM), None, NOW)
    assert not settings.allows(_row(form_id=OTHER_FORM), None, NOW)
    assert settings.allows(_row(form_id=None), None, NOW)  # flow_started has no form yet


def test_audience_all_records_people_with_or_without_a_group() -> None:
    settings = _settings()
    user = uuid4()

    assert settings.allows(_row(user_id=user), None, NOW)
    assert settings.allows(_row(user_id=user), "B", NOW)


def test_an_audience_list_keeps_only_those_groups_and_NONE_means_no_group() -> None:
    settings = _settings(**{"tracking.audience": ["a", "none"]})
    user = uuid4()

    assert settings.allows(_row(user_id=user), "A", NOW)
    assert settings.allows(_row(user_id=user), None, NOW)
    assert not settings.allows(_row(user_id=user), "B", NOW)
    assert settings.allows(_row(user_id=None), None, NOW)  # before login


def test_log_level_drops_quieter_events() -> None:
    settings = _settings(**{"log.level": "warn"})

    assert not settings.allows(_row(severity="info"), None, NOW)
    assert settings.allows(_row(severity="warn"), None, NOW)


def test_business_events_follow_their_own_switch() -> None:
    settings = _settings(**{"tracking.business_events": False})

    assert not settings.allows(_row(flow=None, event="login_failed"), None, NOW)


def test_malformed_settings_fall_back_to_off_not_an_error() -> None:
    settings = parse(
        {"tracking.flows": {"fill_form": "yes", "login": {"on": True, "forms": ["not-a-uuid"]}}},
        version=1,
    )

    assert not settings.allows(_row(), None, NOW)
    assert settings.allows(_row(flow="login"), None, NOW)
