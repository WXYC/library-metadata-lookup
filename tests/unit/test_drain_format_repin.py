"""Unit tests for the resumable Discogs API format-repin drain (scripts/drain_format_repin.py).

Exercises the pure decision core (version picking, grouping, checkpoint I/O,
breaker-aware pause/resume, trackless fallback to next candidate, and guarded
seed-row expansion) with a fake DiscogsService — no DB, no network.
"""

from __future__ import annotations

import types

import pytest

from discogs.breaker import DiscogsBreakerOpenError
from scripts.drain_format_repin import (
    STATUS_ERROR,
    STATUS_NO_VERSION,
    STATUS_RESOLVED,
    STATUS_TRACKLESS,
    FormatDrainOutcome,
    MismatchCard,
    append_checkpoint,
    build_repin_rows,
    drain_master_format,
    group_cards_by_master_format,
    load_checkpoint,
    pick_ranked_versions,
    run_drain,
    write_repin_csv,
)


def _ver(
    release_id: int,
    *,
    major_formats: list[str] | None = None,
    fmt: str = "Album",
    country: str = "US",
    released: str = "1997",
    status: str = "Accepted",
) -> dict:
    return {
        "id": release_id,
        "major_formats": major_formats if major_formats is not None else ["CD"],
        "format": fmt,
        "country": country,
        "released": released,
        "status": status,
    }


def _release(n_tracks: int, *, blank: bool = False):
    title = "" if blank else "Track"
    return types.SimpleNamespace(
        tracklist=[
            types.SimpleNamespace(title=f"{title}{i}" if title else "") for i in range(n_tracks)
        ]
    )


class FakeService:
    """Duck-typed stand-in for DiscogsService.get_master_versions / get_release."""

    def __init__(self, versions=None, releases=None, raise_on=None):
        self.versions = versions or {}  # (master_id, format_filter) -> list[dict] | None
        self.releases = releases or {}  # release_id -> release | None
        self.raise_on = raise_on or set()  # master_ids that raise DiscogsBreakerOpenError
        self.version_calls: list[tuple[int, str | None]] = []
        self.release_calls: list[int] = []

    async def get_master_versions(self, master_id: int, *, format_filter: str | None = None):
        self.version_calls.append((master_id, format_filter))
        if master_id in self.raise_on:
            raise DiscogsBreakerOpenError("breaker open")
        return self.versions.get((master_id, format_filter))

    async def get_release(self, release_id: int):
        self.release_calls.append(release_id)
        return self.releases.get(release_id)


class TestPickRankedVersions:
    def test_prefers_us_non_promo_earliest_pressing(self):
        versions = [
            _ver(13240241, fmt="Album, Promo", country="UK", released="1997"),
            _ver(6347376, fmt="Album", country="Australia", released="1997"),
            _ver(520924, fmt="Album", country="US", released="1997"),
            _ver(999999, fmt="Album, Reissue", country="US", released="2015"),
        ]
        ranked = pick_ranked_versions(versions, "CD")
        assert [v["id"] for v in ranked] == [520924, 999999, 6347376, 13240241]

    def test_filters_out_wrong_format_and_deleted_and_invalid_ids(self):
        versions = [
            _ver(0, major_formats=["CD"]),
            {"id": True, "major_formats": ["CD"], "format": "Album", "country": "US"},
            _ver(100, major_formats=["Vinyl"], fmt="LP, Album"),
            _ver(200, major_formats=["CD"], status="Deleted"),
            _ver(300, major_formats=["CD"], fmt="Album", country="UK"),
        ]
        ranked = pick_ranked_versions(versions, "CD")
        assert [v["id"] for v in ranked] == [300]

    def test_deprioritizes_unofficial_and_promo(self):
        versions = [
            _ver(10, fmt="Album, Unofficial Release", country="US", released="1995"),
            _ver(20, fmt="Album, Promo", country="US", released="1995"),
            _ver(30, fmt="Album", country="UK", released="1998"),
        ]
        ranked = pick_ranked_versions(versions, "CD")
        assert [v["id"] for v in ranked] == [30, 20, 10]


