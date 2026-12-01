"""Verified ``library_id -> discogs_release_id`` override (LML#850).

For a **library album** (a real ``library.db`` row) looked up via
``POST /api/v1/lookup``, LML picks the Discogs release — and therefore the
tracklist — by a **per-request fuzzy match** (``fetch_artwork_for_items`` +
``find_best_typed_match``, the LML#478 80/80 floor). The pick can be wrong
(wrong pressing / master / a sibling release), which surfaces as wrong or empty
tracklists — the LML#506 / LML#560 failure class the Post-launch service
hardening initiative (Project #32) exists to fix.

This module is the durable pin that lets a **hand-verified** correction win
over the fuzzy pick. WXYC DJ Alex L. walked the card catalog one release
at a time and recorded the correct Discogs link for each; this table stores
those pins keyed by the WXYC library release id (== tubafrenzy
``LIBRARY_RELEASE.ID`` == ``LibraryItem.id``, the value that renders
``libraryRelease?id={id}``). The orchestrator prefetches the overrides for a
request's library ids in one query and ``fetch_one`` consults the map before
the trust-bind and fuzzy paths.

Models ``entity/streaming_url_cache.py`` (LML#573) and
``entity/release_resolution_cache.py`` (LML#632): the same LML-owned
``lml_cache`` schema (per WXYC/discogs-etl#288 Option 3, *not* the
discogs-cache-owned ``entity.*``), the same lifespan bootstrap, and the same
best-effort posture — a PG error degrades ``get_library_release_pins`` to
an empty map so the lookup path falls through to the fuzzy pick as if no
override table existed.

Reversibility is by design: every seeded row carries a ``source`` marker, so a
seed run is undone by a single ``DELETE FROM lml_cache.library_release_override
WHERE source = 'alex-l-2026'`` plus turning the ``lml_library_release_override``
flag off.

Two kinds of writer stamp ``source``. Seed scripts write their batch name
(``alex-l-2026``, ``alex-l-2026-masters-api``). A music director setting a
release from the DJ site writes ``md-<user id>`` (the Discogs release picker,
WXYC/Backend-Service#3790), through ``PUT /api/v1/library-release-override/{id}``
(``upsert_release_pin``). The readers return each pin tagged with its source
(:class:`PinnedRelease`) because the two kinds bind differently: an MD pin is
exempt from the ``lml_override_requires_floor`` 80/80 floor, a seed pin is not
(LML#1514).
"""

from __future__ import annotations

import logging
from typing import NamedTuple

from entity.cache_toolkit import swallowing_fetch
from entity.ddl import LML_CACHE_SCHEMA_DDL as _DDL_SCHEMA
from entity.ddl import bootstrap_lml_cache_table
from entity.sources import PgSource

logger = logging.getLogger(__name__)

# Keyed by the WXYC library release id (== tubafrenzy LIBRARY_RELEASE.ID ==
# LibraryItem.id). ``discogs_release_id > 0`` mirrors the LML#401/#518 sentinel
# guard: release ids start at 1, so a structurally-invalid 0/negative pin fails
# loudly at write time rather than silently binding the release_id=0 sentinel.
# ``source`` makes a seed re-runnable and fully reversible (scoped DELETE).
_DDL_TABLE = """\
CREATE TABLE IF NOT EXISTS lml_cache.library_release_override (
    library_id          INTEGER PRIMARY KEY,
    discogs_release_id  INTEGER NOT NULL CHECK (discogs_release_id > 0),
    source              TEXT NOT NULL DEFAULT 'alex-l-2026',
    note                TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
)\
"""

# Single-query prefetch: one round-trip for a whole request's library ids, not
# an N-query fan-out on the hot /lookup path (the amplification the hardening
# project exists to reduce). ``$1`` is the int[] of library ids.
_SELECT_SQL = """\
SELECT library_id, discogs_release_id
FROM lml_cache.library_release_override
WHERE library_id = ANY($1)\
"""

# The same prefetch plus the pin's ``source`` batch marker (LML#1503).
_SELECT_PINS_SQL = """\
SELECT library_id, discogs_release_id, source
FROM lml_cache.library_release_override
WHERE library_id = ANY($1)\
"""


# The pin writer's upsert (WXYC/Backend-Service#3790), run in one transaction
# after ``_LOCK_PIN_SQL`` has read and locked the row it replaces, so the
# response names the pin this write actually replaced.
_LOCK_PIN_SQL = """\
SELECT discogs_release_id, source
FROM lml_cache.library_release_override
WHERE library_id = $1
FOR UPDATE\
"""

_UPSERT_SQL = """\
INSERT INTO lml_cache.library_release_override
    (library_id, discogs_release_id, source, note)
VALUES ($1, $2, $3, $4)
ON CONFLICT (library_id) DO UPDATE SET
    discogs_release_id = EXCLUDED.discogs_release_id,
    source = EXCLUDED.source,
    note = EXCLUDED.note,
    updated_at = now()\
"""

_DELETE_SQL = """\
DELETE FROM lml_cache.library_release_override
WHERE library_id = $1
RETURNING discogs_release_id, source\
"""


# The ``source`` prefix a music director's pin carries (``md-<user id>``).
MD_PIN_SOURCE_PREFIX = "md-"


