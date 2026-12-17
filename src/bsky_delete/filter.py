"""Pure timestamp parsing and deletion eligibility filtering."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Protocol


class HasRecordFields(Protocol):
    """Minimal record shape required by the filter."""

    uri: str
    created_at_raw: str | None


@dataclass(frozen=True)
class FilterResult:
    """Categorized outcome of filtering a set of records."""

    to_delete: list[Any] = field(default_factory=list)
    kept_recent: list[Any] = field(default_factory=list)
    kept_protected: list[Any] = field(default_factory=list)
    skipped_invalid_date: list[Any] = field(default_factory=list)
    cutoff: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def parse_created_at(value: str | None) -> datetime | None:
    """Parse an ATProto ISO-8601 timestamp string into a UTC-aware datetime.

    Returns None when the value is missing or malformed so callers can safely skip
    the record rather than accidentally deleting it.
    """
    if not value or not isinstance(value, str):
        return None

    normalized = value.strip()
    if not normalized:
        return None

    # Python 3.11+ handles trailing 'Z' in fromisoformat, but normalizing supports 3.10+.
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def filter_records(
    records: Iterable[Any],
    *,
    days: float,
    protected_uris: set[str] | None = None,
    now: datetime | None = None,
) -> FilterResult:
    """Split records into deletion candidates and preserved records.

    A record is eligible for deletion iff:
    - Its URI is NOT in ``protected_uris`` (e.g., pinned post or keep-list), AND
    - Its parsed ``createdAt`` timestamp is strictly older than ``now - timedelta(days=days)``.
    """
    if days < 0:
        raise ValueError("days must be >= 0")

    current_time = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    cutoff = current_time - timedelta(days=days)
    protected = protected_uris or set()

    to_delete: list[Any] = []
    kept_recent: list[Any] = []
    kept_protected: list[Any] = []
    skipped_invalid_date: list[Any] = []

    for record in records:
        if record.uri in protected:
            kept_protected.append(record)
            continue

        created_at = parse_created_at(record.created_at_raw)
        if created_at is None:
            skipped_invalid_date.append(record)
            continue

        if created_at < cutoff:
            to_delete.append(record)
        else:
            kept_recent.append(record)

    return FilterResult(
        to_delete=to_delete,
        kept_recent=kept_recent,
        kept_protected=kept_protected,
        skipped_invalid_date=skipped_invalid_date,
        cutoff=cutoff,
    )
