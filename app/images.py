import io
from typing import Tuple

from PIL import Image, ImageOps, UnidentifiedImageError

_FORMATS = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
}


class ImageError(ValueError):
    pass


def validate_image(data: bytes) -> Tuple[str, str]:
    """Return (extension, content_type) or raise ImageError."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            img.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ImageError("That file is not a valid image.") from exc
    if fmt not in _FORMATS:
        raise ImageError("Only JPG, PNG and WEBP images are supported.")
    return _FORMATS[fmt]


def make_thumbnail(data: bytes) -> bytes:
    """Convert any supported image into a YouTube-friendly JPEG (<= 1280x720, well under 2 MB)."""
    validate_image(data)
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        else:
            img = img.convert("RGB")
        img.thumbnail((1280, 720))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=88, optimize=True)
        return out.getvalue()
