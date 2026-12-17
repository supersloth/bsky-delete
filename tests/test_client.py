"""Tests for BlueskyDeleter pagination, pinned lookup, batching, and rate-limit handling."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from atproto.exceptions import AtProtocolError, InvokeTimeoutError, RequestException

from bsky_delete.client import (
    BlueskyDeleter,
    LIKE_COLLECTION,
    POST_COLLECTION,
    REPOST_COLLECTION,
    RecordItem,
    extract_rkey,
)


class FakeRepo:
    def __init__(
        self,
        *,
        profile_record: Any = None,
        profile_error: Exception | None = None,
        pages_by_collection: dict[str, list[tuple[list[Any], str | None]]] | None = None,
    ) -> None:
        self.profile_record = profile_record
        self.profile_error = profile_error
        self.pages_by_collection = pages_by_collection or {}
        self.list_calls: list[dict[str, Any]] = []
        self.apply_writes_calls: list[Any] = []
        self.delete_record_calls: list[dict[str, Any]] = []
        self.apply_writes_side_effects: list[Exception | None] = []
        self.delete_record_side_effects: list[Exception | None] = []

    def get_record(self, params: dict[str, Any]) -> Any:
        if self.profile_error is not None:
            raise self.profile_error
        return self.profile_record

    def list_records(self, params: dict[str, Any]) -> Any:
        self.list_calls.append(dict(params))
        collection = params["collection"]
        pages = self.pages_by_collection.get(collection, [])
        cursor = params.get("cursor")
        page_index = 0 if cursor is None else int(cursor)
        records, next_cursor = pages[page_index]
        return SimpleNamespace(records=records, cursor=next_cursor)

    def apply_writes(self, data: Any) -> Any:
        self.apply_writes_calls.append(data)
        if self.apply_writes_side_effects:
            effect = self.apply_writes_side_effects.pop(0)
            if effect is not None:
                raise effect
        return SimpleNamespace(commit=None)

    def delete_record(self, params: dict[str, Any]) -> Any:
        self.delete_record_calls.append(dict(params))
        if self.delete_record_side_effects:
            effect = self.delete_record_side_effects.pop(0)
            if effect is not None:
                raise effect
        return SimpleNamespace(commit=None)


def make_fake_client(repo: FakeRepo, profile_fallback: Any = None) -> Any:
    return SimpleNamespace(
        com=SimpleNamespace(atproto=SimpleNamespace(repo=repo)),
        get_profile=lambda did: profile_fallback,
    )


def make_raw_record(collection: str, rkey: str, created_at: str, **extra: Any) -> Any:
    value = {"createdAt": created_at, **extra}
    return SimpleNamespace(
        uri=f"at://did:plc:alice/{collection}/{rkey}",
        cid=f"cid-{rkey}",
        value=value,
    )


def test_extract_rkey() -> None:
    assert extract_rkey("at://did:plc:alice/app.bsky.feed.post/3kabc") == "3kabc"
    with pytest.raises(ValueError):
        extract_rkey("https://bsky.app/profile/alice")


def test_plan_delete_posts_paginates_and_protects_pinned() -> None:
    pinned_uri = f"at://did:plc:alice/{POST_COLLECTION}/pinned1"
    repo = FakeRepo(
        profile_record=SimpleNamespace(
            value=SimpleNamespace(pinned_post=SimpleNamespace(uri=pinned_uri, cid="cid-pinned1"))
        ),
        pages_by_collection={
            POST_COLLECTION: [
                (
                    [
                        make_raw_record(POST_COLLECTION, "pinned1", "2024-01-01T00:00:00Z", text="Pinned"),
                        make_raw_record(POST_COLLECTION, "old1", "2026-01-01T00:00:00Z", text="Old 1"),
                    ],
                    "1",
                ),
                (
                    [
                        make_raw_record(POST_COLLECTION, "old2", "2026-02-01T00:00:00Z", text="Old 2"),
                        make_raw_record(POST_COLLECTION, "new1", "2026-12-10T00:00:00Z", text="New 1"),
                    ],
                    None,
                ),
            ]
        },
    )
    deleter = BlueskyDeleter(client=make_fake_client(repo), did="did:plc:alice")

    plan = deleter.plan_delete_posts(
        days=60,
        now=datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc),
    )

    assert plan.kind == "posts"
    assert plan.collection == POST_COLLECTION
    assert plan.total_scanned == 4
    assert plan.pinned_uri == pinned_uri
    assert [r.rkey for r in plan.targeted] == ["old1", "old2"]
    assert len(repo.list_calls) == 2


def test_plan_delete_reposts_and_likes_are_independent() -> None:
    repo = FakeRepo(
        profile_error=AssertionError("profile should not be queried for reposts or likes"),
        pages_by_collection={
            REPOST_COLLECTION: [
                (
                    [
                        make_raw_record(
                            REPOST_COLLECTION,
                            "rp1",
                            "2026-05-01T00:00:00Z",
                            subject={"uri": "at://did:plc:bob/app.bsky.feed.post/1"},
                        ),
                        make_raw_record(
                            REPOST_COLLECTION,
                            "rp2",
                            "2026-12-15T00:00:00Z",
                            subject={"uri": "at://did:plc:bob/app.bsky.feed.post/2"},
                        ),
                    ],
                    None,
                )
            ],
            LIKE_COLLECTION: [
                (
                    [
                        make_raw_record(
                            LIKE_COLLECTION,
                            "lk1",
                            "2026-04-01T00:00:00Z",
                            subject={"uri": "at://did:plc:carol/app.bsky.feed.post/9"},
                        ),
                    ],
                    None,
                )
            ],
        },
    )
    deleter = BlueskyDeleter(client=make_fake_client(repo), did="did:plc:alice")
    now = datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc)

    repost_plan = deleter.plan_delete_reposts(days=60, now=now)
    like_plan = deleter.plan_delete_likes(days=60, now=now)

    assert repost_plan.collection == REPOST_COLLECTION
    assert [r.rkey for r in repost_plan.targeted] == ["rp1"]
    assert repost_plan.pinned_uri is None

    assert like_plan.collection == LIKE_COLLECTION
    assert [r.rkey for r in like_plan.targeted] == ["lk1"]
    assert like_plan.pinned_uri is None


def test_delete_records_chunks_batches_and_handles_429_retry() -> None:
    repo = FakeRepo()
    sleeps: list[float] = []

    rate_limit_exc = RequestException(
        SimpleNamespace(status_code=429, headers={"retry-after": "7"})
    )
    repo.apply_writes_side_effects = [rate_limit_exc, None, None]

    deleter = BlueskyDeleter(
        client=make_fake_client(repo),
        did="did:plc:alice",
        sleep_fn=sleeps.append,
    )

    records = [
        RecordItem(
            uri=f"at://did:plc:alice/{POST_COLLECTION}/r{i}",
            cid=f"cid-{i}",
            collection=POST_COLLECTION,
            rkey=f"r{i}",
            created_at_raw="2025-01-01T00:00:00Z",
            summary=f"post {i}",
            raw_value={},
        )
        for i in range(12)
    ]

    deleted, failed = deleter.delete_records(records, batch_size=10, delay_seconds=0.1)

    assert len(deleted) == 12
    assert failed == []
    # 1st batch failed with 429 then retried (2 calls) + 2nd batch (1 call) = 3 calls
    assert len(repo.apply_writes_calls) == 3
    assert len(repo.apply_writes_calls[0].writes) == 10
    assert len(repo.apply_writes_calls[2].writes) == 2
    # Slept 7s for 429 retry + 0.1s inter-batch delay
    assert sleeps == [7.0, 0.1]


def test_delete_records_falls_back_to_single_delete_on_batch_error() -> None:
    repo = FakeRepo()
    repo.apply_writes_side_effects = [AtProtocolError("batch rejected")]
    repo.delete_record_side_effects = [None, AtProtocolError("record locked")]

    deleter = BlueskyDeleter(
        client=make_fake_client(repo),
        did="did:plc:alice",
        sleep_fn=lambda _: None,
    )

    records = [
        RecordItem(
            uri=f"at://did:plc:alice/{LIKE_COLLECTION}/lk{i}",
            cid=f"cid-{i}",
            collection=LIKE_COLLECTION,
            rkey=f"lk{i}",
            created_at_raw="2025-01-01T00:00:00Z",
            summary="",
            raw_value={},
        )
        for i in range(2)
    ]

    deleted, failed = deleter.delete_records(records, batch_size=10, delay_seconds=0.0)

    assert deleted == [f"at://did:plc:alice/{LIKE_COLLECTION}/lk0"]
    assert len(failed) == 1
    assert failed[0][0] == f"at://did:plc:alice/{LIKE_COLLECTION}/lk1"
    assert len(repo.delete_record_calls) == 2


def test_transient_timeout_retries_with_backoff() -> None:
    repo = FakeRepo()
    sleeps: list[float] = []
    repo.apply_writes_side_effects = [InvokeTimeoutError(), None]

    deleter = BlueskyDeleter(
        client=make_fake_client(repo),
        did="did:plc:alice",
        sleep_fn=sleeps.append,
    )
    records = [
        RecordItem(
            uri=f"at://did:plc:alice/{LIKE_COLLECTION}/lk0",
            cid="cid-0",
            collection=LIKE_COLLECTION,
            rkey="lk0",
            created_at_raw="2025-01-01T00:00:00Z",
            summary="",
            raw_value={},
        )
    ]

    deleted, failed = deleter.delete_records(records, batch_size=10, delay_seconds=0.0)
    assert deleted == [f"at://did:plc:alice/{LIKE_COLLECTION}/lk0"]
    assert failed == []
    assert sleeps == [2.0]
