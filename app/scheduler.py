"""Background publisher: finds due posts and uploads them to YouTube."""
import logging
import os
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import or_, select, update

from . import youtube
from .config import settings
from .database import SessionLocal
from .models import FAILED, PENDING, PUBLISHED, SCHEDULED, Post, User
from .security import decrypt_token
from .storage import get_storage
from .utils import parse_tags, utcnow

log = logging.getLogger("adit.scheduler")

MAX_ATTEMPTS = 3

_scheduler: Optional[BackgroundScheduler] = None
_executor: Optional[ThreadPoolExecutor] = None


def start() -> None:
    global _scheduler, _executor
    recover_stuck()
    _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="publisher")
    _scheduler = BackgroundScheduler(timezone="UTC")
    _scheduler.add_job(
        _tick,
        "interval",
        seconds=settings.SCHEDULER_INTERVAL_SECONDS,
        id="due-posts",
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )
    _scheduler.start()
    log.info("Scheduler started (every %ss)", settings.SCHEDULER_INTERVAL_SECONDS)


def stop() -> None:
    global _scheduler, _executor
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
    if _executor:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None


def trigger(post_id: int) -> None:
    """Publish a post right now in the background (used by 'Publish now' / 'Retry')."""
    if _executor is not None:
        _executor.submit(publish_post, post_id)


def recover_stuck() -> None:
    """If the app died mid-upload, put those posts back in the queue."""
    with SessionLocal() as db:
        db.execute(update(Post).where(Post.status == PENDING).values(status=SCHEDULED))
        db.commit()


def _tick() -> None:
    try:
        now = utcnow()
        with SessionLocal() as db:
            ids = db.scalars(
                select(Post.id)
                .where(
                    Post.status == SCHEDULED,
                    Post.scheduled_at <= now,
                    or_(Post.next_retry_at.is_(None), Post.next_retry_at <= now),
                )
                .order_by(Post.scheduled_at)
                .limit(20)
            ).all()
        for post_id in ids:
            if _executor is not None:
                _executor.submit(publish_post, post_id)
    except Exception:  # noqa: BLE001
        log.exception("Scheduler tick failed")


def publish_post(post_id: int) -> None:
    """Claim a post atomically and publish it. Safe to call more than once for the same id."""
    with SessionLocal() as db:
        claimed = db.execute(
            update(Post)
            .where(Post.id == post_id, Post.status == SCHEDULED)
            .values(status=PENDING, attempts=Post.attempts + 1, error=None)
        )
        db.commit()
        if claimed.rowcount != 1:
            return  # someone else has it, or it was edited/deleted

        post = db.get(Post, post_id)
        try:
            result_id, result_url, warning = _do_publish(db, post)
        except youtube.YouTubeError as exc:
            _handle_failure(db, post, str(exc), exc.retryable)
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("Unexpected error publishing post %s", post_id)
            _handle_failure(db, post, f"Unexpected error: {exc}", True)
            return

        post.status = PUBLISHED
        post.youtube_video_id = result_id
        post.youtube_url = result_url
        post.published_at = utcnow()
        post.next_retry_at = None
        post.error = None
        post.note = warning
        db.commit()
        log.info("Post %s published as %s", post_id, result_id)


def _handle_failure(db, post: Post, message: str, retryable: bool) -> None:
    post.error = message
    if retryable and post.attempts < MAX_ATTEMPTS:
        post.status = SCHEDULED
        post.next_retry_at = utcnow() + timedelta(minutes=2 * post.attempts)
        post.error = f"{message} (attempt {post.attempts}/{MAX_ATTEMPTS}, retrying automatically)"
    else:
        post.status = FAILED
        post.next_retry_at = None
    db.commit()
    log.warning("Post %s: %s -> %s", post.id, message, post.status)


def _do_publish(db, post: Post):
    video = post.video
    if video is None:
        raise youtube.YouTubeError("The video file was deleted before publishing.")

    if settings.DRY_RUN_YOUTUBE:
        fake_id = "dryrun" + uuid.uuid4().hex[:8]
        return fake_id, f"https://www.youtube.com/watch?v={fake_id}", "Dry run: nothing was sent to YouTube."

    user = db.get(User, post.user_id)
    if user is None or user.youtube is None:
        raise youtube.YouTubeError("No YouTube account is connected. Connect one on the dashboard and retry.")
    try:
        refresh_token = decrypt_token(user.youtube.refresh_token_enc)
    except ValueError as exc:
        raise youtube.YouTubeError(str(exc)) from exc

    storage = get_storage()
    if not storage.exists(video.storage_key):
        raise youtube.YouTubeError("The video file is missing from storage.")

    with tempfile.TemporaryDirectory() as tmp:
        ext = os.path.splitext(video.storage_key)[1] or ".mp4"
        video_path = os.path.join(tmp, "video" + ext)
        storage.download(video.storage_key, video_path)

        thumb_path = None
        if post.thumbnail_key and storage.exists(post.thumbnail_key):
            thumb_path = os.path.join(tmp, "thumb.jpg")
            storage.download(post.thumbnail_key, thumb_path)

        result = youtube.upload_video(
            refresh_token=refresh_token,
            video_path=video_path,
            mimetype=video.content_type,
            title=post.title,
            description=post.description,
            tags=parse_tags(post.tags),
            privacy=post.privacy,
            thumbnail_path=thumb_path,
        )
    return result.video_id, result.url, result.warning
