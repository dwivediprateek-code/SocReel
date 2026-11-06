# Personal Poster feature spec

This document describes the app as it behaves in `server.py`. It is the feature list for the local build. It does not describe work that was considered and left out.

## 1. Product

Personal Poster is a one-person social planner. It serves the Facebook Pages from one Meta login, and the Instagram professional account linked to each Page. The browser talks only to this computer. The screen shows one Page at a time. The queue publishes every Page that is still turned on.

The product covers five jobs:

1. Connect that Meta login, keep every chosen Page, and keep the token fresh.
2. Compose a Facebook post, an Instagram post, or both, and put it on a queue.
3. Publish the queue on a timer, including Facebook and Instagram video.
4. Turn videos in a local folder into dated drafts, with optional music, covers, hooks, and captions.
5. Show recent performance, comments, and a casual automatic reply.

The clock is Asia/Kolkata. Stored timestamps are UTC. Datetime fields on the forms are India time with no timezone suffix.

The shell is a compact planner: a dark top bar, an account menu, three pages, white cards, and a lime accent. The layout collapses at 860px. Analytics keeps its summary tiles in one column below that width. Post stat tiles use three columns below that width. Every page asks `/updates` every 45 seconds. The reply is a short version of posts, deliveries, metrics, and stored replies. The page reloads when that version changes, unless the tab is hidden, a field is focused, or the user has typed or changed a control. The check only reads.

## 2. Outside this app

These are boundaries of the current product:

- One Facebook login. Every Page that login manages can be saved, with the Instagram account linked to that Page. A second Facebook user, an Instagram account that is not linked to a Page, and one-click cross-posting are outside this app.
- A Page can be hidden. Hiding it keeps its posts and settings and removes it from the menu until it is chosen again.
- No local password. Anything that can open `https://localhost:8000` on this machine can use the app.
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
| Bind | `127.0.0.1:8000` with TLS. |
| Certificate | `certs/cert.pem` and `certs/key.pem`. Missing files stop startup. |
| Database | `data.sqlite`, WAL, busy timeout 5 seconds, file mode 600. |
| Queue thread | Daemon thread `personal-poster-queue`. Each cycle publishes due posts, may renew the token, may refresh analytics, and may start replies. Then it waits 30 seconds, or wakes sooner after a queue or a retry. |
| Prepare thread | Daemon thread `personal-poster-prepare`. One prepare at a time. |
| Reply thread | Daemon thread `personal-poster-thanks`. One pass at a time. It does not block the queue. |
| Model | Ollama `POST http://127.0.0.1:11434/api/chat`, model `gemma4:12b`, JSON format, thinking off, timeout 90 seconds. |
| Media tools | `ffmpeg` and `ffprobe` on `PATH`. A missing ffmpeg is reported and does not crash the server. |
| Service | User unit `personal-poster.service`. Restart on failure after 3 seconds. Working directory is the app folder. The unit stops when the user session ends unless linger is enabled. |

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
| `voice_note` | Older caption voice. It is no longer edited. Until this Page saves or clears the caption prompt, it is still used as "Write in this voice" |
| `voice_notice` | Older one-shot message. It is no longer shown |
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
| `token_checked_on` | IST date of the last renewal attempt |
| `token_notice` | Last renewal failure |

The planner keys and `comment_scan` are stored per Page. The first saved Page also keeps the original unscoped keys, so an older database still applies to that Page. A later Page does not read those unscoped keys. `token_checked_on` and `token_notice` stay global. `account_id` is the Page currently open. `legacy_account` records the first saved Page and is written once.

## 5. Pages and routes

Unknown paths return 404. Successful HTML is `no-store`.

### GET

