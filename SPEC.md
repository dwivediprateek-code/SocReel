# SocReel feature spec

This document describes the app as it behaves in `server.py`. It is the feature list for the local build. It does not describe work that was considered and left out.

## 1. Product

SocReel is a one-person social planner. It serves the Facebook Pages saved on this computer. More than one Facebook login can be connected, and each login keeps its own token. Each Page keeps the Instagram professional account linked to it. YouTube, LinkedIn, and X can be connected too. The browser talks only to this computer. The screen shows one Facebook Page at a time. Analytics and Planning for that Page also cover its linked Instagram, a matching YouTube channel, and a Threads chip. The queue publishes every Facebook Page that is still turned on. A video whose networks include YouTube is uploaded to the matching channel when its time arrives. LinkedIn, X, and Threads are not published.

The product covers five jobs:

1. Connect that Meta login, keep every chosen Page, and keep the token fresh.
2. Compose a Facebook post, an Instagram post, a YouTube video, or a combination, and put it on a queue.
3. Publish the queue on a timer, including Facebook, Instagram, and YouTube video.
4. Turn videos in a local folder into dated drafts, with optional music, covers, hooks, and captions.
5. Show recent performance, comments, and a casual automatic reply.

The clock is Asia/Kolkata. Stored timestamps are UTC. Datetime fields on the forms are India time with no timezone suffix.

The shell is a compact planner: a white top bar, an account menu, and a sidebar with Today, Pipeline, Calendar, Insights, Create and Settings. The type is Anek Latin with Anek Devanagari for Hindi Page names, served from `/fonts/`. The colours are ink `#16181D`, paper `#FFFFFF`, canvas `#F3F4F6`, graphite `#5C6170` and one accent, marigold `#F2A007`, which marks only what is next or what needs a person. Primary buttons are ink. Corners use three radii (12, 8, 0) and only menus and drawers cast a shadow. Labels are sentence case. Reels show as 9:16 posters in a horizontal reel rail on Today, Pipeline and the Calendar week. The stylesheet is served once as `/assets/app-<hash>.css` and cached. On a phone the top bar is one row and the bottom bar keeps Today, Review, Create, Calendar and Insights. The layout collapses at 860px. Analytics keeps its summary tiles in one column below that width. Post stat tiles use three columns below that width. Every page asks `/updates` every 45 seconds. The reply is a short version of posts, deliveries, metrics, stored post stats, and stored replies. The page reloads when that version changes, unless the tab is hidden, a field is focused, or the user has typed or changed a control. The check only reads.

## 2. Outside this app

These are boundaries of the current product:

- More than one Facebook login. Each login keeps its own token, expiry, and renewal. Every Page that login manages can be saved, with the Instagram account linked to that Page. An Instagram account that is not linked to a Page, and one-click cross-posting, are outside this app.
- A Page can be turned off from Connections. Turning it off keeps its posts and settings and removes it from the menu until it is turned on again.
- Publishing to LinkedIn, X, and Threads. A YouTube channel whose handle matches a Page's Instagram username shares that Page's Analytics and Planning screens. Refresh loads subscribers, lifetime views, the video count, pictures, and up to six recent videos. When the saved login includes YouTube Analytics, it also loads views for the last 30 days, average watch time, watch time, shares, and subscribers gained. It does not invent saves or a skip rate. A checked video is uploaded when its time arrives. The current login has to be connected again and allowed to upload before the first video can go out. Threads is a chip on those screens and says it is not connected. TikTok stays out. LinkedIn and X stay on Connections.
- No local password by default. When `SOCREEL_AUTH` is on, a verified email/password session is required; otherwise anything that can open `https://localhost:8000` on this machine can use the app.
- No separate comment inbox, no ads manager, no competitor tracking, and no PDF report.
- No flirty, romantic, or pet-name replies. The model is told not to flirt, and those lines are replaced before send.
- Followers are not added to an allowlist. There is no per-comment approval queue.
- A draft is never published by Prepare, Make draft, or Save draft. Publishing starts when a post is queued and its time arrives.
- Instagram cannot take a text-only post from this app.
- A `localhost` image URL is rejected. Meta cannot fetch this computer.

## 3. Runtime

| Piece | Behavior |
| --- | --- |
| Process | One Python 3 process. Standard library only. |
| Bind | `0.0.0.0:8000` with TLS. The browser opens `https://localhost:8000`. |
| Certificate | `certs/cert.pem` and `certs/key.pem`. Missing files stop startup. |
| Database | Live: PostgreSQL 16 in `socreeel-postgres`, `127.0.0.1:5433`, database/role `socreeel`, compatibility schema, schema version 21, pg8000 pool of up to 5 connections. Rollback: `data.sqlite` with WAL and a 5-second busy timeout. `SOCREEL_DATABASE_URL` selects PostgreSQL; unset selects SQLite. Provider tokens are stored as `enc:v1:` Fernet ciphertext. |
| Queue thread | Daemon thread `personal-poster-queue`. Each cycle publishes due posts, may renew each saved login, may refresh analytics, and may start replies. Then it waits 30 seconds, or wakes sooner after a queue or a retry. Rows left in `publishing` by a crash are put back to `queued` when the cycle starts. |
| Prepare thread | Daemon thread `personal-poster-prepare`. One prepare at a time. |
| Reply thread | Daemon thread `personal-poster-thanks`. One pass at a time. It does not block the queue. |
| Model | Ollama `POST http://127.0.0.1:11434/api/chat`, model `gemma4:12b`, JSON format, thinking off, timeout 90 seconds. |
| Media tools | `ffmpeg` and `ffprobe` on `PATH`. A missing ffmpeg is reported and does not crash the server. |
| Service | User unit `personal-poster.service`. Restart on failure after 3 seconds. Working directory is the app folder. `MemoryMax=2G`, `TasksMax=512`, a `SIGTERM` stop, and `TimeoutStopSec=120` let an upload finish. There is no watchdog. The unit stops when the user session ends unless linger is enabled. |
| HTTP | HTTP/1.1 with a 120-second idle timeout. Static files support `HEAD`, `Last-Modified`, `ETag`, `If-None-Match` (304), and one `bytes=` range (206 or 416). Redirects and empty responses send `Content-Length: 0`. Media is served `private, max-age=31536000, immutable`. Thumbnails are `private, no-cache`. HTML and JSON are `no-store`. |
| Backups | PostgreSQL: daily `pg_dump -Fc` at 04:30 IST, `pg_restore --list` check, 14 local dumps, 30 copies in pCloud, plus a verified restore drill. Media: weekly pCloud snapshot, two kept. SQLite fallback: daily online copy, `PRAGMA integrity_check`, seven daily plus four weekly files. |
| Logs | `logs/poster.log`, rotated at 2 MB with three old files. |
| Health | `/healthz` and `/health` return JSON and 503 when the database check fails or the newest backup/dump is older than 48 hours. The payload names `backup_kind` (`postgres` or `sqlite`). |
| Catch-up | `POSTER_CATCH_UP_MINUTES` defaults to 0 (off). A positive value marks queued posts older than that window as failed after startup instead of publishing them in a burst. |

Graph calls go to `https://graph.facebook.com/{META_GRAPH_VERSION}/`. Reel bytes go to `rupload.facebook.com` with an `Authorization: OAuth` header, an offset of 0, and the file size. Timeouts on those calls are 120 seconds. Errors stored on a post are scrubbed and cut to 500 characters. `access_token=` values and tokens that start with `EAA` are replaced with `[redacted]`.

## 4. Configuration

`.env` is read at import. Blank lines and `#` comments are skipped. Each setting is `KEY=value`.

| Key | Required | Use |
| --- | --- | --- |
| `META_APP_ID` | Yes | OAuth client id |
| `META_APP_SECRET` | Yes | Code exchange and token renewal |
| `META_REDIRECT_URI` | Yes | Must be the callback on this server |
| `META_GRAPH_VERSION` | Yes | Graph and Facebook dialog version |
| `META_PUBLIC_BASE_URL` | No | Public `https` origin for a local photo that Instagram must fetch |
| `GOOGLE_CLIENT_ID` | No | YouTube login. Missing keys name themselves instead of opening Google |
| `GOOGLE_CLIENT_SECRET` | No | YouTube code exchange and token renewal |
| `GOOGLE_REDIRECT_URI` | No | Overrides `https://localhost:8000/auth/youtube/callback` |
| `LINKEDIN_CLIENT_ID` | No | LinkedIn login. Missing keys name themselves instead of opening LinkedIn |
| `LINKEDIN_CLIENT_SECRET` | No | LinkedIn code exchange and token renewal |
| `LINKEDIN_REDIRECT_URI` | No | Overrides `https://localhost:8000/auth/linkedin/callback` |
| `X_CLIENT_ID` | No | X login. Missing keys name themselves instead of opening X |
| `X_CLIENT_SECRET` | No | X code exchange and token renewal |
| `X_REDIRECT_URI` | No | Overrides `https://localhost:8000/auth/x/callback` |
| `POSTER_CATCH_UP_MINUTES` | No | Off by default (`0`). A positive number marks posts missed by more than that many minutes as failed after startup |
| `SOCREEL_AUTH` | No | Off by default. `1`, `true`, `on`, or `yes` requires an email/password session on the app pages |
| `SOCREEL_VERIFY_LINK` | No | When sign-in is on, the local install shows the verification link after registration. `0` hides it; no mailer is built in yet, so an external mailer or a test must deliver the token |

The login asks for these scopes, in this order:

1. `business_management`
2. `pages_show_list`
3. `pages_read_engagement`
4. `pages_read_user_content`
5. `pages_manage_posts`
6. `pages_manage_engagement`
7. `instagram_basic`
8. `instagram_content_publish`
9. `instagram_manage_comments`
10. `instagram_manage_engagement`
11. `instagram_manage_insights`

A stored token does not gain a scope until that login is completed again in the browser. The app does not request email, messaging, ads, or Instagram-Login-only scope names.

Planner settings live in the `app_state` table:

| Key | Meaning |
| --- | --- |
| `slots` | Comma-separated India clock times, up to 8 |
| `reel_inbox` | Reel folder |
| `music_dir` | Music folder |
| `music_volume` | Song volume, 0–100, default 80 |
| `video_volume` | Original-audio volume, 0–100, default 40 |
| `music_next` | Index of the next track, used when the song choice is in order |
| `music_mode` | `order`, `random`, or `match`. Missing means `order` |
| `music_mix` | `1` mixes a song into each reel. Missing or `0` keeps the reel's own audio |
| `caption_prompt` | Prompt for the kind of caption Prepare writes. Empty keeps "Write a short Instagram Reel." Up to 800 characters |
| `reply_tone` | Prompt for the tone of thank-you replies. Empty keeps the built-in casual tone |
| `weekly_note` | Older short note. It is no longer shown or written |
| `weekly_note_on` | IST date that note was last written |
| `prepare_status` | JSON for the current or last prepare |
| `planner_notice` | One-shot message on Planning |
| `comment_thanks` | `1` sends replies, `0` does not |
| `comment_notice` | Last reply-pass message |
| `comment_likes` | `1` likes comments, `0` does not |
| `comment_like_notice` | Last like-pass message |
| `comment_scan` | Cursor for the older-post reply and like scan |
| `token_checked_on:<group>` | Older IST date of that Facebook login's last renewal attempt. Kept for upgrade only; `next_refresh_at` on the connection now decides. The group is the Facebook user id, or `original` for rows saved before an id existed |
| `token_notice:<group>` | Last renewal failure for that Facebook login |

The planner keys and `comment_scan` are stored per Page. The first saved Page also keeps the original unscoped keys, so an older database still applies to that Page. A later Page does not read those unscoped keys. Renewal is stored once per Facebook login, not per Page. `account_id` is the Page currently open. `legacy_account` records the first saved Page and is written once.

## 5. Pages and routes

Unknown paths return 404. Successful HTML is `no-store`.

### GET

