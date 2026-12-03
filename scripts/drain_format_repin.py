"""Resumable Discogs API drain for format-mismatched release pins.

Finds rows in ``lml_cache.library_release_override`` whose catalog format in
``library.db`` disagrees with the pinned Discogs release's ``format`` (e.g.,
catalog ``cd`` pinned to Discogs ``Vinyl``, or catalog ``vinyl`` pinned to
Discogs ``CD``), queries ``GET /masters/{master_id}/versions?format=<wanted>``
for each distinct ``(master_id, wanted_format)``, picks the best non-promo US
pressing, and calls ``get_release(id)`` to BOTH confirm a non-blank tracklist
and warm the PG ``discogs-cache`` via fallthrough write-back.

Safety & resumability (modeled on ``scripts/drain_master_api_tail.py``):
  * **Dry-run by default** for DB writes — writes a resumable JSONL checkpoint
    and an auditable CSV of proposed repins. Pass ``--execute`` to apply the
    guarded ``UPDATE``s to ``lml_cache.library_release_override``.
  * **Guarded updates** — ``UPDATE ... WHERE library_id = $1 AND
    discogs_release_id = $2 AND source = $3`` so a pin edited out-of-band is
    never clobbered.
  * **Scoped to master-derived pins by default** (``--source-prefix
    alex-l-2026-masters``) so Phase-1 hand-verified direct release pins
    (``alex-l-2026``) are left untouched unless explicitly included.
  * **Breaker-aware pause/resume** — pauses on ``DiscogsBreakerOpenError`` or
    an open saturation breaker instead of marking the backlog failed; aborts
    cleanly after ``--max-breaker-pauses`` consecutive pauses with unsettled
    entries left non-terminal for the next run.

Usage:
    # Smoke-test 10 masters, dry-run (writes checkpoint + CSV, no DB writes)
    uv run python -m scripts.drain_format_repin \\
        --library-db /data/library.db \\
        --checkpoint /tmp/format_repin.jsonl \\
        --out-csv /tmp/format_repin.csv \\
        --limit 10

    # Apply resolved repins to lml_cache.library_release_override
    uv run python -m scripts.drain_format_repin \\
        --library-db /data/library.db \\
        --checkpoint /tmp/format_repin.jsonl \\
        --out-csv /tmp/format_repin.csv \\
        --execute
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from discogs.breaker import DiscogsBreakerOpenError
from discogs.service import _format_matches

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("drain_format_repin")

SOURCE_REPIN_API = "format-repin-api-2026-12"
DEFAULT_SOURCE_PREFIX = "alex-l-2026-masters"

STATUS_RESOLVED = "resolved"
STATUS_NO_VERSION = "no_version"
STATUS_TRACKLESS = "trackless"
STATUS_ERROR = "error"  # non-terminal: retried on next run

TERMINAL_STATUSES = frozenset({STATUS_RESOLVED, STATUS_NO_VERSION, STATUS_TRACKLESS})

_MAX_CANDIDATES_PER_MASTER = 3
_DEFAULT_PAUSE_SECONDS = 65.0
DEFAULT_MAX_BREAKER_PAUSES = 5

_COUNTRY_PRIORITY = {"us": 0, "uk": 1, "canada": 2, "europe": 3}
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

_CSV_HEADER = [
    "card_catalog_id",
    "old_release_id",
    "discogs_release_id",
    "master_id",
    "library_format",
    "old_discogs_format",
    "wanted_format",
    "old_source",
    "track_count",
]


@dataclass(frozen=True)
class MismatchCard:
    """One format-mismatched override row eligible for repinning."""

    library_id: int
    old_release_id: int
    master_id: int
    library_format: str
    old_discogs_format: str
    wanted_format: str  # "CD" or "Vinyl"
    old_source: str


@dataclass(frozen=True)
class FormatDrainOutcome:
    """Terminal-or-retryable outcome for one ``(master_id, wanted_format)``."""

    master_id: int
    wanted_format: str
    chosen_release_id: int | None
    track_count: int | None
    status: str


# ---------------------------------------------------------------------------
# Pure core (no DB, no network)
# ---------------------------------------------------------------------------


def _parse_year(released: str | None) -> int:
    if not released:
        return 9999
    m = _YEAR_RE.search(str(released))
    return int(m.group(1)) if m else 9999


def pick_ranked_versions(versions: Iterable[dict], wanted_format: str) -> list[dict]:
    """Filter and deterministically rank Discogs master versions for ``wanted_format``.

    Excludes invalid/non-positive IDs, deleted/rejected versions, and versions
    that do not match ``wanted_format``. Ranks remaining versions by:
      1. Official non-promo release ahead of Promo ahead of Unofficial Release
      2. Country preference (US > UK > Canada > Europe > other)
      3. Earliest release year (original pressing over reissue)
      4. Lowest release ID (deterministic tiebreak)
    """
    candidates: list[dict] = []
    for v in versions:
        rid = v.get("id")
        if isinstance(rid, bool) or not isinstance(rid, int) or rid <= 0:
            continue
        status = (v.get("status") or "").strip().lower()
        if status in ("deleted", "rejected"):
            continue
        major = v.get("major_formats") or []
        fmt_str = v.get("format") or ""
        if not (
            _format_matches(wanted_format, major if isinstance(major, list) else str(major))
            or _format_matches(wanted_format, fmt_str)
        ):
            continue
        candidates.append(v)

    def _rank_key(v: dict) -> tuple[int, int, int, int]:
        fmt_lower = (v.get("format") or "").lower()
        if "unofficial" in fmt_lower:
            edition_tier = 2
        elif "promo" in fmt_lower:
            edition_tier = 1
        else:
            edition_tier = 0
        country_key = _COUNTRY_PRIORITY.get((v.get("country") or "").strip().lower(), 4)
        year_key = _parse_year(v.get("released"))
        return (edition_tier, country_key, year_key, int(v["id"]))

    candidates.sort(key=_rank_key)
    return candidates


def group_cards_by_master_format(
    cards: Iterable[MismatchCard],
) -> dict[tuple[int, str], list[MismatchCard]]:
    """Group mismatch cards by ``(master_id, wanted_format)`` to deduplicate API calls."""
    grouped: dict[tuple[int, str], list[MismatchCard]] = {}
    for card in cards:
        grouped.setdefault((card.master_id, card.wanted_format), []).append(card)
    return grouped


async def drain_master_format(service, master_id: int, wanted_format: str) -> FormatDrainOutcome:
    """Resolve one ``(master_id, wanted_format)`` pair via the Discogs API.

    Fetches ``get_master_versions(master_id, format_filter=wanted_format)``,
    ranks candidates, and probes up to ``_MAX_CANDIDATES_PER_MASTER`` via
    ``get_release`` (which both confirms a non-blank tracklist and warms the
    PG cache). Raises propagate to the caller for breaker handling.
    """
    versions = await service.get_master_versions(master_id, format_filter=wanted_format)
    if versions is None:
        return FormatDrainOutcome(master_id, wanted_format, None, None, STATUS_ERROR)

    ranked = pick_ranked_versions(versions, wanted_format)
    if not ranked:
        return FormatDrainOutcome(master_id, wanted_format, None, None, STATUS_NO_VERSION)

    last_id: int | None = None
    saw_trackless = False
    for candidate in ranked[:_MAX_CANDIDATES_PER_MASTER]:
        rid = int(candidate["id"])
        last_id = rid
        release = await service.get_release(rid)
        if release is None:
            return FormatDrainOutcome(master_id, wanted_format, rid, None, STATUS_ERROR)
        track_count = sum(
            1 for t in (release.tracklist or []) if (getattr(t, "title", "") or "").strip()
        )
        if track_count > 0:
            return FormatDrainOutcome(master_id, wanted_format, rid, track_count, STATUS_RESOLVED)
        saw_trackless = True

    if saw_trackless:
        return FormatDrainOutcome(master_id, wanted_format, last_id, 0, STATUS_TRACKLESS)
    return FormatDrainOutcome(master_id, wanted_format, None, None, STATUS_NO_VERSION)


def build_repin_rows(
    outcomes: dict[tuple[int, str], FormatDrainOutcome],
    grouped: dict[tuple[int, str], list[MismatchCard]],
) -> list[tuple[MismatchCard, int, int]]:
    """Expand resolved outcomes into ``(card, new_release_id, track_count)`` rows."""
    rows: list[tuple[MismatchCard, int, int]] = []
    for key, oc in sorted(outcomes.items()):
        if oc.status != STATUS_RESOLVED or oc.chosen_release_id is None:
            continue
        tc = oc.track_count or 0
        for card in grouped.get(key, []):
            if card.old_release_id != oc.chosen_release_id:
                rows.append((card, oc.chosen_release_id, tc))
    return rows


def write_repin_csv(path: Path, rows: list[tuple[MismatchCard, int, int]]) -> int:
    """Write resolved repins as an auditable CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(_CSV_HEADER)
        for card, new_rid, tc in rows:
            w.writerow(
                [
                    card.library_id,
                    card.old_release_id,
                    new_rid,
                    card.master_id,
                    card.library_format,
                    card.old_discogs_format,
                    card.wanted_format,
                    card.old_source,
                    tc,
                ]
            )
    return len(rows)