| Path | Page |
| --- | --- |
| `/` | Analytics, or the connect panel when no Page is saved |
| `/compose` | Create post. `?id=` edits a draft or a queued post. `?day=YYYY-MM-DD` prefills that day at the first slot, or 18:00. `?slot=next` prefills the next open slot. `?media=` reuses a saved file. |
| `/schedule` | Planning. `?post=` opens a post. `?select=all` checks every draft. `?view=month` shows four weeks. After Browse, `?use=reel` or `?use=music` with `?path=` fills that box and does not save it. |
| `/media/{name}` | A stored upload. The name must be 16 hex characters, a dot, and an extension. |
| `/thumbs/{name}` | A cached picture. The name must be 20 hex characters and end in `.jpg`, `.png`, or `.webp`. |
| `/auth/meta/start` | Starts Facebook Login. |
| `/auth/meta/callback` | Finishes Facebook Login. |

### POST

| Path | Action |
| --- | --- |
| `/auth/meta/choose` | Saves the ticked Pages after a multi-Page login. |
| `/account` | Opens the Page chosen in the top-bar menu. |

The account menu is a POST form. It lists each turned-on Page as the Page name and `@instagram` username, with an Open button. It is not a script. Create post and Planning send the browser to `/schedule` for the newly opened Page. Every other page sends it to `/`. The choice is the `account_id` setting and survives a refresh. If that Page is hidden or missing, the first turned-on Page is used. With one Page the menu is still shown. The menu is filled on a real request. Rendering a page by itself does not open the database.
| `/compose` | Saves a draft or queues a post. |
| `/posts/action` | `cancel`, `retry`, or `duplicate`. |
| `/analytics/refresh` | Pulls analytics, then redirects home. |
| `/analytics/thanks` | Saves the reply switch. |
| `/analytics/tone` | Saves the reply-tone prompt for the open Page. |
| `/analytics/likes` | Saves the like switch. |
| `/planner/settings` | Slots, folders, music, one reel draft, prepare, the caption prompt, cover, queue, or delete. |
| `/planner/browse` | Opens the computer's folder window for the reel folder or the music folder. A choice redirects back with the path filled in and does not save it. Cancel leaves the box as it was. |
| `/compose/browse` | Opens the computer's file window for a photo or video. A choice returns to Create post with that file selected. |
| `/hashtags` | Saves or deletes a hashtag set. |

Request bodies larger than 100 MB plus 2 MB are rejected. Uploaded files themselves are capped at 100 MB.

## 6. Connect Meta

`/auth/meta/start` sends the browser to the Facebook dialog. A random `state` is stored in an `HttpOnly`, `Secure`, `SameSite=Lax` cookie named `meta_state` for 10 minutes. The callback rejects a missing or mismatched state, a missing code, and an error from Meta.

The code is exchanged for a short-lived user token and then for a long-lived user token. Pages come from `me/accounts` with the Page token and `instagram_business_account{id,username}`, up to 100 Pages.

- No Pages: the connect-failed page says the account needs a Page you manage.
- One Page: it is saved and the browser returns to Analytics. Other saved Pages are left as they are.
- Several Pages: the list is held in `pending_login` until the user ticks the Pages to keep. The page says "Choose the Pages to connect" and each row is a checkbox. A Page already turned on is pre-checked. If none of the listed Pages are already saved, every box starts checked. Each label includes the linked Instagram username when Meta sent one, or says there is no linked Instagram.

Saving writes one `connection` row per ticked Page. The id follows the Page, so ticking a Page again updates that same row and turns it on. A listed Page left unticked is hidden (`active` 0) and stays in the database, so its posts are not orphaned. A Page that was not in this login's list is left alone. The pending login is deleted when the first ticked Page is saved. Zero boxes says "Choose at least one Page." An unknown Page says it was not in the list. Choosing after the pending login is gone says the list expired.

Reconnect is the same button and the same start URL. It refreshes tokens for the saved Pages that this login still returns.

A Page with no linked Instagram still appears. Instagram controls stay empty and disabled.

When the user token expires inside 10 days, opening the app or the background cycle tries to renew it once per IST day. Renewal exchanges the user token from the first saved row, reloads Pages, and updates every saved Page that is still in that list. A refresh does not turn a hidden Page back on. A Page missing from the list keeps its existing token. If the first saved Page is missing, the notice is "Could not renew the Meta login: The saved Page was not in the renewed login." A failure is stored as a warning. The warning names the expiry in India time when the login is inside that 10-day window and has not failed renewal.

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

