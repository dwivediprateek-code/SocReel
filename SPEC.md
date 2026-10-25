# Personal Poster feature spec

This document describes the app as it behaves in `server.py`. It is the feature list for the local build. It does not describe work that was considered and left out.

## 1. Product

Personal Poster is a one-person social planner. It serves one Facebook Page and the Instagram professional account linked to that Page. The browser talks only to this computer.

The product covers five jobs:

1. Connect that Meta login and keep the token fresh.
2. Compose a Facebook post, an Instagram post, or both, and put it on a queue.
3. Publish the queue on a timer, including Facebook and Instagram video.
4. Turn videos in a local folder into dated drafts, with optional music, covers, hooks, and captions.
5. Show recent performance, comments, and a casual automatic reply.

The clock is Asia/Kolkata. Stored timestamps are UTC. Datetime fields on the forms are India time with no timezone suffix.

The shell is a compact planner: a dark top bar, three pages, white cards, and a lime accent. The layout collapses at 860px. Analytics keeps its summary tiles in one column below that width. Post stat tiles use three columns below that width.

## 2. Outside this app

These are boundaries of the current product:

- One connection row. A new login replaces it.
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
10. `instagram_manage_insights`

A stored token does not gain a scope until that login is completed again in the browser. The app does not request email, messaging, ads, or Instagram-Login-only scope names.

Planner settings live in the `app_state` table:

| Key | Meaning |
| --- | --- |
| `slots` | Comma-separated India clock times, up to 8 |
| `reel_inbox` | Reel folder |
| `music_dir` | Music folder |
| `music_volume` | Song volume, 0–100, default 80 |
| `video_volume` | Original-audio volume, 0–100, default 40 |
| `music_next` | Index of the next track |
| `voice_note` | Caption voice, up to 800 characters |
| `prepare_status` | JSON for the current or last prepare |
| `planner_notice` | One-shot message on Planning |
| `comment_thanks` | `1` sends replies, `0` does not |
| `comment_notice` | Last reply-pass message |
| `token_checked_on` | IST date of the last renewal attempt |
| `token_notice` | Last renewal failure |

## 5. Pages and routes

Unknown paths return 404. Successful HTML is `no-store`.

### GET

| Path | Page |
| --- | --- |
| `/` | Analytics, or the connect panel when no Page is saved |
| `/compose` | Create post. `?id=` edits a draft or a queued post. `?day=YYYY-MM-DD` prefills that day at the first slot, or 18:00. `?slot=next` prefills the next open slot. `?media=` reuses a saved file. |
| `/schedule` | Planning. `?post=` opens a post. `?select=all` checks every draft. `?view=month` shows four weeks. |
| `/media/{name}` | A stored upload. The name must be 16 hex characters, a dot, and an extension. |
| `/thumbs/{name}` | A cached picture. The name must be 20 hex characters and end in `.jpg`, `.png`, or `.webp`. |
| `/auth/meta/start` | Starts Facebook Login. |
| `/auth/meta/callback` | Finishes Facebook Login. |

### POST

| Path | Action |
| --- | --- |
| `/auth/meta/choose` | Saves the chosen Page after a multi-Page login. |
| `/compose` | Saves a draft or queues a post. |
| `/posts/action` | `cancel`, `retry`, or `duplicate`. |
| `/analytics/refresh` | Pulls analytics, then redirects home. |
| `/analytics/thanks` | Saves the reply switch. |
| `/planner/settings` | Slots, folders, music, one reel draft, prepare, voice, cover, queue, or delete. |
| `/hashtags` | Saves or deletes a hashtag set. |

Request bodies larger than 100 MB plus 2 MB are rejected. Uploaded files themselves are capped at 100 MB.

## 6. Connect Meta

`/auth/meta/start` sends the browser to the Facebook dialog. A random `state` is stored in an `HttpOnly`, `Secure`, `SameSite=Lax` cookie named `meta_state` for 10 minutes. The callback rejects a missing or mismatched state, a missing code, and an error from Meta.

The code is exchanged for a short-lived user token and then for a long-lived user token. Pages come from `me/accounts` with the Page token and `instagram_business_account{id,username}`, up to 100 Pages.

- No Pages: the connect-failed page says the account needs a Page you manage.
- One Page: it is saved and the browser returns to Analytics.
- Several Pages: the list is held in `pending_login` until the user picks one. Each label includes the linked Instagram username when Meta sent one.

Saving a Page writes the single `connection` row and deletes the pending login. Reconnect uses the same start URL. The Analytics header keeps that link.

