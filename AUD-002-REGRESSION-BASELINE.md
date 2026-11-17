# AUD-002 — Regression Baseline and Test Inventory

**Ticket:** AUD-002 — Regression baseline and test inventory  
**Status:** In Review (documentation only)  
**Date:** 2026-11-15 13:14 IST / 07:44 UTC  
**Repository:** `/home/prateekdwivedi/personal-poster`  
**Scope:** inspect and safely run the existing tests; record exact commands/results and untested critical paths.  
**Code/schema changes:** none. This ticket adds this document only.

> **Post-PUB-002a update (2026-11-15):** the current suite is **343 tests** after FND-001a added six migration tests, AUTH-001 through AUTH-004 added twenty auth tests, WKS-001 through WKS-003 added ten workspace tests, INF-005 added six security tests, INF-002 added six job tests, PUB-002b added five attempt tests, PUB-001 added two queue tests, DASH-002 added one attention test, REEL-001 added three media-library tests, PUB-004 added three capability tests, REEL-002 added two bulk-import tests, INF-006 added three backup tests, CAL-002 added one drawer test, COL-003 added two activity tests, DASH-001 added one overview test, CMP-004 added one media-limit test, PUB-003 added one per-destination cancel test, INF-005 encryption added five token-encryption tests, CMP-002 added seven variant tests, COL-001 added five approval tests, CMP-003 added one preview test, CAL-001 added one day/list view test, CMP-001 added two publish-mode tests, CAL-003 added two campaign tests, UI-002 added one navigation test, the analytics range selector added one test, UI-001 added two design-system tests, INF-002 published-job coverage added two tests, INF-003 added two object-store tests, the Reel Studio hub added two tests, Page/account isolation added three tests, REEL-010 added three preset tests, REEL-005 added three clip tests, REEL-006 added three subtitle tests, REEL-004 added three idea tests, AI-001/002 added one brand-profile test, publish priority added one job test, RPT-001 added one report test, AI-004 added one composer-generation test, and AI-009 added two smart-time tests. The 214-test result in section 3 is the original AUD-002 baseline. The mixed `failed`/`retrying` and `failed`/`queued` cases are now covered.

---

## 1. Baseline environment

| Item | Value |
|---|---|
| Git commit | `725143b988b03bb5cdd3807fef0392d75d9346da` |
| Working tree | Dirty before and after this run (pre-existing changes) |
| Pre-existing modified files | `server.py`, `test_mvp.py`, `README.md`, `SPEC.md`, `.gitignore` |
| Pre-existing untracked files | `DESIGN-REVIEW.md`, `design-preview.html`, `fonts/` |
| Python | `Python 3.14.4` |
| FFmpeg | `ffmpeg version 8.0.1-3ubuntu2` |
| Test file | `test_mvp.py`, 9,170 lines at baseline, 28 test classes, 214 methods at baseline (216 now) |
| Runtime under test | `personal-poster.service` was active during this run |
| Live platform calls | None. The suite uses in-memory and temporary SQLite databases and fake HTTP handlers. |
| Live Ollama calls | None. `LocalModelTests` injects fake askers. |
| Live media/model calls | No live Meta/Google/OAuth/comment calls. FFmpeg is invoked for local test fixtures. |

The suite is designed to be safe while the service is running: `memory_db()` (`test_mvp.py:23`) and `isolated_app()` (`test_mvp.py:92`) use in-memory or temporary databases. For release evidence, run it while the service is idle so a long local ffmpeg test cannot compete with a publish.

---

## 2. Canonical commands

Run from the repository root:

```bash
cd /home/prateekdwivedi/personal-poster
python3 test_mvp.py
```

Focused class:

```bash
python3 -m unittest -v test_mvp.QueueTests
python3 -m unittest -v test_mvp.ReliabilityTests
python3 -m unittest -v test_mvp.FacebookLoginTests
python3 -m unittest -v test_mvp.PrepareTests
python3 -m unittest -v test_mvp.BackupAndHealthTests
```

