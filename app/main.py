import logging
import mimetypes
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import scheduler, youtube
from .config import settings
from .database import Base, engine, get_db
from .images import ImageError, make_thumbnail, validate_image
from .models import (FAILED, PENDING, PUBLISHED, SCHEDULED, STATUSES, Post, Project, ProjectImage, User,
                     Video, YouTubeAccount)
from .security import (burn_password_check, check_csrf, encrypt_token, get_csrf_token, hash_password,
                       verify_password)
from .storage import get_storage
from .utils import clean_description, clean_title, parse_tags, parse_utc, safe_next, utcnow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("adit")

BASE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE / "templates"))

ALLOWED_VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
PRIVACY_OPTIONS = ("public", "unlisted", "private")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MEDIA_KEY_RE = re.compile(r"^u(\d+)/[A-Za-z0-9._-]+$")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(engine)
    if settings.SECRET_KEY == "dev-insecure-secret-change-me":
        log.warning("SECRET_KEY is not set - using an insecure development key. Set it in .env!")
    log.info("Storage backend: %s", get_storage().name)
    if settings.ENABLE_SCHEDULER:
        scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="Ad-it", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SECRET_KEY,
    same_site="lax",
    https_only=settings.cookie_secure,
    max_age=14 * 24 * 3600,
)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")


# --------------------------------------------------------------------------- helpers
class NotAuthenticated(Exception):
    pass


@app.exception_handler(NotAuthenticated)
async def _not_authenticated(_request: Request, _exc: NotAuthenticated):
    return RedirectResponse("/login", status_code=303)


