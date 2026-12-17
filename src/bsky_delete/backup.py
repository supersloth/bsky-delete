"""Local JSONL backup export before deletion."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .client import RecordItem


def write_backup_jsonl(
    records: Iterable[RecordItem],
    *,
    backup_dir: Path | str,
    record_kind: str,
    timestamp: datetime | None = None,
) -> Path:
    """Write candidate records to a timestamped JSONL file and return its path."""
    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    ts = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc)
    filename = f"bsky_{record_kind}_{ts.strftime('%Y%m%dT%H%M%SZ')}.jsonl"
    output_path = target_dir / filename

    with output_path.open("w", encoding="utf-8") as fh:
        for record in records:
            payload = {
                "uri": record.uri,
                "cid": record.cid,
                "collection": record.collection,
                "rkey": record.rkey,
                "createdAt": record.created_at_raw,
                "summary": record.summary,
                "value": record.raw_value,
            }
            fh.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")

    return output_path