Single method:

```bash
python3 -m unittest -v test_mvp.ComposeTests.test_text_post_is_facebook_only
```

The single-method command was verified during this baseline: `Ran 1 test ... OK`.

---

## 3. Exact baseline result

Command:

```bash
/usr/bin/time -f 'ELAPSED=%es' python3 test_mvp.py
```

Result:

```text
Ran 214 tests in 7.558s

OK
ELAPSED=7.71s
```

Exit code: `0`.

Full log: `/tmp/opencode/AUD-002-test-baseline.log` (local audit artifact; not committed).

### Expected noise

The passing run prints messages that are not failures:

- `ResourceWarning: unclosed database` from mocked SQLite connections in tests.
- `music: ffmpeg is not available` and `prepare: down` from tests that intentionally simulate missing tools/models.
- FFmpeg moov-atom / invalid-data warnings from deliberately malformed test fixtures.

There were 130 `ResourceWarning` lines in the baseline log. They do not fail the suite, but they should be cleaned up in a later test-hygiene ticket.

### What “OK” does not prove

A green baseline means the existing assertions pass. It does **not** prove:

- live Meta, Google/YouTube, LinkedIn, or X behavior;
- current OAuth credentials/scopes;
- live Ollama output quality or latency;
- crash consistency during a real network publish;
- tenant isolation or authorization (there is no such code);
- that untested paths are correct.

The audit’s publishing retry defect (mixed permanent failure + transient sibling) was **not covered** by the original 214-test baseline. It is now covered by the PUB-002a regression tests. See section 5.

---

## 4. Test inventory