def login_required(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = request.session.get("user_id")
    user = db.get(User, user_id) if user_id else None
    if user is None:
        request.session.pop("user_id", None)
        raise NotAuthenticated()
    return user


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session.setdefault("_flash", []).append([kind, message])


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def render(request: Request, name: str, user: Optional[User] = None, status_code: int = 200, **ctx):
    ctx.update(
        user=user,
        csrf_token=get_csrf_token(request),
        flashes=request.session.pop("_flash", []),
        settings=settings,
        storage_name=get_storage().name,
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def owned(db: Session, model, obj_id: int, user: User):
    obj = db.get(model, obj_id)
    if obj is None or obj.user_id != user.id:
        raise HTTPException(status_code=404, detail="Not found")
    return obj


def new_key(user: User, ext: str, prefix: str = "") -> str:
    return f"u{user.id}/{prefix}{uuid.uuid4().hex}{ext}"


def read_upload(upload: UploadFile, max_mb: int) -> bytes:
    data = upload.file.read(max_mb * 1024 * 1024 + 1)
    if len(data) > max_mb * 1024 * 1024:
        raise ValueError(f"'{upload.filename}' is larger than {max_mb} MB.")
    return data


def can_publish(user: User) -> bool:
    return settings.DRY_RUN_YOUTUBE or user.youtube is not None


# --------------------------------------------------------------------------- health / media
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/media/{key:path}")
def media(key: str, user: User = Depends(login_required)):
    match = MEDIA_KEY_RE.match(key)
    if not match or int(match.group(1)) != user.id:
        raise HTTPException(status_code=404)
    content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
    return get_storage().response(key, content_type)


# --------------------------------------------------------------------------- auth
@app.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if user_id and db.get(User, user_id):
        return redirect("/dashboard")
    return render(request, "landing.html")


@app.get("/register")
def register_form(request: Request):
    return render(request, "register.html", email="")


@app.post("/register")
def register(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    email = email.strip().lower()
    error = None
    if not EMAIL_RE.match(email) or len(email) > 255:
        error = "Enter a valid email address."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    elif password != confirm:
        error = "Passwords do not match."
    elif db.scalar(select(User).where(User.email == email)):
        error = "An account with this email already exists."
    if error:
        flash(request, error, "error")
        return render(request, "register.html", status_code=400, email=email)
    user = User(email=email, password_hash=hash_password(password))
    db.add(user)
    db.commit()
    request.session.clear()
    request.session["user_id"] = user.id
    flash(request, "Welcome to Ad-it! Start by connecting your YouTube channel.", "success")
    return redirect("/dashboard")


@app.get("/login")
def login_form(request: Request):
    return render(request, "login.html", email="")


@app.post("/login")
def login(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    email = email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        burn_password_check(password)
    if user is None or not verify_password(password, user.password_hash):
        flash(request, "Incorrect email or password.", "error")
        return render(request, "login.html", status_code=401, email=email)
    request.session.clear()
    request.session["user_id"] = user.id
    return redirect("/dashboard")


@app.post("/logout")
def logout(request: Request, csrf_token: str = Form("")):
    check_csrf(request, csrf_token)
    request.session.clear()
    return redirect("/")


# --------------------------------------------------------------------------- dashboard
@app.get("/dashboard")
def dashboard(request: Request, user: User = Depends(login_required), db: Session = Depends(get_db)):
    rows = db.execute(
        select(Post.status, func.count()).where(Post.user_id == user.id).group_by(Post.status)
    ).all()
    counts = {s: 0 for s in STATUSES}
    counts.update({status: n for status, n in rows})
    upcoming = db.scalars(
        select(Post).where(Post.user_id == user.id, Post.status.in_([SCHEDULED, PENDING]))
        .order_by(Post.scheduled_at).limit(5)
    ).all()
    published = db.scalars(
        select(Post).where(Post.user_id == user.id, Post.status == PUBLISHED)
        .order_by(Post.published_at.desc()).limit(5)
    ).all()
    failed = db.scalars(
        select(Post).where(Post.user_id == user.id, Post.status == FAILED)
        .order_by(Post.scheduled_at.desc()).limit(5)
    ).all()
    n_projects = db.scalar(select(func.count()).select_from(Project).where(Project.user_id == user.id))
    n_videos = db.scalar(select(func.count()).select_from(Video).where(Video.user_id == user.id))
    return render(
        request, "dashboard.html", user=user, counts=counts, upcoming=upcoming, published=published,
        failed=failed, n_projects=n_projects, n_videos=n_videos, autorefresh=True,
    )


# --------------------------------------------------------------------------- YouTube OAuth
@app.get("/youtube/connect")
def youtube_connect(request: Request, user: User = Depends(login_required)):
    if not settings.youtube_configured:
        flash(request, "Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env.", "error")
        return redirect("/dashboard")
    url, state, verifier = youtube.build_auth_url()
    request.session["yt_state"] = state
    request.session["yt_verifier"] = verifier
    return RedirectResponse(url, status_code=303)


@app.get("/youtube/callback")
def youtube_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    expected = request.session.pop("yt_state", None)
    verifier = request.session.pop("yt_verifier", None)
    if error:
        flash(request, f"YouTube connection was cancelled ({error}).", "error")
        return redirect("/dashboard")
    if not code or not state or not expected or not secrets.compare_digest(state, expected):
        flash(request, "Invalid OAuth response. Please try connecting again.", "error")
        return redirect("/dashboard")
    try:
        refresh_token, channel_id, channel_title = youtube.finish_auth(code, verifier)
    except youtube.YouTubeError as exc:
        flash(request, str(exc), "error")
        return redirect("/dashboard")

    account = user.youtube
    if account is None:
        account = YouTubeAccount(user_id=user.id)
        db.add(account)
    account.channel_id = channel_id
    account.channel_title = channel_title
    account.refresh_token_enc = encrypt_token(refresh_token)
    account.connected_at = utcnow()
    db.commit()
    flash(request, f"Connected YouTube channel: {channel_title}", "success")
    return redirect("/dashboard")


@app.post("/youtube/disconnect")
def youtube_disconnect(
    request: Request, csrf_token: str = Form(""), user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    account = user.youtube
    if account is not None:
        try:
            from .security import decrypt_token
            youtube.revoke(decrypt_token(account.refresh_token_enc))
        except ValueError:
            pass
        db.delete(account)
        db.commit()
        flash(request, "YouTube account disconnected. Scheduled posts will fail until you reconnect.", "info")
    return redirect("/dashboard")


# --------------------------------------------------------------------------- projects
def _project_fields(name: str, title: str, description: str, tags: str, product_url: str, price: str):
    name = " ".join(name.split())[:120]
    if not name:
        return None, "Project name is required."
    url = product_url.strip()[:500]
    if url and not re.match(r"^https?://", url, re.I):
        return None, "Product link must start with http:// or https://"
    return {
        "name": name,
        "title": clean_title(title),
        "description": clean_description(description),
        "tags": ", ".join(parse_tags(tags)),
        "product_url": url,
        "price": " ".join(price.split())[:60],
    }, None


@app.get("/projects")
def projects_list(request: Request, user: User = Depends(login_required), db: Session = Depends(get_db)):
    projects = db.scalars(select(Project).where(Project.user_id == user.id).order_by(Project.id.desc())).all()
    return render(request, "projects.html", user=user, projects=projects, form={})


@app.post("/projects")
def projects_create(
    request: Request,
    csrf_token: str = Form(""),
    name: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    tags: str = Form(""),
    product_url: str = Form(""),
    price: str = Form(""),
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    fields, error = _project_fields(name, title, description, tags, product_url, price)
    if error:
        flash(request, error, "error")
        projects = db.scalars(select(Project).where(Project.user_id == user.id).order_by(Project.id.desc())).all()
        form = dict(name=name, title=title, description=description, tags=tags, product_url=product_url, price=price)
        return render(request, "projects.html", user=user, status_code=400, projects=projects, form=form)
    project = Project(user_id=user.id, **fields)
    db.add(project)
    db.commit()
    flash(request, "Project created. Now add product images from different angles.", "success")
    return redirect(f"/projects/{project.id}")


@app.get("/projects/{project_id:int}")
def project_detail(project_id: int, request: Request, user: User = Depends(login_required),
                   db: Session = Depends(get_db)):
    project = owned(db, Project, project_id, user)
    videos = db.scalars(select(Video).where(Video.project_id == project.id).order_by(Video.id.desc())).all()
    return render(request, "project_detail.html", user=user, project=project, videos=videos)


@app.post("/projects/{project_id:int}/edit")
def project_edit(
    project_id: int,
    request: Request,
    csrf_token: str = Form(""),
    name: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    tags: str = Form(""),
    product_url: str = Form(""),
    price: str = Form(""),
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    project = owned(db, Project, project_id, user)
    fields, error = _project_fields(name, title, description, tags, product_url, price)
    if error:
        flash(request, error, "error")
        return redirect(f"/projects/{project.id}")
    for key, value in fields.items():
        setattr(project, key, value)
    db.commit()
    flash(request, "Project updated.", "success")
    return redirect(f"/projects/{project.id}")


@app.post("/projects/{project_id:int}/images")
def project_add_images(
    project_id: int,
    request: Request,
    csrf_token: str = Form(""),
    images: Optional[List[UploadFile]] = File(None),
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    project = owned(db, Project, project_id, user)
    files = [f for f in (images or []) if f and f.filename]
    if not files:
        flash(request, "Choose at least one image.", "error")
        return redirect(f"/projects/{project.id}")
    storage = get_storage()
    added = 0
    for upload in files:
        try:
            data = read_upload(upload, settings.MAX_IMAGE_MB)
            ext, content_type = validate_image(data)
        except (ValueError, ImageError) as exc:
            flash(request, f"{upload.filename}: {exc}", "error")
            continue
        key = new_key(user, ext)
        storage.save_bytes(key, data, content_type)
        db.add(ProjectImage(project_id=project.id, user_id=user.id, storage_key=key,
                            filename=Path(upload.filename).name[:255], content_type=content_type))
        added += 1
    db.commit()
    if added:
        flash(request, f"Added {added} image(s).", "success")
    return redirect(f"/projects/{project.id}")


@app.post("/projects/{project_id:int}/images/{image_id:int}/delete")
def project_delete_image(project_id: int, image_id: int, request: Request, csrf_token: str = Form(""),
                         user: User = Depends(login_required), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    project = owned(db, Project, project_id, user)
    image = owned(db, ProjectImage, image_id, user)
    if image.project_id != project.id:
        raise HTTPException(status_code=404)
    get_storage().delete(image.storage_key)
    db.delete(image)
    db.commit()
    flash(request, "Image removed.", "info")
    return redirect(f"/projects/{project.id}")


@app.post("/projects/{project_id:int}/delete")
def project_delete(project_id: int, request: Request, csrf_token: str = Form(""),
                   user: User = Depends(login_required), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    project = owned(db, Project, project_id, user)
    storage = get_storage()
    for image in project.images:
        storage.delete(image.storage_key)
    db.execute(update(Video).where(Video.project_id == project.id).values(project_id=None))
    db.delete(project)
    db.commit()
    flash(request, "Project deleted (its videos were kept and are now unassigned).", "info")
    return redirect("/projects")


# --------------------------------------------------------------------------- videos
@app.get("/videos")
def videos_list(request: Request, user: User = Depends(login_required), db: Session = Depends(get_db)):
    videos = db.scalars(select(Video).where(Video.user_id == user.id).order_by(Video.id.desc())).all()
    projects = db.scalars(select(Project).where(Project.user_id == user.id).order_by(Project.name)).all()
    return render(request, "videos.html", user=user, videos=videos, projects=projects,
                  max_mb=settings.MAX_VIDEO_MB, exts=", ".join(sorted(ALLOWED_VIDEO_EXT)))


@app.post("/videos/upload")
def videos_upload(
    request: Request,
    csrf_token: str = Form(""),
    project_id: str = Form(""),
    next: str = Form(""),
    videos: Optional[List[UploadFile]] = File(None),
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    target = safe_next(next, "/videos")
    project = None
    if project_id.strip():
        try:
            project = owned(db, Project, int(project_id), user)
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad project id")
    files = [f for f in (videos or []) if f and f.filename]
    if not files:
        flash(request, "Choose at least one video file.", "error")
        return redirect(target)
    storage = get_storage()
    saved = 0
    for upload in files:
        name = Path(upload.filename).name
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_VIDEO_EXT:
            flash(request, f"{name}: unsupported type (allowed: {', '.join(sorted(ALLOWED_VIDEO_EXT))}).", "error")
            continue
        upload.file.seek(0, 2)
        size = upload.file.tell()
        upload.file.seek(0)
        if size == 0:
            flash(request, f"{name}: file is empty.", "error")
            continue
        if size > settings.MAX_VIDEO_MB * 1024 * 1024:
            flash(request, f"{name}: larger than {settings.MAX_VIDEO_MB} MB.", "error")
            continue
        content_type = mimetypes.guess_type(name)[0] or "video/mp4"
        key = new_key(user, ext)
        try:
            storage.save(key, upload.file, content_type)
        except Exception as exc:  # noqa: BLE001
            log.exception("Video upload to storage failed")
            flash(request, f"{name}: storage error ({exc}).", "error")
            continue
        db.add(Video(user_id=user.id, project_id=project.id if project else None, label=Path(name).stem[:150] or "video",
                     filename=name[:255], storage_key=key, content_type=content_type, size_bytes=size))
        saved += 1
    db.commit()
    if saved:
        flash(request, f"Uploaded {saved} video(s).", "success")
    return redirect(target)


@app.get("/videos/{video_id:int}")
def video_detail(video_id: int, request: Request, user: User = Depends(login_required),
                 db: Session = Depends(get_db)):
    video = owned(db, Video, video_id, user)
    projects = db.scalars(select(Project).where(Project.user_id == user.id).order_by(Project.name)).all()
    posts = db.scalars(select(Post).where(Post.video_id == video.id).order_by(Post.scheduled_at.desc())).all()
    return render(request, "video_detail.html", user=user, video=video, projects=projects, posts=posts)


@app.post("/videos/{video_id:int}/edit")
def video_edit(video_id: int, request: Request, csrf_token: str = Form(""), label: str = Form(""),
               project_id: str = Form(""), user: User = Depends(login_required), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    video = owned(db, Video, video_id, user)
    label = " ".join(label.split())[:150]
    if not label:
        flash(request, "Video name cannot be empty.", "error")
        return redirect(f"/videos/{video.id}")
    video.label = label
    if project_id.strip():
        try:
            video.project_id = owned(db, Project, int(project_id), user).id
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad project id")
    else:
        video.project_id = None
    db.commit()
    flash(request, "Video updated.", "success")
    return redirect(f"/videos/{video.id}")


@app.post("/videos/{video_id:int}/delete")
def video_delete(video_id: int, request: Request, csrf_token: str = Form(""),
                 user: User = Depends(login_required), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    video = owned(db, Video, video_id, user)
    posts = db.scalars(select(Post).where(Post.video_id == video.id)).all()
    if any(p.status in (SCHEDULED, PENDING) for p in posts):
        flash(request, "This video has scheduled posts. Delete or finish those first.", "error")
        return redirect(f"/videos/{video.id}")
    storage = get_storage()
    for post in posts:
        if post.status == FAILED:
            if post.thumbnail_key:
                storage.delete(post.thumbnail_key)
            db.delete(post)
        else:  # keep published history
            post.video_id = None
    storage.delete(video.storage_key)
    db.delete(video)
    db.commit()
    flash(request, "Video deleted.", "info")
    return redirect("/videos")


# --------------------------------------------------------------------------- scheduling
def _validate_post_fields(title, description, tags, privacy, scheduled_at_utc, existing: Optional[Post] = None):
    title_c = clean_title(title)
    if not title_c:
        return None, "A title is required."
    if privacy not in PRIVACY_OPTIONS:
        return None, "Choose a valid visibility."
    when = parse_utc(scheduled_at_utc)
    if when is None:
        return None, "Choose a valid publish date and time (JavaScript must be enabled)."
    unchanged = existing is not None and existing.scheduled_at == when
    if when <= utcnow() and not unchanged:
        return None, "The publish time must be in the future."
    return {
        "title": title_c,
        "description": clean_description(description),
        "tags": ", ".join(parse_tags(tags)),
        "privacy": privacy,
        "scheduled_at": when,
    }, None


def _thumbnail_from_inputs(db, user, video, upload: Optional[UploadFile], image_id: str):
    """Returns (jpeg_bytes or None, error or None)."""
    try:
        if upload is not None and upload.filename:
            return make_thumbnail(read_upload(upload, settings.MAX_IMAGE_MB)), None
        if image_id.strip():
            image = owned(db, ProjectImage, int(image_id), user)
            if video.project_id is None or image.project_id != video.project_id:
                return None, "That image does not belong to this video's project."
            return make_thumbnail(get_storage().read_bytes(image.storage_key)), None
    except (ValueError, ImageError) as exc:
        return None, str(exc)
    return None, None


def _schedule_defaults(video: Video) -> dict:
    project = video.project
    description = ""
    tags = ""
    title = video.label
    if project:
        title = project.title or project.name
        description = project.description
        if project.price:
            description = (description + f"\n\nPrice: {project.price}").strip()
        if project.product_url:
            description = (description + f"\n\n{project.product_url}").strip()
        tags = project.tags
    return {"title": title, "description": description, "tags": tags, "privacy": "public"}


@app.get("/videos/{video_id:int}/schedule")
def schedule_form(video_id: int, request: Request, user: User = Depends(login_required),
                  db: Session = Depends(get_db)):
    video = owned(db, Video, video_id, user)
    images = video.project.images if video.project else []
    return render(request, "schedule_form.html", user=user, video=video, post=None, images=images,
                  form=_schedule_defaults(video), can_publish=can_publish(user), privacy_options=PRIVACY_OPTIONS)


@app.post("/videos/{video_id:int}/schedule")
def schedule_create(
    video_id: int,
    request: Request,
    csrf_token: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    tags: str = Form(""),
    privacy: str = Form("public"),
    scheduled_at_utc: str = Form(""),
    thumbnail_image_id: str = Form(""),
    thumbnail_file: Optional[UploadFile] = File(None),
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    video = owned(db, Video, video_id, user)
    images = video.project.images if video.project else []
    form = dict(title=title, description=description, tags=tags, privacy=privacy,
                scheduled_at_utc=scheduled_at_utc, thumbnail_image_id=thumbnail_image_id)

    def fail(message: str):
        flash(request, message, "error")
        return render(request, "schedule_form.html", user=user, status_code=400, video=video, post=None,
                      images=images, form=form, can_publish=can_publish(user), privacy_options=PRIVACY_OPTIONS)

    if not can_publish(user):
        return fail("Connect your YouTube account before scheduling.")
    fields, error = _validate_post_fields(title, description, tags, privacy, scheduled_at_utc)
    if error:
        return fail(error)
    thumb, error = _thumbnail_from_inputs(db, user, video, thumbnail_file, thumbnail_image_id)
    if error:
        return fail(error)

    post = Post(user_id=user.id, video_id=video.id, status=SCHEDULED, **fields)
    if thumb:
        key = new_key(user, ".jpg", prefix="thumb-")
        get_storage().save_bytes(key, thumb, "image/jpeg")
        post.thumbnail_key = key
    db.add(post)
    db.commit()
    flash(request, "Scheduled! It will be published automatically at the chosen time.", "success")
    return redirect("/posts")


@app.get("/posts")
def posts_list(request: Request, status: str = "", user: User = Depends(login_required),
               db: Session = Depends(get_db)):
    query = select(Post).where(Post.user_id == user.id)
    if status in STATUSES:
        query = query.where(Post.status == status)
    query = query.order_by(Post.scheduled_at.asc() if status == SCHEDULED else Post.scheduled_at.desc())
    posts = db.scalars(query).all()
    rows = db.execute(select(Post.status, func.count()).where(Post.user_id == user.id).group_by(Post.status)).all()
    counts = {s: 0 for s in STATUSES}
    counts.update({s: n for s, n in rows})
    return render(request, "posts.html", user=user, posts=posts, counts=counts,
                  active=status if status in STATUSES else "", autorefresh=True)


@app.get("/posts/{post_id:int}/edit")
def post_edit_form(post_id: int, request: Request, user: User = Depends(login_required),
                   db: Session = Depends(get_db)):
    post = owned(db, Post, post_id, user)
    if post.status not in (SCHEDULED, FAILED):
        flash(request, "Only scheduled or failed posts can be edited.", "error")
        return redirect("/posts")
    video = post.video
    images = video.project.images if video and video.project else []
    form = dict(title=post.title, description=post.description, tags=post.tags, privacy=post.privacy,
                scheduled_at_utc=post.scheduled_at.strftime("%Y-%m-%dT%H:%M:%SZ"), thumbnail_image_id="")
    return render(request, "schedule_form.html", user=user, video=video, post=post, images=images, form=form,
                  can_publish=can_publish(user), privacy_options=PRIVACY_OPTIONS)


@app.post("/posts/{post_id:int}/edit")
def post_edit(
    post_id: int,
    request: Request,
    csrf_token: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    tags: str = Form(""),
    privacy: str = Form("public"),
    scheduled_at_utc: str = Form(""),
    thumbnail_image_id: str = Form(""),
    remove_thumbnail: str = Form(""),
    thumbnail_file: Optional[UploadFile] = File(None),
    user: User = Depends(login_required),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf_token)
    post = owned(db, Post, post_id, user)
    if post.status not in (SCHEDULED, FAILED):
        flash(request, "Only scheduled or failed posts can be edited.", "error")
        return redirect("/posts")
    video = post.video
    images = video.project.images if video and video.project else []
    form = dict(title=title, description=description, tags=tags, privacy=privacy,
                scheduled_at_utc=scheduled_at_utc, thumbnail_image_id=thumbnail_image_id)

    def fail(message: str):
        flash(request, message, "error")
        return render(request, "schedule_form.html", user=user, status_code=400, video=video, post=post,
                      images=images, form=form, can_publish=can_publish(user), privacy_options=PRIVACY_OPTIONS)

    fields, error = _validate_post_fields(title, description, tags, privacy, scheduled_at_utc, existing=post)
    if error:
        return fail(error)
    thumb = None
    if video is not None:
        thumb, error = _thumbnail_from_inputs(db, user, video, thumbnail_file, thumbnail_image_id)
        if error:
            return fail(error)

    storage = get_storage()
    for key, value in fields.items():
        setattr(post, key, value)
    if thumb:
        if post.thumbnail_key:
            storage.delete(post.thumbnail_key)
        key = new_key(user, ".jpg", prefix="thumb-")
        storage.save_bytes(key, thumb, "image/jpeg")
        post.thumbnail_key = key
    elif remove_thumbnail and post.thumbnail_key:
        storage.delete(post.thumbnail_key)
        post.thumbnail_key = None
    # Editing a failed post puts it back in the queue
    post.status = SCHEDULED
    post.attempts = 0
    post.next_retry_at = None
    post.error = None
    db.commit()
    flash(request, "Scheduled post updated.", "success")
    return redirect("/posts")


@app.post("/posts/{post_id:int}/delete")
def post_delete(post_id: int, request: Request, csrf_token: str = Form(""),
                user: User = Depends(login_required), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    post = owned(db, Post, post_id, user)
    if post.status == PENDING:
        flash(request, "This post is uploading right now and cannot be deleted.", "error")
        return redirect("/posts")
    if post.thumbnail_key:
        get_storage().delete(post.thumbnail_key)
    db.delete(post)
    db.commit()
    flash(request, "Post removed from Ad-it (a published YouTube video stays on YouTube).", "info")
    return redirect("/posts")


@app.post("/posts/{post_id:int}/run-now")
def post_run_now(post_id: int, request: Request, csrf_token: str = Form(""),
                 user: User = Depends(login_required), db: Session = Depends(get_db)):
    """'Publish now' for scheduled posts and 'Retry' for failed ones."""
    check_csrf(request, csrf_token)
    post = owned(db, Post, post_id, user)
    if post.status not in (SCHEDULED, FAILED):
        flash(request, "Only scheduled or failed posts can be published.", "error")
        return redirect("/posts")
    if post.video_id is None:
        flash(request, "The video for this post was deleted.", "error")
        return redirect("/posts")
    if not can_publish(user):
        flash(request, "Connect your YouTube account first.", "error")
        return redirect("/posts")
    post.status = SCHEDULED
    post.scheduled_at = utcnow()
    post.attempts = 0
    post.next_retry_at = None
    post.error = None
    db.commit()
    scheduler.trigger(post.id)
    flash(request, "Publishing started. This page refreshes automatically.", "success")
    return redirect("/posts")
