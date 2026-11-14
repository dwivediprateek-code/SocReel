# Personal Poster

Personal Poster is a planner for the Facebook Pages on this computer, and the Instagram professional account linked to each Page. More than one Facebook login can be connected, and each login keeps its own token. YouTube, LinkedIn, and X can be connected on the same page. A YouTube channel whose handle matches a Page's Instagram username shares that Page's Analytics and Planning. Refresh loads that channel's subscribers, lifetime views, and recent videos with their pictures. When the login allows it, Refresh also loads watch time and views from the last 30 days. A prepared video can go to that channel when its time arrives. LinkedIn and X are not published from here. It runs on this computer at [https://localhost:8000](https://localhost:8000). Times are India time (Asia/Kolkata).

The app connects those logins, composes posts, queues them, publishes them, plans reels from a local folder, and shows analytics. The top bar chooses which Page is on screen. A full description of every behavior is in [SPEC.md](SPEC.md).

## Screens

The top bar has four pages.

| Page | Address | What it is for |
| --- | --- | --- |
| Analytics | `/` | Last 30 days and anything waiting on you, then the week, the chart, reply settings, and recent posts |
| Planning | `/schedule` | The week or month calendar across the full width. The open post starts on the right underneath, and drafts, slots, reels, and music follow that preview. All posts sits on the left |
| Connections | `/connections` | A grid of Facebook, Instagram, YouTube, LinkedIn, and X. Each one can be logged in. Instagram comes with the Facebook Page |
| Create post | `/compose` | Write a post, save a draft, or queue it |

