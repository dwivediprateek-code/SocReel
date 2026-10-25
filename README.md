# Personal Poster

Personal Poster is a single-user planner for one Facebook Page and the Instagram professional account linked to that Page. It runs on this computer at [https://localhost:8000](https://localhost:8000). Times are India time (Asia/Kolkata).

The app connects that one Meta login, composes posts, queues them, publishes them, plans reels from a local folder, and shows analytics. A full description of every behavior is in [SPEC.md](SPEC.md).

## Screens

The top bar has three pages.

| Page | Address | What it is for |
| --- | --- | --- |
| Analytics | `/` | Followers, views, recent posts, comments, and the reply switch |
| Planning | `/schedule` | Week or month calendar, drafts, slots, reels, and music |
| Create post | `/compose` | Write a post, save a draft, or queue it |

Analytics and Planning contain no page script. Create post keeps a local preview script. On Planning, the open post's video plays in a 9:16 frame, the shape of an Instagram Reel.

## Requirements

- Python 3, with the standard library only. There is no package install.
- A self-signed TLS certificate at `certs/cert.pem` and `certs/key.pem`. The server refuses to start without them.
- A `.env` file in this folder. Required keys are `META_APP_ID`, `META_APP_SECRET`, `META_REDIRECT_URI`, and `META_GRAPH_VERSION`.
- The redirect URI is `https://localhost:8000/auth/meta/callback`.
- Optional `META_PUBLIC_BASE_URL`: a public `https` origin so Instagram can fetch a photo that lives on this computer. `localhost` is rejected.
- `ffmpeg` and `ffprobe` for cover frames, video stills, and music mixing.
- [Ollama](http://127.0.0.1:11434) with the local model `gemma4:12b` for reel covers, captions, and comment replies. The queue does not wait on the model.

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

A passing run prints `OK`. The suite uses an in-memory database and stand-ins for Meta and Ollama. It does not publish, refresh the live account, or send a reply. `test_mvp.py` currently holds 114 test methods.

ffmpeg can print a moov-atom warning, and a test that expects a missing ffmpeg prints `music: ffmpeg is not available` or `prepare: down`. Those lines are the expected noise around a passing run.

## What stays on this computer

`.gitignore` keeps these out of git:

- `.env`
- `certs/` and any `*.pem`
- `data.sqlite`, `data.sqlite-wal`, and `data.sqlite-shm`
- `media/` and `thumbs/`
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
