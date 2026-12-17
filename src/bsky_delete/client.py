"""ATProto client wrapper for listing and deleting posts, reposts, and likes."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

import httpx
import truststore
from atproto import Client, models
from atproto.exceptions import AtProtocolError, InvokeTimeoutError, NetworkError, RequestException

from .config import Credentials, DEFAULT_BATCH_SIZE, DEFAULT_DELAY_SECONDS, MAX_BATCH_SIZE
from .filter import FilterResult, filter_records

logger = logging.getLogger(__name__)

POST_COLLECTION = "app.bsky.feed.post"
REPOST_COLLECTION = "app.bsky.feed.repost"
LIKE_COLLECTION = "app.bsky.feed.like"
PROFILE_COLLECTION = "app.bsky.actor.profile"

COLLECTIONS: dict[str, str] = {
    "posts": POST_COLLECTION,
    "reposts": REPOST_COLLECTION,
    "likes": LIKE_COLLECTION,
}


@dataclass(frozen=True)
class RecordItem:
    """Normalized representation of an ATProto repository record."""

    uri: str
    cid: str
    collection: str
    rkey: str
    created_at_raw: str | None
    summary: str
    raw_value: Any


@dataclass(frozen=True)
class DeleteResult:
    """Outcome summary for a single collection prune operation."""

    kind: str
    collection: str
    total_scanned: int
    pinned_uri: str | None
    filter_result: FilterResult
    targeted: list[RecordItem]
    deleted_uris: list[str] = field(default_factory=list)
    failed_uris: list[tuple[str, str]] = field(default_factory=list)
    dry_run: bool = False


def extract_rkey(uri: str) -> str:
    """Extract the record key (rkey) from an AT-URI (at://<repo>/<collection>/<rkey>)."""
    parts = uri.split("/")
    if len(parts) < 5 or parts[0] != "at:":
        raise ValueError(f"Invalid AT-URI: {uri!r}")
    return parts[-1]


def _serialize_value(value: Any) -> Any:
    """Convert an ATProto model or dict value into a JSON-serializable structure."""
    if value is None or isinstance(value, (dict, list, str, int, float, bool)):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json", by_alias=True, exclude_none=True)
        except TypeError:
            return model_dump()
    return str(value)


def _get_field(obj: Any, *names: str) -> Any:
    """Retrieve the first matching attribute or dict key from an object."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return None
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _summarize_record(collection: str, value: Any) -> str:
    """Produce a concise one-line human-readable preview for a record."""
    if collection == POST_COLLECTION:
        text = _get_field(value, "text") or ""
        single_line = " ".join(str(text).split())
        if len(single_line) > 80:
            return single_line[:77] + "..."
        return single_line or "<empty post>"

    if collection in (REPOST_COLLECTION, LIKE_COLLECTION):
        subject = _get_field(value, "subject")
        subject_uri = _get_field(subject, "uri")
        return f"subject={subject_uri}" if subject_uri else "<no subject>"

    return ""


def _is_rate_limit_error(exc: Exception) -> bool:
    """Return True when an atproto exception represents an HTTP 429 rate limit."""
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 429:
        return True
    return exc.__class__.__name__ == "RateLimitExceededError"


def _rate_limit_wait_seconds(exc: Exception, default_wait: float = 60.0) -> float:
    """Extract wait duration in seconds from a 429 error's reset headers or attributes."""
    now_ts = datetime.now(timezone.utc).timestamp()

    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, (int, float)):
        return max(float(retry_after), 5.0)

    reset_at = getattr(exc, "reset_at", None)
    if isinstance(reset_at, datetime):
        return max(reset_at.astimezone(timezone.utc).timestamp() - now_ts + 1.0, 5.0)
    if isinstance(reset_at, (int, float)):
        return max(float(reset_at) - now_ts + 1.0, 5.0)

    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    # Normalize header keys to lowercase for reliable lookup.
    lower_headers = {str(k).lower(): v for k, v in headers.items()}

    if "retry-after" in lower_headers:
        try:
            return max(float(lower_headers["retry-after"]), 5.0)
        except ValueError:
            pass

    if "ratelimit-reset" in lower_headers:
        try:
            reset_ts = float(lower_headers["ratelimit-reset"])
            return max(reset_ts - now_ts + 1.0, 5.0)
        except ValueError:
            pass

    return default_wait


def _is_transient_error(exc: Exception) -> bool:
    """Return True when an exception is a transient timeout, network, or 5xx error."""
    if isinstance(exc, (InvokeTimeoutError, NetworkError)):
        return True
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return isinstance(status, int) and status >= 500