The top bar also has an account menu: the Page name and the linked Instagram username when there is one. Choosing a Page opens it. There is no separate Open button in that menu. Connections still has its own Open button. When two Facebook logins are in the menu, each row also ends with that person's name. Connections lists every saved Page under its Facebook person. On puts that Page in the menu. Off takes it out and leaves its posts and login on this computer. Add a Facebook login is on that page. The same person refreshes that person's Pages. A different person is added beside the first. When that login returns several Pages and one of them is new, each Page is a chip. On keeps it in the menu. Off hides it and leaves its posts on this computer. YouTube, LinkedIn, and X log in from their own cards. A saved login close to expiry is renewed from its refresh token at most once an hour. A temporary name-lookup failure is tried again on the next pass, and the notice on the card ends that error with a period before the expiry time. Instagram is the account linked to each Facebook Page and has no login of its own. A YouTube channel, LinkedIn account, or X account can be turned on, turned off, and opened from Connections. The top menu lists Facebook Pages only. Analytics and Planning have a strip for All, Instagram, Facebook, YouTube, and Threads. YouTube on those pages is the channel whose handle matches that Page's Instagram username. Threads says it is not connected yet. LinkedIn, X, and a YouTube channel that does not match stay on the screen that says that network is not built yet. Create post still says publishing for those networks is not built yet. Refresh loads the matching channel's subscribers, lifetime channel views, and recent videos with their pictures. Those channel views are the lifetime total, not the last 30 days. A separate Views, 30 days tile appears when YouTube Analytics answers. A video can show average watch time, watch time, shares, and subscribers gained. There is no skip rate and no saves count. The clock uploads a checked YouTube video when its time arrives, as a public video. Reconnect YouTube and allow uploading and YouTube Analytics before the first upload and before watch time can load. If the YouTube Analytics API is not turned on, the panel says to turn it on and refresh, and it does not show the Google project number. The choice is saved on this computer and survives a refresh. Opening another Page from Create post or Planning goes to that Page's Planning screen, so a post in progress is not saved onto the wrong Page. Opening one from Analytics stays on Analytics. Opening one from Connections stays on Connections. One saved Page still shows the menu. The menu is a form. Each page includes one small script that checks for changes every 45 seconds and reloads when the tab is visible and nothing is being typed. That reload waits while Planning is showing a prepare or scheduled-reel progress bar. Create post also keeps its local preview script. The clock still publishes due posts for every Page that is turned on, and runs replies and likes for each Page whose own switch is on. On Planning, the reel folder and the music folder each have a Browse button. It opens the computer's folder window, including mounted drives, and the chosen folder fills the box without saving. Create post has a Browse button that opens the same kind of window for a photo or video. On Planning, the Music card has a checkbox, Mix a song into each reel. It is off until that Page saves it on. While it is off, a reel keeps the audio it already has. While it is on, the card chooses the next file in order, a random reel and a random song, or the song gemma4 judges to fit that reel. That model is already on this computer. The choice stays on the next song until it is saved. The open post's video plays in a 9:16 frame, the shape of an Instagram Reel. Replies cover comments from the last 14 days on every post this app published. On Analytics, the last 30 days and anything waiting on you come first. A week line lists every connected Page, then a 90-day chart when two saves exist, the reply tone, the reply switches, and the better hours. Instagram posts come after that and Facebook is at the bottom. Recent posts stay the newest six. Best recent is the strongest post from the last 30 days. Each Instagram Reel can show average watch time, total watch time, skip rate, and follows. Hashtags are the average score of posts this app published. When none are stored, the chips stay the tags on the stronger captions. Hours come from views on saved Reels when those exist, and the hours Meta reports followers are online sit beside them. Inside every post, comments are newest first and the thank-you sits under its comment. A long history is checked in turns, newest posts first. Likes are a separate switch and stay off until it is saved on. A like can go to an older comment. The account's own comments are skipped. Instagram likes need the engagement permission. The login requests it, and a login saved before that permission was added has to be connected again. If Meta accepts the permission and then fails the like, Analytics says Meta returned an internal error. A compliment is answered in the language of the comment. A question or a complaint waits on Analytics and is not answered, and a complaint is not liked. Instagram hashtags go out as the first comment. Prepare keeps each reel to one face. Time that shows another person is cut when most of the reel can stay. A draft or a queued post can be dragged onto another day. Its clock time stays. Each calendar card shows whether the post is a draft, queued, publishing, published, or failed. A failed card has Retry, and the open post keeps Retry as well. A time that has passed, or a minute that Page already uses, stays put. Prepare places new drafts on the posting slots saved for the open Page. Prepare also saves Facebook and Instagram checks for that Page. When a matching YouTube channel is connected, YouTube is a third check and starts unticked. Each draft has the same checks, and Queue uses whatever is still checked. Threads is not a choice. With no YouTube channel, leaving the boxes unticked says "Choose Facebook, Instagram, or both." and does not start Prepare. With a channel, that notice is "Choose Facebook, Instagram, or YouTube." A missing saved choice stays Facebook and Instagram, or Facebook alone when the Page has no Instagram. The Posting slots card also shows the hours when recent Instagram posts did better. Prepare drafts has a checkbox for duplicate reel, one face, quiet edges, and caption match. All four stay on until that Page turns one off. Check scheduled reels runs those same four checks on videos already queued for this Page. The caption, cover, time, and queued status stay. A duplicate is only noted. One face and quiet edges can change the copy that will be published, and a reel due within 2 minutes is left alone. While Prepare drafts or Check scheduled reels is running, Planning leaves the calendar in place, shows a progress bar, and updates the current step about once a second. The page reloads once when the job finishes. A draft with a caption and a clean check is marked Ready. A checked draft can be marked as a trial Reel. Instagram shows that Reel to people who do not follow the account. It can stay a trial until it is shared in the Instagram app, or Instagram can share it if it does well. A trial has to be a new video. Facebook still publishes a normal Reel. An Instagram Reel also goes out as a Story when the video is 3 to 60 seconds and 100 MB or smaller. A trial Reel does not. The Story has no caption. A Story that fails leaves the Reel published. If Instagram says request processing failed, that same upload is checked again. Retry publishes it once it is ready, including a trial or a comment prompt. A photo stays a feed post. Ask for a comment sends the Instagram caption as a prompt people answer in the comments. Prepare writes one short question onto that caption. Planning has a caption prompt for the open Page. An empty prompt keeps the usual short Reel caption. Analytics has a reply-tone prompt for the open Page. An empty prompt keeps the usual casual tone.