Statuses are `draft`, `queued`, `publishing`, `published`, `failed`, and `cancelled`.

Each chosen network has one `delivery` row, unique per post and network. The post status is derived from its deliveries:

| Delivery state | Post status |
| --- | --- |
| Every delivery published | `published` |
| Any delivery failed | `failed` |
| Every delivery cancelled | `cancelled` |
| Any delivery still publishing | `publishing` |
| Anything else | `queued` |

The post error is the joined delivery errors, cut to 500 characters.

| Action | Rule |
| --- | --- |
| Discard | Cancels a `queued` or `draft` post. Only deliveries that are still `queued` become `cancelled`. A published post cannot be discarded. |
| Retry | Only a `failed` post. Failed deliveries return to `queued`, the time becomes now, and the queue wakes. |
| Duplicate | Copies caption, hook, tags, media, cover, frames, and audio label into a new draft on the same Page. The copy has no deliveries. Frame and cover thumbs are copied. |
| Delete | Hard-deletes `draft` rows only, plus their deliveries. Unused media and thumbs are removed. Media still used by another post is kept. |
| Edit | Draft or queued only. |

Published deliveries are left alone on a later retry. A delivery that is already `published` is skipped when the post is claimed again.

## 9. Queue and publish

The worker claims due rows with `status = queued` and `publish_at` at or before the current UTC minute, oldest first. The claim is not limited to the Page on screen. The claim sets the post to `publishing` only if it is still `queued`. Publish then loads that post's Page. If the Page is missing or hidden, the post goes back to `queued` and is not marked failed. The clock does not follow the menu.

A row left in `publishing` by a crash is put back to `queued` at the start of the next cycle, then claimed again. Instagram keeps a saved container id so a retry can finish the same container when Meta still has it.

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
| Video | A `REELS` container with resumable upload. When a cover offset is stored, `thumb_offset` is that many milliseconds. The file is uploaded, the container is polled until `FINISHED` or `PUBLISHED` (40 tries, 3 seconds apart), then `media_publish`. A container in `ERROR` or `EXPIRED` is created again. |
| Photo | `image_url` must be a public `https` URL, either the pasted URL or `{META_PUBLIC_BASE_URL}/media/{file}`. Same container wait, then `media_publish`. |

Instagram's caption is the hook and the caption only. Tags that are not already written as hashtags in that text are posted as the first comment after `media_publish`. A post with no extra tags does not make that call. If the comment fails, the publish still counts as published and the error is printed. Facebook still sends the full text, including those tags.

One network failing still attempts the other. The failed delivery stores the scrubbed error. The Schedule side panel shows the network, the delivery status, the error, and any like and comment counts stored on that delivery.

## 10. Planning

Planning leads with the calendar. Under it are drafts, the all-posts list with a side panel, and the library.

### Calendar

The week starts on Monday in India time. Week is one row. Month is `?view=month`: four Monday weeks, 28 days, headed "This month" with the date range. The first day of each month row shows the month name.

Today is marked. Earlier days are marked past. A weekday that appears in the better Instagram hours is marked good. Cancelled posts are hidden. A draft appears on the calendar only when its time is more than about one minute ahead. Each card shows the time, the song name when one was mixed, and the hook, caption, song, or media kind.

Clicking a day name opens Create post on that date. Clicking a card opens the side panel and keeps the week or month and the select-all state.

### Tag mix

Tags on non-cancelled posts inside the visible week, or the 28 month days, are counted. The chips sit above the calendar. An empty mix asks for a tagged post.

### All posts

The list shows every non-draft, non-cancelled post, including posts outside the calendar window. The side panel shows the open post, its time, tags, music label, delivery results, and actions. A draft that is ready also shows a Ready mark next to its status. A local video plays there in a 9:16 frame, the shape of an Instagram Reel. The frame is no wider than the panel and no wider than `68vh` times 9/16, so the height follows that ratio and stays on screen. The video uses `object-fit: contain`, so the whole picture stays visible, and the cover still is the poster. Calendar cards and draft cards keep a still image. With nothing selected the panel tells the user to pick a post or a day.