| Path | Page |
| --- | --- |
| `/` | Today, or a link to Connections when no Page is turned on. `?network=`, `?range=` and `?comments=` hand the request to Insights. |
| `/insights` | Insights. `?network=` is `all`, `instagram`, `facebook`, `youtube`, or `threads`. `?range=` is 7, 30 or 90. |
| `/pipeline` | Clips, Review and Scheduled in three columns. |
| `/review` | One draft at a time. `?i=` picks the draft. |
| `/settings` | Settings hub linking every surface. |
| `/compose` | Create post. Selected destinations can have independent caption, hook, media, and public-image URL variants. `?id=` edits a draft or a queued post. `?day=YYYY-MM-DD` prefills that day at the first slot, or 18:00. `?slot=next` prefills the next open slot. `?media=` reuses a saved file. |
| `/schedule` | Planning. `?post=` opens a post. `?select=all` checks every draft. `?view=month` shows four weeks. `?network=` uses the same five values as Analytics. After Browse, `?use=reel` or `?use=music` with `?path=` fills that box and does not save it. |
| `/queue` | Publishing queue: per-destination status, attempts, next retry, remote id, container id, error, latest attempt phase, Retry, Cancel, and per-network Cancel. `?status=` is `active`, `all`, `queued`, `retrying`, `publishing`, `failed`, `published`, or `cancelled`. |
| `/studio` | Reel Studio hub: smart times, footage, drafts, media, clips, subtitles, ideas, export, and a link to Planning for prepare and caption prompt. |
| `/library` | Workspace media library. `?q=` searches names/tags; `?kind=image|video|all`. |
| `/connections` | A grid of Facebook, Instagram, YouTube, LinkedIn, and X. Saved accounts are chips with On, Off, and Use; the open one is marked In use. |
| `/login` | Sign-in form. `?next=` returns to a local path after sign-in. Public when sign-in is on. |
| `/register` | Account form with email, password, and confirmation. Public when sign-in is on. |
| `/verify` | Consumes the one-use email verification token. Public when sign-in is on. |
| `/reset` | Password reset request form. Public when sign-in is on. |
| `/reset/confirm` | New-password form for a one-use reset token. Public when sign-in is on. |
| `/settings/account` | Account profile, email/password changes, session list, sign-out-other-sessions, and deletion request. Requires a session. |
| `/settings/workspace` | Workspace name, logo URL, timezone, language, and preferences JSON. Owner/admin. |
| `/approvals` | Draft approval queue. Submit from Create post; owners and admins approve, reject, or request changes. |
| `/settings/activity` | Workspace audit trail. `?q=` searches action/target/detail/actor; `?action=` filters one action. IP shown to owners/admins only. |
| `/settings/members` | Members, roles, add/remove, workspace switch, and workspace creation. Owner/admin. |
| `/settings/workspaces` | Workspaces the signed-in user belongs to, switching, and creation. Any member. |
| `/media/{name}` | A stored upload. The name must be 16 hex characters, a dot, and an extension. Public so Instagram can fetch a photo. |
| `/thumbs/{name}` | A cached picture. The name must be 20 hex characters and end in `.jpg`, `.png`, or `.webp`. |
| `/healthz`, `/health` | JSON health check: queue counts, database integrity, backup age, media/thumbnail sizes, and free disk. Returns 503 when unhealthy. |
| `/auth/meta/start` | Starts Facebook Login. |
| `/auth/meta/callback` | Finishes Facebook Login. |
| `/auth/youtube/start` | Starts the YouTube login, or names the missing Google keys. |
| `/auth/youtube/callback` | Finishes the YouTube login. |
| `/auth/linkedin/start` | Starts the LinkedIn login, or names the missing LinkedIn keys. |
| `/auth/linkedin/callback` | Finishes the LinkedIn login. |
| `/auth/x/start` | Starts the X login, or names the missing X keys. |
| `/auth/x/callback` | Finishes the X login. |

### POST

| Path | Action |
| --- | --- |
| `/login` | Verifies the password and creates a rotated session. Public when sign-in is on. |
| `/register` | Creates an unverified account and one verification token. Public when sign-in is on. |
| `/reset` | Creates one reset token when the email has an account. The response is the same for an unknown email. Public when sign-in is on. |
| `/reset/confirm` | Consumes a reset token, changes the password, and revokes every session. Public when sign-in is on. |
| `/settings/account/password` | Changes the password after the current password and revokes every session. |
| `/settings/account/email` | Changes the email, clears verification, creates a verification token, and revokes every session. |
| `/settings/account/sessions` | Revokes every session except the current one. |
| `/settings/account/delete` | Records a deletion request, an account event, and revokes every session. |
| `/settings/workspace` | Updates the workspace settings. Owner/admin. |
| `/settings/members/add` | Adds an existing account to the workspace by email. Owner/admin. |
| `/settings/members/role` | Changes a member role with owner/admin limits. |
| `/settings/members/remove` | Removes a member and revokes that workspace’s sessions. |
| `/settings/workspaces` | Creates a workspace and makes the signed-in user its owner. |
| `/settings/workspaces/switch` | Switches the session to another workspace the user belongs to. |
| `/logout` | Revokes the current session and clears the cookie. Requires a session. |
| `/auth/meta/choose` | Saves the ticked Pages after a multi-Page login, then opens Connections. |
| `/auth/youtube/choose` | Saves the ticked YouTube channels, then opens Connections. |
| `/connections` | Turns one saved Page on or off. Posts and the login stay. |
| `/account` | Opens the Page chosen in the menu. |

The account menu is a POST form. It lists each turned-on Page as the Page name and `@instagram` username. Choosing a Page submits that form and opens it. The menu has no Use button. The select uses an `onchange` attribute, not a script tag. Connections keeps its own Use control. When two Facebook logins are in the menu, the person's name is added at the end. Create post and Planning send the browser to `/schedule` for the newly opened Page. Connections sends it to `/connections`. Every other page sends it to `/`. The choice is the `account_id` setting and survives a refresh. If that Page is turned off or missing, the first turned-on Page is used. With one Page the menu is still shown. The menu is filled on a real request. Rendering a page by itself does not open the database. YouTube, LinkedIn, and X are not rows in that menu. `?network=` on Analytics and Planning filters the open Page. It does not change which Page is open.
| `/compose` | Saves a draft or queues a post, including per-destination variants. |
| `/posts/action` | `cancel`, `retry`, or `duplicate`. |
| `/analytics/refresh` | Pulls analytics, then redirects home. |
| `/analytics/thanks` | Saves the reply switch. |
| `/analytics/tone` | Saves the reply-tone prompt for the open Page. |
| `/analytics/likes` | Saves the like switch. |
| `/planner/settings` | Slots, folders, music, one reel draft, prepare, the caption prompt, cover, queue, delete, a trial mark, or a comment prompt. |
| `/planner/browse` | Opens the computer's folder window for the reel folder or the music folder. A choice redirects back with the path filled in and does not save it. Cancel leaves the box as it was. |
| `/compose/browse` | Opens the computer's file window for a photo or video. A choice returns to Create post with that file selected. |
| `/hashtags` | Saves or deletes a hashtag set. |
| `/library/upload` | Uploads one or more validated images/videos; skips duplicates in the workspace. |
| `/library/tag` | Saves tags for a workspace file. |
| `/library/delete` | Deletes an unused workspace file. |

### Sign-in

Sign-in is off unless `SOCREEL_AUTH` is on. With it on, `/login`, `/register`, `/verify`, `/healthz`, `/fonts/`, `/assets/`, `/media/`, and `/thumbs/` stay public; every other page and every other state-changing POST needs a verified user session. A POST whose `Origin` or `Referer` names another site is refused. The session cookie is `HttpOnly`, `Secure`, `SameSite=Lax`, and lasts 14 days. Sign-in rotates the session and revokes the old one. Sign out revokes the current session. Registration is open; a duplicate email is refused. Passwords need at least 10 characters and are stored as salted scrypt hashes. A verification token is one-use and expires after 24 hours. A reset token is one-use, expires after one hour, and revokes every session when used. Account settings can change the password or email, list sessions, revoke other sessions, and record a deletion request; a password or email change revokes every session. Responses carry `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, a restrictive Permissions Policy, HSTS, and a CSP. Browser uploads must match a JPEG, PNG, WebP, MP4, MOV, or M4V signature, not only the extension. Sensitive actions write `audit_log`. Workspaces have owner, admin, editor, analyst, and viewer roles. Editors and above can change content; analysts and viewers are read-only; only owners/admins manage members and workspace settings; only an owner can make another owner or change an owner. Pages, posts, deliveries, media, analytics, hashtag sets, comments, account events, and pending logins carry a workspace id. A request only sees its session workspace. Removing a member deletes their membership and revokes that workspace’s sessions. The local install shows the verification or reset link once unless `SOCREEL_VERIFY_LINK=0`; a deployment with a real mailer should set that to `0`. Login attempts are limited per IP and per email in memory; the counter resets when the process restarts.

Request bodies larger than 100 MB plus 2 MB are rejected. Uploaded files themselves are capped at 100 MB.

## 6. Connect Meta

`/auth/meta/start` sends the browser to the Facebook dialog. A random `state` is stored in an `HttpOnly`, `Secure`, `SameSite=Lax` cookie named `meta_state` for 10 minutes. The callback rejects a missing or mismatched state, a missing code, and an error from Meta.

The code is exchanged for a short-lived user token and then for a long-lived user token. The Facebook person's id and name are read from `me`. The id is stored and is not shown. The name is a label. Pages come from `me/accounts` with the Page token and `instagram_business_account{id,username}`, up to 100 Pages.

- No Pages: the connect-failed page says the account needs a Page you manage.
- One Page: it is saved and the browser opens Connections. The new token is written on that Page only. If another login had saved that same Page, this save owns the row and turns it on. If this login already saved that Page, it stays on or off as it was.
- Several Pages this login already saved: each token is refreshed, a Page that is off stays off, and the browser opens Connections. No checkbox list is shown.
- Several Pages, when one of them is new or was saved before a Facebook id existed: the list is held in `pending_login` until the user ticks the Pages to keep. The page says "Choose the Pages to connect" and each Page is a chip. The chip still posts a checkbox named `page_id`. A checked chip reads On and an unticked chip reads Off. A Page already turned on for this Facebook login starts checked. If this login has no saved Pages yet, every box starts checked. A Page already saved for a different Facebook login is left out of the list and stays in the menu. A Page saved before a Facebook id existed is still offered to the login that manages it, and saving stores that person's id. Each chip includes `Instagram @username` when Meta sent one, or says "No linked Instagram". After Save, the browser opens Connections.

Saving writes one `connection` row per ticked Page. The id follows the Page, so ticking a Page this login already owns updates that same row and turns it on. A listed Page left unticked is turned off (`active` 0) only when this login owns it, or when it was saved before a Facebook id existed, and it stays in the database, so its posts are not orphaned. A Page that was not in this login's list is left alone. The pending login is deleted when the first ticked Page is saved. Zero boxes says "Choose at least one Page." A Page that was not offered says it was not in the list. Choosing after the pending login is gone says the list expired.

Add a Facebook login on Connections opens `/auth/meta/start`. The person logged into Facebook in the browser is the person who gets connected. The same person refreshes that person's token and Pages only. A different person is added beside the first, and that token is not copied onto the first person's Pages. The menu label is the Page name and the Instagram username. When two Facebook logins have a Page in the menu, the person's name is added at the end.

Connections is a grid of five cards: Facebook, Instagram, YouTube, LinkedIn, and X. Facebook lists every saved Page under the person's name. A login saved before a name existed is headed "Facebook login". Each Page is a chip with the Page name and `Instagram @username`, or "No linked Instagram". On puts that Page in the menu. Off takes it out and leaves its posts and login on this computer. Use makes it the Page on screen and stays on Connections. The open Page is marked In use. Add a Facebook login is the blue button on that card. Instagram lists the professional account linked to each Page and says it comes with the Facebook Page. It has no login of its own. The Facebook id is stored and is not shown. YouTube, LinkedIn, and X are colored buttons that start that network's login. With no saved account, the card says "Not connected yet." A saved YouTube channel, LinkedIn account, or X account is a chip with On, Off, and Open. The top menu lists Facebook Pages only. A YouTube channel is not a menu row. The numeric id is stored and is not shown. One channel, or channels this Google login already saved, is saved immediately and a hidden channel stays hidden. Several channels, when one is new, open a chip list that posts `channel_id`. On keeps the channel available. Off hides it and leaves its posts on this computer. LinkedIn saves the person. X saves the account. A second login is added beside the first. Its token is not copied onto a Facebook Page. Opening LinkedIn, X, or a YouTube channel whose handle does not match a Page's Instagram username shows that analytics, planning, and publishing for it are not built yet. Opening a channel whose handle matches that username, ignoring case and a leading `@`, switches the open account to that Page and opens Analytics or Planning on YouTube. Connections does not switch away from the channel. While that channel is still the open row, the menu highlights the matching Page. Refresh, Prepare, Queue, replies, likes, and the publisher do not send that token to Meta. The clock still publishes Facebook and Instagram for Pages that are on. When the access token is inside 10 minutes of expiry, the background cycle renews that login from its refresh token on the login's own `next_refresh_at` schedule. A name-lookup failure, a timeout, or a dropped connection is retried after 1, 5, then 15 minutes and does not wait for the next day. The notice puts a period after the error, then says when the saved login expires. A refusal from the login service waits a day before the next try. A failure is stored on that login and does not take a Facebook Page offline. Without `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, or the LinkedIn or X pair, the button opens a page that names the missing key and the redirect to register. It does not redirect and it does not show a secret. The default redirects are `https://localhost:8000/auth/youtube/callback`, `https://localhost:8000/auth/linkedin/callback`, and `https://localhost:8000/auth/x/callback`. YouTube asks for the Google profile, `youtube.readonly`, `youtube.upload`, and `yt-analytics.readonly`. It does not ask for the full YouTube manage scope. A login saved before upload and watch time were requested has to be connected again before those work. LinkedIn asks for `openid profile email`. X asks for `tweet.read users.read offline.access`. LinkedIn and X are not published from here. Analytics keeps Refresh on a Facebook Page. With no Page turned on, Analytics and Create post link to Connections. A Page with no linked Instagram still appears. Instagram controls stay empty and disabled.

