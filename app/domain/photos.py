"""автоконвертация фото (включая heic/heif с iphone) в чистый jpeg без метаданных."""

from collections.abc import Buffer
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pillow_heif
from PIL import Image, ImageOps

from app.domain.items import Item
from app.domain.storage import is_document

pillow_heif.register_heif_opener()

MAX_FILE = 10 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_EDGE = 1600
THUMB_EDGE = 320

SUPPORTED_FORMATS = ("JPEG", "PNG", "WEBP", "HEIF", "AVIF", "BMP", "TIFF", "GIF")
SUPPORTED_MIME_TYPES = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
        "image/heic-sequence",
        "image/heif-sequence",
        "image/avif",
        "image/bmp",
        "image/x-ms-bmp",
        "image/tiff",
        "image/gif",
    }
)
SUPPORTED_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif", ".bmp", ".tif", ".tiff", ".gif"}
)


def is_supported_image(mime_type: str = "", filename: str = "") -> bool:
    """принимает стандартные и экзотические фото-форматы (включая .heic/.heif с iphone)."""
    mime = mime_type.strip().lower().split(";", 1)[0]
    if mime in SUPPORTED_MIME_TYPES:
        return True
    if mime in ("", "application/octet-stream"):
        return Path(filename.strip()).suffix.lower() in SUPPORTED_EXTENSIONS
    return False


def allowed(item: Item) -> bool:
    """фото документов, пропусков и банковских карт не публикуются в каталоге."""
    return not is_document(item)


def photo_required(item: Item) -> bool:
    """для всех находок, кроме документов/карт/пропусков, фото обязательно."""
    return item.kind == "found" and not is_document(item)


class LimitedBuffer(BytesIO):
    def write(self, data: Buffer, /) -> int:
        if self.tell() + memoryview(data).nbytes > MAX_FILE:
            raise ValueError("файл слишком большой")
        return super().write(data)


@dataclass(frozen=True, repr=False)
class Photo:
    full: bytes
    thumb: bytes

    @property
    def digest(self) -> str:
        return sha256(self.full).hexdigest()


def encode(image: Image.Image, edge: int, quality: int) -> bytes:
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    output = BytesIO()
    image.save(output, format="JPEG", quality=quality, optimize=True)
    return output.getvalue()


def prepare(data: bytes) -> Photo:
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError("проверь размер файла")
    with Image.open(BytesIO(data), formats=SUPPORTED_FORMATS) as source:
        is_mpo = source.format == "MPO"
        if (
            source.width * source.height > MAX_PIXELS
            or max(source.size) > 10000
            or (not is_mpo and getattr(source, "n_frames", 1) != 1)
        ):
            raise ValueError("нужен одиночный снимок допустимого размера")
        source.verify()
    with Image.open(BytesIO(data), formats=SUPPORTED_FORMATS) as source:
        source.load()
        ImageOps.exif_transpose(source, in_place=True)
        source.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        clean = Image.new("RGB", source.size, "white")
        if "A" in source.getbands() or "transparency" in source.info:
            rgba = source.convert("RGBA")
            clean.paste(rgba, mask=rgba.getchannel("A"))
        else:
            clean.paste(source.convert("RGB"))
    full = encode(clean, MAX_EDGE, 85)
    if len(full) > 2 * 1024 * 1024:
        full = encode(clean, 1280, 75)
    if len(full) > 2 * 1024 * 1024:
        raise ValueError("фото слишком велико после сжатия")
    return Photo(full, encode(clean, THUMB_EDGE, 78))