### Draft strip

Every current draft is listed, with its cover, hook or caption, song, and time when the time is in the future. A draft is marked Ready when it has a hook or a caption and its prepare note does not say the check failed, the video was left as it is, the caption may not match, the file is missing, or frames were not checked. "Cover frame updated." still counts as ready. An empty note with a caption is ready. Ready is a mark only. It does not change the status and it does not queue the draft. Select all is the GET link `/schedule?select=all`. While a prepare is in `fill` or `prepare`, the queue and delete controls are replaced by a note that the queue stays off until prepare finishes. Per-card Delete posts its own form so it does not submit the checkboxes.

Queue checked drafts:

- Only a `draft` can be queued.
- The time must be more than about one minute ahead.
- The networks must be Facebook, Instagram, or both.
- A new delivery row is inserted, or an unpublished delivery is set back to `queued`.
- A successful queue wakes the worker.
- The notice reports how many were queued and the first reasons any were skipped.

Delete checked drafts uses the hard-delete rule above.

### Posting slots

The slots field accepts clock times. Up to 8 unique `HH:MM` values are stored. Create post's "Next slot" looks ahead 8 days for the next saved time that is more than one minute away. If no slots are saved, that prefill uses 18:00.

### Hashtag sets

A set needs a name and a body. The name is cut at 40 characters and the body at 500. Sets belong to the open Page. They are listed by name and can be deleted. They are insert helpers on Create post. They are separate from the tags stored on a post.

### Reel folder

The folder must resolve inside `/home/prateekdwivedi` or on a mounted drive under `/mnt`, `/media`, `/run/media`, or a desktop `gvfs` mount. An empty setting is allowed. `/tmp` and other system folders are rejected. The message says the folder has to stay inside the home directory or on a mounted drive. A path that is not a directory is rejected. The same path cannot be the reel folder or the music folder of another Page, including a hidden Page. The message is "Another account already uses that folder." An empty path is not a conflict. One Page may use the same folder for reels and music. Each Page has its own folder, volumes, next track, song choice, mix switch, and caption prompt.

The folder box has a Browse button. It posts to `/planner/browse` and opens the computer's folder window on this login's desktop. The window starts in the saved folder when that folder is allowed, otherwise in the home directory. Choosing a folder fills the box and does not write the setting. Save folder still does. Cancel leaves the box unchanged. A folder outside home and the mounted drives is refused. If the window cannot open, Planning says "The folder window could not open." Planning stays free of page script.

The list under the form shows the newest 24 video files once the browser is closed. Directories, unreadable entries, and symlinks whose target leaves the folder are skipped. Prepare uses the same filter with no 24-file cap.

Make draft:

- Copies that one video into `media/`. When mixing is on for that Page, a song is mixed in first.
- Creates a draft for both Facebook and Instagram.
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

Prepare is a background job for the Page that was open when it was clicked. The form offers 7 or 14 reels. Any other count becomes 7. One prepare runs at a time on this computer. A second prepare, from any Page, sets that Page's notice to "A prepare is already running." The other Page's Planning screen stays idle and does not name the busy Page. Drafts land only on the Page that started the job.

The same card has one checkbox for each quality check: Duplicate reel, One face, Quiet edges, and Caption match. Each is on until this Page saves it off. Clicking Prepare drafts or Check scheduled reels saves the four choices for the open Page, including when a prepare is already running. A missing value stays on. An unchecked box skips only that check. Duplicate reel also applies when Make draft copies one file. One face off skips the reel check. Quiet edges off skips the silence trim. Caption match off skips the caption check. Cover frames, spoken words, and the hook, caption, and tags are still written.

The job:

1. Reads better Instagram hours from that Page's analytics snapshot. Those hours become the placement times. If none parse, that Page's slots are used. If those are empty, the times are 10:00 and 18:00 IST.
2. Walks reel files that are not already the source of a non-cancelled post. Random mode shuffles that list first only when mixing is on. Otherwise, and for the other modes, the order stays newest-first.
3. Places each draft on the next free minute. A minute is taken when any non-cancelled post already uses it. The search looks 120 days ahead. If it runs out, the rest of the batch stops with "No open time in the next few months."
4. Makes each draft. Music is mixed only when that Page's mix switch is on and a folder is set.
5. Prepares each new draft. The reel check, the quiet-edge trim, and the caption check run only when that Page's checkbox for them is on. Frames, cover, spoken words, hook, caption, and tags still run.

While the stage is `fill`, `prepare`, or `recheck`, Planning shows a progress bar and the current step on the yellow banner. The count line still names the file. During `prepare` it says it is checking the reel, then the cover and caption. During `recheck` it says it is checking scheduled reels. The bar is the files already finished, plus a fraction of the file in progress. That fraction is split evenly across the phases this Page will run. The face phase is split again across the frames the vision check looks at. A check that is off does not take a slice. Copying files uses finished drafts out of the batch size and does not split the current file. The step line says what this file is doing now, such as sampling frames, looking at one frame, checking quiet edges, grabbing cover frames, writing the caption, or checking the caption. A short trail under the bar keeps the last few steps for the current file. The page does not reload on a timer during the job. A script asks `GET /planner/progress` about once a second and replaces the banner. That request only reads this Page's prepare status. The 45-second reload stays quiet while the banner is up. When the stage is `done`, the script reloads Planning once. That view shows the result, then clears the status. A prepare result says how many drafts were created. A scheduled check says how many queued reels were checked, and lists a note for each reel that was skipped or flagged. It does not say drafts were created. A job that was still `fill`, `prepare`, or `recheck` when the process starts is marked done with "The prepare stopped. Run it again."

### Check scheduled reels

The same card has a second button, Check scheduled reels. It saves the four checkboxes for the open Page, then checks videos that are already queued for that Page. Drafts, photos, and other Pages are left out. One prepare or scheduled check runs at a time. A second click sets "A prepare is already running."

The caption, hook, tags, cover, publish time, networks, and queued status stay. The file in the reel folder is not written. A duplicate is noted with "Duplicate reel." and stays queued. The reel is not compared with itself. One face and quiet edges can change the copy in `media/` that will be published, using the same rules as a new draft. Caption match can add "The caption may not match this reel." and does not clear the caption. A reel whose time is within 2 minutes, or that is no longer queued, is left alone and is not counted as checked. A missing video file is noted and stays queued. Planning updates the progress bar in place while the check runs, then reloads once when it finishes.

### Reel check

The check runs while preparing a new video draft, and again when Check scheduled reels looks at a queued video, and only when this Page's One face box is checked. It runs on the file in `media/`. While preparing a draft, it runs before cover frames are taken. It does not run on a draft that is sitting idle, and the queue thread does not call it. The file in the reel folder is not written. An unchecked box skips the check and does not add a note.

About two frames a second are sampled. YuNet finds every face in those samples, and the reel is kept to one face. Faces are grouped across the whole reel. Two faces in the same sample stay different people unless the boxes sit on top of each other. Across samples, a face joins a person when the aligned picture is close. A face that stays near the same place can join that person with a looser match. The person in the most samples is the reel's face. A tie keeps the larger face. A sample that shows anyone else is bad, including a sample that shows the reel's face and another person together. Samples of only that one face are not bad for this reason. A reel with no face does not fail this part.

- The reel's face is clear when its score is at least 0.85, the box is at least 8% of the frame on both sides, and the box is not clipped on both axes.
- A sample with no face, or only the reel's face when that face fails those tests, is odd.

Qwen3-VL 8B looks at odd stretches only. It sees every frame in the stretch, up to 24 frames for the whole reel. Clear frames are not sent. It is asked to mark a frame bad only for a melted face, half a face, a smear, a face torn away, or a hard seam. A normal frame with no person, and a clear single face, are not bad. If any looked-at frame in a stretch is bad, the whole stretch is bad. A model error does not mark the stretch bad. Frames past the 24-look budget are noted as not checked. The reel check waits behind a reply that is already waiting for the local chat. The call that is already running finishes first.

