"""YouTube Data API v3 + Google OAuth 2.0 helpers."""
import json
import logging
import os
from dataclasses import dataclass
from typing import List, Optional, Tuple

import httplib2
import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from .config import settings

log = logging.getLogger("adit.youtube")

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
TOKEN_URI = "https://oauth2.googleapis.com/token"
CATEGORY_ID = "22"  # People & Blogs


class YouTubeError(Exception):
    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class UploadResult:
    video_id: str
    warning: Optional[str] = None

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def _flow() -> Flow:
    config = {
        "web": {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": TOKEN_URI,
            "redirect_uris": [settings.redirect_uri],
        }
    }
    return Flow.from_client_config(config, scopes=SCOPES, redirect_uri=settings.redirect_uri)


def build_auth_url() -> Tuple[str, str, Optional[str]]:
    """Returns (authorization_url, state, pkce_code_verifier)."""
    flow = _flow()
    url, state = flow.authorization_url(access_type="offline", include_granted_scopes="true", prompt="consent")
    return url, state, getattr(flow, "code_verifier", None)


def finish_auth(code: str, verifier: Optional[str]) -> Tuple[str, str, str]:
    """Exchange the OAuth code. Returns (refresh_token, channel_id, channel_title)."""
    flow = _flow()
    if verifier:
        flow.code_verifier = verifier
    try:
        flow.fetch_token(code=code)
    except Exception as exc:  # noqa: BLE001
        raise YouTubeError(f"Google rejected the authorization: {exc}") from exc
    creds = flow.credentials
    if not creds.refresh_token:
        raise YouTubeError(
            "Google did not return a refresh token. Remove Ad-it at https://myaccount.google.com/permissions "
            "and connect again."
        )
    try:
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        items = yt.channels().list(part="snippet", mine=True).execute().get("items", [])
    except HttpError as exc:
        raise _from_http_error(exc) from exc
    if not items:
        raise YouTubeError("This Google account has no YouTube channel. Create one at youtube.com first.")
    return creds.refresh_token, items[0]["id"], items[0]["snippet"]["title"]


def revoke(refresh_token: str) -> None:
    try:
        requests.post("https://oauth2.googleapis.com/revoke", params={"token": refresh_token}, timeout=10)
    except Exception:  # noqa: BLE001
        log.warning("Token revoke failed (ignored)", exc_info=True)


def _from_http_error(exc: HttpError) -> YouTubeError:
    status = getattr(exc.resp, "status", 0) or 0
    reason, message = "", str(exc)
    try:
        err = json.loads(exc.content.decode("utf-8")).get("error", {})
        message = err.get("message", message)
        reason = (err.get("errors") or [{}])[0].get("reason", "")
    except Exception:  # noqa: BLE001
        pass
    if reason == "quotaExceeded":
        message = "YouTube API daily quota exceeded (an upload costs 1,600 units; default quota is 10,000/day)."
    elif reason == "uploadLimitExceeded":
        message = "This channel has hit YouTube's daily upload limit."
    elif reason in ("youtubeSignupRequired", "channelNotFound"):
        message = "The connected Google account has no usable YouTube channel."
    retryable = status in (500, 502, 503, 504) or reason in ("backendError", "internalError")
    label = f"{status} {reason}".strip()
    return YouTubeError(f"YouTube API error ({label}): {message}", retryable=retryable)


def upload_video(
    refresh_token: str,
    video_path: str,
    mimetype: str,
    title: str,
    description: str,
    tags: List[str],
    privacy: str,
    thumbnail_path: Optional[str] = None,
) -> UploadResult:
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        scopes=SCOPES,
    )
    try:
        creds.refresh(GoogleRequest())
    except RefreshError as exc:
        raise YouTubeError(
            "Google access was revoked or has expired. Disconnect and reconnect your YouTube account."
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise YouTubeError(f"Could not reach Google to refresh access: {exc}", retryable=True) from exc

    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {
        "snippet": {"title": title, "description": description, "tags": tags, "categoryId": CATEGORY_ID},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video_path, mimetype=mimetype or "video/*", chunksize=8 * 1024 * 1024, resumable=True)
    warnings: List[str] = []
    try:
        request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            _status, response = request.next_chunk(num_retries=3)
    except HttpError as exc:
        raise _from_http_error(exc) from exc
    except (OSError, httplib2.HttpLib2Error) as exc:
        raise YouTubeError(f"Network error during upload: {exc}", retryable=True) from exc
    finally:
        fd = getattr(media, "_fd", None)
        if fd is not None:
            try:
                fd.close()
            except Exception:  # noqa: BLE001
                pass

    video_id = response["id"]
    actual = (response.get("status") or {}).get("privacyStatus", privacy)
    if actual != privacy:
        warnings.append(
            f"YouTube set visibility to '{actual}' instead of '{privacy}'. Videos uploaded by API projects that "
            "have not passed Google's compliance audit are locked to private."
        )

    if thumbnail_path and os.path.isfile(thumbnail_path):
        try:
            yt.thumbnails().set(
                videoId=video_id, media_body=MediaFileUpload(thumbnail_path, mimetype="image/jpeg")
            ).execute()
        except HttpError as exc:
            warnings.append(f"Video published, but the thumbnail was rejected: {_from_http_error(exc)}")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Video published, but setting the thumbnail failed: {exc}")

    return UploadResult(video_id=video_id, warning=" ".join(warnings) or None)