## Requirements

- Python 3. The server itself uses the standard library. The reel check also uses OpenCV and a YuNet face model kept in this folder (`.vendor/` and `models/`), not installed into the system Python.
- A self-signed TLS certificate at `certs/cert.pem` and `certs/key.pem`. The server refuses to start without them.
- A `.env` file in this folder. Required keys are `META_APP_ID`, `META_APP_SECRET`, `META_REDIRECT_URI`, and `META_GRAPH_VERSION`. The app still starts without the optional YouTube, LinkedIn, and X keys. Those buttons then name the missing key instead of opening the network.
- The Facebook redirect URI is `https://localhost:8000/auth/meta/callback`. Optional keys are `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (redirect `https://localhost:8000/auth/youtube/callback`), `LINKEDIN_CLIENT_ID` and `LINKEDIN_CLIENT_SECRET` (redirect `https://localhost:8000/auth/linkedin/callback`), and `X_CLIENT_ID` and `X_CLIENT_SECRET` (redirect `https://localhost:8000/auth/x/callback`). A `GOOGLE_REDIRECT_URI`, `LINKEDIN_REDIRECT_URI`, or `X_REDIRECT_URI` overrides that default.
- Optional `META_PUBLIC_BASE_URL`: a public `https` origin so Instagram can fetch a photo that lives on this computer. `localhost` is rejected.
- `ffmpeg` and `ffprobe` for cover frames, video stills, and music mixing.
- [Ollama](http://127.0.0.1:11434) with `gemma4:12b` for covers, captions, and replies, and `qwen3-vl:8b` for the reel check. Whisper small, kept in this folder, reads words spoken in the reel. One local chat runs at a time, and a waiting reply goes before the next prepare or reel-check call. The queue does not wait on either model. If the reply model is not answering, the comment is left for the next pass instead of sending the standby line. A Whisper file that is missing or the wrong size leaves the spoken line blank, and the caption is still written.

## Run

From this folder:

```bash
python3 server.py
```

The process listens on `0.0.0.0:8000` and prints `Personal Poster listening on https://localhost:8000`. The browser must trust the local certificate.

A user systemd unit, `personal-poster.service`, runs the same command with `Restart=on-failure` and `RestartSec=3`. Its working directory is this folder.

```bash
systemctl --user start personal-poster.service
systemctl --user status personal-poster.service
```

Run one copy. The queue and the SQLite database live in that process. A second listener on port 8000 will fight the first one for the same posts.

The unit is tied to the user session. It stops when that session ends unless linger is enabled for the account and the machine stays awake.

On startup the server creates `data.sqlite` (mode 600), `media/`, and `thumbs/` when they are missing. SQLite uses WAL mode.

## Tests

```bash
python3 test_mvp.py
```

A passing run prints `OK`. The suite uses an in-memory database and stand-ins for Meta and Ollama. It does not publish, refresh the live account, or send a reply. `test_mvp.py` currently holds 190 test methods.

ffmpeg can print a moov-atom warning, and a test that expects a missing ffmpeg prints `music: ffmpeg is not available` or `prepare: down`. Those lines are the expected noise around a passing run.

## What stays on this computer

`.gitignore` keeps these out of git:

- `.env`
- `certs/` and any `*.pem`
- `data.sqlite`, `data.sqlite-wal`, and `data.sqlite-shm`
- `media/` and `thumbs/`
- `.vendor/` and `models/`
- `__pycache__/`

The database holds the Page token, the user token, posts, and analytics. Do not commit it or copy it into a container image.

## Layout

| Path | Role |
| --- | --- |
| `server.py` | The whole app |
| `test_mvp.py` | Feature tests |
| `SPEC.md` | Feature spec |
| `.env` | Meta app settings, local only |
| `certs/` | TLS certificate and key, local only |
| `data.sqlite` | Posts, login, and analytics, local only |
| `media/` | Uploaded and mixed videos, local only |
| `thumbs/` | Cover frames and cached pictures, local only |