A cut needs at least two bad samples in a row. One bad sample stays in the file. The bad time is removed with ffmpeg, and the audio is trimmed to the same times. The draft note says how many seconds were cut.

If the bad stretches are more than 40% of the reel, or less than one second would remain, the file is left unchanged and the note says the video was left as it is. If the check cannot run, or the cut fails, the draft is still prepared and the note says so. A file that is not inside `media/` is not checked.

### Cover, hook, and caption

Prepare runs only on a video draft. A missing file or a draft that is no longer a draft is left usable and noted.

Frames: up to five JPEGs, scaled to 480 pixels wide. Offsets are about 1 second, then 20%, 45%, 70%, and 90% of the duration, kept inside the file. Each frame is at least 32 bytes and at most 2 MB.

YuNet looks at the frames first. One clear face becomes the cover, and Gemma is not called. Two or more clear faces: Gemma sees only those frames and breaks the tie. No clear face: Gemma sees every frame, as before. A bad answer uses the first frame of the set it was shown. A frame that is not a readable JPEG is not treated as a clear face. The user can later pick another saved frame. That writes the cover and the note "Cover frame updated." Only a draft can change its cover. Picking a frame needs at least two saved frames before the buttons appear.

The caption call can include the cover JPEG and a 12-second mono 16 kHz speech excerpt starting one second in, when the file has audio. Whisper small reads that excerpt on the CPU and the prompt can include "Words spoken in the reel". The excerpt is still attached for Gemma. Spoken text is left blank when the Whisper program is missing, the model file is missing or not the full small model, the excerpt is too short, or the program fails. The prompt also includes up to 16 hashtags that already appear on posts with a like count above zero. An empty caption prompt starts with "Write a short Instagram Reel." A saved caption prompt replaces that sentence. Whitespace is collapsed and the text is cut at 800 characters. The model still has to answer with JSON: a hook, a caption, and up to 8 tags. Liked tags are merged in after the model's tags. The hook is cut at 180 characters. Hook plus caption stay within 2200.

After a hook or caption is written, and when this Page's Caption match box is checked, the same frames are checked once more. An unchecked box skips that call. The note "The caption may not match this reel." is added only when the model says the words describe a place, object, or action that is not in the frames. A missing answer, or a failed call, does not add that note and does not clear the caption. The draft stays a draft. Check scheduled reels uses the same note and does not clear a caption that is already saved.

Text the user has already typed is kept. A hook, caption, tag list, or cover that is already stored is not replaced by the model. If the draft is deleted or queued before the model returns, the result is discarded.

A failure to grab frames, choose a cover, or write a caption stores a short note and leaves the draft. Instagram publish sends `thumb_offset` only when a cover offset is stored.

The caption prompt is saved on Planning for the open Page. The card is Caption prompt. The box is labeled Prompt, holds 800 characters, and shows an example of a short caption instruction. Save prompt stores it. Clear prompt stores an empty prompt. It is not posted by itself. An empty prompt, including one saved as blank, uses "Write a short Instagram Reel." A voice note saved before this card is shown in the box as "Write a short Instagram Reel. Write in this voice: …" and Planning says it is the old voice note. That text is still sent until this Page saves or clears the caption prompt. Saving or clearing removes the voice note. The prompt saved while a prepare is running is used for drafts that do not yet have a caption.

Duplicate reel runs before the media copy is made, when this Page's Duplicate reel box is checked. An unchecked box still stores the picture hash and does not skip the file. One frame near the middle is hashed. A reel whose hash is within 8 bits of a non-cancelled post on the same Page is skipped with "Duplicate reel." A hash that cannot be computed does not skip the reel. The cover chosen later replaces that hash while the row is still a draft.

After the reel check, and when this Page's Quiet edges box is checked, quiet at the very start or the very end is trimmed when it lasts at least 0.35 seconds. Check scheduled reels uses the same trim on a queued video. An unchecked box leaves the audio untouched. Quiet in the middle stays. The file is left unchanged when the reel is shorter than 2 seconds, less than 1 second would remain, or ffmpeg fails. The note says "Trimmed quiet at the start", "the end", or both.

