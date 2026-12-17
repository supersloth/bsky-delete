"""Command-line interface for bsky-delete with separate posts, reposts, and likes subcommands."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Callable, Sequence

from .backup import write_backup_jsonl
from .client import BlueskyDeleter, DeleteResult
from .config import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_DELAY_SECONDS,
    DEFAULT_RETENTION_DAYS,
    MAX_BATCH_SIZE,
    load_credentials,
)


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _batch_size_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1 or parsed > MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_BATCH_SIZE}")
    return parsed


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--days",
        type=_non_negative_float,
        default=DEFAULT_RETENTION_DAYS,
        help=f"Delete records strictly older than this many days (default: {int(DEFAULT_RETENTION_DAYS)}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview records that would be deleted without making any delete calls.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt before deleting.",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Cap the maximum number of records deleted in this run.",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Directory where a timestamped JSONL backup of targeted records will be written before deletion.",
    )
    parser.add_argument(
        "--batch-size",
        type=_batch_size_int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Deletes per applyWrites request, 1-{MAX_BATCH_SIZE} (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--delay",
        type=_non_negative_float,
        default=DEFAULT_DELAY_SECONDS,
        help=f"Seconds to pause between delete batches (default: {DEFAULT_DELAY_SECONDS}).",
    )
    parser.add_argument(
        "--handle",
        default=None,
        help="Bluesky handle (overrides BSKY_HANDLE).",
    )
    parser.add_argument(
        "--app-password",
        default=None,
        help="Bluesky App Password (overrides BSKY_APP_PASSWORD).",
    )
    parser.add_argument(
        "--pds-url",
        default=None,
        help="Bluesky PDS base URL (overrides BSKY_PDS_URL; default: https://bsky.social).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to a .env file.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print detailed record-level logs.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser with separate subcommands for posts, reposts, and likes."""
    parser = argparse.ArgumentParser(
        prog="bsky-delete",
        description=(
            "Delete old Bluesky posts (preserving your pinned post), reposts, or likes. "
            "Each record type is invoked as its own subcommand."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        title="commands",
        metavar="{posts,reposts,likes}",
    )

    posts_parser = subparsers.add_parser(
        "posts",
        help="Delete posts older than --days while preserving your pinned post.",
    )
    _add_common_options(posts_parser)
    posts_parser.add_argument(
        "--keep-uri",
        action="append",
        default=[],
        help="Additional post AT-URI to preserve (repeatable).",
    )

    reposts_parser = subparsers.add_parser(
        "reposts",
        help="Delete reposts older than --days.",
    )
    _add_common_options(reposts_parser)

    likes_parser = subparsers.add_parser(
        "likes",
        help="Delete likes older than --days.",
    )
    _add_common_options(likes_parser)

    return parser


def _print_plan_summary(plan: DeleteResult, *, days: float, verbose: bool) -> None:
    fr = plan.filter_result
    print(f"Collection:        {plan.collection} ({plan.kind})")
    print(f"Retention window:  {days:g} day(s) (cutoff UTC: {fr.cutoff.isoformat()})")
    print(f"Total scanned:     {plan.total_scanned}")
    if plan.kind == "posts":
        print(f"Pinned post:       {plan.pinned_uri or 'none'}")
        print(f"Kept (protected):  {len(fr.kept_protected)}")
    print(f"Kept (recent):     {len(fr.kept_recent)}")
    if fr.skipped_invalid_date:
        print(f"Skipped (bad date): {len(fr.skipped_invalid_date)}")
    print(f"Eligible to delete: {len(fr.to_delete)}")
    if len(plan.targeted) < len(fr.to_delete):
        print(f"Targeted (--limit): {len(plan.targeted)}")

    if plan.targeted and (verbose or len(plan.targeted) <= 10):
        print("\nTargeted records:")
        for rec in plan.targeted:
            print(f"  - [{rec.created_at_raw}] {rec.uri} | {rec.summary}")
    elif plan.targeted:
        print("\nSample targeted records (first 5; pass --verbose to list all):")
        for rec in plan.targeted[:5]:
            print(f"  - [{rec.created_at_raw}] {rec.uri} | {rec.summary}")


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    deleter_factory: Callable[..., BlueskyDeleter] = BlueskyDeleter,
    input_fn: Callable[[str], str] = input,
) -> int:
    """Run the CLI and return an exit status code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    try:
        creds = load_credentials(
            handle=args.handle,
            app_password=args.app_password,
            pds_url=args.pds_url,
            env_file=args.env_file,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    deleter = deleter_factory(creds)
    did = deleter.login()
    print(f"Authenticated as {creds.handle} ({did})")

    if args.command == "posts":
        plan = deleter.plan_delete_posts(
            days=args.days,
            keep_uris=set(args.keep_uri),
            limit=args.limit,
        )
    elif args.command == "reposts":
        plan = deleter.plan_delete_reposts(
            days=args.days,
            limit=args.limit,
        )
    elif args.command == "likes":
        plan = deleter.plan_delete_likes(
            days=args.days,
            limit=args.limit,
        )
    else:  # pragma: no cover - guarded by argparse required subcommand
        parser.error(f"Unknown command: {args.command}")
        return 2

    _print_plan_summary(plan, days=args.days, verbose=args.verbose)

    if not plan.targeted:
        print(f"\nNo {args.command} matched deletion criteria. Nothing to do.")
        return 0

    if args.dry_run:
        print(f"\n[DRY RUN] Would delete {len(plan.targeted)} {args.command}. No changes made.")
        return 0

    if not args.yes:
        answer = input_fn(
            f"\nPermanently delete {len(plan.targeted)} {args.command}? [y/N]: "
        ).strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted. No records were deleted.")
            return 0

    if args.backup_dir is not None:
        backup_path = write_backup_jsonl(
            plan.targeted,
            backup_dir=args.backup_dir,
            record_kind=args.command,
        )
        print(f"Wrote backup of {len(plan.targeted)} {args.command} to {backup_path}")

    result = deleter.execute_plan(
        plan,
        batch_size=args.batch_size,
        delay_seconds=args.delay,
    )

    print(f"\nDeleted {len(result.deleted_uris)} {args.command}.")
    if result.failed_uris:
        print(f"Failed to delete {len(result.failed_uris)} {args.command}:", file=sys.stderr)
        for uri, err in result.failed_uris:
            print(f"  - {uri}: {err}", file=sys.stderr)
        return 1

    return 0


def main() -> None:
    """Console script entrypoint."""
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
