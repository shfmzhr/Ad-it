# Ad-it — Automated Product Video Scheduling & YouTube Publishing

A web platform where users register, organise product projects (images from several angles + product details),
upload videos made with *any* external tool (stored in **Cloudflare R2**), connect their **YouTube** channel via
**Google OAuth 2.0**, pick a date/time, and let a background scheduler publish the video automatically through the
**YouTube Data API v3**. A dashboard tracks scheduled / pending / published / failed uploads and links to the live videos.

**Stack:** Python 3.10+, FastAPI, Jinja2, SQLAlchemy (SQLite by default), APScheduler, boto3 (R2), Google API client.

## Features (mapped to the project brief)
| Brief item | Where |
|---|---|
| Register / login / manage projects | `/register`, `/login`, `/projects` |
| Upload multiple product images, enter titles/descriptions/tags | `/projects/<id>` |
| YouTube OAuth 2.0, secure token handling | `/youtube/connect` — refresh token stored **encrypted** (Fernet), never shown |
| Video upload to Cloudflare R2, preview, organise | `/videos`, `/videos/<id>` |
| Choose date & time, background scheduling | `/videos/<id>/schedule` + `app/scheduler.py` |
| Auto upload with title, description, tags, thumbnail, visibility | `app/youtube.py` |
| Dashboard: edit/delete scheduled posts, statuses, YouTube links | `/dashboard`, `/posts` |

Extras: retries with back-off for transient errors (3 attempts), "Publish now"/"Retry" buttons, local-time display,
CSRF protection, per-user data isolation, local-disk storage fallback, and a **dry-run mode**.

## Quick start (local, no accounts needed)
```bash
git clone https://github.com/shfmzhr/Ad-it.git && cd Ad-it
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # Windows: copy .env.example .env
# edit .env: set SECRET_KEY, and for a first smoke test set DRY_RUN_YOUTUBE=1
uvicorn app.main:app --port 8000
```
Open http://localhost:8000. **Run a single worker** (no `--workers N`): the scheduler lives inside the app process.

### Smoke test in 2 minutes (no Google, no R2)
1. `.env`: `DRY_RUN_YOUTUBE=1`, `SCHEDULER_INTERVAL_SECONDS=10`.
2. Sign up → Projects → create a project → add a few images.
3. Videos → upload any small `.mp4` → **Schedule** → pick a time ~1–2 minutes ahead → Schedule.
4. Watch **Schedule** page: status goes Scheduled → Pending → **Published** (with a simulated link).
5. Try Edit, Delete, "Publish now", and a past time (should be rejected).

Automated checks: `pip install -r requirements-dev.txt && pytest -q`.

## Real YouTube publishing
1. **Google Cloud Console** → create a project → *APIs & Services* → enable **YouTube Data API v3**.
2. *OAuth consent screen*: External, add your Google account under **Test users**.
3. *Credentials* → **Create OAuth client ID** → *Web application* →
   Authorized redirect URI: `http://localhost:8000/youtube/callback` (use your real URL in production).
4. Put the client ID/secret in `.env`, set `DRY_RUN_YOUTUBE=0`, restart, click **Connect YouTube** on the dashboard.

**Important YouTube rules (not bugs):**
- API projects that haven't passed Google's audit have uploads **locked to private**. Ad-it detects this and shows a
  note on the post. For the course demo this is expected; the video still appears in YouTube Studio.
- While the OAuth app is in *Testing*, refresh tokens expire after **7 days** → just reconnect.
- Each upload costs **1,600 quota units**; default quota is 10,000/day (~6 uploads/day).
- Custom thumbnails need a phone-verified channel; if rejected, the video still publishes with a warning.

## Cloudflare R2 (free tier)
Dashboard → R2 → create bucket → *Manage R2 API Tokens* → create token with **Object Read & Write** →
fill `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` in `.env`.
Keep the bucket **private** — Ad-it serves previews through short-lived signed URLs after checking ownership.
Without R2 variables, files are stored under `data/uploads/` (the footer shows which backend is active).

## How scheduling works
`app/scheduler.py` runs every `SCHEDULER_INTERVAL_SECONDS` (default 30s), finds posts whose time has arrived,
**atomically claims** each (`scheduled → pending`, so nothing is published twice), downloads the video from storage,
uploads it to YouTube (resumable upload), and records `published` + link, or `failed` + the reason.
Transient errors (network/5xx) retry up to 3 times automatically; permanent errors (revoked access, quota) fail
immediately and can be fixed → **Retry**. If the app crashes mid-upload, those posts are re-queued on restart.
Posts are published on time only while the app is running (an overdue post is published as soon as it starts).

## Project layout
```
app/main.py        routes (auth, projects, videos, scheduling, OAuth)
app/scheduler.py   background publisher
app/youtube.py     OAuth + YouTube upload
app/storage.py     Cloudflare R2 / local storage
app/models.py      database tables
app/security.py    password hashing, CSRF, token encryption
app/templates/     pages   |   app/static/   CSS + JS
tests/             end-to-end tests
```

## Deployment note
Needs an always-on single process (background scheduler) and persistent disk or an external DB for SQLite — e.g. a small VPS,
Railway/Fly.io with a volume, or just run locally for the demo. Set `BASE_URL` to your HTTPS URL and add the matching
redirect URI in Google Cloud.