## 11. Analytics

Analytics is the home page for the open Page. With no connection it offers Connect Meta. A Page with no linked Instagram still shows its Facebook panel, and the Instagram panel says it is not connected.

The background cycle refreshes each turned-on Page whose snapshot is missing, older than 12 hours, or unreadable. History is stored per Page. The snapshot id is that Page's connection id. A snapshot whose every error is a transient network failure is retried after 2 minutes. Those markers are name resolution, temporary failure, timed out, network unreachable, connection refused, and connection reset. Any other error is kept until the 12-hour age or a manual Refresh.

Manual Refresh always fetches the open Page, stores that Page's snapshot, and updates like and comment counts on its latest published deliveries. The page shows the fetch time and says Facebook view counts often lag by a day or two.

The account window is the last 29 days. Each network panel is labeled "Last 30 days." Instagram is the first network panel, directly under the reply switches. The better-times panel stays with Instagram. Facebook is the last panel.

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

Each network asks for 6 recent posts.

Facebook fields fall back in steps: full post with reactions, comments, and shares; then picture fields; then id, message, time, and link. Likes on that card are the reaction summary count.

Instagram asks for caption, type, time, likes, comments, permalink, and a thumbnail. Video and reels prefer the thumbnail URL. Other media prefer the media URL.

Pictures are downloaded into `thumbs/` and the HTML points at `/thumbs/`. Meta picture URLs are not put in the page.

### Per-post tiles

The tile order is Views, Reach, Likes, Comments, Saves, Shares. Views, likes, and comments show an integer even when it is 0. Reach, saves, and shares are hidden when they are 0. A missing number is omitted. Views uses a highlighted tile. The row sits under the caption, full width: up to six tiles on a wide screen, three columns below 860px.

Numbers come from a separate insights call so a views failure does not wipe reach. The call tries the metric plain, then with `period=lifetime` and `metric_type=total_value`. Posts with no id are skipped.

| Network | Views | Reach | Saves and shares |
| --- | --- | --- | --- |
| Instagram | `views`, then `plays` | `reach` on the same media insights call as `saved` and `shares` | `saved` is shown as Saves |
| Facebook | `post_media_view`, then `post_impressions` | `post_impressions_unique` | Shares from the post when that count is an integer |

### Best recent post

Score is likes + comments + saves + shares. Reach and views are not in the score. The highest score wins. A tie keeps the earlier post in the list, which is the newer one from Graph. A best score of 0 or below leaves every post under Recent posts.

The winner is rendered once, under "Best recent", including its comments. The other posts stay in their original order under "Recent posts". When the winner is the only post, the Recent posts heading is omitted.

### Hashtags

Instagram only. Tags are read from captions. The chips are the tags on posts whose score equals the best score, when that score is above 0, up to 6. The heading is "Hashtags on stronger posts". A weaker post's caption can still show its own tags. The chip text is the raw tag. The small-label style capitalizes it visually.

### Better times

From the recent Instagram posts, likes plus comments are averaged by weekday and hour. Up to three hours are shown as chips, such as a Monday 18:00. The matching weekdays are highlighted. The panel is "Better recent Instagram times".

One sentence is added when there is a week delta or a label:

- Interactions up, down, or level with last week.
- The first label is called a strong hour.

The hint says the hours come from likes and comments on the recent posts.

### Audience

Shown only when Meta returns data. Facebook reads lifetime `page_fans_gender_age` style breakdowns. Instagram reads `follower_demographics` for this month, broken down by city and by age. The line shows up to 3 city labels and 2 age labels. An empty breakdown is omitted, and a network with neither is omitted. Failures on this call are not added to the panel errors.

### Comments on the post

