"""End-to-end smoke tests (no network, no Google). Run: pytest -q"""
import io
import os
import re
import tempfile
from datetime import timedelta

_TMP = tempfile.mkdtemp(prefix="adit_test_")
os.environ.update(
    DATA_DIR=_TMP,
    DATABASE_URL="",
    SECRET_KEY="test-secret",
    ENABLE_SCHEDULER="0",
    DRY_RUN_YOUTUBE="1",
    BASE_URL="http://localhost:8000",
    R2_ACCOUNT_ID="", R2_ACCESS_KEY_ID="", R2_SECRET_ACCESS_KEY="", R2_BUCKET="",
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import scheduler, youtube  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Post, User, YouTubeAccount  # noqa: E402
from app.security import encrypt_token  # noqa: E402
from app.utils import utcnow  # noqa: E402


def png_bytes(color=(200, 30, 60)):
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), color).save(buf, format="PNG")
    return buf.getvalue()


def csrf(client, path="/login"):
    html = client.get(path).text
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def future_iso(minutes=30):
    return (utcnow() + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(scope="module")
def client():
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture(scope="module")
def logged_in(client):
    tok = csrf(client, "/register")
    r = client.post("/register", data={"email": "a@b.com", "password": "password123", "confirm": "password123", "csrf_token": tok})
    assert r.status_code == 303
    return client


def post(client, url, data=None, files=None, page="/dashboard"):
    data = dict(data or {})
    data["csrf_token"] = csrf(client, page)
    return client.post(url, data=data, files=files)


def test_health_and_auth_required(client):
    assert client.get("/health").json() == {"status": "ok"}
    r = client.get("/dashboard")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = client.post("/login", data={"email": "x@y.com", "password": "x", "csrf_token": "bad"})
    assert r.status_code == 403  # CSRF enforced


def test_register_login_logout(client, logged_in):
    assert client.get("/dashboard").status_code == 200
    r = post(client, "/register", {"email": "a@b.com", "password": "password123", "confirm": "password123"}, page="/dashboard")
    assert r.status_code in (400, 303)
    post(client, "/logout")
    assert client.get("/dashboard").status_code == 303
    tok = csrf(client)
    bad = client.post("/login", data={"email": "a@b.com", "password": "wrongpass", "csrf_token": tok})
    assert bad.status_code == 401
    tok = csrf(client)
    ok = client.post("/login", data={"email": "a@b.com", "password": "password123", "csrf_token": tok})
    assert ok.status_code == 303


def test_full_flow(client):
    c = client
    # project
    r = post(c, "/projects", {"name": "Red Mug", "title": "Red Mug <b>", "description": "Nice mug", "tags": "mug, red,#mug, kitchen", "product_url": "https://shop.example/mug", "price": "$9"}, page="/projects")
    assert r.status_code == 303
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    # images (+ one empty file part, as browsers send)
    files = [("images", ("front.png", png_bytes(), "image/png")), ("images", ("side.png", png_bytes((1, 2, 3)), "image/png")), ("images", ("bad.png", b"not an image", "image/png"))]
    r = post(c, f"/projects/{pid}/images", files=files, page=f"/projects/{pid}")
    assert r.status_code == 303
    page = c.get(f"/projects/{pid}").text
    assert page.count("<figure>") == 2
    key = re.search(r'src="(/media/u\d+/[^"]+)"', page).group(1)
    assert c.get(key).status_code == 200
    assert c.get("/media/u999/abc.png").status_code == 404
    # video upload with project
    r = post(c, "/videos/upload", {"project_id": str(pid), "next": f"/projects/{pid}"}, files=[("videos", ("promo.mp4", b"\x00\x00\x00 ftypmp42" + b"0" * 5000, "video/mp4"))], page="/videos")
    assert r.status_code == 303 and r.headers["location"] == f"/projects/{pid}"
    r = post(c, "/videos/upload", files=[("videos", ("evil.exe", b"MZ", "application/octet-stream"))], page="/videos")
    assert r.status_code == 303
    vpage = c.get("/videos").text
    vid = int(re.search(r"/videos/(\d+)/schedule", vpage).group(1))
    assert vpage.count("/schedule\"") == 1  # the .exe was rejected
    # schedule form is prefilled from the project
    form = c.get(f"/videos/{vid}/schedule").text
    assert "Red Mug b" in form and "https://shop.example/mug" in form and "front.png" in form
    # validation errors
    r = post(c, f"/videos/{vid}/schedule", {"title": "T", "privacy": "public", "scheduled_at_utc": "2020-01-01T00:00:00Z"}, page=f"/videos/{vid}/schedule")
    assert r.status_code == 400
    r = post(c, f"/videos/{vid}/schedule", {"title": "T", "privacy": "bogus", "scheduled_at_utc": future_iso()}, page=f"/videos/{vid}/schedule")
    assert r.status_code == 400
    # valid schedule with empty thumbnail file part + project image thumbnail
    r = post(c, f"/videos/{vid}/schedule", {"title": "Launch <script>", "description": "d", "tags": "a,b", "privacy": "unlisted", "scheduled_at_utc": future_iso(), "thumbnail_image_id": re.search(r'<option value="(\d+)"', form).group(1)}, files=[("thumbnail_file", ("", b"", "application/octet-stream"))], page=f"/videos/{vid}/schedule")
    assert r.status_code == 303 and r.headers["location"] == "/posts"
    with SessionLocal() as db:
        p = db.scalars(select(Post)).one()
        assert p.title == "Launch script" and p.status == "scheduled" and p.thumbnail_key and p.privacy == "unlisted"
        pid_post = p.id
    assert "Launch script" in c.get("/posts").text and "Launch script" in c.get("/dashboard").text
    # edit
    r = post(c, f"/posts/{pid_post}/edit", {"title": "Edited", "privacy": "public", "scheduled_at_utc": future_iso(90), "remove_thumbnail": "1"}, page=f"/posts/{pid_post}/edit")
    assert r.status_code == 303
    # publish (dry run) via the publisher function
    scheduler.publish_post(pid_post)
    with SessionLocal() as db:
        p = db.get(Post, pid_post)
        assert p.status == "published" and p.youtube_url.startswith("https://www.youtube.com/watch?v=dryrun") and p.thumbnail_key is None
    assert "Watch on YouTube" in c.get("/posts?status=published").text
    # published can't be edited, can be deleted; publishing twice is a no-op
    scheduler.publish_post(pid_post)
    assert post(c, f"/posts/{pid_post}/edit", {"title": "x", "scheduled_at_utc": future_iso()}, page="/posts").status_code == 303
    assert post(c, f"/posts/{pid_post}/delete", page="/posts").status_code == 303
    # video + project deletion
    assert post(c, f"/videos/{vid}/delete", page=f"/videos/{vid}").status_code == 303
    assert post(c, f"/projects/{pid}/delete", page=f"/projects/{pid}").status_code == 303
    assert "promo" not in c.get("/videos").text


def test_isolation_between_users(client):
    other = TestClient(app, follow_redirects=False)
    tok = csrf(other, "/register")
    other.post("/register", data={"email": "z@z.com", "password": "password123", "confirm": "password123", "csrf_token": tok})
    r = post(other, "/projects", {"name": "Secret"}, page="/projects")
    secret_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert client.get(f"/projects/{secret_id}").status_code == 404
    assert post(client, f"/projects/{secret_id}/delete", page="/dashboard").status_code == 404


def _make_post(video_id=None):
    with SessionLocal() as db:
        user = db.scalars(select(User).where(User.email == "a@b.com")).one()
        from app.models import Video
        v = Video(user_id=user.id, label="v", filename="v.mp4", storage_key=f"u{user.id}/vid.mp4", content_type="video/mp4", size_bytes=3)
        db.add(v); db.flush()
        from app.storage import get_storage
        get_storage().save_bytes(v.storage_key, b"abc", "video/mp4")
        p = Post(user_id=user.id, video_id=v.id, title="T", scheduled_at=utcnow() - timedelta(minutes=1), status="scheduled")
        db.add(p); db.commit()
        return p.id, user.id


def test_real_path_retry_then_failure_and_success(monkeypatch):
    monkeypatch.setattr(settings, "DRY_RUN_YOUTUBE", False)
    post_id, user_id = _make_post()
    # No account connected -> permanent failure
    scheduler.publish_post(post_id)
    with SessionLocal() as db:
        assert db.get(Post, post_id).status == "failed"
        db.add(YouTubeAccount(user_id=user_id, channel_id="c", channel_title="Chan", refresh_token_enc=encrypt_token("rt")))
        p = db.get(Post, post_id); p.status = "scheduled"; p.attempts = 0; db.commit()

    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        assert kw["refresh_token"] == "rt" and os.path.isfile(kw["video_path"])
        if calls["n"] == 1:
            raise youtube.YouTubeError("backend hiccup", retryable=True)
        return youtube.UploadResult("abc123", "private-note")

    monkeypatch.setattr(youtube, "upload_video", flaky)
    scheduler.publish_post(post_id)
    with SessionLocal() as db:
        p = db.get(Post, post_id)
        assert p.status == "scheduled" and p.attempts == 1 and p.next_retry_at > utcnow()
        p.next_retry_at = None; db.commit()
    scheduler.publish_post(post_id)
    with SessionLocal() as db:
        p = db.get(Post, post_id)
        assert p.status == "published" and p.youtube_url.endswith("abc123") and p.note == "private-note"


def test_permanent_error_and_recover(monkeypatch):
    monkeypatch.setattr(settings, "DRY_RUN_YOUTUBE", False)
    post_id, _ = _make_post()
    monkeypatch.setattr(youtube, "upload_video", lambda **kw: (_ for _ in ()).throw(youtube.YouTubeError("quota", retryable=False)))
    scheduler.publish_post(post_id)
    with SessionLocal() as db:
        assert db.get(Post, post_id).status == "failed"
        p = db.get(Post, post_id); p.status = "pending"; db.commit()
    scheduler.recover_stuck()
    with SessionLocal() as db:
        assert db.get(Post, post_id).status == "scheduled"