| Class | Tests | Main coverage |
|---|---:|---|
| `ComposeTests` | 11 | Compose validation, India time, multipart, previews, publish now, AI generation |
| `CampaignTests` | 2 | Campaign create/assign/filter/delete and workspace isolation |
| `DesignSystemTests` | 2 | Theme cookie/toggle and reusable design tokens |
| `AnalyticsCacheTests` | 2 | Analytics cache freshness/retry |
| `QueueTests` | 10 | Claim, cancel, retry, edit, crash-recovery basics |
| `PlannerTests` | 8 | Draft behavior, slots, hashtags, folder allowlist |
| `MusicTests` | 17 | Music folder, volume, rotation, mixing, song choice |
| `ThumbTests` | 8 | Thumbnail validation/caching, local stills, escaping |
| `PageTests` | 3 | Page rendering/escaping, preview script scope |
| `PublishShapeTests` | 12 | Facebook/Instagram request shapes, container reuse, comment prompt |
| `TokenTests` | 4 | Meta token expiry and renewal timing |
| `SettingsTests` | 8 | Slots, folders, volumes, hashtags, media reuse |
| `WeekFillTests` | 10 | Batch fill, progress, duplicates, cover behavior |
| `PrepareTests` | 18 | Prepare, QC, cut rules, caption retention, progress |
| `QueueBatchTests` | 6 | Draft queueing, delete, cover offset, batch limits, day/list views |
| `FeatureCoverageTests` | 17 | Analytics, compose, login, routes, rendering, replies |
| `CommentThanksTests` | 9 | Automatic replies/likes, refusals, holds, model-down behavior |
| `AccountTests` | 1 | Two Pages keep separate settings/queues (Page-level, not tenant) |
| `LocalModelTests` | 15 | Reply/caption/QC prompts, fallbacks, model-gate ordering |
| `UpdatesTests` | 6 | `/updates` version stability/read-only behavior |
| `ProgressTests` | 4 | Progress ratio, trail, phase names, read-only endpoint |
| `TrialReelTests` | 1 | Trial/comment-prompt marks |
| `StoryTests` | 1 | Instagram Story alongside a Reel |
| `DragRescheduleTests` | 1 | Day-level drag keeps the clock |
| `FacebookLoginTests` | 12 | Meta OAuth, Page choice, token isolation, refresh, menu |
| `ConnectionPageTests` | 10 | Connections, external logins, YouTube upload, channel matching |
| `ReliabilityTests` | 11 | Retry/backoff, budget, permanent failure, per-network retry, failed/retrying and failed/queued siblings |
| `FileServingTests` | 8 | Whole-file/range/ETag/HEAD/cache behavior |
| `BackupAndHealthTests` | 5 | SQLite backup, retention, restore, health |
| `MigrationTests` | 6 | Schema version, idempotent migration, existing-DB adoption, media backfill, newer-schema refusal |
| `AuthTests` | 20 | Password hashes, registration, verification, password reset, account settings, session revocation, deletion requests, logout, expiry, CSRF origin, throttling |
| `WorkspaceTests` | 11 | Ownership, roles, switching, isolation, activity, role-aware navigation |
| `SecurityTests` | 6 | Security headers, browser upload content checks, env auth flags, origin matching |
| `CryptoTokenTests` | 5 | Ciphertext storage, transparent reads, migration, pending payloads, key backup |
| `VariantTests` | 7 | Per-network caption/media overlays, publishing, composer, validation, duplicate/delete |
| `ApprovalTests` | 6 | Submit, approver role, changes, edit invalidation, workspace isolation, publish-now guard |
| `JobTests` | 6 | Deduplication, single claim, leases, recovery, retry limits, analytics handler |
| `PublishJobTests` | 3 | Durable publish tick, dedupe, priority |
| `ObjectStoreTests` | 2 | Content-addressed store and media fallback |
| `StudioTests` | 2 | Reel Studio hub and connect-first state |
| `AccountScopeTests` | 3 | Queue/library/calendar/campaign/approval Page isolation and switching |
| `PresetTests` | 3 | Preset versions, vertical export, missing-video error |
| `ClipTests` | 3 | Add/order/remove/validate clips and render a new vertical file |
| `SubtitleTests` | 3 | SRT round-trip, save/burn, Studio editor |
| `IdeaTests` | 3 | Media-bound suggestions, apply, Studio panel |
| `BrandTests` | 1 | Per-Page profile and prompt injection |
| `ReportTests` | 1 | Report totals, growth, top posts, CSV |
| `SmartTimeTests` | 2 | Sample threshold, ranked buckets, composer time prefill |
| `AttemptTests` | 5 | Published/uncertain/crash-window attempts and manual retry |
| `QueueDashboardTests` | 6 | Queue, retry, filters, attention, overview, cancel, analytics range |
| `LibraryTests` | 5 | Media listing/tags/delete, upload validation, duplicate skipping, batch isolation, metadata |
| `CapabilityTests` | 4 | Registry rules, composer guidance, publisher blocking, media limits |
| `BackupTests` | 3 | Database backup, media snapshot, and verification failures |
| `DragRescheduleTests` | 2 | Day move and the unscheduled drawer |
| `CatchUpTests` | 2 | Missed-post policy |

Total: **54 classes, 343 tests** (214 at the original AUD-002 baseline).

---

## 5. Critical-path coverage matrix

Legend: **Covered** = direct assertion; **Partial** = indirect or one branch; **Not covered** = no test; **Absent** = no implementation to test.

### 5.1 Publishing