After a successful post list, each post with an id loads up to 20 comments. The account's own comments stay in this view. They are labeled "You". Other people show the Instagram username or the Facebook name. Up to 8 comments are shown under that post, newest first, on the top post and on every post under Recent posts. The thank-you stays under its own comment, so it moves with that comment. A post with no comment text stays a single row. The caption is not repeated above the thread.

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
| `connection` | One row per Facebook Page. The id stays with that Page. `active` is 1 while the Page is in the menu. Page id is unique. Page name, Page token, Instagram id and username, the shared user token, expiry, and updated time. |
| `pending_login` | One row, id 1, while the user is choosing Pages. |
| `post` | Caption, hook, tags, media path and kind, public image URL, networks, publish time, status, error, audio label, source file name, prepare note, frame times, cover offset, frame hash, the Page id, created and updated times. |
| `delivery` | Network, status, remote id, Instagram container id, error, likes, comments, views, updated time. Unique per post and network. |
| `media_file` | Stored file name and the Page that first saved it. |
| `metric_snapshot` | One row per Page. The id is the connection id. Analytics JSON and the fetch time. |
| `metric_point` | Follower, view, interaction, and reach samples for a Page, pruned after 90 days. |
| `app_state` | The settings in section 4, including the per-Page copies. |
| `hashtag_set` | Name, body, the Page id, created time. |
| `comment_reply` | Comment id (unique), network, remote post id, message, created time. |
| `comment_like` | Comment id (unique), network, remote post id, created time. |
| `comment_hold` | Comment id (unique), the Page id, network, remote post id, kind (`question`, `complaint`, or `skip`), body, author, created time. |

## 14. Files on disk

| Path | Kept in git | Contents |
| --- | --- | --- |
| `server.py` | Yes | The app |
| `test_mvp.py` | Yes | Feature tests |
| `README.md`, `SPEC.md` | Yes | This documentation |
| `.gitignore` | Yes | Ignores secrets and generated files |
| `.env` | No | Meta app settings |
| `certs/` | No | TLS certificate and key |
| `data.sqlite` and its WAL/SHM files | No | Login, posts, analytics |
| `media/` | No | Uploads and mixed videos, directory mode 700 |
| `thumbs/` | No | Frames and cached pictures, directory mode 700, files mode 600 |
| `.vendor/` | No | OpenCV, NumPy, and the Whisper command |
| `models/` | No | The YuNet face model and the Whisper small model |

Thumbnail bytes written by the app must be JPEG, between 32 bytes and 2 MB.

## 15. Tests

`python3 test_mvp.py` from this folder runs the suite. It uses an in-memory database and fake HTTP handlers. Tokens in the tests are placeholders. The suite covers compose rules, OAuth state matching, publish branching, the queue and crash recovery, planner placement, music and reel path checks, prepare text retention, the reel check's cut rules, analytics math and tiles, comment threads, the casual reply rules including the replacement line and the permission notice, and separate Pages that do not share a screen, a folder, a queue, or a reply pass.

A passing run prints `OK`. The current file contains 160 test methods. The tests do not call the live Page, do not send a reply, do not open the folder window, and do not read the reel folder used by the running app. They also cover comment sorting, the caption check, the Ready mark, a duplicate reel, one face per reel, optional quality checks, a scheduled reel that keeps its caption and time, the prepare progress bar, a read-only updates check, spoken words in the caption prompt, the caption prompt for Prepare, the reply-tone prompt, Instagram hashtags as the first comment, a waiting reply running before the next prepare call, a mounted drive as an allowed folder, and the folder window filling the box.

## 16. Operational notes

- Keep a single process on port 8000.
- Restart the service only when this code has changed, prepare is idle, nothing is `publishing`, and no queued post is already due. A restart with the reply switch on starts a reply pass. Comments already stored are not sent again.
- Do not commit `.env`, the database, certificates, `media/`, `thumbs/`, `.vendor/`, or `models/`.
- Reel and music folders must stay inside `/home/prateekdwivedi` or on a mounted drive.
- Covers, captions, and replies use `gemma4:12b`. The reel check uses `qwen3-vl:8b`. Whisper small runs on the CPU and does not use Ollama. One local chat runs at a time, and a waiting reply goes first. The queue must not wait on either model. Prepare and replies already run on their own threads.
