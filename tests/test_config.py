import pytest

from src.config import Environment, settings


def test_only_staging_and_production_are_deployed() -> None:
    assert Environment.LOCAL.is_deployed is False
    assert Environment.TESTING.is_deployed is False
    assert Environment.STAGING.is_deployed is True
    assert Environment.PRODUCTION.is_deployed is True


def test_settings_default_values() -> None:
    # DATABASE_URL/KOTLIN_BACKEND_URL/GO_BACKEND_URL have no default -- they
    # come from tests/conftest.py's os.environ.setdefault calls, required
    # before `import src.main` (and therefore this settings instance) works.
    assert settings.CORS_ORIGINS == ["http://localhost:5173"]
    assert settings.APP_VERSION == "0.1.0"
    assert settings.ENVIRONMENT == Environment.LOCAL


def test_api_docs_default_on_except_production() -> None:
    from src.config import Settings

    base = {"API_DOCS_ENABLED": None}
    assert settings.model_copy(update={**base, "ENVIRONMENT": Environment.STAGING}).docs_enabled
    assert not settings.model_copy(
        update={**base, "ENVIRONMENT": Environment.PRODUCTION}
    ).docs_enabled
    forced = settings.model_copy(
        update={"API_DOCS_ENABLED": True, "ENVIRONMENT": Environment.PRODUCTION}
    )
    assert isinstance(forced, Settings) and forced.docs_enabled


@pytest.mark.parametrize(
    ("vercel_env", "environment", "expected"),
    [
        # Unset or left at .env.sample's "local": Vercel's own VERCEL_ENV wins.
        ("production", None, Environment.PRODUCTION),
        ("production", "local", Environment.PRODUCTION),
        ("production", "testing", Environment.PRODUCTION),
        ("preview", None, Environment.STAGING),
        ("preview", "local", Environment.STAGING),
        # An explicit deployed value is kept.
        ("production", "staging", Environment.STAGING),
        ("preview", "production", Environment.PRODUCTION),
        # `vercel dev` and not on Vercel at all: ENVIRONMENT as given.
        ("development", None, Environment.LOCAL),
        ("", None, Environment.LOCAL),
        ("", "production", Environment.PRODUCTION),
    ],
)
def test_a_vercel_deployment_is_never_local(
    vercel_env: str, environment: str | None, expected: Environment
) -> None:
    from src.config import Settings

    given = {"VERCEL_ENV": vercel_env}
    if environment is not None:
        given["ENVIRONMENT"] = environment
    loaded = Settings(_env_file=None, **given)  # type: ignore[call-arg, arg-type]
    assert loaded.ENVIRONMENT is expected


def test_a_vercel_production_deployment_hides_the_docs() -> None:
    from src.config import Settings

    given = {"VERCEL_ENV": "production", "ENVIRONMENT": "local"}
    on_vercel = Settings(_env_file=None, **given)  # type: ignore[call-arg, arg-type]
    assert on_vercel.ENVIRONMENT.is_deployed
    assert not on_vercel.docs_enabled
