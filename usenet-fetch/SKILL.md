---
name: usenet-fetch
description: Search abook.link for audiobooks, unlock releases for search strings and passwords, search raw Usenet newsgroup headers, generate an NZB, rename it as "[Author] - [Title (Year)] - [Series Position]", and push it directly to NZBGet with a configurable category and verified unpack password. Use when the user asks to find/grab/download an audiobook title, search abook.link, search a Usenet newsgroup, or push a release to NZBGet.
---

# Usenet & abook.link Audiobook Pipeline

Use the bundled script `scripts/usenet_pipeline.py` (relative to this `SKILL.md` directory) to search `abook.link`, unlock releases, search raw Usenet headers, and push NZBs directly to NZBGet via JSON-RPC.

## Configuration & Defaults
All credentials, server endpoints, and defaults are loaded from environment variables or a `.env` file placed in this skill directory (see `.env.example` in the repository root):
- **Newsgroup (`--group`)**: Defaults to `USENET_DEFAULT_GROUP` (`alt.binaries.mp3.abooks` if unset) unless the user specifies otherwise.
- **NZBGet Category (`--category`)**: Defaults to `NZBGET_CATEGORY` (`Audiobooks` if unset; set `NZBGET_CATEGORY` in `.env` or pass `--category` to match your NZBGet setup).
- **NZB Naming Scheme**: `[Author] - [Title (Year)] - [Series Position]`
  - Example: `Author Name - Book Title (2024) - Series Name #3`
  - Standalone (no series): `[Author] - [Title (Year)]`
  - Automatically computed by `format_abook_name()` from `abook.link` metadata (and overrideable via `--name`).
- **Secrets handling**: Keep API keys, unlocked `searchString`, and archive passwords out of CLI arguments and logs. Prefer `abook-fetch`, which unlocks and passes the password strictly in memory.

---

## Workflow A: Search & Fetch by Audiobook Title (abook.link)

Use this workflow whenever the user asks for a book/audiobook by title, author, narrator, or series.

1. **Search the `abook.link` catalogue:**
   ```bash
   python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" abook-search --query "<title or keywords>" [--author "<author>"] [--series "<series>"] [--narrator "<narrator>"] [--limit 20]
   ```
   - Inspect the returned `items` (`id`, `subject`, `createdAt`, `board`, `book`, `suggested_name`).
   - Optionally call `abook-info --id <id>` to inspect narrator, format, duration, size, or description without spending an unlock.
   - **Unlock quota awareness**: Non-mod accounts have a daily API unlock limit (50 new unlocks per 24h by default; already-thanked posts don't count). If multiple editions/formats match (e.g. `m4b Rip` vs `mp3 Rip`, or different narrators/books), show the options to the user and ask which ID to unlock unless their preference is already clear. If there is a single unambiguous match, proceed directly.

2. **Unlock, Search Usenet, Rename, and Push to NZBGet:**
   ```bash
   python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" abook-fetch --id "<discussion_id>"
   ```
   This single command:
   - Fetches release metadata and formats the NZB name as `[Author] - [Title (Year)] - [Series Position]` (override with `--name` if needed).
   - Calls `POST /api/abook/v1/books/{id}/unlock` to thank the post and obtain `searchString` and `password` in memory.
   - Searches `USENET_DEFAULT_GROUP` around `createdAt` (±1 day first, automatically widening to `-5/+2` days if needed; override with `--start`/`--end` or `--group`).
   - Builds the NZB and pushes all matched files to NZBGet under `NZBGET_CATEGORY` (or `--category`) with `*Unpack:Password` attached and verified (`password_verified: true`).
   - Optional flags: `--dry-run` (unlock + Usenet search only, without pushing), `--save-local`, `--category`, `--group`, `--name`, `--start`, `--end`, `--pad-days`.

---

## Workflow B: Direct Raw Usenet Search & Push

Use this workflow when the user already provides a Usenet search string, approximate post date, and optional password.

1. **Extract parameters:**
   - `--group`: Defaults to `USENET_DEFAULT_GROUP` (`alt.binaries.mp3.abooks`).
   - `--start` / `--end`: Date range (`YYYY-MM-DD`). For a single target date, pad by ±1 day to account for timezone offsets unless exact bounds are specified.
   - `--query`: Regex pattern (or add `--literal` for exact substring matching).
   - Push parameters: `--name`, `--category` (defaults to `NZBGET_CATEGORY`), `--password`.

2. **Run Search Mode:**
   ```bash
   python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" search --group "<group>" --start "<YYYY-MM-DD>" --end "<YYYY-MM-DD>" --query "<query>"
   ```

3. **Review results and Run Push Mode:**
   ```bash
   python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" push --indices "<1,2,3|all>" --name "<nzb_name>" --category "<category>" --password "<password>"
   ```
   Add `--save-local` if the user also wants the `.nzb` file saved locally.

---

## Rate Limits & Batch Fetching
- **Daily API Unlock Limit**: **50 new API unlocks per rolling 24 hours** (default unless changed by an admin; your `abook.link` Security page shows the exact allowance, configurable via `ABOOK_DAILY_UNLOCK_LIMIT`).
  - Website thanks do **not** count toward the API limit, and moderators/admins have no limit.
  - Releases you have **already thanked** still unlock (`thanked: false`) even while at the limit.
- **General API Rate Limit**: **60 requests per minute** across all keys (`429 rate_limited`); `usenet_pipeline.py` automatically sleeps for `Retry-After` and retries once.
- **Tracking & Handling `429 unlock_limit` in Batches**:
  - Every new API unlock (`thanked: true`) is recorded locally in `unlock_state.json` (rolling 24h window). Run `abook-quota` before or during large multi-book batches to see estimated remaining unlocks and when the oldest slot expires.
  - If `abook-fetch` or `abook-unlock` hits `429 unlock_limit`, it records the exact `retryAtLocal` / `retryAtUtc` (from the `Retry-After` header) in `unlock_state.json`, outputs `"status": "unlock_limit_reached"`, and exits with code `42`.
  - **When grabbing multiple books and hitting the limit**: stop unlocking further new titles immediately, note the exact timestamp when the limit was hit, the `retry_at` time from `Retry-After`, and the remaining ungrabbed titles/discussion IDs so they can be retried once the window reopens.

---

## Utility Commands
- Check tracked rolling 24h unlock quota and cooldown status:
  ```bash
  python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" abook-quota
  ```
- Verify `abook.link` API key and scopes:
  ```bash
  python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" abook-capabilities
  ```
- Inspect one release without unlocking:
  ```bash
  python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" abook-info --id "<discussion_id>"
  ```
- Unlock only (without Usenet search):
  ```bash
  python -B "<SKILL_DIR>/scripts/usenet_pipeline.py" abook-unlock --id "<discussion_id>"
  ```