When the user token expires inside 10 days, opening the app or the background cycle tries to renew it once per IST day. Renewal exchanges the user token, reloads Pages, and keeps the saved Page only if it is still in that list. A failure is stored as a warning. The warning names the expiry in India time when the login is inside that 10-day window and has not failed renewal.

## 7. Create post

The composer is available after a Page is connected. Both networks are pre-selected when Instagram is linked. Otherwise only Facebook is pre-selected.

Fields:

- Hook, collapsed to one line and cut at 180 characters. It is published above the caption.
- Caption.
- Hashtags. The cleaner keeps up to 8 unique lowercase tags. Each tag keeps letters, numbers, `_`, and `-`, and is cut at 24 characters. Saved hashtag sets can be inserted into the caption.
- Networks: Facebook, Instagram, or both.
- A local image or video, a public image URL, or a previously saved file. The two media choices are exclusive with a video: a video file and an image URL together are rejected.
- When: now, or a date and time. Schedule with an empty time asks for a date and time.
- Intent: schedule, or save a draft.

Accepted local files:

| Kind | Extensions |
| --- | --- |
| Image | `.jpg`, `.jpeg`, `.png`, `.webp` |
| Video | `.mp4`, `.mov`, `.m4v` |

Saved files are renamed to 16 hex characters plus the extension, stored in `media/` at mode 600. The composer lists the 8 newest names that match that pattern. Replacing a file deletes the old file when no other post still uses it.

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
| Duplicate | Copies caption, hook, tags, media, cover, frames, and audio label into a new draft. The copy has no deliveries. Frame and cover thumbs are copied. |
| Delete | Hard-deletes `draft` rows only, plus their deliveries. Unused media and thumbs are removed. Media still used by another post is kept. |
| Edit | Draft or queued only. |

Published deliveries are left alone on a later retry. A delivery that is already `published` is skipped when the post is claimed again.

## 9. Queue and publish

The worker claims due rows with `status = queued` and `publish_at` at or before the current UTC minute, oldest first. The claim sets the post to `publishing` only if it is still `queued`.

A row left in `publishing` by a crash is put back to `queued` at the start of the next cycle, then claimed again. Instagram keeps a saved container id so a retry can finish the same container when Meta still has it.

### Facebook

The published text is the hook, the caption, and any tags that are not already in that text as hashtags. Tags are appended after a blank line. The whole string is cut at 2200 characters.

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

The list shows every non-draft, non-cancelled post, including posts outside the calendar window. The side panel shows the open post, its time, tags, music label, delivery results, and actions. A local video plays there in a 9:16 frame, the shape of an Instagram Reel. The frame is no wider than the panel and no wider than `68vh` times 9/16, so the height follows that ratio and stays on screen. The video uses `object-fit: contain`, so the whole picture stays visible, and the cover still is the poster. Calendar cards and draft cards keep a still image. With nothing selected the panel tells the user to pick a post or a day.

### Draft strip

Every current draft is listed, with its cover, hook or caption, song, and time when the time is in the future. Select all is the GET link `/schedule?select=all`. While a prepare is in `fill` or `prepare`, the queue and delete controls are replaced by a note that the queue stays off until prepare finishes. Per-card Delete posts its own form so it does not submit the checkboxes.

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

A set needs a name and a body. The name is cut at 40 characters and the body at 500. Sets are listed by name and can be deleted. They are insert helpers on Create post. They are separate from the tags stored on a post.

### Reel folder

The folder must resolve inside `/home/prateekdwivedi`. An empty setting is allowed. A path outside that home directory, or a path that is not a directory, is rejected.

The list shows the newest 24 video files. Directories, unreadable entries, and symlinks whose target leaves the folder are skipped. Prepare uses the same filter with no 24-file cap.

Make draft:

- Copies that one video into `media/`, or mixes music first.
- Creates a draft for both Facebook and Instagram.
- Leaves the caption empty.
- Stores the source file name so the same file is not drafted again while a non-cancelled post still points at it.
- Does not publish.

A source file over 100 MB is rejected. The original file in the reel folder is not modified.

### Music

The music folder follows the same home-directory rule. Tracks are regular files whose resolved parent is the folder, in case-insensitive name order. Extensions are `.mp3`, `.m4a`, `.aac`, `.wav`, `.ogg`, and `.flac`.

Each new reel draft, when a music folder is set, takes the next track and advances the index. ffmpeg loops the song to the video length, mixes it, and writes an AAC mp4 (192 kbps, 48 kHz, stereo, faststart). The first attempt copies the video stream. If that file has no audio, a second attempt re-encodes with libx264. The original soundtrack is included only when the video has audio and the original volume is above 0.