| Path | Status | Evidence / gap |
|---|---|---|
| Due claim, future left alone | Covered | `QueueTests.test_claim_publishes_due_once_and_leaves_future` |
| Per-destination partial success | Covered | `QueueTests.test_one_network_failing_still_tries_the_other` |
| Successful destination not repeated | Covered | `QueueTests.test_publish_skips_a_network_that_already_went_out` |
| Crash recovery from `publishing` | Covered | `QueueTests.test_a_post_left_publishing_is_tried_again` |
| Transient retry/backoff | Covered | `ReliabilityTests.test_a_transient_failure_is_retried_with_backoff` |
| Retry budget | Covered | `ReliabilityTests.test_the_retry_budget_eventually_gives_up` |
| Permanent failure not retried | Covered | `ReliabilityTests.test_a_permanent_failure_is_not_retried` |
| Retry only the failed network | Covered | `ReliabilityTests.test_an_automatic_retry_repeats_only_the_network_that_fell_over` |
| Manual per-network retry | Covered | `ReliabilityTests.test_retry_can_name_one_network_and_keeps_the_other` |
| Inactive Page left queued | Covered | `ReliabilityTests.test_inactive_accounts_are_left_in_the_queue` |
| Instagram container reuse | Covered | `PublishShapeTests.test_instagram_reel_does_not_reupload_when_finished`; processing-blip tests |
| Facebook Reel resume | Partial | Request-shape test; no crash-between-start-and-finish test |
| YouTube stored-file upload | Partial | `ConnectionPageTests.test_a_youtube_video_uploads_when_it_is_due`; fake HTTP only |
| Instagram Story publish/skip | Partial | `StoryTests.test_instagram_story_goes_out_with_a_reel`; no Story retry/duplicate test |
| Mixed permanent failure + transient sibling | Covered | `ReliabilityTests.test_a_failed_network_does_not_block_a_retrying_network` (added by PUB-002a) |
| Failed sibling + queued delivery | Covered | `ReliabilityTests.test_a_failed_network_does_not_hide_a_queued_network` (added by PUB-002a) |
| Crash after remote success, before DB write | Covered | `AttemptTests` covers remote-started blocking and published-attempt recovery; the delivery attempt ledger is `delivery_attempt`. |
| **Orphan post with missing Page** | **Not covered** | Code requeues forever; no test |
| **Two workers / concurrent duplicate claim** | **Not covered** | Single-process design only |
| Token expiry / permission loss during publish | Partial | Refresh tests; no publish-time permission-loss integration test |

### 5.2 OAuth and connections

| Path | Status | Evidence / gap |
|---|---|---|
| Meta state match | Covered | `FacebookLoginTests.test_login_start_and_callback_stay_on_this_computer` |
| Page choice saves only selected Pages | Covered | `FacebookLoginTests.test_page_choice_saves_only_the_selected_page` |
| Token isolation between logins | Covered | `test_one_returned_page_does_not_spread_its_token`, `test_a_second_login_does_not_overwrite_the_first_token` |
| Token refresh/backoff | Covered | `TokenTests`; `FacebookLoginTests.test_the_same_facebook_login_refreshes_only_its_pages`, `test_renewal_updates_only_that_login` |
| YouTube/LinkedIn/X login | Covered | `ConnectionPageTests.test_youtube_linkedin_and_x_open_their_own_login`, `test_linkedin_and_x_logins_save_one_account` |
| YouTube channel choice/save | Covered | `ConnectionPageTests.test_youtube_login_saves_channels_and_leaves_meta_alone` |
| **OAuth state expiry/replay** | **Not covered** | Cookie `Max-Age` exists; no replay/expiry test |
| **PKCE** | Partial | X implements PKCE; no dedicated PKCE test |
| **OAuth callback code logging** | **Not covered** | `log_message` logs request lines; no assertion |
| **Concurrent pending login** | **Not covered** | `pending_login` is a global singleton |

### 5.3 Media and Reel

