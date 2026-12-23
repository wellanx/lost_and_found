"""из исходного файла оставляем только пиксели с учётом ориентации."""

from collections.abc import Buffer
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO

from PIL import Image, ImageOps

from app.domain.categories import CATEGORIES
from app.domain.items import Item
from app.domain.storage import sensitive

MAX_FILE = 10 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_EDGE = 1600
THUMB_EDGE = 320


def allowed(item: Item) -> bool:
    return item.features.get("category") in CATEGORIES and not sensitive(item)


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
    with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as source:
        if (
            source.width * source.height > MAX_PIXELS
            or max(source.size) > 10000
            or getattr(source, "n_frames", 1) != 1
        ):
            raise ValueError("нужен одиночный снимок допустимого размера")
        source.verify()
    with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as source:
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
