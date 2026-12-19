<div align="center">

# SocReel

**Self-hosted social publishing workspace for Reels, Posts, Analytics, and local AI workflows.**

[![Python 3](https://img.shields.io/badge/Python-3.x%20stdlib-3776AB?logo=python&logoColor=white)](#requirements)
[![Database](https://img.shields.io/badge/Database-PostgreSQL%2016%20%7C%20SQLite-4169E1?logo=postgresql&logoColor=white)](#architecture)
[![Local AI](https://img.shields.io/badge/Local%20AI-Ollama%20%2B%20Whisper%20%2B%20OpenCV-16181D)](#local-ai--media-pipeline)
[![Tests](https://img.shields.io/badge/Tests-418%20unit%20%26%20integration-22C55E)](#testing)
[![License: MIT](https://img.shields.io/badge/License-MIT-F2A007.svg)](LICENSE)

[Features](#key-features) • [Screenshots](#product-tour) • [Screens](#screens--routes) • [Architecture](#architecture) • [Quick Start](#quick-start) • [Configuration](#configuration) • [Operations](#reliability-security--operations) • [Testing](#testing)

</div>

---

<p align="center">
  <img src="docs/screenshots/today.png" alt="SocReel Today Dashboard showing attention alerts, upcoming scheduled reel rail, and 30-day performance summary" width="100%" />
</p>

SocReel is a private, self-hosted command center for creators and small teams managing **Facebook Pages**, linked **Instagram Professional accounts**, and matching **YouTube channels**—with OAuth connections also supported for **LinkedIn** and **X**.

Running locally over HTTPS (`https://localhost:8000`, `Asia/Kolkata` time), SocReel turns raw video clips in a local folder into quality-checked, captioned, scheduled Reels and Shorts using local AI models (`Ollama`, `Whisper`, `OpenCV`/`YuNet`, and `ffmpeg`)—without handing your media, credentials, or analytics to a cloud SaaS.

For the exhaustive behavioral specification, see [SPEC.md](SPEC.md).

---

## Key Features

- **Reel-First Publishing Pipeline**: Import local clips via file picker or drag-and-drop, run automated QC (duplicate detection, single-face framing via YuNet, quiet-edge trimming, and `qwen3-vl:8b` vision review), mix background music, generate captions/hooks with `gemma4:12b` + Whisper transcription, and swipe through drafts one by one on **Review**.
- **Multi-Network Publishing**: Publish simultaneously to **Facebook** (Reels & feed posts), **Instagram** (Reels, Trial Reels, automatic Story cross-posting for eligible Reels, first-comment hashtags, and comment prompts), and matching **YouTube** channels (public videos/Shorts). Multiple Facebook logins and Pages stay strictly isolated.
- **Visual Calendar & Campaigns**: Switch between **Week, Month, Day, and List** views, filter by network or status (`All`, `Scheduled`, `Published`, `Failed`, `Drafts`), organize posts into color-coded campaigns, drag-and-drop to reschedule, and inspect posts in a desktop slide-over drawer.
- **Actionable Insights & Engagement**: Track 7/30/90-day KPIs, audience growth charts, rate snapshots, video length buckets, and a sortable **Reels performance table** (hook retention, saves per 1,000 views, and ratio vs. median views). Auto-reply to compliments in the commenter's language, like eligible comments, and hold questions/complaints with AI-assisted reply suggestions.
- **Reel Studio & Brand Memory**: Trim/order clips, generate & burn Whisper subtitles, brainstorm AI Reel ideas, repurpose posts across connected networks, export with versioned presets, and ground AI captions in your per-Page **Brand Voice** and **Brand Knowledge** library.
- **Production-Grade Self-Hosting**: Zero-dependency Python 3 stdlib HTTP/TLS server, **PostgreSQL 16** (with SQLite fallback), Fernet-encrypted OAuth tokens at rest (`enc:v1:`), content-addressed media object storage (local or S3-compatible), durable publish/retry queue, optional multi-user auth & RBAC workspaces, and automated daily backups and bugchecks.

---

## Product Tour

### Pipeline & Automated Reel Prep
Ingest raw footage from your reel folder or drag-and-drop uploads, prepare drafts in batch with configurable QC checks, and move clean reels into your schedule.

![SocReel Pipeline screen showing new clips in the folder, batch prepare options, and drafts ready for review](docs/screenshots/pipeline.png)

### Visual Calendar & Campaigns
Plan across Week, Month, Day, and List views with network and status filters, campaign labels, and drag-and-drop rescheduling.

![SocReel Calendar screen showing a 7-day week grid with published and queued posts, campaign badges, and network filters](docs/screenshots/calendar.png)

### Insights & Performance Analytics
Monitor 30-day KPIs with sparklines, 90-day audience growth trends, Reels retention tables, and comment engagement across Instagram, Facebook, and YouTube.

![SocReel Insights screen showing 30-day Instagram KPIs with sparklines and 90-day audience growth chart](docs/screenshots/insights.png)

### Multi-Network Composer & Live Previews
Compose with per-destination variants, live Feed / Square / Story previews, platform media validation, quick slot picks, and brand-aware AI caption generation.

![SocReel Create Post screen showing multi-network selection, caption composer, and live Instagram preview](docs/screenshots/compose.png)

---

## Screens & Routes

The desktop workspace uses a collapsible **left navigation rail** (`Today`, `Pipeline`, `Calendar`, `Insights`, `Create`, `Settings`), a top bar with global search, workspace/Page switchers, light/dark theme toggle, and notifications, plus a **mobile bottom navigation bar** (`Today`, `Pipeline`, `Review`, `Create`, `Calendar`, `Insights`).

| Section | Route | Purpose |
| :--- | :--- | :--- |
| **Today** | `/` | Daily home dashboard: marigold "needs attention" alerts (failed posts, QC-held reels, expiring logins, waiting comments, reach/skip-rate anomalies), next-10 scheduled reel rail, 30-day summary, and top reel |
| **Pipeline** | `/pipeline` | Three-rail reel workflow: raw clips (import/drag-and-drop), drafts waiting for review (`Ready` / `Fix`), and the scheduled queue |
| **Review** | `/review` | Focused one-at-a-time draft triage with Approve & Schedule, Skip, Edit caption, Change time, and mobile horizontal swipe gestures |
| **Calendar** | `/schedule` | Week, Month, Day, and List views with network/status filters, campaigns, drag-and-drop rescheduling, and desktop slide-over post drawer |
| **Insights** | `/insights` | 7/30/90-day KPIs, trend charts, Reels table (hook retention, saves/1k, median ratio), reply automation, waiting comments, and CSV export |
| **Create** | `/compose` | Multi-network composer with per-destination captions/hooks/media, live previews, quick time slots, publish-now/schedule/draft modes, and **Write with AI** |
| **Reel Studio** | `/studio` | Advanced video workshop: clip trimming/ordering (`/studio/clips`), Whisper subtitles (`/studio/subtitles`), AI ideas (`/studio/ideas`), repurposing (`/studio/repurpose`), export presets (`/studio/export`), and smart posting times |
| **Settings Hub** | `/settings` | Central hub for **Connections** (`/connections`), **Brand Voice** (`/settings/brand`), **Queue** (`/queue`), **Library** (`/library`), **Reports** (`/reports`), **Approvals** (`/approvals`), **Activity** (`/settings/activity`), **Workspace**, **Members**, **Plan**, and **Account** |
| **Global Search** | `/search` | Instant search across posts, media library assets, and connected Pages |

---

## Architecture

```mermaid
flowchart LR
    UI["Browser UI (Desktop Rail & Mobile Nav)<br/>HTML / CSS / Anek Fonts / Light & Dark Theme"]
    SRV["server.py (Python 3 stdlib HTTPS)<br/>Router · Durable Publish Queue · Background Jobs"]
    DB[("PostgreSQL 16 (Live)<br/>or SQLite WAL (Fallback)")]
    OBJ[("Media & Object Store<br/>media/ · thumbs/ · objects/ or S3")]
    KEY["Fernet Token Key<br/>~/.config/socreeel/token.key"]
    AI["Local AI & Media Stack<br/>Ollama (gemma4:12b, qwen3-vl:8b)<br/>Whisper · OpenCV/YuNet · ffmpeg"]
    API["Social APIs<br/>Meta Graph (FB + IG)<br/>YouTube Data & Analytics<br/>LinkedIn · X"]

    UI <-->|HTTPS :8000| SRV
    SRV <--> DB
    SRV <--> OBJ
    SRV -.->|Decrypt/Encrypt enc:v1:| KEY
    SRV <--> AI
    SRV <--> API
```

### Local AI & Media Pipeline
- **Captions, Covers & Replies**: Local [Ollama](http://127.0.0.1:11434) running `gemma4:12b` (single-flight chat queue prioritizing waiting comment replies ahead of batch preparation).
- **Vision QC Check**: `qwen3-vl:8b` (overridable via `SOCREEL_QC_MODEL`), paired with local OpenCV + YuNet face detection (`.vendor/` and `models/`) for single-face framing and `ffmpeg`/`ffprobe` for edge-silence trimming, cover extraction, and music mixing.
- **Speech Transcription**: Local Whisper `small` model for spoken-word context in captions and burned-in subtitles.

---

## Requirements

- **Python 3** (the HTTP server uses only the Python standard library; optional `pg8000` for PostgreSQL and local `.vendor/` OpenCV + `models/` YuNet for Reel QC)
- **TLS Certificate**: Self-signed cert and key at `certs/cert.pem` and `certs/key.pem` (required on startup)
- **Database**: **PostgreSQL 16** for production (e.g., Docker container `socreeel-postgres` on `127.0.0.1:5433` via `SOCREEL_DATABASE_URL`), or **SQLite** (`data.sqlite`, WAL mode) when `SOCREEL_DATABASE_URL` is unset
- **Token Encryption Key**: `~/.config/socreeel/token.key` (mode `0600`, stored outside the repo)
- **Media Tools**: `ffmpeg` and `ffprobe` on `PATH`
- **Local AI (optional for manual posting, required for AI workflows)**: Ollama at `http://127.0.0.1:11434` with `gemma4:12b` and `qwen3-vl:8b`, plus Whisper `small`

---

## Quick Start

### 1. Clone and create local TLS certificates

```bash
git clone https://github.com/dwivediprateek-code/SocReel.git
cd SocReel
mkdir -p certs
openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout certs/key.pem -out certs/cert.pem \
  -days 365 -subj "/CN=localhost"
```

### 2. Configure `.env`

Create a `.env` file in the repository root with your Meta app credentials (and any optional integrations):

```dotenv
# Required: Meta (Facebook Pages + Instagram Professional)
META_APP_ID=your_meta_app_id
META_APP_SECRET=your_meta_app_secret
META_REDIRECT_URI=https://localhost:8000/auth/meta/callback
META_GRAPH_VERSION=v21.0

# Optional: PostgreSQL 16 (omit to run on local SQLite data.sqlite)
# SOCREEL_DATABASE_URL=postgresql://user:pass@127.0.0.1:5433/socreeel

# Optional: Public HTTPS origin so Instagram can fetch local photos
# META_PUBLIC_BASE_URL=https://media.example.com

# Optional: Enable multi-user email/password authentication & workspaces
# SOCREEL_AUTH=1

# Optional: Additional social providers
# GOOGLE_CLIENT_ID=...
# GOOGLE_CLIENT_SECRET=...
# LINKEDIN_CLIENT_ID=...
# LINKEDIN_CLIENT_SECRET=...
# X_CLIENT_ID=...
# X_CLIENT_SECRET=...
```

### 3. Start SocReel

```bash
python3 server.py
```

The server listens on `0.0.0.0:8000` and prints:

```text
SocReel listening on https://localhost:8000
```

> **Note:** Run only **one** instance at a time—the publishing queue and job worker run in-process, so a second listener on port `8000` will contend for due deliveries.

### Running as a systemd user service

A user systemd unit (`personal-poster.service`) is supported for always-on local operation (`Restart=on-failure`, `MemoryMax=2G`, `TasksMax=512`, `TimeoutStopSec=120` so in-flight video uploads finish cleanly):

```bash
systemctl --user start personal-poster.service
systemctl --user status personal-poster.service
```

---

## Configuration

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `META_APP_ID`, `META_APP_SECRET` | Yes | — | Meta App credentials for Facebook & Instagram OAuth |
| `META_REDIRECT_URI` | Yes | `https://localhost:8000/auth/meta/callback` | OAuth callback URL registered in your Meta App |
| `META_GRAPH_VERSION` | Yes | — | Meta Graph API version (e.g. `v21.0`) |
| `META_PUBLIC_BASE_URL` | No | — | Public `https://` origin for Instagram photo fetches (`localhost` rejected) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | No | — | Enables YouTube channel connection, uploads, and YouTube Analytics (`GOOGLE_REDIRECT_URI` optional) |
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | No | — | Enables LinkedIn OAuth connection (`LINKEDIN_REDIRECT_URI` optional) |
| `X_CLIENT_ID`, `X_CLIENT_SECRET` | No | — | Enables X OAuth connection (`X_REDIRECT_URI` optional) |
| `SOCREEL_DATABASE_URL` | No | SQLite (`data.sqlite`) | PostgreSQL connection URL for live production storage |
| `SOCREEL_TOKEN_KEY_FILE` | No | `~/.config/socreeel/token.key` | Path to Fernet key used to encrypt/decrypt saved OAuth tokens |
| `SOCREEL_AUTH` | No | `0` (off) | Set to `1` to require email/password login, sessions, and workspace RBAC |
| `SOCREEL_VERIFY_LINK` | No | `1` (local) | Set to `0` to hide the local one-time verification link when using an external mailer |
| `SOCREEL_QC_MODEL` | No | `qwen3-vl:8b` | Ollama vision model used for Reel QC checks |
| `SOCREEL_OBJECT_DIR` / `SOCREEL_S3_*` | No | `objects/` | Local content-addressed object directory or S3-compatible bucket/endpoint/region/prefix |
| `POSTER_CATCH_UP_MINUTES` | No | `0` (off) | Marks posts missed by more than *N* minutes during downtime as failed instead of burst-publishing |

---

## Reliability, Security & Operations

### Publishing Queue & Retries
- **Transient failures** (timeouts, rate limits, 5xx) retry automatically with backoff: **1, 5, 15, 60, and 60 minutes** before marking `failed`.
- **Permanent failures** (invalid aspect ratio, missing permission) fail immediately without wasting retries—and never block other networks on the same post.
- **Ambiguous failures** after a request may have reached the platform enter an `uncertain` state and pause automatic retries until verified, preventing duplicate publishes.
- Published deliveries are **idempotent** and never re-sent; per-network Retry targets only the failed destination.

### Security & Authentication
- **Encrypted Tokens at Rest**: All OAuth tokens are encrypted with Fernet (`enc:v1:`) using a key stored outside the repository. Verify zero plaintext tokens anytime with `python3 encrypt_tokens.py --check`, and back up the key with `python3 key_backup.py export`.
- **Optional Multi-User Auth (`SOCREEL_AUTH=1`)**: `HttpOnly`, `Secure`, `SameSite=Lax` sessions, cross-origin POST refusal, password/email change session revocation, one-use verification & reset links, role-based access (`owner`, `admin`, `editor`, `analyst`, `viewer`), strict workspace isolation, content-sniffed uploads, CSP/HSTS/nosniff/frame headers, and full `audit_log`.

### Backups, Health & Daily Bugcheck
- **`/healthz` (and `/health`)**: Returns JSON with queue counts, DB check, backup kind/age, media/thumb sizes, and free disk (returns `503` if DB fails or latest backup is > 48h old).
- **Daily PostgreSQL Backup (`04:30 IST`)**: `socreeel-pgdump.timer` runs `backup_postgres.py` (`pg_dump -Fc`, verified with `pg_restore --list`, 14 local + 30 pCloud copies). See [POSTGRES-CUTOVER.md](POSTGRES-CUTOVER.md) for restore drills.
- **Daily Automated Bugcheck (`03:00 IST`)**: `socreeel-bugcheck.timer` runs `bugcheck.py` (full test suite, `/healthz`, queue, DB, backups, token encryption, disk, auto-restarts `personal-poster.service` if down) and logs to `logs/bugcheck/latest.md`.
- **Weekly Offsite Media Sync**: `socreeel-media-offsite.timer` copies media originals to pCloud every Sunday (2 weekly snapshots).

---

## Testing

Run the full unit and integration suite (418 test methods):

```bash
python3 test_mvp.py
```

The suite forces an isolated in-memory SQLite database even when `.env` points to PostgreSQL, uses fake Meta/Ollama handlers, and never touches live accounts or folders. A passing run prints `OK`.

PostgreSQL-specific verification tools are separate:

```bash
# Read-only check, safe against the live PostgreSQL database
python3 postgres_readcheck.py

# Write-capable smoke test (rehearsal database only; name must end in _rehearsal)
python3 postgres_smoke.py
```

---

## Project Layout

| Area | Key Files |
| :--- | :--- |
| **Core Application** | `server.py` (HTTP/TLS server, UI & workflows), `database.py` (SQLite + PostgreSQL pool), `auth.py` (sessions, users, RBAC), `jobs.py` (durable background jobs), `attempts.py` (publish attempt ledger), `approvals.py`, `capabilities.py`, `plans.py`, `presets.py` |
| **Security & Storage** | `crypto.py` (Fernet `enc:v1:`), `key_backup.py`, `encrypt_tokens.py`, `encrypt_sqlite_tokens.py`, `object_store.py` (local/S3 content-addressed store), `sync_media_objects.py` |
| **PostgreSQL & Ops** | `postgres_schema.sql`, `postgres_schema_compat.sql`, `migrate_to_postgres.py`, `backup_postgres.py`, `backup_verify.py`, `backup_media_offsite.py`, `bugcheck.py`, `qc_sweep.py`, `systemd/` |
| **Tests & Rehearsal** | `test_mvp.py` (418 tests), `postgres_readcheck.py`, `postgres_smoke.py`, `postgres_stage_server.py` |
| **Assets & Docs** | `fonts/` (self-hosted Anek Latin, Anek Devanagari, Inter), `docs/screenshots/`, [SPEC.md](SPEC.md), [POSTGRES-CUTOVER.md](POSTGRES-CUTOVER.md), [INF-005-TOKEN-ENCRYPTION.md](INF-005-TOKEN-ENCRYPTION.md), and feature architecture notes (`AI-*`, `CAL-*`, `CMP-*`, `INF-*`, `PUB-*`, `REEL-*`) |

### What Stays Local (`.gitignore`)
`.env`, `certs/` (`*.pem`), `data.sqlite*`, `media/`, `thumbs/`, `objects/`, `backups/`, `logs/`, `.vendor/`, `models/`, and `__pycache__/` are excluded from Git and never committed.

---

## License

MIT — see [LICENSE](LICENSE).