| Path | Status | Evidence / gap |
|---|---|---|
| Folder allowlist / symlink escape | Covered | `PlannerTests`, `MusicTests`, `PrepareTests` |
| Reel draft copy / music mix | Covered | `MusicTests`, `WeekFillTests` |
| Prepare captions/QC/cuts | Covered | `PrepareTests` (fake model) |
| Duplicate/face/quiet/caption checks | Covered | `PrepareTests`, `WeekFillTests` |
| Media/thumbnail route + traversal | Covered | `FeatureCoverageTests.test_media_route_serves_a_saved_file_and_rejects_traversal`; `FileServingTests` |
| Range/ETag/HEAD/cache | Covered | `FileServingTests` |
| **Media ownership/authorization on read** | **Not covered / absent** | `/media` and `/thumbs` do not check `media_file.account_id` |
| **Upload magic-byte/content validation** | **Not covered** | `save_upload` checks extension and size only |
| **100 MB memory/concurrency behavior** | **Not covered** | Body is read into memory; no load test |
| **Media/thumbnail backup and restore** | **Not covered** | Backup tests cover SQLite only |
| **Live ffmpeg/Whisper quality** | **Not covered** | Local fixtures only |
| **Reel timeline/clip selection/subtitles/export** | **Absent** | No implementation |

### 5.4 Backups and health

| Path | Status | Evidence / gap |
|---|---|---|
| SQLite online backup, mode 600 | Covered | `BackupAndHealthTests.test_a_backup_is_private_and_restorable` |
| Daily/weekly retention | Covered | `test_seven_daily_backups_are_kept`, `test_a_sunday_backup_keeps_one_weekly_copy` |
| Health queue/database/backup warning | Covered | `test_health_reports_the_queue_and_warns_without_a_backup` |
| Restore into a clean environment with media | Covered | PostgreSQL restore drill plus weekly media copy; `POSTGRES-CUTOVER.md` |
| Backup encryption / key rotation | Covered | `CryptoTokenTests`; provider tokens use `enc:v1:`; key rotation overlap documented in `INF-005-TOKEN-ENCRYPTION.md` |
| Media/object-storage backup | Partial | Weekly pCloud media snapshots and local hard-link snapshots; no S3/object storage |

### 5.5 Security, tenancy, and migrations

| Path | Status | Evidence / gap |
|---|---|---|
| Page-level settings/queue separation | Partial | `AccountTests.test_two_accounts_keep_separate_pages_settings_and_queues` |
| Application auth | Partial / behind `SOCREEL_AUTH` | `AuthTests` and `WorkspaceTests` cover registration, verification, password hashes, password reset, account settings, workspaces, roles, switching, cross-workspace refusals, session revocation, deletion requests, rotation, logout, expiry. Auth is off by default to preserve the current local install. |
| Tenant isolation | Covered for core paths | `WorkspaceTests` covers scoped accounts/posts, compose/edit, queue/delete, post actions, and media. Thumbnail ownership still needs a mapping. |
| CSRF | Partial | Same-origin `Origin`/`Referer` check for POSTs plus `SameSite=Lax`; no per-form token. |
| Security headers/CSP/HSTS | Covered | `SecurityTests` checks headers; `Handler.send_response` adds them to every response. |
| Rate limiting | Partial | In-process login/registration throttle; no general endpoint limiter. |
| Upload content checks | Covered | Browser uploads are checked by JPEG/PNG/WebP/MP4/MOV/M4V signature. |
| Audit events | Partial | `audit_log` records login, account, workspace, member, connection, post, and publish actions; coverage is not exhaustive. |
| **Upload validation / path traversal (write path)** | Partial | Path checks covered; content validation not |

| Versioned migration baseline | Covered | `MigrationTests` covers the current version (10), idempotent rerun, existing-schema adoption, media backfill, newer-schema refusal, and `connect_db`; a read-only live-DB copy was migrated manually with counts checked |
| PostgreSQL schema/export | Covered (INF-001 stage 1) | `postgres_schema.sql` + `migrate_to_postgres.py` loaded into PostgreSQL 16 and passed count/FK/workspace/delivery verification. Runtime cutover is still absent. |

### 5.6 Analytics, comments, UI