When a login's user token expires inside 10 days, opening the app or the background cycle tries to renew that login when its `next_refresh_at` time arrives. Rows saved before a Facebook id existed are one original group. Each group uses its own token. Renewal updates only Pages in that group that the renewed login still returns. A missing Page keeps its token. A hidden Page stays hidden. A transient failure is scheduled after 1, 5, then 15 minutes and records an attempt count. A permanent refusal is scheduled a day later. If the Page that started the check is missing, the notice is "Could not renew the Meta login: The saved Page was not in the renewed login." The stored notice also names the expiry in India time. It is shown on that login's Pages only. If the older `token_checked_on` value is already today, it is no longer used as a gate; the per-login schedule decides. A Facebook token that Meta reports as never expiring is stored with its data-access deadline instead, so the usual renewal still happens before access ends. A login with no known expiry shows a warning on Connections and is checked through `debug_token` at most once every 12 hours.

## 7. Create post

The composer is available after a Page is connected. Both networks are pre-selected when Instagram is linked. Otherwise only Facebook is pre-selected.

Fields:

- Hook, collapsed to one line and cut at 180 characters. It is published above the caption.
- Caption.
- Hashtags. The cleaner keeps up to 8 unique lowercase tags. Each tag keeps letters, numbers, `_`, and `-`, and is cut at 24 characters. Saved hashtag sets can be inserted into the caption.
- Networks: Facebook, Instagram, or both.
- A local image or video, a public image URL, or a previously saved file. The Photo or video Browse button posts to `/compose/browse` and opens the computer's file window, including mounted drives. The chosen file is named beside the button and is copied into `media/` when the post is saved. The two media choices are exclusive with a video: a video file and an image URL together are rejected.
- When: now, or a date and time. Schedule with an empty time asks for a date and time.
- Intent: schedule, or save a draft.

Accepted local files:

| Kind | Extensions |
| --- | --- |
| Image | `.jpg`, `.jpeg`, `.png`, `.webp` |
| Video | `.mp4`, `.mov`, `.m4v` |

Saved files are renamed to 16 hex characters plus the extension, stored in `media/` at mode 600. `/media/{name}` stays publicly fetchable so Instagram can download a photo. The composer lists the 8 newest matching names that belong to the open Page, including files already on that Page's posts. A call with no Page still lists the 8 newest matching files on disk. Reusing a file another Page owns says "That saved file belongs to another account." The first Page to save a name owns it. Replacing a file deletes the old file only when no post, on any Page, still uses it.

### Validation for a queued post

- At least one network.
- Instagram requires a linked professional account.
- Hook plus caption is at most 2200 characters. A hook and a caption are joined with one newline.
- A public image URL must be `https` and its host must not be `localhost`, `127.0.0.1`, or `::1`.
- A video file and an image URL cannot both be set.
- The post needs a caption, a photo, or a video.
- Instagram needs a video, or a photo Meta can fetch. A photo file on this computer counts only when `META_PUBLIC_BASE_URL` is itself a public `https` origin. Otherwise the form asks for a public image URL or an mp4.
- A chosen time more than about one minute in the past is rejected.

### Validation for a draft

A draft still rejects an over-long caption, a non-public image URL, and a completely empty post. It can be saved without a future time and without a network check. The queue step applies those checks later.

Editing is limited to rows whose status is `draft` or `queued`. Saving a non-draft wakes the queue. The browser then opens that post on Planning.

## 8. Post lifecycle

Statuses are `draft`, `queued`, `retrying`, `publishing`, `published`, `failed`, and `cancelled`.

Each chosen network has one `delivery` row, unique per post and network. The post status is derived from its deliveries:

| Delivery state | Post status |
| --- | --- |
| Every delivery published | `published` |
| Every delivery cancelled | `cancelled` |
| Any delivery still publishing | `publishing` |
| Any delivery waiting for an automatic retry | `retrying` |
| Any delivery still queued | `queued` |
| Any delivery failed, with no delivery still publishing, retrying, or queued | `failed` |
| Anything else | `queued` |

A failed network does not hide work that is still pending on another network. A post with one permanently failed delivery and one delivery still publishing, retrying, or queued keeps the work status until that delivery finishes. If the retry later succeeds, the post becomes `failed` again because the other delivery is still failed; the published delivery is never repeated.

A retrying post schedules its `publish_at` at the earliest delivery `next_attempt_at`, so the schedule shows when it will try again. The post error is the joined delivery errors, cut to 500 characters.

A transient failure is retried after 1, 5, 15, 60, and 60 minutes when the request clearly did not reach the platform: a refused connection, a name lookup failure, or a rate limit. After the fifth attempt the delivery becomes `failed` with `error_kind=transient`. A timeout, connection reset, 5xx response, or still-processing answer may have reached the platform; the delivery becomes `failed` with `error_kind=uncertain` and is not retried automatically. Any other failure is `failed` at once with `error_kind=permanent` and is not retried automatically.

Every attempt is recorded in `delivery_attempt`: `started`, `remote_started`, `published`, `retrying`, `failed`, `uncertain`, or `superseded`. A `published` attempt is used to recover a delivery whose row write was lost. A `remote_started` or `uncertain` attempt blocks an automatic republish; Manual Retry marks it `superseded` and starts a new attempt.

| Action | Rule |
| --- | --- |
| Discard | Cancels a `queued` or `draft` post. Only deliveries that are still `queued` become `cancelled`. A published post cannot be discarded. |
| Retry | A `failed` or `retrying` post. Failed and retrying deliveries return to `queued` with their attempt count cleared, the time becomes now, and the queue wakes. A named network (`delivery_network`) retries only that delivery, so another network that already published stays published. |
| Duplicate | Copies caption, hook, tags, media, cover, frames, and audio label into a new draft on the same Page. The copy has no deliveries. Frame and cover thumbs are copied. |
| Delete | Hard-deletes `draft` rows only, plus their deliveries. Unused media and thumbs are removed. Media still used by another post is kept. |
| Edit | Draft or queued only. |

Published deliveries are left alone on a later retry. A delivery that is already `published` is skipped when the post is claimed again. A YouTube delivery that already has a video id is marked published and is not uploaded again. Facebook, Instagram, and YouTube decide the post status. A Story still does not.

## 9. Queue and publish

The worker claims due rows with `status` in `queued` or `retrying` and `publish_at` at or before the current UTC minute, oldest first. A row whose Page is turned off is left in the queue; a row whose Page no longer exists is still claimed. The claim is not limited to the Page on screen. The claim sets the post to `publishing` and records a lease (`lease_owner`, `lease_until`) only if its status still matches. Publish then loads that post's Page. If the Page is missing or turned off, the post goes back to `queued` and is not marked failed. The clock does not follow the menu.

A row left in `publishing` by a crash is put back to `queued` at the start of the next cycle, then claimed again. Instagram keeps a saved container id. Retry publishes that container when it is finished or still processing, including a trial or a comment prompt. A real rejection or an expired container is uploaded again. Facebook keeps a started Reel's `video_id` in `container_id` and resumes it without starting a second Reel. A Story uses its own container, and that id is not stored on the Reel.

### Facebook

The published text is the hook, the caption, and any tags that are not already in that text as hashtags. Tags are appended after a blank line. The whole string is cut at 2200 characters. Facebook uses this full text.

| Media | Call |
| --- | --- |
| Video | `/{page-id}/video_reels`: start, upload the file, wait until the upload phase is complete, then finish with `video_state=PUBLISHED` and the description. The wait allows 20 tries, 3 seconds apart. |
| Local image | Multipart `POST /{page-id}/photos` with `published=true`. |
| Public image URL | `POST /{page-id}/photos` with that URL. |
| Text only | `POST /{page-id}/feed`. |

### Instagram

| Media | Call |
| --- | --- |
| Video | A `REELS` container with resumable upload. When a cover offset is stored, `thumb_offset` is that many milliseconds. A trial adds `trial_params` with `graduation_strategy` `MANUAL` or `SS_PERFORMANCE`. A comment prompt sets `is_comment_prompt_used` and sends the caption plus the stored question. The file is uploaded, the container is polled until `FINISHED` or `PUBLISHED` (40 tries, 3 seconds apart), then `media_publish`. Instagram can answer `ERROR` with "Request processing failed" while that same upload is still processing. That answer is polled again. A saved container that is `FINISHED`, `PUBLISHED`, or still processing is published, including a trial or a comment prompt. A new file is uploaded only when the container is `EXPIRED` or the error is a real rejection. A trial whose source file this Page already published on Instagram fails before the request. |
| Photo | `image_url` must be a public `https` URL, either the pasted URL or `{META_PUBLIC_BASE_URL}/media/{file}`. Same container wait, then `media_publish`. A comment prompt sets `is_comment_prompt_used` on that container. A photo is never sent as a trial or as a Story. |

### YouTube

A YouTube delivery uploads the video file already stored for that post. It does not read the reel folder again. The upload starts when the queue reaches the post, as a public video in category People & Blogs. It is not held as a private video with a publish time. The title is the hook, or the first caption line, or "Video", cut at 100 characters. The description is the caption, cut at 5,000 characters. Tags on the post are split on commas and `#`, at most 15, each at most 30 characters. The file has to be a video, at least 32 bytes, and at most 100 MB. A missing file says "YouTube needs the video file." An empty or larger file says "That video is empty or larger than 100 MB." No matching channel says "YouTube is not connected yet." A login that cannot upload says "Reconnect YouTube and allow uploading videos." The returned video id is stored on that delivery. A later retry that already has the id does not upload the file again. YouTube's own frame is the thumbnail. This app does not send a separate thumbnail. A trial Reel can still go to YouTube as a normal video. YouTube does not create an Instagram Story. An Instagram Story still runs only after a successful Instagram Reel.

Instagram's caption is the hook and the caption only. When the post asks for a comment, the question is added on its own line if it is not already in that text. An empty caption with the prompt on fails before the request. Tags that are not already written as hashtags in the hook and caption are posted as the first comment after `media_publish`. A post with no extra tags does not make that call. If the comment fails, the publish still counts as published and the error is printed. Facebook still sends the full text, including those tags, and a trial does not change the Facebook Reel.

After that Reel is published, the same file is sent as an Instagram Story. The Story container is `media_type=STORIES` with resumable upload, the same wait, and `media_publish`. It sends no caption, no `trial_params`, and no comment prompt. The video has to be from 3 to 60 seconds and at most 100 MB. A missing file, an unreadable length, a shorter video, a longer video, or a larger file is stored as `skipped` and no Story request is made. The stored reasons are "The video file is missing.", "The video length could not be read, so no Story was posted.", "A story has to be at least 3 seconds.", "A story has to be 60 seconds or less.", and "A story has to be 100 MB or smaller." A trial Reel is skipped with "A trial Reel is not posted as a Story." A Story that already published is left as it is. Facebook is unchanged.

