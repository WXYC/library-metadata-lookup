"""Unit tests for ``core.auth.require_pin_writer_key`` (Discogs release picker, BS#3790).

The pin write endpoints accept only a dedicated pin-writer key: a per-consumer
key whose caller name is in ``LML_PIN_WRITER_CALLERS``. The shared
``LML_API_KEY`` and every other consumer's key get 403, and a key is required
whatever ``LML_REQUIRE_AUTH`` says.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from config.settings import Settings
from core.api_key_cache import ApiKeyCache, hash_token, reset_api_key_cache
from core.auth import require_lml_key, require_pin_writer_key

PIN_WRITER_TOKEN = "pin-writer-token"
BACKEND_TOKEN = "backend-token"
LEGACY_KEY = "legacy-shared-key"


def _settings(
    *, require_auth: bool = False, callers: str = "backend-service-pin-writer"
) -> Settings:
    return Settings(
        lml_require_auth=require_auth,
        lml_api_key=LEGACY_KEY,
        discogs_token=None,
        database_url_discogs=None,
        sentry_dsn=None,
        posthog_api_key=None,
        enable_telemetry=False,
        library_db_path="test.db",
        lml_pin_writer_callers=callers,
    )


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "PUT",
            "scheme": "http",
            "path": "/api/v1/library-release-override/17",
            "raw_path": b"/api/v1/library-release-override/17",
            "query_string": b"",
            "headers": [],
            "client": ("10.0.0.7", 51234),
            "server": ("test", 80),
        }
    )


def _seeded_cache(token_to_caller: dict[str, str]) -> ApiKeyCache:
    cache = ApiKeyCache(pg=None)  # type: ignore[arg-type]
    cache._hash_to_caller = {hash_token(t): caller for t, caller in token_to_caller.items()}
    return cache


@pytest.fixture(autouse=True)
def _cache():
    reset_api_key_cache(
        _seeded_cache(
            {PIN_WRITER_TOKEN: "backend-service-pin-writer", BACKEND_TOKEN: "backend-service"}
        )
    )
    yield
    reset_api_key_cache()


def test_default_pin_writer_callers():
    assert _settings().pin_writer_callers == frozenset({"backend-service-pin-writer"})


def test_pin_writer_callers_are_comma_separated():
    settings = _settings(callers=" a , b,,")
    assert settings.pin_writer_callers == frozenset({"a", "b"})


@pytest.mark.asyncio
@pytest.mark.parametrize("require_auth", [False, True])
async def test_pin_writer_key_passes_whatever_lml_require_auth_says(require_auth):
    caller = await require_pin_writer_key(
        request=_request(),
        settings=_settings(require_auth=require_auth),
        authorization=f"Bearer {PIN_WRITER_TOKEN}",
    )
    assert caller == "backend-service-pin-writer"


@pytest.mark.asyncio
async def test_a_caller_named_in_the_setting_passes():
    caller = await require_pin_writer_key(
        request=_request(),
        settings=_settings(callers="backend-service"),
        authorization=f"Bearer {BACKEND_TOKEN}",
    )
    assert caller == "backend-service"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authorization", "status"),
    [
        pytest.param(None, 401, id="missing"),
        pytest.param("", 401, id="empty"),
        pytest.param(f"Basic {PIN_WRITER_TOKEN}", 401, id="wrong-scheme"),
        pytest.param("Bearer never-issued", 401, id="unknown-token"),
        pytest.param(f"Bearer {LEGACY_KEY}", 403, id="legacy-shared-key"),
        pytest.param(f"Bearer {BACKEND_TOKEN}", 403, id="other-consumer-key"),
    ],
)
@pytest.mark.parametrize("require_auth", [False, True])
async def test_rejections(authorization, status, require_auth):
    with pytest.raises(HTTPException) as exc_info:
        await require_pin_writer_key(
            request=_request(),
            settings=_settings(require_auth=require_auth),
            authorization=authorization,
        )
    assert exc_info.value.status_code == status


@pytest.mark.asyncio
async def test_no_cache_rejects_even_the_pin_writer_token():
    reset_api_key_cache()
    with pytest.raises(HTTPException) as exc_info:
        await require_pin_writer_key(
            request=_request(),
            settings=_settings(),
            authorization=f"Bearer {PIN_WRITER_TOKEN}",
        )
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_pin_routes_take_the_pin_writer_key_and_not_the_shared_one(method):
    from main import app
    from tests.unit.test_auth import _collect_dep_callables, _find_route

    route = _find_route(app, method, "/api/v1/library-release-override/{legacy_release_id}")
    assert route is not None
    deps = _collect_dep_callables(route)
    assert require_pin_writer_key in deps
    assert require_lml_key not in deps
