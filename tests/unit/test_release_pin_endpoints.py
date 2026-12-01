"""Unit tests for ``PUT``/``DELETE /api/v1/library-release-override/{legacy_release_id}`` (BS#3790).

The pin-writer auth is overridden here (it has its own tests in
``test_pin_writer_auth.py``); the PG writers are monkeypatched at the router,
so these tests cover validation, the would-it-bind check and the status codes.
The writers' real SQL, and the 409 path against a real table, are covered by
``tests/integration/test_library_release_override.py`` (``pg`` marker).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from asyncpg.exceptions import PostgresError
from httpx import ASGITransport, AsyncClient

from discogs.breaker import DiscogsBreakerOpenError
from entity.library_release_override import PinnedRelease
from entity.sources import PgSource
from tests.unit.conftest import override_deps

URL = "/api/v1/library-release-override/{}"
BODY = {"discogs_release_id": 530321, "source": "md-42", "note": "picked on the card"}


@pytest.fixture
def pins(mock_settings, monkeypatch):
    import routers.release_pins as router_module
    from config.settings import get_settings
    from core.auth import require_pin_writer_key
    from core.dependencies import (
        get_discogs_cache_pg,
        get_discogs_service,
        get_library_db,
    )
    from main import app

    mock_settings.lml_library_release_override = True
    library_db = MagicMock()
    library_db.is_available = AsyncMock(return_value=True)
    library_db.get_items_by_ids = AsyncMock(side_effect=lambda ids: dict.fromkeys(ids, object()))
    discogs = MagicMock()
    discogs.get_release = AsyncMock(return_value=object())
    state = {
        "settings": mock_settings,
        "library_db": library_db,
        "discogs": discogs,
        "upsert": AsyncMock(return_value=None),
        "delete": AsyncMock(return_value=PinnedRelease(530321, "md-42")),
    }
    monkeypatch.setattr(router_module, "upsert_release_pin", state["upsert"])
    monkeypatch.setattr(router_module, "delete_release_pin", state["delete"])
    with override_deps(
        app,
        {
            get_settings: mock_settings,
            get_library_db: library_db,
            get_discogs_service: discogs,
            get_discogs_cache_pg: AsyncMock(spec=PgSource),
            require_pin_writer_key: "backend-service-pin-writer",
        },
    ):
        state["app"] = app
        yield state


async def _send(state, method, legacy_id, body=None):
    async with AsyncClient(transport=ASGITransport(app=state["app"]), base_url="http://test") as ac:
        return await ac.request(method, URL.format(legacy_id), json=body)


@pytest.mark.asyncio
class TestPut:
    async def test_writes_and_reports_binds_with_no_replaced_pin(self, pins):
        resp = await _send(pins, "PUT", 39541, BODY)
        assert resp.status_code == 200
        assert resp.json() == {
            "legacy_release_id": 39541,
            "discogs_release_id": 530321,
            "source": "md-42",
            "binds": True,
            "replaced": None,
        }
        pins["upsert"].assert_awaited_once()
        assert pins["upsert"].await_args.args[1:] == (39541, 530321, "md-42", "picked on the card")

    async def test_reports_the_seed_pin_it_replaced(self, pins):
        pins["upsert"].return_value = PinnedRelease(36792451, "alex-l-2026")
        resp = await _send(pins, "PUT", 39541, BODY)
        assert resp.json()["replaced"] == {
            "discogs_release_id": 36792451,
            "source": "alex-l-2026",
        }

    @pytest.mark.parametrize(
        ("setup", "reason"),
        [
            pytest.param("flag_off", "LML_LIBRARY_RELEASE_OVERRIDE", id="override-setting-off"),
            pytest.param("not_in_library", "library.db", id="legacy-id-not-in-library-db"),
        ],
    )
    async def test_a_pin_that_would_not_bind_is_409_and_nothing_is_written(
        self, pins, setup, reason
    ):
        if setup == "flag_off":
            pins["settings"].lml_library_release_override = False
        else:
            pins["library_db"].get_items_by_ids = AsyncMock(return_value={})
        resp = await _send(pins, "PUT", 39541, BODY)
        assert resp.status_code == 409
        assert reason in resp.json()["message"]
        pins["upsert"].assert_not_awaited()

    async def test_a_minted_legacy_id_not_yet_in_library_db_is_409(self, pins):
        """BS#2073's Backend-minted ids (>= 1,000,000) bind only once the ETL
        has written the row to library.db; until then the pin is refused, so a
        stored pin always binds (the choice recorded on LML#1515)."""
        pins["library_db"].get_items_by_ids = AsyncMock(return_value={})
        resp = await _send(pins, "PUT", 1_000_123, BODY)
        assert resp.status_code == 409
        pins["upsert"].assert_not_awaited()

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({**BODY, "source": "alex-l-2026"}, id="seed-source"),
            pytest.param({**BODY, "source": "MD-42"}, id="uppercase-md"),
            pytest.param({**BODY, "discogs_release_id": 0}, id="zero-release"),
            pytest.param({**BODY, "discogs_release_id": -5}, id="negative-release"),
            pytest.param({**BODY, "discogs_release_id": 2**31}, id="release-over-int4"),
            pytest.param({"source": "md-42"}, id="missing-release"),
        ],
    )
    async def test_invalid_body_is_422_and_nothing_is_written(self, pins, body):
        resp = await _send(pins, "PUT", 39541, body)
        assert resp.status_code == 422
        pins["upsert"].assert_not_awaited()

    @pytest.mark.parametrize("legacy_id", [0, -1, 2**31])
    async def test_out_of_range_legacy_id_is_422(self, pins, legacy_id):
        resp = await _send(pins, "PUT", legacy_id, BODY)
        assert resp.status_code == 422
        pins["upsert"].assert_not_awaited()

    async def test_release_that_does_not_resolve_is_422(self, pins):
        pins["discogs"].get_release = AsyncMock(return_value=None)
        resp = await _send(pins, "PUT", 39541, BODY)
        assert resp.status_code == 422
        assert "530321" in resp.json()["message"]
        pins["upsert"].assert_not_awaited()

    @pytest.mark.parametrize(
        "setup",
        [
            pytest.param("breaker", id="discogs-breaker-open"),
            pytest.param("no_discogs", id="discogs-not-configured"),
            pytest.param("no_library", id="library-db-unavailable"),
            pytest.param("pg_error", id="pg-write-fails"),
        ],
    )
    async def test_transient_failures_are_503(self, pins, setup):
        from core.dependencies import get_discogs_service

        if setup == "breaker":
            pins["discogs"].get_release = AsyncMock(side_effect=DiscogsBreakerOpenError("shed"))
        elif setup == "no_discogs":
            pins["app"].dependency_overrides[get_discogs_service] = lambda: None
        elif setup == "no_library":
            pins["library_db"].is_available = AsyncMock(return_value=False)
        else:
            pins["upsert"].side_effect = PostgresError("boom")
        resp = await _send(pins, "PUT", 39541, BODY)
        assert resp.status_code == 503

    async def test_no_discogs_cache_pg_is_503(self, pins):
        from core.dependencies import get_discogs_cache_pg

        pins["app"].dependency_overrides[get_discogs_cache_pg] = lambda: None
        resp = await _send(pins, "PUT", 39541, BODY)
        assert resp.status_code == 503
        pins["upsert"].assert_not_awaited()


@pytest.mark.asyncio
class TestDelete:
    async def test_removes_and_returns_the_pin(self, pins):
        resp = await _send(pins, "DELETE", 39541)
        assert resp.status_code == 200
        assert resp.json() == {
            "legacy_release_id": 39541,
            "removed": {"discogs_release_id": 530321, "source": "md-42"},
        }

    async def test_no_pin_is_404(self, pins):
        pins["delete"].return_value = None
        resp = await _send(pins, "DELETE", 39541)
        assert resp.status_code == 404

    async def test_pg_error_is_503(self, pins):
        pins["delete"].side_effect = PostgresError("boom")
        resp = await _send(pins, "DELETE", 39541)
        assert resp.status_code == 503
