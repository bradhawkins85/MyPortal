"""Company banner and icon image files: validation, storage and rendering.

Every upload is decoded and written again as PNG, so nothing but pixels from
the uploaded file is ever stored or served. Files live in
``private_uploads/company-logos/<company>/`` and are only served through the
company API, which checks access.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[2] / "private_uploads" / "company-logos"
# The largest stored size of each kind of image.
KINDS: dict[str, tuple[int, int]] = {"icon": (512, 512), "banner": (1600, 600)}
MAX_BYTES = 5 * 1024 * 1024
_MAX_PIXELS = 40_000_000
_MIN_EDGE = 16
_FORMATS = ("PNG", "JPEG", "WEBP")
_TALK_PICTURE_SIZE = (300, 300)
_UNSUPPORTED = "Unsupported or invalid image. Use a PNG, JPEG or WebP file."


def require_kind(kind: str) -> None:
    if kind not in KINDS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")


def logo_path(logo: Mapping[str, Any]) -> Path:
    """Where a stored logo is on disk."""
    name = str(logo.get("storage_name") or "")
    if not name or Path(name).name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")
    return ROOT / str(int(logo["company_id"])) / name


def _refuse_cut_off(data: bytes) -> None:
    """Raise for an incomplete file.

    WeasyPrint tells Pillow, for the whole process, to accept images whose end
    is missing, so decoding alone does not notice.
    """
    with Image.open(BytesIO(data), formats=_FORMATS) as source:
        is_png = source.format == "PNG"
        is_webp = source.format == "WEBP"
        source.verify()  # reads a PNG to its last chunk; does little for the others
    if is_png:
        return
    if is_webp:
        complete = len(data) >= int.from_bytes(data[4:8], "little") + 8
    else:  # JPEG: the end marker comes after the start of the last scan
        complete = data.rfind(b"\xff\xd9") > data.rfind(b"\xff\xda")
    if not complete:
        raise ValueError("The image is incomplete")


def _decode(data: bytes) -> Image.Image:
    try:
        with Image.open(BytesIO(data), formats=_FORMATS) as source:
            width, height = source.size
            if width * height > _MAX_PIXELS:
                raise HTTPException(status_code=413, detail="The image's dimensions are too large.")
            if min(width, height) < _MIN_EDGE:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="The image is too small. Use one at least 16 pixels wide and tall.",
                )
            _refuse_cut_off(data)
            return ImageOps.exif_transpose(source).convert("RGBA")
    except HTTPException:
        raise
    except Image.DecompressionBombError as exc:
        raise HTTPException(status_code=413, detail="The image's dimensions are too large.") from exc
    except Exception as exc:  # Pillow raises many types for damaged files
        raise HTTPException(status_code=415, detail=_UNSUPPORTED) from exc


def store(data: bytes, company_id: int, kind: str) -> dict[str, Any]:
    image = _decode(data)
    image.thumbnail(KINDS[kind])
    if kind == "icon" and image.width != image.height:
        side = max(image.size)
        square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        square.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
        image = square
    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    payload = output.getvalue()
    name = f"{kind}-{uuid4().hex}.png"
    path = logo_path({"company_id": company_id, "storage_name": name})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return {
        "storage_name": name,
        "width": image.width,
        "height": image.height,
        "size_bytes": len(payload),
        "content_hash": hashlib.sha256(payload).hexdigest(),
    }


def remove_files(company_id: int) -> None:
    """Delete a deleted company's image files (its rows go with the company)."""
    shutil.rmtree(ROOT / str(int(company_id)), ignore_errors=True)


async def talk_picture(company_id: int, storage_name: str) -> bytes:
    """A company icon as Unifi Talk takes contact pictures.

    Talk keeps pictures as JPEG, which has no transparency, so the icon is put
    on white first.
    """

    def render() -> bytes:
        with Image.open(logo_path({"company_id": company_id, "storage_name": storage_name})) as source:
            icon = source.convert("RGBA").resize(_TALK_PICTURE_SIZE, Image.Resampling.LANCZOS)
        picture = Image.new("RGB", _TALK_PICTURE_SIZE, (255, 255, 255))
        picture.paste(icon, mask=icon.getchannel("A"))
        output = BytesIO()
        picture.save(output, "PNG", optimize=True)
        return output.getvalue()

    return await asyncio.to_thread(render)
