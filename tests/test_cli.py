"""Tests for CLI subcommands, dry-run safety, confirmation, and backups."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from bsky_delete.cli import run_cli
from bsky_delete.client import (
    DeleteResult,
    LIKE_COLLECTION,
    POST_COLLECTION,
    REPOST_COLLECTION,
    RecordItem,
)
from bsky_delete.filter import FilterResult


class StubDeleter:
    def __init__(self, creds) -> None:
        self.creds = creds
        self.plan_calls: list[tuple[str, dict]] = []
        self.executed: list[DeleteResult] = []

    def login(self) -> str:
        return "did:plc:testuser"

    def _make_plan(self, kind: str, collection: str, limit: int | None) -> DeleteResult:
        items = [
            RecordItem(
                uri=f"at://did:plc:testuser/{collection}/r1",
                cid="cid1",
                collection=collection,
                rkey="r1",
                created_at_raw="2025-01-01T00:00:00Z",
                summary="item 1",
                raw_value={"createdAt": "2025-01-01T00:00:00Z"},
            ),
            RecordItem(
                uri=f"at://did:plc:testuser/{collection}/r2",
                cid="cid2",
                collection=collection,
                rkey="r2",
                created_at_raw="2025-01-02T00:00:00Z",
                summary="item 2",
                raw_value={"createdAt": "2025-01-02T00:00:00Z"},
            ),
        ]
        targeted = items[:limit] if limit is not None else items
        fr = FilterResult(
            to_delete=items,
            kept_recent=[],
            kept_protected=[],
            skipped_invalid_date=[],
            cutoff=datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc),
        )
        return DeleteResult(
            kind=kind,
            collection=collection,
            total_scanned=len(items),
            pinned_uri=f"at://did:plc:testuser/{POST_COLLECTION}/pin" if kind == "posts" else None,
            filter_result=fr,
            targeted=targeted,
            dry_run=True,
        )

    def plan_delete_posts(self, *, days: float, keep_uris: set[str], limit: int | None) -> DeleteResult:
        self.plan_calls.append(("posts", {"days": days, "keep_uris": keep_uris, "limit": limit}))
        return self._make_plan("posts", POST_COLLECTION, limit)

    def plan_delete_reposts(self, *, days: float, limit: int | None) -> DeleteResult:
        self.plan_calls.append(("reposts", {"days": days, "limit": limit}))
        return self._make_plan("reposts", REPOST_COLLECTION, limit)

    def plan_delete_likes(self, *, days: float, limit: int | None) -> DeleteResult:
        self.plan_calls.append(("likes", {"days": days, "limit": limit}))
        return self._make_plan("likes", LIKE_COLLECTION, limit)

    def execute_plan(self, plan: DeleteResult, *, batch_size: int, delay_seconds: float) -> DeleteResult:
        self.executed.append(plan)
        return DeleteResult(
            kind=plan.kind,
            collection=plan.collection,
            total_scanned=plan.total_scanned,
            pinned_uri=plan.pinned_uri,
            filter_result=plan.filter_result,
            targeted=plan.targeted,
            deleted_uris=[r.uri for r in plan.targeted],
            failed_uris=[],
            dry_run=False,
        )


def test_posts_dry_run_never_executes() -> None:
    holders: list[StubDeleter] = []

    def factory(creds):
        d = StubDeleter(creds)
        holders.append(d)
        return d

    exit_code = run_cli(
        [
            "posts",
            "--days",
            "60",
            "--dry-run",
            "--keep-uri",
            "at://did:plc:testuser/app.bsky.feed.post/keepme",
            "--handle",
            "alice.bsky.social",
            "--app-password",
            "app-pw",
        ],
        deleter_factory=factory,
    )

    assert exit_code == 0
    assert holders[0].plan_calls == [
        (
            "posts",
            {
                "days": 60.0,
                "keep_uris": {"at://did:plc:testuser/app.bsky.feed.post/keepme"},
                "limit": None,
            },
        )
    ]
    assert holders[0].executed == []


def test_reposts_aborts_when_user_declines() -> None:
    holders: list[StubDeleter] = []

    def factory(creds):
        d = StubDeleter(creds)
        holders.append(d)
        return d

    exit_code = run_cli(
        [
            "reposts",
            "--days",
            "30",
            "--handle",
            "alice.bsky.social",
            "--app-password",
            "app-pw",
        ],
        deleter_factory=factory,
        input_fn=lambda _: "n",
    )

    assert exit_code == 0
    assert holders[0].plan_calls == [("reposts", {"days": 30.0, "limit": None})]
    assert holders[0].executed == []


def test_likes_executes_with_yes_limit_and_backup(tmp_path: Path) -> None:
    holders: list[StubDeleter] = []

    def factory(creds):
        d = StubDeleter(creds)
        holders.append(d)
        return d

    exit_code = run_cli(
        [
            "likes",
            "--days",
            "45",
            "--limit",
            "1",
            "--yes",
            "--backup-dir",
            str(tmp_path),
            "--handle",
            "alice.bsky.social",
            "--app-password",
            "app-pw",
        ],
        deleter_factory=factory,
    )

    assert exit_code == 0
    assert holders[0].plan_calls == [("likes", {"days": 45.0, "limit": 1})]
    assert len(holders[0].executed) == 1
    assert len(holders[0].executed[0].targeted) == 1

    backup_files = list(tmp_path.glob("bsky_likes_*.jsonl"))
    assert len(backup_files) == 1
    lines = backup_files[0].read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["collection"] == LIKE_COLLECTION
    assert payload["rkey"] == "r1"