# ---------------------------------------------------------------------------
# Checkpoint I/O (JSONL, append-only, last-write-wins)
# ---------------------------------------------------------------------------


def load_checkpoint(path: Path) -> dict[tuple[int, str], FormatDrainOutcome]:
    """Read JSONL checkpoint into ``{(master_id, wanted_format): outcome}``."""
    out: dict[tuple[int, str], FormatDrainOutcome] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            oc = FormatDrainOutcome(
                master_id=int(d["master_id"]),
                wanted_format=str(d["wanted_format"]),
                chosen_release_id=d.get("chosen_release_id"),
                track_count=d.get("track_count"),
                status=str(d["status"]),
            )
        except (json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
            log.warning("skipping malformed checkpoint line (%s): %.80s", exc, line)
            continue
        out[(oc.master_id, oc.wanted_format)] = oc
    return out


def append_checkpoint(path: Path, outcome: FormatDrainOutcome) -> None:
    """Append one outcome as a JSON line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(asdict(outcome)) + "\n")


def _live_breaker_is_open() -> bool:
    from discogs.breaker import BreakerState
    from discogs.ratelimit import get_discogs_breaker

    return get_discogs_breaker().state is not BreakerState.CLOSED


def _pending_keys(
    grouped: dict[tuple[int, str], list[MismatchCard]],
    done: dict[tuple[int, str], FormatDrainOutcome],
) -> list[tuple[int, str]]:
    return [
        key
        for key in sorted(grouped)
        if (done.get(key) is None or done[key].status not in TERMINAL_STATUSES)
    ]


async def run_drain(
    service,
    grouped: dict[tuple[int, str], list[MismatchCard]],
    checkpoint_path: Path,
    *,
    concurrency: int = 2,
    limit: int | None = None,
    breaker_is_open: Callable[[], bool] | None = None,
    pause_seconds: float = _DEFAULT_PAUSE_SECONDS,
    max_breaker_pauses: int = DEFAULT_MAX_BREAKER_PAUSES,
) -> dict[tuple[int, str], FormatDrainOutcome]:
    """Drain all non-terminal ``(master_id, wanted_format)`` pairs with checkpointing."""
    if concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be >= 1 when set, got {limit}")
    if max_breaker_pauses < 1:
        raise ValueError(f"max_breaker_pauses must be >= 1, got {max_breaker_pauses}")
    if pause_seconds < 0:
        raise ValueError(f"pause_seconds must be >= 0, got {pause_seconds}")
    if breaker_is_open is None:
        breaker_is_open = _live_breaker_is_open

    done = load_checkpoint(checkpoint_path)
    pending = _pending_keys(grouped, done)
    todo = pending[:limit] if limit is not None else pending
    log.info(
        "format-repin drain: %d pairs total, %d already terminal, %d to process this run",
        len(grouped),
        len(grouped) - len(pending),
        len(todo),
    )
    if not todo:
        return done

    sem = asyncio.Semaphore(concurrency)
    write_lock = asyncio.Lock()
    pause_lock = asyncio.Lock()
    resume = asyncio.Event()
    resume.set()
    counts: dict[str, int] = {}
    ctrl = {"consecutive_pauses": 0, "aborted": False}

    async def pause_for_breaker() -> bool:
        if ctrl["aborted"]:
            return False
        drive = False
        async with pause_lock:
            if ctrl["aborted"]:
                return False
            if resume.is_set():
                ctrl["consecutive_pauses"] += 1
                if ctrl["consecutive_pauses"] > max_breaker_pauses:
                    ctrl["aborted"] = True
                    resume.set()
                    log.warning(
                        "Discogs breaker saturated after %d pauses — stopping cleanly; "
                        "remaining pairs stay non-terminal for the next run.",
                        max_breaker_pauses,
                    )
                    return False
                resume.clear()
                drive = True
                counts["_paused"] = counts.get("_paused", 0) + 1
                log.warning(
                    "Discogs breaker OPEN — pausing %.0fs (%d/%d)",
                    pause_seconds,
                    ctrl["consecutive_pauses"],
                    max_breaker_pauses,
                )
        if drive:
            try:
                await asyncio.sleep(pause_seconds)
            finally:
                resume.set()
        else:
            await resume.wait()
        return not ctrl["aborted"]

    async def worker(key: tuple[int, str]) -> None:
        master_id, wanted_format = key
        while True:
            await resume.wait()
            if ctrl["aborted"]:
                return
            shed = False
            async with sem:
                try:
                    outcome = await drain_master_format(service, master_id, wanted_format)
                except DiscogsBreakerOpenError:
                    shed = True
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "(%d, %s) raised (%s) — left for retry", master_id, wanted_format, exc
                    )
                    async with write_lock:
                        counts["_raised"] = counts.get("_raised", 0) + 1
                    return
            if not shed and outcome.status not in TERMINAL_STATUSES and breaker_is_open():
                shed = True
            if shed:
                if await pause_for_breaker():
                    continue
                return
            async with write_lock:
                ctrl["consecutive_pauses"] = 0
                append_checkpoint(checkpoint_path, outcome)
                done[key] = outcome
                counts[outcome.status] = counts.get(outcome.status, 0) + 1
                settled = sum(v for k, v in counts.items() if not k.startswith("_"))
                if settled % 25 == 0:
                    log.info("progress: %d/%d settled (%s)", settled, len(todo), dict(counts))
            return

    await asyncio.gather(*(worker(k) for k in todo))
    log.info("drain complete: %s", dict(counts))
    return done


# ---------------------------------------------------------------------------
# DB discovery & guarded apply
# ---------------------------------------------------------------------------


async def load_mismatched_cards(
    conn,
    library_db_path: Path,
    *,
    source_prefix: str = DEFAULT_SOURCE_PREFIX,
) -> list[MismatchCard]:
    """Find format-mismatched override rows in PG compared against ``library.db``."""
    with sqlite3.connect(f"file:{library_db_path}?mode=ro", uri=True) as sq:
        lib_fmt: dict[int, str] = {
            int(row[0]): (row[1] or "") for row in sq.execute("SELECT id, format FROM library")
        }

    rows = await conn.fetch(
        """
        SELECT o.library_id, o.discogs_release_id, o.source,
               r.format AS discogs_format, r.master_id
        FROM lml_cache.library_release_override o
        JOIN release r ON r.id = o.discogs_release_id
        WHERE r.master_id IS NOT NULL
          AND r.master_id > 0
          AND o.source LIKE $1
        """,
        f"{source_prefix}%",
    )

    out: list[MismatchCard] = []
    for r in rows:
        lf_raw = lib_fmt.get(r["library_id"], "")
        lf = lf_raw.lower()
        df_raw = r["discogs_format"] or ""
        df = df_raw.lower()
        want: str | None = None
        if "cd" in lf and "vinyl" in df:
            want = "CD"
        elif "vinyl" in lf and "cd" in df:
            want = "Vinyl"
        if want:
            out.append(
                MismatchCard(
                    library_id=int(r["library_id"]),
                    old_release_id=int(r["discogs_release_id"]),
                    master_id=int(r["master_id"]),
                    library_format=lf_raw,
                    old_discogs_format=df_raw,
                    wanted_format=want,
                    old_source=str(r["source"]),
                )
            )
    log.info("discovered %d format-mismatched cards (source prefix=%r)", len(out), source_prefix)
    return out


async def apply_repins(
    conn,
    rows: list[tuple[MismatchCard, int, int]],
    *,
    new_source: str = SOURCE_REPIN_API,
) -> int:
    """Apply guarded repin updates to ``lml_cache.library_release_override``."""
    updated = 0
    async with conn.transaction():
        for card, new_rid, _tc in rows:
            note = (
                f"format-repin-api: {card.library_format} in catalog; "
                f"replaced {card.old_discogs_format} {card.old_release_id} "
                f"(prev_source={card.old_source})"
            )
            res = await conn.execute(
                """
                UPDATE lml_cache.library_release_override
                SET discogs_release_id = $1,
                    source = $2,
                    note = $3,
                    updated_at = now()
                WHERE library_id = $4
                  AND discogs_release_id = $5
                  AND source = $6
                """,
                new_rid,
                new_source,
                note,
                card.library_id,
                card.old_release_id,
                card.old_source,
            )
            if res == "UPDATE 1":
                updated += 1
    log.info("applied %d/%d guarded repins (source=%s)", updated, len(rows), new_source)
    return updated


async def _run(args: argparse.Namespace) -> None:
    import os

    import asyncpg

    from config.settings import get_settings
    from discogs.cache_service import DiscogsCacheService
    from discogs.service import DiscogsService

    settings = get_settings()
    db_url = settings.database_url_discogs or os.environ.get("DATABASE_URL_DISCOGS")
    token = settings.discogs_token or os.environ.get("DISCOGS_TOKEN")
    if not db_url:
        raise SystemExit("DATABASE_URL_DISCOGS is required")
    if not token:
        raise SystemExit("DISCOGS_TOKEN is required")

    pool = await asyncpg.create_pool(db_url, min_size=2, max_size=max(2, args.concurrency))
    try:
        async with pool.acquire() as conn:
            cards = await load_mismatched_cards(
                conn, Path(args.library_db), source_prefix=args.source_prefix
            )
        grouped = group_cards_by_master_format(cards)
        cache_service = DiscogsCacheService(pool)
        service = DiscogsService(token=token, cache_service=cache_service)
        try:
            outcomes = await run_drain(
                service,
                grouped,
                Path(args.checkpoint),
                concurrency=args.concurrency,
                limit=args.limit,
                pause_seconds=args.pause_seconds,
                max_breaker_pauses=args.max_breaker_pauses,
            )
        finally:
            await service.close()

        repin_rows = build_repin_rows(outcomes, grouped)
        written = write_repin_csv(Path(args.out_csv), repin_rows)
        log.info("wrote %d resolved repin rows -> %s", written, args.out_csv)

        if args.execute and repin_rows:
            async with pool.acquire() as conn:
                await apply_repins(conn, repin_rows, new_source=args.source)
        elif not args.execute:
            log.info("dry-run complete (pass --execute to apply %d repins)", len(repin_rows))
    finally:
        await pool.close()


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--library-db", required=True, help="Path to library.db (read-only)")
    p.add_argument(
        "--checkpoint",
        default="format_repin_checkpoint.jsonl",
        help="Resumable JSONL checkpoint path",
    )
    p.add_argument(
        "--out-csv",
        default="format_repin_resolved.csv",
        help="Output CSV path for resolved repins",
    )
    p.add_argument(
        "--source-prefix",
        default=DEFAULT_SOURCE_PREFIX,
        help="Override source LIKE prefix to scan (default: %(default)s)",
    )
    p.add_argument(
        "--source",
        default=SOURCE_REPIN_API,
        help="New source tag when --execute is passed (default: %(default)s)",
    )
    p.add_argument("--concurrency", type=int, default=2, help="In-flight Discogs requests")
    p.add_argument("--limit", type=int, default=None, help="Max pairs to process this run")
    p.add_argument(
        "--pause-seconds",
        type=float,
        default=_DEFAULT_PAUSE_SECONDS,
        help="Cool-down seconds when Discogs saturation breaker opens",
    )
    p.add_argument(
        "--max-breaker-pauses",
        type=int,
        default=DEFAULT_MAX_BREAKER_PAUSES,
        help="Stop cleanly after this many consecutive breaker pauses",
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="Apply resolved repins to lml_cache.library_release_override (default: dry-run)",
    )
    return p


if __name__ == "__main__":
    asyncio.run(_run(_build_arg_parser().parse_args()))
