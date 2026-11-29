"""Central configuration. Everything is read from environment variables / .env."""
import base64
import hashlib
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


class Settings:
    def __init__(self) -> None:
        self.SECRET_KEY = os.getenv("SECRET_KEY") or "dev-insecure-secret-change-me"
        self.BASE_URL = (os.getenv("BASE_URL") or "http://localhost:8000").rstrip("/")
        self.DATA_DIR = Path(os.getenv("DATA_DIR") or (BASE_DIR / "data"))
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)

        db_url = os.getenv("DATABASE_URL") or f"sqlite:///{(self.DATA_DIR / 'adit.db').as_posix()}"
        if db_url.startswith("postgres://"):
            db_url = db_url.replace("postgres://", "postgresql://", 1)
        self.DATABASE_URL = db_url

        # Cloudflare R2 (S3 compatible). If any value is missing we fall back to local disk.
        self.R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "").strip()
        self.R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "").strip()
        self.R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
        self.R2_BUCKET = os.getenv("R2_BUCKET", "").strip()
        self.LOCAL_STORAGE_DIR = self.DATA_DIR / "uploads"

        # Google / YouTube OAuth
        self.GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
        self.GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()

        self.MAX_VIDEO_MB = _int("MAX_VIDEO_MB", 500)
        self.MAX_IMAGE_MB = _int("MAX_IMAGE_MB", 15)
        self.SCHEDULER_INTERVAL_SECONDS = max(5, _int("SCHEDULER_INTERVAL_SECONDS", 30))
        self.ENABLE_SCHEDULER = _flag("ENABLE_SCHEDULER", "1")
        # When on, the publisher simulates the YouTube upload (nothing is sent to Google).
        self.DRY_RUN_YOUTUBE = _flag("DRY_RUN_YOUTUBE", "0")

        # oauthlib refuses http:// redirects unless told otherwise (needed for localhost only).
        if self.BASE_URL.startswith("http://"):
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
        # Google may return extra previously granted scopes; don't crash on that.
        os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"

    @property
    def use_r2(self) -> bool:
        return all([self.R2_ACCOUNT_ID, self.R2_ACCESS_KEY_ID, self.R2_SECRET_ACCESS_KEY, self.R2_BUCKET])

    @property
    def youtube_configured(self) -> bool:
        return bool(self.GOOGLE_CLIENT_ID and self.GOOGLE_CLIENT_SECRET)

    @property
    def redirect_uri(self) -> str:
        return f"{self.BASE_URL}/youtube/callback"

    @property
    def cookie_secure(self) -> bool:
        return self.BASE_URL.startswith("https://")

    @property
    def token_key(self) -> bytes:
        raw = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
        if raw:
            return raw.encode()
        digest = hashlib.sha256(("adit-token:" + self.SECRET_KEY).encode()).digest()
        return base64.urlsafe_b64encode(digest)


settings = Settings()
