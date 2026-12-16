"""Every route has a door that identifies the caller, or is public on purpose
(docs-and-plan#354).

Services authorise with require(), but only after a door has turned the
request into an Actor. A new route that forgets its door would skip both, so
this test walks every route of the real app and fails on one that has none
and is not on the public list below. Adding to PUBLIC is a decision a
reviewer should see.
"""

from collections.abc import Iterator, Sequence
from typing import Any

from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

from src.main import app

# Dependencies that identify the caller (or another trusted service).
GUARDS = frozenset(
    {
        "current_actor",  # Bearer access token
        "require_cron_secret",  # /internal/cron/*
        "require_service_key",  # /service/* (first-party services)
        "parse_line_events",  # LINE webhook signature
        "resolve_liff_user",  # LIFF pages
    }
)

# (method, path) pairs anyone may call, each for a reason.
PUBLIC = frozenset(
    {
        ("GET", "/health"),
        # Signing in or up: there is no caller to identify yet.
        ("POST", "/api/v1/auth/register"),
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/refresh"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/auth/forgot-password"),
        ("POST", "/api/v1/auth/forgot-password/confirm"),
        ("POST", "/api/v1/auth/line/login"),
        ("POST", "/api/v1/auth/line/link"),
        ("POST", "/api/v1/auth/sso/exchange"),
        # System log: the login and register screens record events before
        # there is anyone to identify, and need the settings to know what to
        # record. A bearer token, when sent, is still checked (optional_actor),
        # and without one only register/login events are kept.
        ("POST", "/api/v1/system-log/events"),
        ("GET", "/api/v1/system-log/config"),
    }
)

# Developer-only routes, registered only when not deployed (src/main.py).
DEV_ONLY_PREFIX = "/conversation/test/"


def _routes(routes: Sequence[Any], prefix: str = "") -> Iterator[tuple[str, APIRoute]]:
    """Every APIRoute with its full path. Newer FastAPI keeps included
    routers as wrappers, so look inside them too."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix, route
            continue
        inner = getattr(route, "original_router", None) or getattr(route, "router", None)
        if inner is not None and hasattr(inner, "routes"):
            yield from _routes(inner.routes, prefix + (getattr(route, "prefix", "") or ""))


def _dependency_names(dependant: Dependant) -> set[str]:
    names: set[str] = set()
    for sub in dependant.dependencies:
        names.add(getattr(sub.call, "__name__", type(sub.call).__name__))
        names |= _dependency_names(sub)
    return names


def _unguarded() -> list[str]:
    found = []
    for prefix, route in _routes(app.routes):
        path = prefix + route.path
        if path.startswith(DEV_ONLY_PREFIX) or _dependency_names(route.dependant) & GUARDS:
            continue
        found += [
            f"{method} {path}"
            for method in sorted(route.methods or ())
            if (method, path) not in PUBLIC
        ]
    return found


def test_every_route_identifies_its_caller_or_is_public_on_purpose() -> None:
    assert _unguarded() == []


def test_the_walk_sees_the_whole_app() -> None:
    """Guards the guard: if the walk stopped finding routes (a FastAPI change),
    the test above would pass on nothing."""
    paths = {prefix + route.path for prefix, route in _routes(app.routes)}

    assert len(paths) > 60
    assert {
        "/api/v1/tasks/{task_id}/responses",
        "/line/webhook",
        "/internal/cron/reminders",
    } <= paths


def test_public_list_has_no_stale_entries() -> None:
    """A route removed or renamed must leave PUBLIC too, so the list never
    quietly allows a path someone adds later."""
    routes = {
        (method, prefix + route.path)
        for prefix, route in _routes(app.routes)
        for method in route.methods or ()
    }

    assert PUBLIC - routes == set()