| Path | Status | Evidence / gap |
|---|---|---|
| Analytics fetch/math/tiles/comments | Covered (fake Graph) | `WeekFillTests`, `FeatureCoverageTests`, `AnalyticsCacheTests` |
| Auto replies/likes/refusals/holds | Covered (fake model/Graph) | `CommentThanksTests`, `LocalModelTests` |
| Live Meta/YouTube analytics | **Not covered** | Fake payloads only |
| Unified inbox/approval | **Absent** | No code |
| Page escaping/poll script | Covered | `PageTests`, `UpdatesTests` |
| Accessibility/responsive behavior | **Not covered** | No automated accessibility test |
| CSRF on rendered forms | Partial | Same-origin `Origin`/`Referer` check is covered; no per-form token. |

---

## 6. Known untested critical paths (prioritised)

1. **PUB-002a — mixed permanent/transient retry correctness.** Done: covered by `test_a_failed_network_does_not_block_a_retrying_network` and `test_a_failed_network_does_not_hide_a_queued_network`.
2. **PUB-002b — crash/idempotency.** Done: attempt ledger, ambiguous-state blocking, Story attempts, manual-retry supersession, and published-attempt recovery. Platform reconciliation remains manual.
3. **INF-002 — durable jobs.** Job foundation is done: dedupe, single claim, leases, recovery, retry limits, and analytics handler are covered. Publishing is still on the post/delivery queue.
4. **AUTH-001..AUTH-004 / WKS-001..WKS-003 / INF-005 — auth, workspaces, security baseline.** Done behind `SOCREEL_AUTH`: `AuthTests`, `WorkspaceTests`, and `SecurityTests` cover auth, sessions, reset, account settings, workspace ownership, roles, switching, cross-workspace refusals, security headers, upload content checks, and audit events. A per-form CSRF token and default-on enforcement remain.
5. **WKS-003 — tenant isolation.** Core negative tests are in `WorkspaceTests`; thumbnail ownership and public-media exceptions still need hardening.
6. **INF-005 — security baseline.** Add header, rate-limit, OAuth-state replay, upload-magic-byte, and token-encryption tests.
7. **INF-006 — backup/restore.** Add a clean-environment restore test that includes media/thumbnails.
8. **FND-001a/INF-001 — migrations.** FND-001a and INF-001 stage 1 are done: versioned SQLite, PostgreSQL schema/export/COPY, and a verified PostgreSQL 16 load. Runtime cutover and adapter work remain.
9. **REEL-005/006/010 — Reel Studio.** Add tests only after the editing/export features exist.
10. **Platform contract tests.** Add mock/contract tests for current official Meta/Google/LinkedIn/X behavior before claiming live support.

---

## 7. Safe-run rules

- Use `python3 test_mvp.py` or focused `unittest` commands from the repo root.
- Do not point `DB_PATH` at live `data.sqlite`; use `memory_db()` or `isolated_app()`.
- Do not call live Meta/Google/OAuth/Ollama endpoints in unit tests.
- Do not use real tokens in test data; use placeholders.
- Treat ResourceWarnings and expected tool-missing messages as noise, not passes.
- For release evidence, stop or idle the service, run the full suite, and attach the exact command/output.
- Never report a test as passing unless the command was run.

---

## 8. Completion report for AUD-002

| Requirement | Result |
|---|---|
| Inspect existing tests | Done: 28 classes, 214 methods, `test_mvp.py` |
| Safely run tests | Done: `python3 test_mvp.py`, exit 0 |
| Exact result | `Ran 214 tests in 7.558s` / `OK` |
| Reproducible command | `python3 test_mvp.py`; focused commands in section 2 |
| Publishing coverage identified | Section 5.1 |
| OAuth coverage identified | Section 5.2 |
| Media coverage identified | Section 5.3 |
| Backup coverage identified | Section 5.4 |
| Untested critical paths identified | Section 6 |
| Source/schema changes | None |
| Files added | `AUD-002-REGRESSION-BASELINE.md` |

**Limitations:** this baseline is evidence about the current test suite, not a release pass. Live platform and live-model behavior remain unverified. The audit’s retry-starvation defect is not covered by the current suite; the next ticket should add the failing regression test before fixing it.