One network failing still attempts the other. The failed delivery stores the scrubbed error. A failed Story stores its own error and leaves the Reel published. The Schedule side panel shows the network, the delivery status, the error, and any like and comment counts stored on that delivery. A Story row is labeled "Instagram story".

## 10. Planning

Planning leads with the calendar, and the week or month uses the full width of the board. Under the calendar, All posts is on the left. The open post starts on the right, and the drafts and six closed sections follow under that preview: Prepare drafts, Caption prompt, Posting slots, Hashtag sets, Reel folder, and Music. A section opens when its folder is being browsed, that folder has an error, or Prepare or a scheduled check is running. The caption section also opens when it has a notice. At 860px the board is one column: calendar, open post, drafts and tools, then all posts.

The same network strip sits under the Planning title: All, Instagram, Facebook, YouTube, and Threads. All is the default when `network` is missing. All, Instagram, and Facebook keep the calendar and the side tools. Instagram keeps posts whose networks include Instagram. Facebook keeps posts whose networks include Facebook. YouTube keeps posts whose networks include YouTube. A post on more than one network stays on each of those chips. A Facebook draft and an Instagram draft stay two cards. When a turned-on channel matches this Page, YouTube shows the same Prepare, slots, reel folder, music, caption prompt, hashtag sets, and drafts. It does not say scheduling is unavailable. Day names on YouTube still do not open Create post. Prepare is the way a video is aimed at YouTube. Threads, and a YouTube chip with no matching channel, keep the calendar and say scheduling is not available yet. Those screens hide Prepare, slots, the reel folder, music, the caption prompt, hashtag sets, and drafts. Their day names do not open Create post. A planner save posted with `network` set to `threads`, or to `youtube` when no channel matches, changes nothing and does not wake the queue. A save on a matching YouTube chip does change that Page's slots, folder, and checks. Week, month, and post links keep an explicit `network`, including `all`. A missing `network` does not add one, so the usual calendar links stay the same. Dragging still moves one draft or queued card, keeps the clock time, and does not publish.

### Calendar

The week starts on Monday in India time. Week is one row. Month is `?view=month`: four Monday weeks, 28 days, headed "This month" with the date range. The first day of each month row shows the month name.

Today is marked. Earlier days are marked past. A weekday that appears in the better Instagram hours is marked good. Cancelled posts are hidden. A draft appears on the calendar only when its time is more than about one minute ahead. Each card shows the time, the song name when one was mixed, the status, and the hook, caption, song, or media kind. Draft, queued, publishing, published, and failed cards are tinted. A failed card has Retry, which posts the same retry action as the side panel. The side panel keeps Retry too. A trial shows Trial, or Trial · shares if it does well. A comment prompt shows Asks for a comment.

Clicking a day name opens Create post on that date. Clicking a card opens the side panel and keeps the week or month and the select-all state.

A draft or a queued post can be dragged onto a day. The card keeps its India clock time and only the date changes. A published, failed, or publishing post has no drag handle. A drop onto a time that is not more than about one minute ahead is refused with "Pick a time that is still ahead." A drop onto a minute already used by another non-cancelled post on this Page is refused with "That minute is already used." The same minute on another Page is free. The post stays where it was, and Planning shows the notice. A move does not publish, does not wake the queue, and does not change the caption, the networks, or the status. Month view sends the month flag so the calendar stays on the month.

### Tag mix

Tags on non-cancelled posts inside the visible week, or the 28 month days, are counted. The chips sit above the calendar. An empty mix asks for a tagged post.

### All posts

The list shows every non-draft, non-cancelled post, including posts outside the calendar window. Each card shows the same Trial and Asks for a comment marks. The side panel shows the open post, its time, tags, music label, delivery results, and actions. A draft that is ready also shows a Ready mark next to its status. The side panel also shows those marks, the trial note, and the stored question. A local video plays there in a 9:16 frame, the shape of an Instagram Reel. The frame is no wider than the panel and no wider than `68vh` times 9/16, so the height follows that ratio and stays on screen. The video uses `object-fit: contain`, so the whole picture stays visible, and the cover still is the poster. Calendar cards and draft cards keep a still image. With nothing selected the panel tells the user to pick a post or a day.

### Draft strip

Every current draft is listed, with its cover, hook or caption, song, and time when the time is in the future. Each draft card, and the open post when that post is still a draft, has Facebook and Instagram checks. When a matching YouTube channel is turned on, YouTube is a third check. Save posts its own form and rewrites that draft. A queued, publishing, published, or failed post has no checks. Saving one of those says "Only a draft can change where it posts." Unticking Instagram clears a trial and a comment prompt on that draft. The stored question stays, and it is hidden until Instagram is checked again. Unticking Facebook drops the Facebook Reel. Unticking YouTube drops the YouTube upload. All of them can be unticked. Queue then keeps the draft. With no matching channel the notice is "Choose Facebook, Instagram, or both." With a channel it is "Choose Facebook, Instagram, or YouTube." Saving these checks does not wake the queue and does not move the time. Instagram is disabled when this Page has no linked Instagram. Threads is not a check. A draft is marked Ready when it has a hook or a caption and its prepare note does not say the check failed, the video was left as it is, the caption may not match, the file is missing, or frames were not checked. "Cover frame updated." still counts as ready. An empty note with a caption is ready. Ready is a mark only. It does not change the status and it does not queue the draft. A trial and a comment prompt are separate marks on the card, next to Ready, and the stored question is shown under the caption. Select all is the GET link `/schedule?select=all`. While a prepare is in `fill` or `prepare`, the queue, delete, trial, and comment-prompt controls are replaced by a note that the queue stays off until prepare finishes. Per-card Delete posts its own form so it does not submit the checkboxes.

Queue checked drafts:

- Only a `draft` can be queued.
- The time must be more than about one minute ahead.
- The networks must include Facebook, Instagram, or YouTube. YouTube is kept only when a matching channel is turned on.
- A new delivery row is inserted, or an unpublished delivery is set back to `queued`.
- A successful queue wakes the worker.
- The notice reports how many were queued and the first reasons any were skipped.

Delete checked drafts uses the hard-delete rule above.

Trial, keep it and Trial, share if it does well mark the checked drafts before they are queued. Not a trial clears that mark. Ask for a comment and Don't ask set or clear the comment prompt. Nothing checked says "Choose a draft first." Only a draft on this Page can be marked. The publisher is not woken.

A trial is refused unless Instagram is one of the networks, the media is a video, and this Page has not already published that source file on Instagram. A blank source name cannot be detected, so it is allowed. The skip reasons are "Choose Instagram before marking a trial.", "A trial has to be a video.", and "A trial has to be a new video. This one was already posted." Ask for a comment is refused unless Instagram is one of the networks, with "A comment prompt goes to Instagram." An empty question is allowed. The caption already stored is then the prompt. Clearing a trial or a comment prompt does not require Instagram.

The notice uses the same shape as the queue: how many drafts changed, the first skip reason when none changed, and the skip reasons joined on when some changed. A kept trial stays a trial until it is shared in the Instagram app. A shared trial can be shared by Instagram if it does well. Facebook still publishes a normal Reel. The hint under those buttons says an Instagram Reel also goes out as a Story when the video is 3 to 60 seconds and 100 MB or smaller, and that a trial Reel does not.

### Posting slots

The slots field accepts clock times. Up to 8 unique `HH:MM` values are stored. Prepare places new drafts on those saved times. Create post's "Next slot" looks ahead 8 days for the next saved time that is more than one minute away. If no slots are saved, that prefill uses 18:00. When the analytics snapshot has better Instagram hours, the card shows the same line as the calendar: "Recent Instagram posts did better around …". That line is a recommendation. It does not change the saved times Prepare uses.

### Hashtag sets

A set needs a name and a body. The name is cut at 40 characters and the body at 500. Sets belong to the open Page. They are listed by name and can be deleted. They are insert helpers on Create post. They are separate from the tags stored on a post.

### Reel folder

The folder must resolve inside `/home/prateekdwivedi` or on a mounted drive under `/mnt`, `/media`, `/run/media`, or a desktop `gvfs` mount. An empty setting is allowed. `/tmp` and other system folders are rejected. The message says the folder has to stay inside the home directory or on a mounted drive. A path that is not a directory is rejected. The same path cannot be the reel folder or the music folder of another Page, including a hidden Page. The message is "Another account already uses that folder." An empty path is not a conflict. One Page may use the same folder for reels and music. Each Page has its own folder, volumes, next track, song choice, mix switch, and caption prompt.

The folder box has a Browse button. It posts to `/planner/browse` and opens the computer's folder window on this login's desktop. The window starts in the saved folder when that folder is allowed, otherwise in the home directory. Choosing a folder fills the box and does not write the setting. Save folder still does. Cancel leaves the box unchanged. A folder outside home and the mounted drives is refused. If the window cannot open, Planning says "The folder window could not open." Planning stays free of page script.

The list under the form shows the newest 24 video files once the browser is closed. Directories, unreadable entries, and symlinks whose target leaves the folder are skipped. Prepare uses the same filter with no 24-file cap.

Make draft:

- Copies that one video into `media/`. When mixing is on for that Page, a song is mixed in first.
- Creates a draft for the Facebook and Instagram choices saved on Prepare for this Page. A missing choice is both, or Facebook alone when this Page has no Instagram. An empty choice is refused with "Choose Facebook, Instagram, or both." and no draft is created.
- Leaves the caption empty.
- Stores the source file name so the same file is not drafted again while a non-cancelled post still points at it.
- Does not publish.

A source file over 100 MB is rejected. The original file in the reel folder is not modified.

### Music

The music folder follows the same home-directory and mounted-drive rule. Its box has the same Browse button as the reel folder, and that window does not change the next song. Save music stores the folder, the volumes, and the song choice. Tracks are regular files whose resolved parent is the folder, in case-insensitive name order. Extensions are `.mp3`, `.m4a`, `.aac`, `.wav`, `.ogg`, and `.flac`.

The Music card has a checkbox, "Mix a song into each reel," saved with the folder, the volumes, and the song choice. A missing value is off, and so is `0`. Off keeps the reel's own audio. The folder and volumes stay saved. An empty folder, a folder of songs, or a bad saved path does not block the draft and does not move the next-song index. Prepare takes reels newest-first. The song choice is not used, and Gemma is not asked to pick a song. Saving the form with the box unchecked stores off for that Page only. Saving it checked stores on for that Page only. One Page's switch does not change another's.

While the box is on, the three choices apply. Until one is saved, the choice is the next song in order.

- Next song in order. Each new reel draft takes the next track and advances the index. Prepare walks the reel folder from newest to oldest.
- Random from the folder. Prepare shuffles the videos that do not already have a draft, and each one gets a random song. A song is not repeated in that batch until every other song has been used. The index does not move.
- Best song for this reel. Prepare keeps the newest-to-oldest reel order. Gemma (`gemma4:12b`, already used for captions) sees up to three frames and the song list, and returns one file name. The list sent to the model is at most 40 songs, spread across the folder in name order. Each line can include the length and a loudness label: calm, medium, or driving. The model does not receive the folder path. If it is not answering, or the name is not in that list, the draft still uses a random song and the music line ends with "random song". The index does not move.

ffmpeg loops the chosen song to the video length, mixes it, and writes an AAC mp4 (192 kbps, 48 kHz, stereo, faststart). The first attempt copies the video stream. If that file has no audio, a second attempt re-encodes with libx264. The original soundtrack is included only when the video has audio and the original volume is above 0. The queue does not wait on the model. Matching runs on the prepare thread, and on Make draft for the one chosen file.

Both volumes at 0 are rejected. Volumes outside 0–100 are clamped. The draft stores a label of `track name · music {n} · original {n}`. The mixed file must be between 32 bytes and 100 MB. A mix failure does not create the draft. Existing drafts are not remixed. Replacing the media on a post clears the audio label. A duplicate keeps it.

Defaults before a saved volume are song 80 and original 40.

### Prepare drafts

Prepare is a background job for the Page that was open when it was clicked. The form offers 7 reels, 14 reels, or All reels in the folder. All means every video in the folder that does not already have a non-cancelled post, capped by the plan's remaining posts this month. Any other count becomes 7. One prepare runs at a time on this computer. A second prepare, from any Page, sets that Page's notice to "A prepare is already running." The other Page's Planning screen stays idle and does not name the busy Page. Drafts land only on the Page that started the job.