class PinnedRelease(NamedTuple):
    """One pin: the Discogs release and the ``source`` that wrote it."""

    release_id: int
    source: str

    @property
    def exempt_from_floor(self) -> bool:
        """True for a music director's pin, which binds without the 80/80 floor.

        An MD chose this release by hand, on the record's own card, usually
        because the card's title is defective -- the case the floor fails on
        (LML#1290's notes: 85% of floor failures are correct pins on such
        rows). A demoted MD pin would also let the enrichment worker and the
        BS#3137 re-ask overwrite the MD's choice. The title gate in
        ``lookup/enrichment/item.py`` still applies: it guards the request, not
        the pin (LML#1514).
        """
        return self.source.startswith(MD_PIN_SOURCE_PREFIX)


def _pins_from_rows(rows: list) -> dict[int, PinnedRelease]:
    return {
        row["library_id"]: PinnedRelease(row["discogs_release_id"], row["source"]) for row in rows
    }


async def set_up_library_release_override_schema(pg: PgSource) -> None:
    """Apply the idempotent override-schema DDL.

    Called once from ``main.py`` lifespan. Schema + table creation are both
    ``IF NOT EXISTS`` so re-running on every boot is safe and never mutates a
    seeded row. If the discogs-cache PG is unreachable at startup the caller
    logs and continues; the read helper degrades to an empty map, so /lookup
    falls through to the pre-override fuzzy pick. Runs as one transaction
    behind a ``lock_timeout`` preamble
    (``entity.ddl.bootstrap_lml_cache_table``, LML#1038 PR-2).
    """
    await bootstrap_lml_cache_table(pg, _DDL_SCHEMA, _DDL_TABLE)


async def get_library_release_pins(
    pg: PgSource, library_ids: list[int]
) -> dict[int, PinnedRelease]:
    """Prefetch the request's pins, tagged with their source, in one query.

    Returns a map for the subset of ``library_ids`` that carry an override; ids
    without a pin are simply absent. An empty ``library_ids`` short-circuits
    without touching PG. A PG failure degrades to an empty map (best-effort
    posture, same as the streaming / resolution caches) so a transient outage
    can never break the lookup path — the caller falls through to the fuzzy
    pick. The best-effort sibling of :func:`get_library_release_pins_strict`.
    """
    if not library_ids:
        return {}
    rows = await swallowing_fetch(
        pg,
        _SELECT_PINS_SQL,
        library_ids,
        miss=[],
        logger=logger,
        log_label="library_release_override prefetch failed for %d ids",
        log_args=(len(library_ids),),
        many=True,
    )
    return _pins_from_rows(rows)


async def get_library_release_overrides_strict(
    pg: PgSource, library_ids: list[int]
) -> dict[int, int]:
    """The same single-query prefetch, with the OPPOSITE failure posture.

    LML#1138's bulk-resolve arm reads the pins as its v1 release-identity
    mapping (the 2026-08-08 decision record on that issue) and must be able
    to TELL a PG outage apart from "these rows simply have no pin": the
    router degrades the affected inputs to the unvisited
    ``(tracks_attempted: false, tracks: [])`` state either way, but only a
    visible failure can fire the ``single_artist_track_read_fail_open``
    counter that distinguishes "PG is unhappy" from "the catalog isn't
    pinned yet" (the same rationale as LML#1021's
    ``compilation_track_read_fail_open``). The swallowing reader above —
    correct for the best-effort ``/lookup`` path it serves — would blind
    that counter, so PG failures PROPAGATE here instead.
    """
    if not library_ids:
        return {}
    rows = await pg.fetchall(_SELECT_SQL, library_ids)
    return {row["library_id"]: row["discogs_release_id"] for row in rows}


async def get_library_release_pins_strict(
    pg: PgSource, library_ids: list[int]
) -> dict[int, PinnedRelease]:
    """``library_id -> (discogs_release_id, source)`` in one query (LML#1503).

    The pinned-tracklists route must report which override batch a pin came
    from, which ``get_library_release_overrides_strict`` deliberately does
    not select. Same strict posture: PG failures propagate so the route can
    answer 503 instead of passing an outage off as "no pin".
    """
    if not library_ids:
        return {}
    rows = await pg.fetchall(_SELECT_PINS_SQL, library_ids)
    return _pins_from_rows(rows)


async def upsert_release_pin(
    pg: PgSource, library_id: int, discogs_release_id: int, source: str, note: str | None
) -> PinnedRelease | None:
    """Set ``library_id``'s pin; return the pin it replaced, or ``None``.

    The pin writer behind ``PUT /api/v1/library-release-override/{id}``
    (``routers/release_pins.py``). An existing pin, seed or manual, is
    overwritten and its ``updated_at`` bumped. PG errors propagate, so the
    route answers 503 rather than claiming a write that did not happen.
    """
    async with pg.acquire() as conn, conn.transaction():
        old = await conn.fetchrow(_LOCK_PIN_SQL, library_id)
        await conn.execute(_UPSERT_SQL, library_id, discogs_release_id, source, note)
    if old is None:
        return None
    return PinnedRelease(old["discogs_release_id"], old["source"])


async def delete_release_pin(pg: PgSource, library_id: int) -> PinnedRelease | None:
    """Remove ``library_id``'s pin; return it, or ``None`` when there was none.

    Behind ``DELETE /api/v1/library-release-override/{id}``. PG errors propagate.
    """
    row = await pg.fetchone(_DELETE_SQL, library_id)
    if row is None:
        return None
    return PinnedRelease(row["discogs_release_id"], row["source"])
