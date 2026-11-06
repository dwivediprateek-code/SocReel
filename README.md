# Personal Poster

Personal Poster is a single-user planner for the Facebook Pages on one Meta login, and the Instagram professional account linked to each Page. It runs on this computer at [https://localhost:8000](https://localhost:8000). Times are India time (Asia/Kolkata).

The app connects that one Meta login, composes posts, queues them, publishes them, plans reels from a local folder, and shows analytics. The top bar chooses which Page is on screen. A full description of every behavior is in [SPEC.md](SPEC.md).

## Screens

The top bar has three pages.

| Page | Address | What it is for |
| --- | --- | --- |
| Analytics | `/` | Followers, views, recent posts, comments, and the reply switch |
| Planning | `/schedule` | Week or month calendar, drafts, slots, reels, and music |
| Create post | `/compose` | Write a post, save a draft, or queue it |

The top bar also has an account menu: the Page name, the linked Instagram username when there is one, and an Open button. The choice is saved on this computer and survives a refresh. Opening another Page from Create post or Planning goes to that Page's Planning screen, so a post in progress is not saved onto the wrong Page. Opening one from Analytics stays on Analytics. One saved Page still shows the menu. The menu is a form. Each page includes one small script that checks for changes every 45 seconds and reloads when the tab is visible and nothing is being typed. That reload waits while Planning is showing a prepare or scheduled-reel progress bar. Create post also keeps its local preview script. The clock still publishes due posts for every Page that is turned on, and runs replies and likes for each Page whose own switch is on. On Planning, the reel folder and the music folder each have a Browse button. It opens the computer's folder window, including mounted drives, and the chosen folder fills the box without saving. Create post has a Browse button that opens the same kind of window for a photo or video. On Planning, the Music card has a checkbox, Mix a song into each reel. It is off until that Page saves it on. While it is off, a reel keeps the audio it already has. While it is on, the card chooses the next file in order, a random reel and a random song, or the song gemma4 judges to fit that reel. That model is already on this computer. The choice stays on the next song until it is saved. The open post's video plays in a 9:16 frame, the shape of an Instagram Reel. Replies cover comments from the last 14 days on every post this app published. On Analytics, Instagram is shown under the reply switches and Facebook is at the bottom. The highest-scoring post stays on top. Inside every post, comments are newest first and the thank-you sits under its comment. A long history is checked in turns, newest posts first. Likes are a separate switch and stay off until it is saved on. A like can go to an older comment. The account's own comments are skipped. Instagram likes need the engagement permission. The login requests it, and a login saved before that permission was added has to be connected again. If Meta accepts the permission and then fails the like, Analytics says Meta returned an internal error. A compliment is answered in the language of the comment. A question or a complaint waits on Analytics and is not answered, and a complaint is not liked. Instagram hashtags go out as the first comment. Prepare keeps each reel to one face. Time that shows another person is cut when most of the reel can stay. Prepare drafts has a checkbox for duplicate reel, one face, quiet edges, and caption match. All four stay on until that Page turns one off. Check scheduled reels runs those same four checks on videos already queued for this Page. The caption, cover, time, and queued status stay. A duplicate is only noted. One face and quiet edges can change the copy that will be published, and a reel due within 2 minutes is left alone. While Prepare drafts or Check scheduled reels is running, Planning leaves the calendar in place, shows a progress bar, and updates the current step about once a second. The page reloads once when the job finishes. A draft with a caption and a clean check is marked Ready. Planning has a caption prompt for the open Page. An empty prompt keeps the usual short Reel caption. Analytics has a reply-tone prompt for the open Page. An empty prompt keeps the usual casual tone.

## Requirements

- Python 3. The server itself uses the standard library. The reel check also uses OpenCV and a YuNet face model kept in this folder (`.vendor/` and `models/`), not installed into the system Python.
- A self-signed TLS certificate at `certs/cert.pem` and `certs/key.pem`. The server refuses to start without them.
- A `.env` file in this folder. Required keys are `META_APP_ID`, `META_APP_SECRET`, `META_REDIRECT_URI`, and `META_GRAPH_VERSION`.
- The redirect URI is `https://localhost:8000/auth/meta/callback`.
- Optional `META_PUBLIC_BASE_URL`: a public `https` origin so Instagram can fetch a photo that lives on this computer. `localhost` is rejected.
- `ffmpeg` and `ffprobe` for cover frames, video stills, and music mixing.
- [Ollama](http://127.0.0.1:11434) with `gemma4:12b` for covers, captions, and replies, and `qwen3-vl:8b` for the reel check. Whisper small, kept in this folder, reads words spoken in the reel. One local chat runs at a time, and a waiting reply goes before the next prepare or reel-check call. The queue does not wait on either model. If the reply model is not answering, the comment is left for the next pass instead of sending the standby line. A Whisper file that is missing or the wrong size leaves the spoken line blank, and the caption is still written.

## Run

From this folder:

```bash
python3 server.py
```

The process listens on `127.0.0.1:8000` and prints `Personal Poster listening on https://localhost:8000`. The browser must trust the local certificate.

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

A passing run prints `OK`. The suite uses an in-memory database and stand-ins for Meta and Ollama. It does not publish, refresh the live account, or send a reply. `test_mvp.py` currently holds 160 test methods.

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