The same card has one checkbox for each quality check: Duplicate reel, One face, Quiet edges, and Caption match. Each is on until this Page saves it off. Clicking Prepare drafts or Check scheduled reels saves the four choices for the open Page, including when a prepare is already running. A missing value stays on. An unchecked box skips only that check. Duplicate reel also applies when Make draft copies one file. One face off skips the reel check. Quiet edges off skips the silence trim. Caption match off skips the caption check. Cover frames, spoken words, and the hook, caption, and tags are still written.

The same form has Facebook and Instagram checks. When a matching YouTube channel is turned on, YouTube is a third check and the hint says the video uploads when its time arrives. Prepare and Check scheduled reels save them for this Page. New drafts, including Make draft, use that saved choice. A missing choice is Facebook and Instagram, or Facebook alone when this Page's row has no Instagram. YouTube is not added to a missing choice. A Page row that does not exist still defaults to both. The stored order is Facebook, then Instagram, then YouTube. Instagram is disabled when this Page has no linked Instagram. The YouTube box is absent when no channel matches, and a saved YouTube choice is ignored until a channel matches again. An empty choice does not start Prepare. With no channel the notice is "Choose Facebook, Instagram, or both." With a channel it is "Choose Facebook, Instagram, or YouTube." Check scheduled reels still runs after saving an empty choice. Threads stays on the strip and is not a choice. An Instagram Reel still goes out as a Story only when Instagram is one of the networks that actually publish, the Reel is not a trial, and the video is 3 to 60 seconds and 100 MB or smaller. A YouTube video is not sent as a Story.

The job:

1. Reads this Page's saved posting slots. Those clocks, in sorted order, are the placement times. If none are saved, better Instagram hours from that Page's analytics snapshot are used. If none parse, the times are 10:00 and 18:00 IST.
2. Walks reel files that are not already the source of a non-cancelled post. Random mode shuffles that list first only when mixing is on. Otherwise, and for the other modes, the order stays newest-first. A count above the number of remaining files stops at the number of files.
3. Places each draft on the next free minute. A minute is taken when any non-cancelled post already uses it. The search looks 120 days ahead. If it runs out, the rest of the batch stops with "No open time in the next few months."
4. Makes each draft. Music is mixed only when that Page's mix switch is on and a folder is set.
5. Prepares each new draft. The reel check, the quiet-edge trim, and the caption check run only when that Page's checkbox for them is on. Frames, cover, spoken words, hook, caption, and tags still run.

While the stage is `fill`, `prepare`, or `recheck`, Planning shows a progress bar and the current step on the yellow banner. The count line still names the file. During `prepare` it says it is checking the reel, then the cover and caption. During `recheck` it says it is checking scheduled reels. The bar is the files already finished, plus a fraction of the file in progress. That fraction is split evenly across the phases this Page will run. The face phase is split again across the frames the vision check looks at. A check that is off does not take a slice. Copying files uses finished drafts out of the batch size and does not split the current file. The step line says what this file is doing now, such as sampling frames, looking at one frame, checking quiet edges, grabbing cover frames, writing the caption, or checking the caption. A short trail under the bar keeps the last few steps for the current file. The page does not reload on a timer during the job. A script asks `GET /planner/progress` about once a second and replaces the banner. That request only reads this Page's prepare status. The 45-second reload stays quiet while the banner is up. When the stage is `done`, the script reloads Planning once. That view shows the result, then clears the status. A prepare result says how many drafts were created. A scheduled check says how many queued reels were checked, and lists a note for each reel that was skipped or flagged. It does not say drafts were created. A job that was still `fill`, `prepare`, or `recheck` when the process starts is marked done with "The prepare stopped. Run it again."

### Check scheduled reels

The same card has a second button, Check scheduled reels. It saves the four checkboxes for the open Page, then checks videos that are already queued for that Page. Drafts, photos, and other Pages are left out. One prepare or scheduled check runs at a time. A second click sets "A prepare is already running."

The caption, hook, tags, cover, publish time, and networks stay. The file in the reel folder is not written. A duplicate is noted with "Duplicate reel." and stays queued. The reel is not compared with itself. One face and quiet edges can change the copy in `media/` that will be published, using the same rules as a new draft. Caption match can add "The caption may not match this reel." and does not clear the caption. A reel whose time is within 2 minutes, or that is no longer queued, is left alone and is not counted as checked. A missing video file is noted and stays queued. A reel that fails the face or length gate is taken out of the queue: its deliveries are cancelled, it returns to the held state, and its note starts with "Held by QC:". Planning updates the progress bar in place while the check runs, then reloads once when it finishes.

### Reel check

The check runs while preparing a new video draft, and again when Check scheduled reels looks at a queued video, and only when this Page's One face box is checked. It runs on the file in `media/`. While preparing a draft, it runs before cover frames are taken. It does not run on a draft that is sitting idle, and the queue thread does not call it. The file in the reel folder is not written. An unchecked box skips the check and does not add a note.

About two frames a second are sampled. YuNet finds every face in those samples, and the reel is kept to one face. Faces are grouped across the whole reel. Two faces in the same sample stay different people unless the boxes sit on top of each other. Across samples, a face joins a person when the aligned picture is close. A face that stays near the same place can join that person with a looser match. The person in the most samples is the reel's face. A tie keeps the larger face. A sample that shows anyone else is bad, including a sample that shows the reel's face and another person together. Samples of only that one face are not bad for this reason. A reel with no face does not fail this part.

- The reel's face is clear when its score is at least 0.85, the box is at least 8% of the frame on both sides, and the box is not clipped on both axes.
- A sample with no face, or only the reel's face when that face fails those tests, is odd.

Between neighbouring samples, the five face landmarks are compared relative to the face box. A frame whose shape sits far from the reel's own shape is treated as odd, so a face that changes shape between frames is looked at even when the detector calls it clear.

Qwen3-VL 8B looks at numbered contact sheets. Each sheet holds up to five consecutive odd frames, plus one sheet of up to three evenly spaced clear frames so a confident detector is spot-checked. The sheets use at most 24 frames for the whole reel. If a sheet cannot be built or the model errors, its frames are counted as not checked. It is asked to list the broken frames for a melted face, half a face, a smear, a face torn away, a hard seam, a face that changes shape or identity between frames, or a mouth and chin that jitter. A normal frame with no person, and a steady clear face, are fine. When a caller supplies a per-frame checker instead, the older single-frame path is used. The reel check waits behind a reply that is already waiting for the local chat. The call that is already running finishes first.

A cut needs at least two bad samples in a row. One bad sample stays in the file. The bad time is removed with ffmpeg, and the audio is trimmed to the same times. The draft note says how many seconds were cut.

If the bad stretches are more than 40% of the reel, or less than one second would remain, the file is left unchanged and the note says the video was left as it is. If the check cannot run, or the cut fails, the draft is still prepared and the note says so. A file that is not inside `media/` is not checked.

The first check keeps one untouched copy of the reel in `media/` and cuts always read from that copy, so the same edits can be re-run without stacking compression. The copy is removed when no edit was needed, when the media is replaced from Create post, clips, subtitles, or an export, or when the draft is deleted.

When a face-recognition model is installed at `models/face_embedding.onnx` (112x112 aligned input), its unit-normalised embedding decides whether two faces are the same person. Without the file, the built-in aligned grey patch is used.

### Quality gate and report

After every check and edit, a reel gets one verdict: `passed`, `review`, or `failed`. A failed reel is held: it leaves the draft strip, its checkbox, Select all, Queue, trial and comment actions, the calendar, and the publish claim path all skip it. It is not deleted. The copy and its report stay until the Page keeps it anyway, checks it again, or deletes it.

A reel fails when the face check could not rescue it (more than 40% bad), when fewer than 2 seconds would remain after the cuts, or when more than 25% of the frames the review planned were never checked. A caption mismatch, a duplicate, a single odd frame, or a small number of unchecked frames makes it `review`: it stays a draft and can still be scheduled. The draft note for a held reel starts with "Held by QC:" followed by the first reason.

Each verdict writes one row to `qc_report`, with the checks, reasons, cut ranges, duration before and after, frames looked at and unchecked, jitter count, model, and prompt version. Studio shows the report for the open draft and a Held by QC panel with each held reel's still, summary, Report, Keep anyway, Check again, and Delete. Planning's side panel says "Held by QC" with a link to the report. Analytics counts held reels apart from drafts and shows a red "N reels held by QC" chip that opens that panel. Keep anyway marks the reel `passed`, records an audit entry, and lets it be scheduled. Check again clears the state and starts one background check on that draft; it runs the Page's four checks over the untouched copy, writes a new report, and the Studio banner shows the step until it finishes. Nothing else can use the prepare lock while it runs. The report can be downloaded as JSON.

A reel is Ready only when it is a draft, has a hook or caption, its note has none of the not-ready marks, and its QC state is not `failed`.

### Cover, hook, and caption

Prepare runs only on a video draft. A missing file or a draft that is no longer a draft is left usable and noted.

Frames: up to five JPEGs, scaled to 480 pixels wide. Offsets are about 1 second, then 20%, 45%, 70%, and 90% of the duration, kept inside the file. Each frame is at least 32 bytes and at most 2 MB.

YuNet looks at the frames first. One clear face becomes the cover, and Gemma is not called. Two or more clear faces: Gemma sees only those frames and breaks the tie. No clear face: Gemma sees every frame, as before. When Prepare runs with the real local model, the five candidates are also shown to the vision check as one numbered sheet; a candidate it marks broken is skipped, and the next clean frame becomes the cover. A test or custom caption model skips that extra call. A bad answer uses the first frame of the set it was shown. A frame that is not a readable JPEG is not treated as a clear face. The user can later pick another saved frame. That writes the cover and the note "Cover frame updated." Only a draft can change its cover. Picking a frame needs at least two saved frames before the buttons appear.

The caption call can include the cover JPEG and a 12-second mono 16 kHz speech excerpt starting one second in, when the file has audio. Whisper small reads that excerpt on the CPU and the prompt can include "Words spoken in the reel". The excerpt is still attached for Gemma. Spoken text is left blank when the Whisper program is missing, the model file is missing or not the full small model, the excerpt is too short, or the program fails. The prompt also includes up to 16 hashtags that already appear on posts with a like count above zero. An empty caption prompt starts with "Write a short Instagram Reel." A saved caption prompt replaces that sentence. Whitespace is collapsed and the text is cut at 800 characters. The model still has to answer with JSON: a hook, a caption, up to 8 tags, and one short question people can answer in a comment. The question is not a hashtag. It is stored only when the draft does not already have one, and it is cut at 120 characters. Liked tags are merged in after the model's tags. The hook is cut at 180 characters. Hook plus caption stay within 2200.

After a hook or caption is written, and when this Page's Caption match box is checked, the same frames are checked once more. An unchecked box skips that call. The note "The caption may not match this reel." is added only when the model says the words describe a place, object, or action that is not in the frames. A missing answer, or a failed call, does not add that note and does not clear the caption. The draft stays a draft. Check scheduled reels uses the same note and does not clear a caption that is already saved.

Text the user has already typed is kept. A hook, caption, tag list, cover, or comment question that is already stored is not replaced by the model. A failed caption call does not clear a question that is already stored. If the draft is deleted or queued before the model returns, the result is discarded.

A failure to grab frames, choose a cover, or write a caption stores a short note and leaves the draft. Instagram publish sends `thumb_offset` only when a cover offset is stored.

The caption prompt is saved on Planning for the open Page. The card is Caption prompt. The box is labeled Prompt, holds 800 characters, and shows an example of a short caption instruction. Save prompt stores it. Clear prompt stores an empty prompt. It is not posted by itself. An empty prompt, including one saved as blank, uses "Write a short Instagram Reel." The prompt saved while a prepare is running is used for drafts that do not yet have a caption.

Duplicate reel runs before the media copy is made, when this Page's Duplicate reel box is checked. An unchecked box still stores the picture hash and does not skip the file. One frame near the middle is hashed. A reel whose hash is within 8 bits of a non-cancelled post on the same Page is skipped with "Duplicate reel." A hash that cannot be computed does not skip the reel. The cover chosen later replaces that hash while the row is still a draft.