class BlueskyDeleter:
    """Client wrapper exposing independent list/delete operations for posts, reposts, and likes."""

    def __init__(
        self,
        credentials: Credentials | None = None,
        *,
        client: Any | None = None,
        did: str | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._credentials = credentials
        self._client = client
        self._did = did
        self._sleep = sleep_fn
        self._timeout_seconds = timeout_seconds

    @property
    def client(self) -> Any:
        if self._client is None:
            raise RuntimeError("Client is not connected. Call login() first.")
        return self._client

    @property
    def did(self) -> str:
        if self._did is None:
            raise RuntimeError("DID is not available. Call login() first.")
        return self._did

    def login(self) -> str:
        """Authenticate with the PDS and return the authenticated account DID."""
        if self._client is not None and self._did is not None:
            return self._did

        if self._credentials is None:
            raise RuntimeError("Credentials are required to log in.")

        if not os.getenv("SSL_CERT_FILE"):
            truststore.inject_into_ssl()

        client = Client(base_url=self._credentials.pds_url)
        http_client = getattr(getattr(client, "request", None), "_client", None)
        if http_client is not None:
            http_client.timeout = httpx.Timeout(self._timeout_seconds)

        profile = self._call_with_rate_limit(
            lambda: client.login(self._credentials.handle, self._credentials.app_password)
        )
        self._client = client
        self._did = getattr(profile, "did", None) or getattr(client.me, "did", None)
        if not self._did:
            raise RuntimeError("Login succeeded but no DID was returned by the PDS.")
        return self._did

    def _call_with_rate_limit(self, fn: Callable[[], Any], max_retries: int = 5) -> Any:
        """Execute an API call, retrying on HTTP 429 rate limits and transient network/timeout errors."""
        for attempt in range(max_retries + 1):
            try:
                return fn()
            except (RequestException, AtProtocolError) as exc:
                if attempt < max_retries and _is_rate_limit_error(exc):
                    wait = _rate_limit_wait_seconds(exc)
                    logger.warning(
                        "Rate limit reached (attempt %d/%d). Sleeping %.1fs before retry...",
                        attempt + 1,
                        max_retries,
                        wait,
                    )
                    self._sleep(wait)
                    continue
                if attempt < max_retries and _is_transient_error(exc):
                    wait = min(2.0 ** (attempt + 1), 30.0)
                    logger.warning(
                        "Transient request error %s (attempt %d/%d). Retrying in %.1fs...",
                        exc.__class__.__name__,
                        attempt + 1,
                        max_retries,
                        wait,
                    )
                    self._sleep(wait)
                    continue
                raise

    def get_pinned_post_uri(self) -> str | None:
        """Fetch the authenticated user's pinned post AT-URI directly from the PDS."""
        try:
            record = self._call_with_rate_limit(
                lambda: self.client.com.atproto.repo.get_record(
                    {
                        "repo": self.did,
                        "collection": PROFILE_COLLECTION,
                        "rkey": "self",
                    }
                )
            )
            value = getattr(record, "value", None)
            pinned = _get_field(value, "pinned_post", "pinnedPost")
            uri = _get_field(pinned, "uri")
            if uri:
                return str(uri)
            return None
        except AtProtocolError as exc:
            logger.debug("Direct profile get_record failed (%s); falling back to get_profile.", exc)

        try:
            profile = self._call_with_rate_limit(lambda: self.client.get_profile(self.did))
            pinned = _get_field(profile, "pinned_post", "pinnedPost")
            uri = _get_field(pinned, "uri")
            return str(uri) if uri else None
        except AtProtocolError as exc:
            logger.warning("Could not fetch profile to check pinned post: %s", exc)
            return None

    def list_collection_records(self, collection: str, page_size: int = 100) -> list[RecordItem]:
        """Paginate through every record in a single repository collection."""
        items: list[RecordItem] = []
        cursor: str | None = None

        while True:
            params: dict[str, Any] = {
                "repo": self.did,
                "collection": collection,
                "limit": page_size,
            }
            if cursor is not None:
                params["cursor"] = cursor

            response = self._call_with_rate_limit(
                lambda p=params: self.client.com.atproto.repo.list_records(p)
            )
            records = getattr(response, "records", None) or []

            for rec in records:
                uri = str(rec.uri)
                cid = str(getattr(rec, "cid", ""))
                value = getattr(rec, "value", None)
                created_at_raw = _get_field(value, "created_at", "createdAt")
                items.append(
                    RecordItem(
                        uri=uri,
                        cid=cid,
                        collection=collection,
                        rkey=extract_rkey(uri),
                        created_at_raw=str(created_at_raw) if created_at_raw is not None else None,
                        summary=_summarize_record(collection, value),
                        raw_value=_serialize_value(value),
                    )
                )

            next_cursor = getattr(response, "cursor", None)
            if not next_cursor or next_cursor == cursor or not records:
                break
            cursor = str(next_cursor)

        return items

    def list_posts(self) -> list[RecordItem]:
        """List all app.bsky.feed.post records."""
        return self.list_collection_records(POST_COLLECTION)

    def list_reposts(self) -> list[RecordItem]:
        """List all app.bsky.feed.repost records."""
        return self.list_collection_records(REPOST_COLLECTION)

    def list_likes(self) -> list[RecordItem]:
        """List all app.bsky.feed.like records."""
        return self.list_collection_records(LIKE_COLLECTION)

    def delete_records(
        self,
        records: Sequence[RecordItem],
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        delay_seconds: float = DEFAULT_DELAY_SECONDS,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """Delete a list of records using applyWrites batches with single-record fallback."""
        if batch_size < 1 or batch_size > MAX_BATCH_SIZE:
            raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")

        deleted: list[str] = []
        failed: list[tuple[str, str]] = []

        total_batches = (len(records) + batch_size - 1) // batch_size
        for batch_index in range(total_batches):
            chunk = records[batch_index * batch_size : (batch_index + 1) * batch_size]
            writes = [
                models.ComAtprotoRepoApplyWrites.Delete(
                    collection=item.collection,
                    rkey=item.rkey,
                )
                for item in chunk
            ]
            data = models.ComAtprotoRepoApplyWrites.Data(repo=self.did, writes=writes)

            try:
                self._call_with_rate_limit(
                    lambda d=data: self.client.com.atproto.repo.apply_writes(d)
                )
                deleted.extend(item.uri for item in chunk)
            except AtProtocolError as batch_exc:
                logger.warning(
                    "Batch delete failed (%s); retrying %d record(s) individually.",
                    batch_exc,
                    len(chunk),
                )
                for item in chunk:
                    try:
                        self._call_with_rate_limit(
                            lambda rec=item: self.client.com.atproto.repo.delete_record(
                                {
                                    "repo": self.did,
                                    "collection": rec.collection,
                                    "rkey": rec.rkey,
                                }
                            )
                        )
                        deleted.append(item.uri)
                    except AtProtocolError as single_exc:
                        failed.append((item.uri, str(single_exc)))

            if delay_seconds > 0 and batch_index + 1 < total_batches:
                self._sleep(delay_seconds)

        return deleted, failed

    def _plan_collection_delete(
        self,
        *,
        kind: str,
        days: float,
        protect_pinned: bool,
        keep_uris: set[str] | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> DeleteResult:
        collection = COLLECTIONS[kind]
        pinned_uri = self.get_pinned_post_uri() if protect_pinned else None

        protected: set[str] = set(keep_uris or set())
        if pinned_uri:
            protected.add(pinned_uri)

        all_records = self.list_collection_records(collection)
        filtered = filter_records(
            all_records,
            days=days,
            protected_uris=protected,
            now=now,
        )

        targeted = list(filtered.to_delete)
        if limit is not None:
            targeted = targeted[:limit]

        return DeleteResult(
            kind=kind,
            collection=collection,
            total_scanned=len(all_records),
            pinned_uri=pinned_uri,
            filter_result=filtered,
            targeted=targeted,
            dry_run=True,
        )

    def plan_delete_posts(
        self,
        *,
        days: float = 60.0,
        keep_uris: set[str] | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> DeleteResult:
        """Identify posts older than ``days`` that are neither pinned nor in ``keep_uris``."""
        return self._plan_collection_delete(
            kind="posts",
            days=days,
            protect_pinned=True,
            keep_uris=keep_uris,
            limit=limit,
            now=now,
        )

    def plan_delete_reposts(
        self,
        *,
        days: float = 60.0,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> DeleteResult:
        """Identify reposts older than ``days``."""
        return self._plan_collection_delete(
            kind="reposts",
            days=days,
            protect_pinned=False,
            limit=limit,
            now=now,
        )

    def plan_delete_likes(
        self,
        *,
        days: float = 60.0,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> DeleteResult:
        """Identify likes older than ``days``."""
        return self._plan_collection_delete(
            kind="likes",
            days=days,
            protect_pinned=False,
            limit=limit,
            now=now,
        )

    def execute_plan(
        self,
        plan: DeleteResult,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        delay_seconds: float = DEFAULT_DELAY_SECONDS,
    ) -> DeleteResult:
        """Execute a previously planned deletion and return the completed DeleteResult."""
        deleted, failed = self.delete_records(
            plan.targeted,
            batch_size=batch_size,
            delay_seconds=delay_seconds,
        )
        return DeleteResult(
            kind=plan.kind,
            collection=plan.collection,
            total_scanned=plan.total_scanned,
            pinned_uri=plan.pinned_uri,
            filter_result=plan.filter_result,
            targeted=plan.targeted,
            deleted_uris=deleted,
            failed_uris=failed,
            dry_run=False,
        )
