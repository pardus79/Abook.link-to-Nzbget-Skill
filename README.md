# usenet-fetch

An AI agent skill and zero-dependency Python CLI for searching **abook.link**, unlocking releases, searching raw **Usenet** newsgroup headers via NNTP, generating `.nzb` files renamed as `[Author] - [Title (Year)] - [Series Position]`, and pushing them directly to **NZBGet** with verified unpack passwords.

## Features

- **abook.link v1 API integration**: Search by title, author, series, narrator, or board; inspect public metadata without spending unlocks; unlock releases in memory so search strings and passwords never appear in CLI arguments or logs.
- **Rolling 24h unlock quota tracking**: Tracks new API unlocks locally in `unlock_state.json`, automatically handles `429 rate_limited` (60 req/min), and cleanly catches `429 unlock_limit` (50 unlocks/24h default) with exact `Retry-After` timestamps and exit code `42`.
- **Direct NNTP header search**: Binary-searches article IDs by date range, scans `XOVER` headers, correctly parses trailing `yEnc (part/total)` segment numbers, and builds valid `.nzb` XML.
- **NZBGet JSON-RPC push + password verification**: Uses NZBGet's proper `PPParameters` key-value format (`[{"*Unpack:Password": "..."}]`), supports configurable categories, and verifies via `listgroups` that `*Unpack:Password` was attached (with an `editqueue` fallback).
- **Zero third-party dependencies**: Pure Python 3 standard library.

## Installation

### 1. Install the skill

Copy the `usenet-fetch/` directory into your agent's skills folder:

- **Global (Antigravity / Gemini)**: `~/.gemini/config/skills/usenet-fetch/`
- **Project-scoped**: `.agents/skills/usenet-fetch/`

### 2. Configure credentials & defaults

Copy `.env.example` to `.env` inside your installed `usenet-fetch/` folder (or export the variables in your shell environment):

```bash
cp .env.example ~/.gemini/config/skills/usenet-fetch/.env
```

Edit `.env` with your own values:

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `NNTP_HOST` | Yes (for Usenet search) | — | Your Usenet provider's NNTP hostname |
| `NNTP_PORT` | No | `563` | NNTP port (`563` for SSL, `119` for plaintext) |
| `NNTP_USE_SSL` | No | `true` | Enable TLS/SSL (`true`/`false`) |
| `NNTP_USER` | Usually | `""` | NNTP username |
| `NNTP_PASS` | Usually | `""` | NNTP password |
| `USENET_DEFAULT_GROUP` | No | `alt.binaries.mp3.abooks` | Default newsgroup when `--group` is omitted |
| `NZBGET_URL` | Yes (for push) | — | NZBGet JSON-RPC endpoint (e.g. `http://localhost:6789/jsonrpc`) |
| `NZBGET_USER` | If auth enabled | `""` | NZBGet ControlUsername |
| `NZBGET_PASS` | If auth enabled | `""` | NZBGet ControlPassword |
| `NZBGET_CATEGORY` | No | `Audiobooks` | Default NZBGet category (change to match your NZBGet setup, or leave empty for no category) |
| `ABOOK_URL` | No | `https://abook.link` | Base URL for abook.link |
| `ABOOK_API_KEY` | Yes (for `abook-*`) | — | Developer key with `catalogue:read` and `releases:unlock` scopes |
| `ABOOK_DAILY_UNLOCK_LIMIT` | No | `50` | Daily rolling 24h API unlock limit shown on your abook.link Security page |

> **Tip**: Setting `NZBGET_CATEGORY` in `.env` changes the default category for both `push` and `abook-fetch`. You can still override it per command with `--category "YourCategory"`.

## CLI Usage

Verify your `abook.link` API key and scopes:

```bash
python usenet-fetch/scripts/usenet_pipeline.py abook-capabilities
```

Search `abook.link`:

```bash
python usenet-fetch/scripts/usenet_pipeline.py abook-search --query "Project Hail Mary" --author "Andy Weir"
```

Inspect one release (read-only, does not spend an unlock):

```bash
python usenet-fetch/scripts/usenet_pipeline.py abook-info --id 12345
```

Unlock, search Usenet, rename (`[Author] - [Title (Year)] - [Series Position]`), and push to NZBGet in one step:

```bash
python usenet-fetch/scripts/usenet_pipeline.py abook-fetch --id 12345
# Override category or filename if needed:
python usenet-fetch/scripts/usenet_pipeline.py abook-fetch --id 12345 --category "Books" --name "Custom Name"
```

Check your tracked rolling 24-hour unlock quota:

```bash
python usenet-fetch/scripts/usenet_pipeline.py abook-quota
```

Direct raw Usenet header search & manual push:

```bash
python usenet-fetch/scripts/usenet_pipeline.py search --start 2024-01-01 --end 2024-01-03 --query "your-search-string" --literal
python usenet-fetch/scripts/usenet_pipeline.py push --indices all --name "Author - Title (2024)" --category "Books" --password "secret"
```

## Security Notes

- Never commit `.env` or `unlock_state.json`. Both are excluded in `.gitignore`.
- Prefer `abook-fetch` over `abook-unlock --show-secrets` + `push` so search strings and archive passwords stay in memory and never appear in shell history or logs.