After the reel check, and when this Page's Quiet edges box is checked, quiet at the very start or the very end is trimmed when it lasts at least 0.35 seconds. Check scheduled reels uses the same trim on a queued video. An unchecked box leaves the audio untouched. Quiet in the middle stays. The file is left unchanged when the reel is shorter than 2 seconds, less than 1 second would remain, or ffmpeg fails. The note says "Trimmed quiet at the start", "the end", or both.

## 11. Analytics

Insights is the analytics page for the open Page. With no Page turned on it links to Connections. A Page with no linked Instagram still shows its Facebook panel, and the Instagram panel says it is not connected.

Today is the home page. It greets the Page, lists what needs a person (failed posts, reels held by QC, logins that need a reconnect, waiting comments) as marigold bars, the next ten scheduled posts as a reel rail, and the last 30 days with views, followers and engagement rate plus the top reel. Pipeline shows three rails: new clips with Import videos and a Prepare button each, drafts waiting for a look with a Schedule checkbox, and the scheduled queue. The reel folder path is set in Pipeline defaults. Review shows one draft at a time with Skip, Approve and schedule, Edit caption and Change time. Settings is a hub that links Connections, Pipeline defaults, Brand voice, Approvals, Reports, Queue, Library, Plan, Workspace, Account, Members and Activity.

Insights adds a Reels table. Rows are ordered by views, with hook retention, saves per 1,000 views and a ratio against the Page's median views; opening a row explains the comparison and the length and posting hour. Calendar adds a status strip: All, Scheduled, Published, Failed and Drafts. Opening a post on a wide screen shows it in a slide-over drawer with a Close control. Review accepts a right swipe to approve and a left swipe to skip. Pipeline imports local video files into the reel folder. Create offers quick time picks from the saved slots and the model-backed Write with AI action. Today adds derived alerts when weekly reach falls by 30% or more, or when the average skip rate rises by more than 10 points.

Under the title, the strip offers All, Instagram, Facebook, YouTube, and Threads. All is the default. All keeps the Instagram tiles, then the Facebook tiles, and adds a YouTube subscribers tile when a turned-on channel's handle matches this Page's Instagram username. Before a Refresh has stored YouTube numbers, that tile names the channel and says YouTube numbers are not loaded yet. After a Refresh, it shows the stored subscriber count. It does not invent a count, it does not add the other networks together, and it does not put the channel's lifetime views on that strip. Threads is not a tile. The week lines stay on All. When only one of Instagram or Facebook has a stored history, the chart stays followers and views for that network. When both have a history, the chart is one followers line each: Instagram `#6228d7` and Facebook `#1877f2`. YouTube is not a line on that chart. The YouTube chip shows a subscriber line after two saves and does not plot lifetime views as a 30-day series. Instagram or Facebook shows only that network's tiles, trend, and posts. Smart times in Reel Studio are the scheduling recommendation surface. Reply tone, thank-you replies, comment likes, and waiting questions stay on All, Instagram, and Facebook. Threads hides Refresh, those switches, and the waiting list. YouTube hides those switches and the waiting list, and it shows Refresh when a matching channel is connected. Before numbers are stored, YouTube names the matching channel and says numbers are not loaded yet, with empty Subscribers and Views. After Refresh it shows subscribers, the lifetime channel view total, the video count, and up to six recent videos. Each video uses the picture YouTube returned, saved on this computer. The strongest of those videos is Best recent when it has likes, comments, or shares. The others stay under Recent videos. A video can show views, likes, comments, average watch time, watch time, shares, and subscribers gained as Follows. Saves and skip rate are not shown. When the 30-day report is present, a Views, 30 days tile sits beside the lifetime total and does not replace it. That tile is not added to the All strip. If the login cannot read YouTube Analytics, the numbers and pictures stay and the panel says "Reconnect YouTube to load watch time." If Google says the YouTube Analytics API is not turned on, the panel says "Turn on the YouTube Analytics API, then refresh." and does not show the project number. A missing count stays a dash. With no matching channel it says YouTube is not connected yet. Threads says Threads is not connected yet. Refresh updates this Page, its Instagram, and the matching YouTube channel. A YouTube failure stays on the YouTube block and does not discard the Facebook and Instagram numbers.

The background cycle refreshes each turned-on Page whose snapshot is missing, older than 12 hours, or unreadable. History is stored per Page. The snapshot id is that Page's connection id. A snapshot whose every error is a transient network failure is retried after 2 minutes. Those markers are name resolution, temporary failure, timed out, network unreachable, connection refused, and connection reset. Any other error is kept until the 12-hour age or a manual Refresh.

Manual Refresh always fetches the open Page, stores that Page's snapshot, and updates like and comment counts on its latest published deliveries. When a matching YouTube channel is turned on, the same Refresh also asks YouTube for the channel statistics, the latest videos, their pictures, and a 30-day watch report. The report needs the YouTube Analytics permission. Without it, the subscribers, lifetime views, and pictures stay, and the panel asks for a reconnect. Refresh does not upload a video. The page shows the fetch time and says Facebook view counts often lag by a day or two. The YouTube chip says channel views are the lifetime total.

The account tiles use the last 29 days. Under the Updated line, a Last 30 days strip shows the open Page's Instagram numbers and then its Facebook numbers. Waiting questions and complaints come next. A This week panel lists every connected Page. A Last 90 days chart follows when the open Page has at least two stored points. Reply tone, the reply and like switches, and the better-times panel come after the chart. Instagram posts follow. Facebook is the last panel. Each network panel is still labeled "Last 30 days." With no snapshot yet, waiting items stay above the empty message, and the reply switches sit under it.

After the chart, a Rates panel covers the selected range (7, 30, or 90 days). It shows one row per network: engagement, save, and share rate by post reach, follows per 1,000 views, and hook retention (the share who did not skip). Each value is compared with the same number of days before. A rate with no denominator shows a dash. A network that returns no post reach or views is named in a note instead of showing a row of dashes. Reach is the sum of post reach, not unique accounts. Below it, By reel length groups video posts into Under 30s, 30–45s, and 45s+, with reels, average views, watch-through, skip, and engagement. A bucket with fewer than three reels says small sample. Reels with no stored length are counted in a note. Both panels appear for All, Instagram, and Facebook; Threads and YouTube do not show them. Stored post stats and daily points are kept for 24 months.

### This week

One line per connected Page. The open Page is marked open. A Page with a linked Instagram account uses its Instagram points. Otherwise the line uses Facebook. The latest stored point is compared with a point saved between 10 days and 6 days earlier. Followers are the change in the follower count. Views are the change in the stored 30-day view total. Either number is omitted when it is missing. When neither change can be made, the line says "No week yet".

### Last 90 days

The chart is the open Page. Instagram is used when that block is present. Otherwise Facebook is used. Followers are the count at each save. Views are the 30-day total saved at the same time. Each line has its own scale. The legend shows the earliest stored value and the latest one. Fewer than two points for a line hides that line. Both lines hidden hides the chart. `metric_point` rows older than 90 days are deleted on the next analytics save.

### Account tiles

Each connected network shows followers, views, and interactions. Reach is added when the number exists. A missing number is an em dash. Thousands separators are used.

A tile shows a week change only when both the current value and the delta are integers:

- positive: `+N vs last week`
- negative: `-N vs last week`
- zero: `0 vs last week`

View, interaction, and reach deltas are this 7-day window minus the previous 7-day window from Graph. Follower deltas prefer the Graph follower series. When that series did not supply an integer, the page fills the follower delta from local history: the latest follower count stored between 10 days and 6 days before the snapshot. Rolling view and reach totals are not differenced from that history.

A `metric_point` row is written for a network when at least one of followers, views, interactions, or reach is an integer. Rows older than 90 days are deleted in the same save.

### Facebook insight limit

When followers is an integer under 100 and both the view total and the interaction total are missing, the panel shows: "Facebook only returns view and interaction totals for Pages with at least 100 likes. Recent posts are still listed." That empty result is not stored as an error. Per-post Facebook views can also stay empty under the same Meta limit. Likes and comments on those posts still render.

### Recent posts

Each network asks for posts from the last 30 days, newest first, up to 40. The walk uses pages of 25 and stops at the first post older than 30 days. That older post is not included. A repeated cursor, or a page that adds nothing, ends the walk. The screen lists the newest 6. The full window is kept for ranking and is stored.

Facebook fields fall back in steps: full post with reactions, comments, and shares; then picture fields; then id, message, time, and link. A successful empty list does not try the next field list. Likes on that card are the reaction summary count.

Instagram asks for caption, type, product type, time, likes, comments, permalink, and a thumbnail. Video and reels are stored as reels and prefer the thumbnail URL. Other media prefer the media URL. A failed first field list tries a shorter list. An empty success does not.

Pictures are downloaded into `thumbs/` and the HTML points at `/thumbs/`. Meta picture URLs are not put in the page.

Each stored post is one `post_stat` row for that Page, network, and remote id. The row keeps the posted time, a caption clipped to 180 characters, the link, the tile numbers, watch time, skip rate, follows, and whether it is a reel. A later save keeps a number the new fetch did not return. A blank posted time, caption, link, or media kind does not wipe the stored one. Rows whose posted time is older than 90 days are deleted. A blank posted time is kept. Posts with no id are not stored. A refresh that fails to return the window does not delete the rows still inside 90 days. When the snapshot has no window, the page ranks from the stored rows for that Page.

### Per-post tiles

The tile order is Views, Reach, Likes, Comments, Saves, Shares, then Avg watch, Watch time, Skip, and Follows when a Reel returned them. Views, likes, and comments show an integer even when it is 0. Reach, saves, and shares are hidden when they are 0. A missing number is omitted. Views uses a highlighted tile. The row sits under the caption, full width, and uses three columns below 860px.

Numbers come from a separate insights call so a views failure does not wipe reach. The call tries the metric plain, then with `period=lifetime` and `metric_type=total_value`. Posts with no id are skipped.

An Instagram Reel also asks for `ig_reels_avg_watch_time`, `ig_reels_video_view_total_time`, and `follows`, then for `reels_skip_rate`. A miss on those calls does not clear views. Follows is shown when it is an integer, including 0. Average watch and total watch time are milliseconds. Under 10 seconds the label is `N.Ns`. Under a minute it is `Ns`. After that it is `Nm SS`. A skip rate of 1 or below is a fraction and is shown as a percent, so 1 is 100%. A number above 1 and at most 100 is already a percent. A skip above 100 is omitted.

| Network | Views | Reach | Saves and shares |
| --- | --- | --- | --- |
| Instagram | `views`, then `plays` | `reach` on the same media insights call as `saved` and `shares` | `saved` is shown as Saves |
| Facebook | `post_media_view`, then `post_impressions` | `post_impressions_unique` | Shares from the post when that count is an integer |

### Best recent post

Score is likes + comments + saves + shares. Reach and views are not in the score. The highest score in the 30-day window wins. A tie keeps the newer post. A best score of 0 or below leaves every shown post under Recent posts.

The winner is rendered once, under "Best recent", including its comments. When that post is one of the newest six, it is removed from Recent posts and the others stay in their original order. When the winner is older than those six, the six stay and Best recent shows the older post. When the winner is the only shown post, the Recent posts heading is omitted. Comment threads are loaded for the newest six and for that winner when it sits outside the six.

### Hashtags

Instagram only. When this Page has posts it published in the last 30 days, with saved tags and stored stats, the heading is "Your hashtags". Each chip is the tag and the average score of the posts that used it, up to 6. The same post on both networks counts the Instagram stats. The hint says the number is the average of likes, comments, saves, and shares.

When that list is empty, tags are read from captions in the 30-day window, or from the newest posts when no window is stored. The chips are the tags on posts whose score equals the best score, when that score is above 0, up to 6. The heading is "Hashtags on stronger posts". A weaker post's caption can still show its own tags. The chip text is the raw tag. The small-label style capitalizes it visually.

### Better times

When saved Instagram reels from the last 30 days exist, weekday and hour are ranked by views. A reel with no view count uses likes plus comments. Up to three hours are shown as chips, such as a Monday 18:00. The matching weekdays are highlighted. The panel stays "Better recent Instagram times". The hint says the hours come from views on reels saved over the last 30 days.

When no saved reels exist, likes plus comments on the recent Instagram posts are averaged the same way. The hint says the hours come from likes and comments on the recent posts.

One sentence is added when there is a week delta or a label:

- Interactions up, down, or level with last week.
- The first label is called a strong hour.

