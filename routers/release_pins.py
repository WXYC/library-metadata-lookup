"""Release-pin write endpoints for the Discogs release picker (WXYC/Backend-Service#3790).

``PUT /api/v1/library-release-override/{legacy_release_id}`` sets a music
director's pin (``source`` ``md-<user id>``) in
``lml_cache.library_release_override``; ``DELETE`` removes a pin. Both take
only a pin-writer key (``core.auth.require_pin_writer_key``).

**A pin that would not bind is never written.** Paths that skip the lookup's
gates, such as ``bulk_resolve``'s track derivation and Backend's track index,
read the table directly, so a stored-but-unbound pin would change a record's
tracks while the MD saw an error. The ``PUT`` therefore checks first that the
next ``/lookup`` built from the record's own artist and title would bind the
pin, and answers 409 with the reason, writing nothing, when it would not:

- ``LML_LIBRARY_RELEASE_OVERRIDE`` is off, so no lookup reads pins;
- the legacy id has no row in ``library.db``, so no lookup surfaces the record.
  This covers a Backend-minted id (1,000,000 and up, BS#2073) until the ETL
  writes its row; the 200's ``binds`` is therefore always ``true``.

The 80/80 floor (``LML_OVERRIDE_REQUIRES_FLOOR``) never demotes an ``md-*``
pin (``PinnedRelease.exempt_from_floor``, LML#1514), and the title gate passes
any request built from the row's own title, so neither can refuse a pin here.
The release must also resolve through ``DiscogsService.get_release``, or the
request is a 422.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Path

from config.settings import Settings, get_settings
from core.bulk_body import TRANSIENT_PG_ERRORS
from core.dependencies import get_discogs_cache_pg, get_discogs_service, lease_library_db
from discogs.breaker import DiscogsBreakerOpenError
from discogs.service import DiscogsService
from entity.library_release_override import (
    PinnedRelease,
    delete_release_pin,
    upsert_release_pin,
)
from entity.sources import PgSource
from generated.api_models import (
    ReleasePin,
    ReleasePinDeleteResponse,
    ReleasePinWriteRequest,
    ReleasePinWriteResponse,
)
from library.db import LibraryDB

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/library-release-override", tags=["lookup"])

#: ``library_id`` and ``discogs_release_id`` are int4 columns.
_INT4_MAX = 2**31 - 1

_LegacyReleaseId = Path(ge=1, le=_INT4_MAX, description="The record's `library.legacy_release_id`.")


def _wire(pin: PinnedRelease) -> ReleasePin:
    return ReleasePin(discogs_release_id=pin.release_id, source=pin.source)


async def _reason_pin_would_not_bind(
    legacy_release_id: int, settings: Settings, library_db: LibraryDB
) -> str | None:
    """Why the next own-title ``/lookup`` would not bind a pin, or ``None``."""
    if not settings.lml_library_release_override:
        return "LML_LIBRARY_RELEASE_OVERRIDE is off, so no lookup would use the pin."
    if not await library_db.is_available():
        raise HTTPException(status_code=503, detail="library.db is not available; retry.")
    if legacy_release_id not in await library_db.get_items_by_ids([legacy_release_id]):
        return (
            f"Legacy release {legacy_release_id} is not in LML's library.db yet, "
            "so no lookup would surface the record."
        )
    return None


async def _require_release(discogs: DiscogsService | None, release_id: int) -> None:
    """422 unless ``release_id`` resolves through ``get_release``; 503 if Discogs can't be asked."""
    if discogs is None:
        raise HTTPException(status_code=503, detail="Discogs service is not configured.")
    try:
        release = await discogs.get_release(release_id)
    except DiscogsBreakerOpenError:
        raise HTTPException(
            status_code=503, detail="Discogs temporarily shed (rate-saturated); retry shortly."
        ) from None
    if release is None:
        raise HTTPException(
            status_code=422,
            detail=f"Discogs release {release_id} did not resolve (no such release, "
            "or Discogs did not answer).",
        )


@router.put(
    "/{legacy_release_id}",
    response_model=ReleasePinWriteResponse,
    summary="Pin a library record to a Discogs release",
    responses={
        401: {"description": "Missing or unknown bearer token."},
        403: {"description": "The token is valid but is not a pin-writer key."},
        409: {"description": "The pin would not bind; nothing is written."},
        422: {"description": "Invalid body, or the release does not resolve."},
        503: {"description": "Transient database or Discogs error; nothing is written."},
    },
)
async def set_release_pin(
    body: ReleasePinWriteRequest,
    legacy_release_id: int = _LegacyReleaseId,
    settings: Settings = Depends(get_settings),
    library_db: LibraryDB = Depends(lease_library_db),
    discogs: DiscogsService | None = Depends(get_discogs_service),
    pg: PgSource | None = Depends(get_discogs_cache_pg),
) -> ReleasePinWriteResponse:
    """Set the record's ``md-*`` pin, refusing with 409 a pin that would not bind."""
    if body.discogs_release_id > _INT4_MAX:
        raise HTTPException(status_code=422, detail="discogs_release_id is out of range.")
    reason = await _reason_pin_would_not_bind(legacy_release_id, settings, library_db)
    if reason is not None:
        logger.info("release pin refused for %d: %s", legacy_release_id, reason)
        raise HTTPException(status_code=409, detail=reason)
    await _require_release(discogs, body.discogs_release_id)
    if pg is None:
        raise HTTPException(status_code=503, detail="Discogs cache is not available.")
    try:
        replaced = await upsert_release_pin(
            pg, legacy_release_id, body.discogs_release_id, body.source, body.note
        )
    except TRANSIENT_PG_ERRORS:
        logger.exception("release pin write failed for %d", legacy_release_id)
        raise HTTPException(status_code=503, detail="Discogs cache query failed.") from None
    logger.info(
        "release pin set: legacy=%d release=%d source=%s replaced=%s",
        legacy_release_id,
        body.discogs_release_id,
        body.source,
        replaced,
    )
    return ReleasePinWriteResponse(
        legacy_release_id=legacy_release_id,
        discogs_release_id=body.discogs_release_id,
        source=body.source,
        binds=True,
        replaced=None if replaced is None else _wire(replaced),
    )


@router.delete(
    "/{legacy_release_id}",
    response_model=ReleasePinDeleteResponse,
    summary="Remove a library record's release pin",
    responses={
        401: {"description": "Missing or unknown bearer token."},
        403: {"description": "The token is valid but is not a pin-writer key."},
        404: {"description": "The record has no pin."},
        503: {"description": "Transient database error; nothing is removed."},
    },
)
async def remove_release_pin(
    legacy_release_id: int = _LegacyReleaseId,
    pg: PgSource | None = Depends(get_discogs_cache_pg),
) -> ReleasePinDeleteResponse:
    """Remove the record's pin, seed or manual, so its lookups match automatically again."""
    if pg is None:
        raise HTTPException(status_code=503, detail="Discogs cache is not available.")
    try:
        removed = await delete_release_pin(pg, legacy_release_id)
    except TRANSIENT_PG_ERRORS:
        logger.exception("release pin delete failed for %d", legacy_release_id)
        raise HTTPException(status_code=503, detail="Discogs cache query failed.") from None
    if removed is None:
        raise HTTPException(
            status_code=404, detail=f"Legacy release {legacy_release_id} has no pin."
        )
    logger.info("release pin removed: legacy=%d was=%s", legacy_release_id, removed)
    return ReleasePinDeleteResponse(legacy_release_id=legacy_release_id, removed=_wire(removed))
