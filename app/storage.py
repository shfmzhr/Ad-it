"""File storage: Cloudflare R2 when configured, otherwise local disk (great for testing)."""
import logging
import os
import shutil
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO

from fastapi.responses import FileResponse, RedirectResponse, Response

from .config import settings

log = logging.getLogger("adit.storage")


class LocalStorage:
    name = "local disk"

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root not in path.parents:
            raise ValueError("Invalid storage key")
        return path

    def save(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as out:
            shutil.copyfileobj(fileobj, out, length=1024 * 1024)

    def save_bytes(self, key: str, data: bytes, content_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def read_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def download(self, key: str, dest: str) -> None:
        shutil.copyfile(self._path(key), dest)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        try:
            self._path(key).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            log.warning("Could not delete %s", key, exc_info=True)

    def response(self, key: str, content_type: str) -> Response:
        path = self._path(key)
        if not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, media_type=content_type)


class R2Storage:
    name = "Cloudflare R2"

    def __init__(self) -> None:
        import boto3
        from botocore.config import Config

        kwargs = dict(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"})
        try:  # botocore >= 1.36 adds checksums that R2 does not accept by default
            cfg = Config(
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                **kwargs,
            )
        except TypeError:
            cfg = Config(**kwargs)
        self.bucket = settings.R2_BUCKET
        self.client = boto3.client(
            "s3",
            endpoint_url=f"https://{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=settings.R2_ACCESS_KEY_ID,
            aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=cfg,
        )

    def save(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        self.client.upload_fileobj(fileobj, self.bucket, key, ExtraArgs={"ContentType": content_type})

    def save_bytes(self, key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def read_bytes(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def download(self, key: str, dest: str) -> None:
        self.client.download_file(self.bucket, key, dest)

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, key: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        except Exception:  # noqa: BLE001
            log.warning("Could not delete %s from R2", key, exc_info=True)

    def response(self, key: str, content_type: str) -> Response:
        url = self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key, "ResponseContentType": content_type},
            ExpiresIn=3600,
        )
        return RedirectResponse(url, status_code=302)


@lru_cache(maxsize=1)
def get_storage():
    if settings.use_r2:
        log.info("Using Cloudflare R2 bucket %s", settings.R2_BUCKET)
        return R2Storage()
    log.info("R2 not configured - using local disk storage at %s", settings.LOCAL_STORAGE_DIR)
    return LocalStorage(settings.LOCAL_STORAGE_DIR)