Beside those chips, up to three more chips show lifetime `online_followers` hours, strongest first, labeled `Online HH:00` with the clock Meta returns and no weekday. A map whose largest count is 0 is omitted. A failure on that call is not a panel error. The hint then adds that followers online is the clock hours Meta reports, without a weekday. The panel is shown when there is an hour label or an online hour.

### Audience

Shown only when Meta returns data. Facebook reads lifetime `page_fans_gender_age` style breakdowns. Instagram reads `follower_demographics` for this month, broken down by city and by age. The line shows up to 3 city labels and 2 age labels. An empty breakdown is omitted, and a network with neither is omitted. Failures on this call are not added to the panel errors.

### Comments on the post

After a successful post list, the newest six posts with an id, and the best post when it is older than those six, each load up to 20 comments. The account's own comments stay in this view. They are labeled "You". Other people show the Instagram username or the Facebook name. Up to 8 comments are shown under that post, newest first, on Best recent and on every post under Recent posts. The thank-you stays under its own comment, so it moves with that comment. A post with no comment text stays a single row. The caption is not repeated above the thread.

If the thread key is missing, the panel says "Refresh to show who wrote on these posts." If a comment read fails, the panel says comments could not be read for that network. There is no separate comments page and no network filter. `/?comments=instagram` still renders both networks.

A reply already stored for that comment id is shown under the comment with a Thanked mark, unless the comment is the account's own.

### Delivery counts

Refresh, and the same step after a background analytics save, updates likes and comments on the 8 newest published deliveries that have a remote id. Instagram reads `like_count` and `comments_count`. Facebook reads `likes.summary(true)` and `comments.summary(true)`. These counts appear on Planning. They are separate from the analytics post tiles.

## 12. Automatic replies

The Analytics page has one row: a checkbox labeled "Send thank-you replies", a Save button, and this hint:

> A short casual reply goes out on its own for a compliment from the last 14 days. It uses their name, stays in the language they wrote in, and shows under that comment. A question or a complaint waits here. Emoji-only and giveaway bait are skipped. Turn this off to stop.

Questions and complaints are listed under "Waiting on you", newest first, up to 8. A skipped comment is not listed. The same pass stores those comments so a later pass does not answer them.

Saving the switch off clears the notice for the open Page. Saving it on starts a pass immediately. The background cycle starts a pass whenever any turned-on Page has its reply switch or its like switch on. Each Page uses its own switch. A pass already running is left alone.

There is no second list of sent replies and no per-comment approval. The reply shows under the comment after the next analytics refresh.

### Which comments

The pass looks at every turned-on Page. For each Page it reads published deliveries from that Page that have a remote id, newest first. The newest 8 are checked on every pass. When more than 24 deliveries exist, the next 16 older ones rotate through the rest, so a long history is still covered without reading every post on every pass. For each chosen post it reads up to 20 comments and keeps those from the last 14 days that have text. It skips that Page's own Instagram username and that Page's own Facebook comments. Comments already present in `comment_reply` or `comment_hold` for that Page are not sent again. The insert is `INSERT OR IGNORE` on the comment id. At most 5 replies are sent per Page per pass.

One model call sorts each new comment. A compliment is answered. A question, a complaint, or a skip is stored and not answered. The prompt includes up to 6 replies already sent on that Page so the same line is not repeated, and it asks for the language of the comment, including Hindi and Hinglish. A missing kind is treated as a compliment, so an answer that only has a reply still sends. An empty comment does not call the model and uses the replacement line.

### Likes

The same panel has a second row: a checkbox labeled "Like comments", a Save button, and a hint that a like goes out on its own, including older comments, that the account's own comments are skipped, and that a complaint is not liked. The switch starts off.

A complaint stored for that Page is not liked. When the reply switch is off, the like pass sorts the comment itself. A complaint is stored and not liked. A question or a skip is stored and then liked. A compliment is liked. If that sort fails, the comment is still liked. When the reply switch is on, the like pass uses the complaint rows already stored and does not sort again.

Saving it on starts a pass. The background cycle runs the pass when any turned-on Page has either switch on. At most 5 likes are sent per Page per pass. A comment already stored in `comment_like` is not liked again.

Facebook likes use `POST /{comment-id}/likes` with the Page token. Instagram likes use `POST /{ig-user-id}/likes` with the user token and `comment_id`. The age cutoff used for replies does not apply to likes. The pass still reads the first 20 comments on each chosen post. A permission failure on one network does not stop the other network. Instagram-only refusal stores "Meta refused the Instagram like. This login can read comments, but it is not allowed to like them yet." Facebook-only refusal names Facebook the same way. Both networks store "Meta refused the like. This login can read comments, but it is not allowed to like them yet." A pass that does send likes, while one network is refused, keeps the liked count and adds which network is not allowed. None of these notices ask for a reconnect. A post Meta can no longer load is skipped. Instagram likes need `instagram_manage_engagement`. The login requests it. A token saved before that scope was added does not include it until that login is completed again. When Instagram returns an internal error instead of a permission refusal, the notice is "Instagram could not save the like. Meta returned an internal error." That sentence does not ask for a reconnect. A later pass that likes comments, or that finds nothing to like, clears it.

### The line

The model is asked for one public reply a person would type on a phone. With no saved tone, that request is casual, funny, a little witty, one or two short sentences, the name used once, and one emoji such as a laugh, a smile, or a sparkle. A saved reply tone for that Page replaces those sentences. The prompt still says to reply in the language of the comment, not to sound like a consultant, a brand, or a generated reply, and not to flirt, compliment a body, or use a pet name. The answer must be JSON with a `kind` and a `reply`. `kind` is compliment, question, complaint, or skip. The reply text is used only for a compliment.

Analytics shows a Reply tone box under the reply switches, before the Updated line. The box is a prompt of up to 800 characters, saved for the open Page only. An empty save clears it. One Page's prompt does not change another's. An empty prompt keeps the built-in casual tone. Saving the prompt does not send a reply.

An Instagram author is used only when the handle matches 1–30 letters, numbers, dots, or underscores. It is prefixed with `@`. A Facebook name has tags stripped, then keeps letters, numbers, spaces, apostrophes, periods, and hyphens, up to 40 characters, and must contain a letter. Otherwise no name is added, and the model is told not to invent one.

The mention is prefixed when the body does not already contain it. The first letter is lowercased unless the body starts with "I ". The result is cut at 220 characters.

The whole model line is replaced when it is empty or contains any of: flirt, babe, sexy, kiss, darling, gorgeous, cutie, love you, honey, sweetheart, kind words, means a lot, means the world, so glad, glad you, resonated, your support, thank you so much, thanks so much, warms my heart, i appreciate, delighted, thank you for. The check runs on the model text before the name is added.

The replacement line is exactly:

`Okay you win, this comment made my whole day 😂`

That line is used only when the model answers with an empty or rejected line. If the model call itself fails, the comment is left unanswered and the next pass tries again. Analytics then says "Replies are waiting. The local model is not answering." A later pass that sends a reply replaces that notice. A pass that does not call the model leaves the notice in place.

A surviving line with no emoji in the pictographic or miscellaneous-symbol ranges gets ` 😄` appended, then the 220-character cut. An empty comment skips the model and uses the replacement line, still addressed when a name is safe.

One local chat runs at a time. A reply that is waiting runs before the next prepare, reel-check, or voice-note call. The call already in progress finishes first. Whisper does not take that turn. The queue thread still does not call the model.

The old "A note on recent posts" panel is not shown. The daily pass that wrote it does not run. A note already stored is left in place and is not displayed.

### Notices

- One send: `Thanked 1 comment.`
- Several sends: `Thanked N comments.`
- A reply was refused for permission: `Meta refused the thank-you. This login can read comments, but it is not allowed to reply yet.`

That failure notice does not ask the user to reconnect. A post Meta can no longer load is skipped and does not count as a permission refusal. A later pass with nothing new and no permission error clears that refusal sentence. Any other previous notice stays as it was.

## 13. Data model

| Table | Contents |
| --- | --- |
| `connection` | One row per Facebook Page. The id stays with that Page. `active` is 1 while the Page is in the menu. Page id is unique. Page name, Page token, Instagram id and username, that Page's user token, expiry, and refresh token, the next renewal time and attempt count, the Facebook person's id and name, and updated time. The id is not shown. |
| `pending_login` | One row, id 1, while the user is choosing Pages. It also holds that Facebook person's id and name. |
| `post` | Caption, hook, tags, media path and kind, public image URL, networks, publish time, status, error, audio label, source file name, prepare note, frame times, cover offset, frame hash, trial (`manual`, `performance`, or blank), the comment question, the ask-for-a-comment flag, the Page id, worker lease owner and expiry, created and updated times. |
| `delivery` | Network, status, remote id, Instagram container id or Facebook Reel id, error, attempt count, next automatic attempt time, error kind (`transient` or `permanent`), likes, comments, views, updated time. Unique per post and network. An Instagram Story is a separate `instagram_story` row. That row does not change the post status, and its error is not copied onto the post. |
| `media_file` | Stored file name, Page, workspace, kind, size, SHA-256, tags, created time. |
| `post_variant` | Per-post, per-network caption, hook, media, public URL, settings, and timestamps. |
| `post_approval` | Append-only draft approval events: version, status, comment, content fingerprint, actor, and time. |
| `campaign` | Workspace campaign name, colour, date range, and timestamps. |
| `metric_snapshot` | One row per Page. The id is the connection id. Analytics JSON and the fetch time. |
| `metric_point` | Follower, view, interaction, and reach samples for a Page, pruned after 90 days. |
| `post_stat` | One row per Page, network, and remote post. Posted time, a short caption, link, tile numbers, watch time, skip rate, follows, media kind, and fetch time. A later save keeps a number the new fetch missed. Posted times older than 90 days are pruned. |
| `brand_source` | Per-Page approved knowledge source: title, kind, optional file name, plain text, character count, and timestamps. Listing, retrieval, and deletion are scoped to one workspace and Page. |
| `app_state` | The settings in section 4, including the per-Page copies. |
| `hashtag_set` | Name, body, the Page id, created time. |
| `comment_reply` | Comment id (unique), network, remote post id, message, created time. |
| `comment_like` | Comment id (unique), network, remote post id, created time. |
| `comment_hold` | Comment id (unique), the Page id, network, remote post id, kind (`question`, `complaint`, or `skip`), body, author, created time. |
| `comment_suggestion` | Human-reviewed AI reply for a waiting comment: body, sentiment, sensitive flag, reason, and timestamps. Unique per workspace, Page, and comment. |
| `schema_migrations` | Applied schema version and time. Version 1 is the original baseline, version 2 adds the auth tables, version 3 adds password reset tokens, version 4 adds account events and the deletion marker, version 5 adds workspaces and workspace ids, version 6 adds the audit log, version 7 adds durable jobs, version 8 adds publishing attempts, version 9 adds media metadata, version 10 adds media dimensions and duration, and version 11 adds per-destination variants, and version 12 adds draft approvals, and version 13 adds campaigns, and version 14 adds account scope to campaigns and approvals, and version 15 adds clip segments, and version 16 adds subtitles, and version 17 adds brand profiles, and version 18 adds brand knowledge sources, and version 19 adds repurpose source links, and version 20 adds workspace plans, and version 21 adds reviewed comment suggestions; `PRAGMA user_version` mirrors the highest applied version. |
| `user` | Email (unique), salted scrypt password hash, email verification time, deletion request time, disabled time, created and updated times. |
| `email_verification` | User id, hashed one-use token, expiry, used time, created time. |
| `password_reset` | User id, hashed one-use reset token, expiry, used time, created time. |
| `account_event` | Account event kind, user id, workspace id, detail, time, and IP. A deletion request is recorded here. |
| `workspace` | Name, logo URL, timezone, language, preferences JSON, plan, creator, created and updated times. |
| `workspace_member` | Workspace id, user id, role (`owner`, `admin`, `editor`, `analyst`, `viewer`), created and updated times. Unique per workspace and user. |
| `audit_log` | Workspace id, user id, action, target, detail, IP, and time for sensitive account, workspace, member, connection, post, and publish actions. |
| `job` | Durable background job kind, workspace, dedupe key, payload, status, run time, attempts, lease owner/expiry, last error, and timestamps. |
| `delivery_attempt` | One row per publishing attempt: workspace, post, network, phase, remote id, container id, error, error kind, and timestamps. |