Both volumes at 0 are rejected. Volumes outside 0–100 are clamped. The draft stores a label of `track name · music {n} · original {n}`. The mixed file must be between 32 bytes and 100 MB. A mix failure does not create the draft. Existing drafts are not remixed. Replacing the media on a post clears the audio label. A duplicate keeps it.

Defaults before a saved volume are song 80 and original 40.

### Prepare drafts

Prepare is a background job. The form offers 7 or 14 reels. Any other count becomes 7. A second prepare while one is running sets the notice "A prepare is already running."

The job:

1. Reads better Instagram hours from the saved analytics snapshot. Those hours become the placement times. If none parse, the saved slots are used. If those are empty, the times are 10:00 and 18:00 IST.
2. Walks reel files that are not already the source of a non-cancelled post.
3. Places each draft on the next free minute. A minute is taken when any non-cancelled post already uses it. The search looks 120 days ahead. If it runs out, the rest of the batch stops with "No open time in the next few months."
4. Makes each draft, including music when a folder is set.
5. Prepares each new draft: frames, cover, hook, caption, and tags.

While the stage is `fill` or `prepare`, Planning adds a meta refresh every 3 seconds. The banner names the file and the count. When the stage is `done`, the next Planning view shows the created count and the skip reasons once, then clears the status. A prepare that was still `fill` or `prepare` when the process starts is marked done with "The prepare stopped. Run it again."

### Cover, hook, and caption

Prepare runs only on a video draft. A missing file or a draft that is no longer a draft is left usable and noted.

Frames: up to five JPEGs, scaled to 480 pixels wide. Offsets are about 1 second, then 20%, 45%, 70%, and 90% of the duration, kept inside the file. Each frame is at least 32 bytes and at most 2 MB.

The model sees the frames and returns a frame index. A bad answer uses the first frame. The user can later pick another saved frame. That writes the cover and the note "Cover frame updated." Only a draft can change its cover. Picking a frame needs at least two saved frames before the buttons appear.

The caption call can include the cover JPEG and a 12-second mono 16 kHz speech excerpt starting one second in, when the file has audio. The prompt includes the voice note and up to 16 hashtags that already appear on posts with a like count above zero. The model returns a hook, a caption, and up to 8 tags. Liked tags are merged in after the model's tags. The hook is cut at 180 characters. Hook plus caption stay within 2200.

Text the user has already typed is kept. A hook, caption, tag list, or cover that is already stored is not replaced by the model. If the draft is deleted or queued before the model returns, the result is discarded.

A failure to grab frames, choose a cover, or write a caption stores a short note and leaves the draft. Instagram publish sends `thumb_offset` only when a cover offset is stored.

The voice note is saved on Planning, included in later caption prompts, and can be cleared. It is not posted by itself.

## 11. Analytics

Analytics is the home page. With no connection it offers Connect Meta.

The background cycle refreshes the snapshot when it is missing, older than 12 hours, or unreadable. A snapshot whose every error is a transient network failure is retried after 2 minutes. Those markers are name resolution, temporary failure, timed out, network unreachable, connection refused, and connection reset. Any other error is kept until the 12-hour age or a manual Refresh.

Manual Refresh always fetches, stores the snapshot, and updates like and comment counts on the latest published deliveries. The page shows the fetch time and says Facebook view counts often lag by a day or two.

The account window is the last 29 days. Each network panel is labeled "Last 30 days."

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

After a successful post list, each post with an id loads up to 20 comments. The account's own comments stay in this view. They are labeled "You". Other people show the Instagram username or the Facebook name. Up to 8 comments are shown, newest first, under that post. A post with no comment text stays a single row. The caption is not repeated above the thread.

If the thread key is missing, the panel says "Refresh to show who wrote on these posts." If a comment read fails, the panel says comments could not be read for that network. There is no separate comments page and no network filter. `/?comments=instagram` still renders both networks.

A reply already stored for that comment id is shown under the comment with a Thanked mark, unless the comment is the account's own.

### Delivery counts

Refresh, and the same step after a background analytics save, updates likes and comments on the 8 newest published deliveries that have a remote id. Instagram reads `like_count` and `comments_count`. Facebook reads `likes.summary(true)` and `comments.summary(true)`. These counts appear on Planning. They are separate from the analytics post tiles.

## 12. Automatic replies

The Analytics page has one row: a checkbox labeled "Send thank-you replies", a Save button, and this hint:

