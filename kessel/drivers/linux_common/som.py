"""PNG helpers and in-memory Set-of-Marks annotation. Pillow is optional; nothing touches the screen."""

from __future__ import annotations

import io
import struct
import zlib

from ...core.types import Element

try:  # optional: SoM labels and 1:1 logical resizing
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover - exercised only where Pillow is missing
    Image = ImageDraw = None

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def png_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) read from the PNG IHDR chunk, without Pillow."""
    if len(data) < 24 or not data.startswith(PNG_MAGIC):
        return None
    return struct.unpack(">II", data[16:24])


def screenshot_to_global(sx: float, sy: float, origin_x: float, origin_y: float) -> tuple[float, float]:
    """Pixel of the (logical-scale) capture -> global logical coordinates."""
    return origin_x + sx, origin_y + sy


def _chunk(tag: bytes, payload: bytes) -> bytes:
    body = tag + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def encode_rgb_png(width: int, height: int, rgb: bytes) -> bytes:
    """PNG (RGB, 8 bit) from raw ``width*height*3`` bytes, stdlib only.

    Rows are left unfiltered: Pillow's adaptive filtering made a 1600x1000 capture take 45 ms instead of 12,
    for a file of about the same size. Readers decode it faster too.
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid image size {width}x{height}")
    if len(rgb) != width * height * 3:
        raise ValueError(f"expected {width * height * 3} RGB bytes for {width}x{height}, got {len(rgb)}")
    stride, rows = width * 3, memoryview(rgb)
    raw = b"".join(part for y in range(height) for part in (b"\x00", rows[y * stride:(y + 1) * stride]))
    return (
        PNG_MAGIC
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw, 1))
        + _chunk(b"IEND", b"")
    )


def resize_png(png: bytes, width: int, height: int) -> bytes:
    """Resize to ``width x height`` (LANCZOS) so pixels map 1:1 to logical coordinates."""
    if Image is None or png_size(png) in (None, (width, height)):
        return png
    with Image.open(io.BytesIO(png)) as img:
        out = io.BytesIO()
        img.convert("RGBA").resize((width, height), Image.LANCZOS).save(out, "PNG")
    return out.getvalue()


def annotate_som_png(
    png_bytes: bytes, elements: list[Element], origin_x: float = 0.0, origin_y: float = 0.0
) -> bytes:
    """Draw boxes and ``[index]`` pills on a copy of the PNG. Never touches the screen."""
    if not elements or Image is None:
        return png_bytes
    boxes = [(e.index, e.rect.global_rect) for e in elements if e.rect and e.rect.global_rect]
    if not boxes:
        return png_bytes
    try:
        with Image.open(io.BytesIO(png_bytes)) as src:
            img = src.convert("RGBA")
    except (OSError, ValueError):
        return png_bytes
    draw = ImageDraw.Draw(img)
    for index, (gx, gy, gw, gh) in boxes:
        x0, y0 = gx - origin_x, gy - origin_y
        x1, y1 = x0 + gw, y0 + gh
        if x1 < 0 or y1 < 0 or x0 > img.width or y0 > img.height:
            continue
        draw.rectangle((x0, y0, x1, y1), outline=(230, 40, 40, 255), width=2 if gw * gh > 400 else 1)
        label = f"[{index}]"
        l, t, r, b = draw.textbbox((0, 0), label)
        pill_w, pill_h = r - l + 6, b - t + 4
        px, py = max(0.0, x0), max(0.0, y0)
        draw.rectangle((px, py, px + pill_w, py + pill_h), fill=(230, 40, 40, 255))
        draw.text((px + 3 - l, py + 2 - t), label, fill=(255, 255, 255, 255))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()