Every Page, post, delivery, media, analytics, hashtag, comment, account event, pending login, and session row carries a `workspace_id`. The request scope selects one workspace. `app_state`, `schema_migrations`, `workspace`, and `workspace_member` are the only global/auth tables.
| `session` | User id, hashed session token, CSRF value, created/expires/last-seen times, revoked time, IP, user agent. |

## 14. Files on disk

| Path | Kept in git | Contents |
| --- | --- | --- |
| `server.py` | Yes | The app |
| `database.py` | Yes | Database layer: SQLite migrations, pg8000 adapter, PostgreSQL pool |
| `auth.py` | Yes | Users, password hashes, email verification, and sessions |
| `jobs.py` | Yes | Durable background job queue |
| `attempts.py` | Yes | Publishing attempt/idempotency ledger |
| `approvals.py` | Yes | Draft approval workflow |
| `capabilities.py` | Yes | Platform capability registry |
| `crypto.py` | Yes | Fernet token encryption and key handling |
| `presets.py` | Yes | Versioned Reel export presets |
| `object_store.py` | Yes | Content-addressed local/S3 object store |
| `sync_media_objects.py` | Yes | Populate and verify media objects |
| `key_backup.py` | Yes | Passphrase-encrypted key export/import |
| `encrypt_tokens.py` | Yes | Encrypt existing tokens or check for plaintext |
| `encrypt_sqlite_tokens.py` | Yes | Encrypt tokens in SQLite rollback files |
| `backup_verify.py` | Yes | Standalone backup checker |
| `postgres_schema.sql` | Yes | Typed target PostgreSQL schema (INF-001) |
| `postgres_schema_compat.sql` | Yes | SQLite-compatible PostgreSQL staging schema |
| `migrate_to_postgres.py` | Yes | SQLite export and PostgreSQL COPY/verify tooling |
| `backup_postgres.py` | Yes | Daily pg_dump, verification, and pCloud copy |
| `backup_media_offsite.py` | Yes | Weekly media copy to pCloud |
| `postgres_readcheck.py` | Yes | Read-only live PostgreSQL page/count check |
| `postgres_smoke.py` | Yes | Write-capable PostgreSQL smoke test (rehearsal only) |
| `postgres_stage_server.py` | Yes | HTTP crawl against a rehearsal database |
| `POSTGRES-CUTOVER.md` | Yes | Live PostgreSQL runbook, backup/restore, and rollback |
| `INF-005-TOKEN-ENCRYPTION.md` | Yes | Token encryption, key custody, rotation, and recovery |
| `INF-001-POSTGRES-MIGRATION.md` | Yes | PostgreSQL migration history and tooling |
| `INF-002-DURABLE-JOBS.md` | Yes | Durable job queue runbook |
| `PUB-002b-IDEMPOTENCY.md` | Yes | Publishing attempt/idempotency runbook |
| `PUB-001-QUEUE-DASHBOARD.md` | Yes | Publishing queue dashboard notes |
| `CMP-002-VARIANTS.md` | Yes | Per-destination variant notes |
| `COL-001-APPROVALS.md` | Yes | Draft approval workflow notes |
| `CMP-003-PREVIEWS.md` | Yes | Platform preview notes |
| `CAL-001-CALENDAR-VIEWS.md` | Yes | Day and list calendar notes |
| `CMP-001-PUBLISH-NOW.md` | Yes | Composer publish-mode notes |
| `CAL-003-CAMPAIGNS.md` | Yes | Campaign organization notes |
| `UI-002-NAVIGATION-SHELL.md` | Yes | Navigation shell notes |
| `UI-001-DESIGN-SYSTEM.md` | Yes | Theme tokens, dark mode, and component classes |
| `INF-003-OBJECT-STORAGE.md` | Yes | Content-addressed media store and S3 adapter |
| `REEL-STUDIO-HUB.md` | Yes | Reel Studio workspace hub notes |
| `WKS-003-ACCOUNT-SCOPE.md` | Yes | Page/account isolation inside a workspace |
| `REEL-010-EXPORT-PRESETS.md` | Yes | Platform export preset notes |
| `REEL-005-CLIP-EDITOR.md` | Yes | Clip trimming/ordering notes |
| `REEL-006-SUBTITLES.md` | Yes | Transcription and subtitle notes |
| `REEL-004-AI-IDEAS.md` | Yes | AI Reel ideas/storyboard notes |
| `AI-001-002-BRAND.md` | Yes | Per-Page brand profile and voice |
| `AI-003-BRAND-KNOWLEDGE.md` | Yes | Per-Page brand knowledge sources and retrieval |
| `AI-005-CONTENT-REPURPOSING.md` | Yes | Source-linked platform variants from a draft, post, or brief |
| `BILL-001-SUBSCRIPTION-PLANS.md` | Yes | Workspace plans, usage, and entitlement enforcement |
| `ENG-003-AI-REPLY-SUGGESTIONS.md` | Yes | Reviewed reply suggestions for waiting comments |
| `RPT-001-REPORT-BUILDER.md` | Yes | Analytics report builder notes |
| `AI-004-CAPTION-GENERATOR.md` | Yes | Composer AI caption notes |
| `AI-009-SMART-TIMES.md` | Yes | Smart scheduling recommendation notes |
| `CMP-004-MEDIA-VALIDATION.md` | Yes | Media/platform validation notes |
| `test_mvp.py` | Yes | Feature tests |
| `README.md`, `SPEC.md` | Yes | This documentation |
| `.gitignore` | Yes | Ignores secrets and generated files |
| `.env` | No | Meta app settings |
| `certs/` | No | TLS certificate and key |
| `data.sqlite` and its WAL/SHM files | No | Frozen SQLite rollback copy |
| `media/` | No | Uploads and mixed videos, directory mode 700 |
| `thumbs/` | No | Frames and cached pictures, directory mode 700, files mode 600 |
| `backups/` | No | PostgreSQL dumps in `backups/postgres/`, SQLite copies, and media snapshots; directory mode 700 |
| `logs/` | No | `poster.log`, rotated at 2 MB, directory mode 700 |
| `.vendor/` | No | OpenCV, NumPy, and the Whisper command |
| `models/` | No | The YuNet face model and the Whisper small model |

Thumbnail bytes written by the app must be JPEG, between 32 bytes and 2 MB.

## 15. Tests

`python3 test_mvp.py` from this folder runs the suite. It forces SQLite even when `.env` points at PostgreSQL, uses an in-memory database, and uses fake HTTP handlers. Tokens in the tests are placeholders. The suite covers compose rules, OAuth state matching, publish branching, the queue and crash recovery, planner placement, music and reel path checks, prepare text retention, the reel check's cut rules, analytics math and tiles, comment threads, the casual reply rules including the replacement line and the permission notice, and separate Pages that do not share a screen, a folder, a queue, or a reply pass.

A passing run prints `OK`. The current file contains 418 test methods. PostgreSQL-specific checks are `postgres_readcheck.py` (read-only, live-safe) and `postgres_smoke.py` (write-capable, rehearsal-only). The tests do not call the live Page, do not send a reply, do not open the folder window, and do not read the reel folder used by the running app. They also cover comment sorting, the caption check, the Ready mark, a duplicate reel, one face per reel, optional quality checks, a scheduled reel that keeps its caption and time, the prepare progress bar, a read-only updates check, spoken words in the caption prompt, the caption prompt for Prepare, the reply-tone prompt, Instagram hashtags as the first comment, a waiting reply running before the next prepare call, a mounted drive as an allowed folder, the folder window filling the box, Reel watch time and skip rate, the 30-day ranking, the 90-day chart, hashtags from posts this app published, a week line for every Page, trial Reels, the comment prompt, an Instagram Story with each eligible Reel, dragging a draft or queued post onto another day, a second Facebook login whose token stays on its own Pages, the Connections page, and YouTube, LinkedIn, and X logins that do not call Meta, a creator's Analytics and Planning across All, Instagram, Facebook, YouTube, and Threads, and Facebook, Instagram, and YouTube checks on Prepare and on each draft, a YouTube Refresh that stores subscribers, lifetime views, pictures, watch time, and recent videos, and a YouTube upload of the stored video when its time arrives, an Instagram processing blip that keeps the same upload, and a YouTube renewal that tries a name-lookup failure again.

The suite also covers automatic publish retry and backoff, the retry budget, a permanent failure that is not retried, per-network retry that preserves a published delivery, a permanently failed network that still lets another network retry, a failed network that still leaves a queued network claimable, the schema version and adoption of an existing database, password hashes, registration, one-use email verification, password reset, account settings, email/password changes, session revocation, deletion requests, workspace ownership, membership roles, workspace switching, cross-workspace post/media/compose/queue/delete refusal, security headers, browser upload content checks, audit events, durable job claims/leases/retries, publishing attempt phases and uncertain-state blocking, queue dashboard diagnostics, needs-attention panel, media library upload/tags/search/duplicate checks, bulk import isolation, draggable unscheduled drafts, workspace activity history, workspace overview counts, platform capability and media-limit checks, per-destination variants, draft approval, platform previews, day/list calendar views, publish-now mode, campaign labels, role-aware navigation, dark theme/design tokens, durable publish jobs, content-addressed media objects, Reel Studio hub, export presets, clip trimming/ordering, subtitles, AI Reel ideas, brand memory, brand knowledge retrieval and deletion isolation, content repurposing with source links and connected-platform limits, plan usage and entitlement enforcement, reviewed reply suggestions with sensitive-case escalation, analytics reports, composer AI captions, smart scheduling recommendations, Page-level account isolation, token encryption at rest, passphrase key backup, per-destination cancellation in the queue, login/session rotation, logout, expired sessions, cross-origin POST refusal, login throttling, token renewal backoff without an hourly gate, a Facebook Reel resumed without a second upload, inactive Pages left in the queue, `HEAD`/`Range`/`ETag` file responses, the media and thumbnail cache policy, backup creation and restore, backup retention, the health payload, and catch-up policy.

## 16. Operational notes

- Keep a single process on port 8000.
- SQLite schema migrations run once per process through `database.py`. `schema_migrations` records each applied version and `PRAGMA user_version` mirrors it. PostgreSQL schema changes are applied by the migration tooling; the app only reads the installed schema.
- The live database is the local Docker container `socreeel-postgres`. It restarts with Docker, keeps data in `socreeel-pgdata`, and listens only on `127.0.0.1:5433`.
- `SOCREEL_DATABASE_URL` in `.env` switches the app to PostgreSQL. Removing it and restarting returns to the frozen `data.sqlite` rollback copy.
- Provider tokens are encrypted at rest with `enc:v1:` Fernet ciphertext. The key is `~/.config/socreeel/token.key` (mode 0600), outside the app folder. `python3 encrypt_tokens.py --check` must report zero plaintext values. `python3 key_backup.py export` writes a passphrase-encrypted copy to pCloud; losing both the key and passphrase means reconnecting the social accounts.
- Restart the service only when this code has changed, prepare is idle, nothing is `publishing`, and no queued post is already due. A restart with the reply switch on starts a reply pass. Comments already stored are not sent again. The service stops with `SIGTERM` and is given 120 seconds.
- PostgreSQL restore: stop the service, restore the chosen dump into `socreeel` (or a test database first), then start. The full commands and the SQLite rollback path are in `POSTGRES-CUTOVER.md`.
- `/healthz` shows queue counts, database integrity, backup age, and disk space. A missing backup or one older than 48 hours makes it return 503. `logs/poster.log` holds publish outcomes and retries.
- A transient publish failure is retried automatically. Only a failure that stays failed needs a person. A post that shows `retrying` has its next attempt time beside the network.
- A media response is cached for a year by file name; thumbnails revalidate. A phone that asks for a byte range receives a 206.
- Set `POSTER_CATCH_UP_MINUTES` in the service environment if a long stop should mark missed posts instead of trying them all when the app returns. The default `0` keeps the old catch-up behavior.
- Do not commit `.env`, the database, certificates, `media/`, `thumbs/`, `backups/`, `logs/`, `.vendor/`, or `models/`.
- Reel and music folders must stay inside `/home/prateekdwivedi` or on a mounted drive.
- Covers, captions, and replies use `gemma4:12b`. The reel check uses `qwen3-vl:8b`. Whisper small runs on the CPU and does not use Ollama. One local chat runs at a time, and a waiting reply goes first. The queue must not wait on either model. Prepare and replies already run on their own threads.