class TestDrainMasterFormat:
    @pytest.mark.asyncio
    async def test_resolves_best_matching_version_with_tracks(self):
        svc = FakeService(
            versions={(27461, "CD"): [_ver(520924, country="US", released="1997")]},
            releases={520924: _release(16)},
        )
        oc = await drain_master_format(svc, 27461, "CD")
        assert oc == FormatDrainOutcome(27461, "CD", 520924, 16, STATUS_RESOLVED)

    @pytest.mark.asyncio
    async def test_falls_back_to_next_candidate_if_first_is_trackless(self):
        svc = FakeService(
            versions={
                (27461, "CD"): [
                    _ver(100, country="US", released="1997"),
                    _ver(200, country="UK", released="1997"),
                ]
            },
            releases={100: _release(3, blank=True), 200: _release(12)},
        )
        oc = await drain_master_format(svc, 27461, "CD")
        assert oc == FormatDrainOutcome(27461, "CD", 200, 12, STATUS_RESOLVED)
        assert svc.release_calls == [100, 200]

    @pytest.mark.asyncio
    async def test_no_matching_version_returns_no_version(self):
        svc = FakeService(versions={(27461, "CD"): []})
        oc = await drain_master_format(svc, 27461, "CD")
        assert oc == FormatDrainOutcome(27461, "CD", None, None, STATUS_NO_VERSION)
        assert svc.release_calls == []

    @pytest.mark.asyncio
    async def test_api_error_returns_non_terminal_error(self):
        svc = FakeService(versions={})  # get_master_versions -> None
        oc = await drain_master_format(svc, 27461, "CD")
        assert oc == FormatDrainOutcome(27461, "CD", None, None, STATUS_ERROR)

    @pytest.mark.asyncio
    async def test_all_candidates_trackless_returns_trackless(self):
        svc = FakeService(
            versions={(27461, "CD"): [_ver(100)]},
            releases={100: _release(0)},
        )
        oc = await drain_master_format(svc, 27461, "CD")
        assert oc == FormatDrainOutcome(27461, "CD", 100, 0, STATUS_TRACKLESS)


class TestCheckpointAndRunDrain:
    @pytest.mark.asyncio
    async def test_resumes_from_checkpoint_and_skips_terminal(self, tmp_path):
        cp = tmp_path / "cp.jsonl"
        append_checkpoint(cp, FormatDrainOutcome(100, "CD", 500, 10, STATUS_RESOLVED))
        # Malformed line must be ignored cleanly
        cp.write_text(cp.read_text() + "{bad json\n")

        cards = [
            MismatchCard(1, 10, 100, "cd", "Vinyl", "CD", "alex-l-2026-masters"),
            MismatchCard(2, 20, 200, "vinyl", "CD", "Vinyl", "alex-l-2026-masters"),
        ]
        grouped = group_cards_by_master_format(cards)
        svc = FakeService(
            versions={(200, "Vinyl"): [_ver(600, major_formats=["Vinyl"], fmt="LP, Album")]},
            releases={600: _release(8)},
        )
        outcomes = await run_drain(svc, grouped, cp, concurrency=2, pause_seconds=0)
        assert svc.version_calls == [(200, "Vinyl")]  # 100 already terminal
        assert outcomes[(100, "CD")].chosen_release_id == 500
        assert outcomes[(200, "Vinyl")].chosen_release_id == 600

        reloaded = load_checkpoint(cp)
        assert reloaded[(200, "Vinyl")].chosen_release_id == 600

        rows = build_repin_rows(outcomes, grouped)
        assert len(rows) == 2
        out_csv = tmp_path / "repins.csv"
        written = write_repin_csv(out_csv, rows)
        assert written == 2

    @pytest.mark.asyncio
    async def test_breaker_open_pauses_and_aborts_cleanly_without_marking_terminal(self, tmp_path):
        cp = tmp_path / "cp.jsonl"
        cards = [MismatchCard(1, 10, 100, "cd", "Vinyl", "CD", "alex-l-2026-masters")]
        grouped = group_cards_by_master_format(cards)
        svc = FakeService(raise_on={100})
        outcomes = await run_drain(
            svc,
            grouped,
            cp,
            concurrency=1,
            breaker_is_open=lambda: True,
            pause_seconds=0,
            max_breaker_pauses=2,
        )
        assert (100, "CD") not in outcomes
        assert load_checkpoint(cp) == {}
