"""Tests for timestamp parsing and record filtering."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from bsky_delete.filter import filter_records, parse_created_at


@dataclass
class DummyRecord:
    uri: str
    created_at_raw: str | None


def test_parse_created_at_variants() -> None:
    assert parse_created_at("2026-10-01T12:30:00Z") == datetime(
        2026, 10, 1, 12, 30, 0, tzinfo=timezone.utc
    )
    assert parse_created_at("2026-10-01T12:30:00.123456Z") == datetime(
        2026, 10, 1, 12, 30, 0, 123456, tzinfo=timezone.utc
    )
    assert parse_created_at("2026-10-01T05:30:00-07:00") == datetime(
        2026, 10, 1, 12, 30, 0, tzinfo=timezone.utc
    )
    assert parse_created_at("2026-10-01T12:30:00") == datetime(
        2026, 10, 1, 12, 30, 0, tzinfo=timezone.utc
    )
    assert parse_created_at(None) is None
    assert parse_created_at("") is None
    assert parse_created_at("not-a-timestamp") is None


def test_filter_records_respects_cutoff_pinned_and_bad_dates() -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    # 60 days before 2026-12-17T12:00:00Z is 2026-10-18T12:00:00Z
    records = [
        DummyRecord("at://did:plc:u/app.bsky.feed.post/old", "2026-10-18T11:59:59Z"),
        DummyRecord("at://did:plc:u/app.bsky.feed.post/exact", "2026-10-18T12:00:00Z"),
        DummyRecord("at://did:plc:u/app.bsky.feed.post/recent", "2026-12-01T00:00:00Z"),
        DummyRecord("at://did:plc:u/app.bsky.feed.post/pinned", "2024-01-01T00:00:00Z"),
        DummyRecord("at://did:plc:u/app.bsky.feed.post/bad", "invalid"),
        DummyRecord("at://did:plc:u/app.bsky.feed.post/none", None),
    ]

    result = filter_records(
        records,
        days=60,
        protected_uris={"at://did:plc:u/app.bsky.feed.post/pinned"},
        now=now,
    )

    assert [r.uri for r in result.to_delete] == ["at://did:plc:u/app.bsky.feed.post/old"]
    assert [r.uri for r in result.kept_recent] == [
        "at://did:plc:u/app.bsky.feed.post/exact",
        "at://did:plc:u/app.bsky.feed.post/recent",
    ]
    assert [r.uri for r in result.kept_protected] == ["at://did:plc:u/app.bsky.feed.post/pinned"]
    assert [r.uri for r in result.skipped_invalid_date] == [
        "at://did:plc:u/app.bsky.feed.post/bad",
        "at://did:plc:u/app.bsky.feed.post/none",
    ]


def test_filter_records_rejects_negative_days() -> None:
    with pytest.raises(ValueError, match="days must be >= 0"):
        filter_records([], days=-1)
