"""Small copies of product pictures for shop cards, tiles and lists.

Product pictures are kept as supplied, often megabytes each, while lists show
them a few centimetres wide. A thumbnail is made the first time one is asked
for and kept beside the originals. Stored pictures never change (a new picture
gets a new name), so a thumbnail never goes out of date.
"""

from __future__ import annotations

import asyncio
import os
import warnings
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps

from app.core.logging import log_warning

# Cards show pictures up to 12rem wide; this stays sharp on high-density screens.
THUMBNAIL_SIZE = (400, 400)
# Pictures already this small gain nothing from another copy.
_SMALL_ENOUGH_BYTES = 20 * 1024
_MAX_PIXELS = 40_000_000

# A page can ask for dozens of new thumbnails at once; leave CPU for other requests.
_slots = asyncio.Semaphore(2)


def _make(original: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f".{uuid4().hex}.tmp")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(original) as source:
                if source.width * source.height > _MAX_PIXELS:
                    raise ValueError("picture has too many pixels")
                source.draft("RGB", THUMBNAIL_SIZE)
                image = ImageOps.exif_transpose(source)
                image = image.convert("RGBA" if image.has_transparency_data else "RGB")
        image.thumbnail(THUMBNAIL_SIZE)
        image.save(partial, "WEBP", quality=80)
        # Another worker may be making the same one; readers never see half a file.
        os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)


async def thumbnail(original: Path, uploads_root: Path) -> Path:
    """Return the thumbnail of a stored product picture, or the picture itself
    when it is already small or cannot be read."""
    destination = uploads_root / "shop-thumbnails" / f"{original.name}.webp"
    if destination.is_file():
        return destination
    if original.stat().st_size <= _SMALL_ENOUGH_BYTES:
        return original
    async with _slots:
        if destination.is_file():
            return destination
        try:
            await asyncio.to_thread(_make, original, destination)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            log_warning("Could not make a product thumbnail", file=original.name, error=str(exc))
            return original
    return destination


__all__ = ["THUMBNAIL_SIZE", "thumbnail"]