> A short casual reply goes out on its own for a new comment from the last 14 days. It uses their name, stays funny, and shows under that comment. Turn this off to stop.

Saving the switch off clears the notice. Saving it on starts a pass immediately. The background cycle starts a pass whenever the switch is on. A pass already running is left alone.

There is no second list of sent replies and no per-comment approval. The reply shows under the comment after the next analytics refresh.

### Which comments

The pass looks at the 8 newest published deliveries from this app that have a remote id. For each, it reads up to 20 comments and keeps those from the last 14 days that have text. It skips the account's own Instagram username and the Page's own Facebook comments. Comments already present in `comment_reply` are not sent again. The insert is `INSERT OR IGNORE` on the comment id. At most 5 replies are sent per pass.

### The line

The model is asked for one public reply a person would type on a phone: casual, funny, a little witty, one or two short sentences, the name used once, and one emoji such as a laugh, a smile, or a sparkle. It is told not to sound like a consultant, a brand, or a generated reply, and not to flirt, compliment a body, or use a pet name. The answer must be JSON with a `reply` field.

An Instagram author is used only when the handle matches 1–30 letters, numbers, dots, or underscores. It is prefixed with `@`. A Facebook name has tags stripped, then keeps letters, numbers, spaces, apostrophes, periods, and hyphens, up to 40 characters, and must contain a letter. Otherwise no name is added, and the model is told not to invent one.

The mention is prefixed when the body does not already contain it. The first letter is lowercased unless the body starts with "I ". The result is cut at 220 characters.

The whole model line is replaced when it is empty or contains any of: flirt, babe, sexy, kiss, darling, gorgeous, cutie, love you, honey, sweetheart, kind words, means a lot, means the world, so glad, glad you, resonated, your support, thank you so much, thanks so much, warms my heart, i appreciate, delighted, thank you for. The check runs on the model text before the name is added.

The replacement line is exactly:

`Okay you win, this comment made my whole day 😂`

A surviving line with no emoji in the pictographic or miscellaneous-symbol ranges gets ` 😄` appended, then the 220-character cut. An empty comment skips the model and uses the replacement line, still addressed when a name is safe.

### Notices

- One send: `Thanked 1 comment.`
- Several sends: `Thanked N comments.`
- No send, and Meta returned an error: `Meta refused the thank-you. This login can read comments, but it is not allowed to reply yet.`

That failure notice does not ask the user to reconnect. A pass with nothing new and no error leaves the previous notice as it was.

## 13. Data model

| Table | Contents |
| --- | --- |
| `connection` | One row, id 1: Page id, Page name, Page token, Instagram id and username, user token, expiry, updated time. |
| `pending_login` | One row, id 1, while the user is choosing a Page. |
| `post` | Caption, hook, tags, media path and kind, public image URL, networks, publish time, status, error, audio label, source file name, prepare note, frame times, cover offset, created and updated times. |
| `delivery` | Network, status, remote id, Instagram container id, error, likes, comments, views, updated time. Unique per post and network. |
| `metric_snapshot` | One row, id 1: the analytics JSON and the fetch time. |
| `metric_point` | Follower, view, interaction, and reach samples, pruned after 90 days. |
| `app_state` | The settings in section 4. |
| `hashtag_set` | Name, body, created time. |
| `comment_reply` | Comment id (unique), network, remote post id, message, created time. |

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

Thumbnail bytes written by the app must be JPEG, between 32 bytes and 2 MB.

## 15. Tests

`python3 test_mvp.py` from this folder runs the suite. It uses an in-memory database and fake HTTP handlers. Tokens in the tests are placeholders. The suite covers compose rules, OAuth state matching, publish branching, the queue and crash recovery, planner placement, music and reel path checks, prepare text retention, analytics math and tiles, comment threads, and the casual reply rules including the replacement line and the permission notice.

A passing run prints `OK`. The current file contains 114 test methods. The tests do not call the live Page, do not send a reply, and do not read the reel folder used by the running app.

## 16. Operational notes

- Keep a single process on port 8000.
- Restart the service only when this code has changed, prepare is idle, nothing is `publishing`, and no queued post is already due. A restart with the reply switch on starts a reply pass. Comments already stored are not sent again.
- Do not commit `.env`, the database, certificates, `media/`, or `thumbs/`.
- Reel and music folders must stay inside `/home/prateekdwivedi`.
- The local model is `gemma4:12b` on this machine. The queue must not wait on it. Prepare and replies already run on their own threads.
