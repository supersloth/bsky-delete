# bsky-delete

A Python CLI tool to delete old Bluesky **posts** (preserving your pinned post), **reposts**, and **likes** older than a configurable retention period (default: **60 days**).

Each record type is its own independent subcommand and API workflow so posts, reposts, and likes are never mixed in a single call.

## Setup

1. Create a Bluesky **App Password** in the Bluesky app under **Settings → Privacy and Security → App Passwords** (do not use your main account password).
2. Copy `.env.example` to `.env` and fill in your credentials:
   ```bash
   cp .env.example .env
   ```
3. Install dependencies with [`uv`](https://docs.astral.sh/uv/):
   ```bash
   uv sync
   ```

## Usage

### Delete old posts (keeps your pinned post)

```bash
# Preview posts older than 60 days without deleting anything
uv run bsky-delete posts --dry-run

# Delete posts older than 60 days (asks for confirmation)
uv run bsky-delete posts

# Delete posts older than 30 days non-interactively, saving a JSONL backup first
uv run bsky-delete posts --days 30 --yes --backup-dir ./backups

# Protect additional specific post URIs besides your pinned post
uv run bsky-delete posts --days 60 --keep-uri at://did:plc:.../app.bsky.feed.post/...

# Test carefully by capping deletions to 1 record
uv run bsky-delete posts --limit 1
```

### Delete old reposts (separate call)

```bash
uv run bsky-delete reposts --dry-run
uv run bsky-delete reposts --days 60
uv run bsky-delete reposts --days 60 --yes --backup-dir ./backups
```

### Delete old likes (separate call)

```bash
uv run bsky-delete likes --dry-run
uv run bsky-delete likes --days 60
uv run bsky-delete likes --days 60 --yes --backup-dir ./backups
```

## Common Options

Available on all three subcommands (`posts`, `reposts`, `likes`):

| Option | Default | Description |
| --- | --- | --- |
| `--days N` | `60` | Delete records strictly older than `N` days (supports decimals, e.g. `0.5`). |
| `--dry-run` | off | Show what would be deleted without making any delete API calls. |
| `--yes` / `-y` | off | Skip interactive confirmation prompt (useful for cron/CI). |
| `--limit N` | none | Maximum number of records to delete in this run. |
| `--backup-dir PATH` | none | Write targeted records to a timestamped `.jsonl` file before deleting. |
| `--batch-size N` | `10` | Number of deletes per `applyWrites` call (1–10). |
| `--delay SECONDS` | `0.2` | Delay between delete batches to avoid IP rate limits. |
| `--handle HANDLE` | `BSKY_HANDLE` | Override Bluesky handle from environment. |
| `--app-password PW` | `BSKY_APP_PASSWORD` | Override Bluesky App Password from environment. |
| `--pds-url URL` | `BSKY_PDS_URL` / `https://bsky.social` | Override PDS URL. |
| `--env-file PATH` | `.env` | Path to `.env` file. |
| `--verbose` / `-v` | off | Print detailed record-level output. |

Additional option on `posts`:
- `--keep-uri URI` (repeatable): Protect extra post AT-URIs in addition to your pinned post.

## How It Works

- **Direct PDS enumeration:** Uses `com.atproto.repo.listRecords` to enumerate every record in `app.bsky.feed.post`, `app.bsky.feed.repost`, or `app.bsky.feed.like`.
- **Pinned post protection (`posts`):** Reads `app.bsky.actor.profile/self` directly from your PDS via `com.atproto.repo.getRecord` to find `pinned_post.uri` and excludes it from deletion.
- **Batched deletes & rate-limit handling:** Uses `com.atproto.repo.applyWrites` (up to 10 deletes per request, with automatic single-record fallback if a batch fails) and handles HTTP `429` (`RateLimitExceededError`) by sleeping until the rate-limit reset window.

## Development

```bash
uv run pytest
```
