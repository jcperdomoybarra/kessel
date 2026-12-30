"""OS-agnostic local perception: OCR + visual readiness sensors.

Everything heavy (PIL, numpy, rapidocr_onnxruntime) is imported lazily and
degrades cleanly when missing, so this module is importable with the stdlib
alone and costs nothing while idle.
"""

from __future__ import annotations

import bisect
import functools
import hashlib
import io
import ntpath
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from kessel.common.som import encode_rgb_png
from kessel.core import textmatch
from kessel.core.types import Element, Rect


@dataclass
class OcrLine:
    text: str
    x: float
    y: float
    w: float
    h: float
    conf: float = 1.0
    words: tuple[tuple[str, float, float, float, float], ...] = ()  # (text, x, y, w, h) per word, if known
    word_confs: tuple[float, ...] = ()  # same order as words, when the engine reports them

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "conf": self.conf,
            "cx": self.cx,
            "cy": self.cy,
        }


# ---------------------------------------------------------------------------
# OCR engines
# ---------------------------------------------------------------------------

CREATE_NO_WINDOW = 0x08000000


def _is_windows(platform: str | None = None) -> bool:
    if platform is not None:
        plat = str(platform).lower()
        return plat in ("win32", "nt", "windows") or plat.startswith("win")
    return os.name == "nt" or sys.platform.lower() in ("win32", "nt", "windows") or sys.platform.lower().startswith("win")


def _run_kwargs() -> dict[str, Any]:
    """Windows: no console window may flash for a hidden tesseract run. Linux keeps its old call."""
    return {"creationflags": CREATE_NO_WINDOW} if _is_windows() else {}


def _env_get(env: Mapping[str, str] | None, key: str) -> str:
    source = os.environ if env is None else env
    if key in source:
        return source.get(key) or ""
    wanted = key.casefold()
    for name, value in source.items():
        if str(name).casefold() == wanted:
            return str(value or "")
    return ""


def _join_windows_path(base: str, *parts: str) -> str:
    text = str(base)
    if os.name == "nt" or "\\" in text or (len(text) > 1 and text[1] == ":"):
        return ntpath.normpath(ntpath.join(text, *parts))
    return os.path.join(text, *parts)


def _windows_tesseract_candidates(env: Mapping[str, str] | None) -> list[str]:
    drive = (_env_get(env, "SystemDrive") or "C:").rstrip("\\/")
    program_files = (
        _env_get(env, "PROGRAMFILES")
        or _env_get(env, "PROGRAMW6432")
        or f"{drive}\\Program Files"
    )
    program_files_x86 = _env_get(env, "PROGRAMFILES(X86)") or f"{drive}\\Program Files (x86)"
    local = _env_get(env, "LOCALAPPDATA")
    if not local:
        profile = _env_get(env, "USERPROFILE") or _env_get(env, "HOME")
        if profile:
            local = _join_windows_path(profile, "AppData", "Local")
    out = [
        _join_windows_path(program_files, "Tesseract-OCR", "tesseract.exe"),
        _join_windows_path(program_files_x86, "Tesseract-OCR", "tesseract.exe"),
    ]
    if local:
        out.append(_join_windows_path(local, "Programs", "Tesseract-OCR", "tesseract.exe"))
    return out


def resolve_tesseract_bin(
    tesseract_bin: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    isfile: Callable[[str], bool] | None = None,
) -> str:
    """The binary to run: an explicit caller value is kept as is; Windows searches PATH then the usual
    install roots. Linux keeps returning ``tesseract`` exactly as before."""
    requested = "tesseract" if not tesseract_bin else str(tesseract_bin)
    if requested != "tesseract" or not _is_windows(platform):
        return requested
    if which is not None:
        found = which(requested)
    elif env is None:
        found = shutil.which(requested)
    else:
        env_path = _env_get(env, "PATH")
        found = shutil.which(requested, path=env_path) if env_path else None
    if found:
        return found
    is_file = os.path.isfile if isfile is None else isfile
    for candidate in _windows_tesseract_candidates(env):
        if is_file(candidate):
            return candidate
    return requested


RAPIDOCR_MAX_WIDTH = 1280
_RAPID: Any = None
_RAPID_FAILED = False
_RAPID_LOCK = threading.Lock()


def _get_rapidocr() -> Any:
    """Return the cached RapidOCR instance, or None if unavailable."""
    global _RAPID, _RAPID_FAILED
    if _RAPID is not None or _RAPID_FAILED:
        return _RAPID
    with _RAPID_LOCK:
        if _RAPID is None and not _RAPID_FAILED:
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore

                _RAPID = RapidOCR(use_angle_cls=False, intra_op_num_threads=4, inter_op_num_threads=1)
            except Exception:
                _RAPID_FAILED = True
    return _RAPID


def _polygon_to_box(poly: Any) -> tuple[float, float, float, float]:
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    x0, y0 = min(xs), min(ys)
    return x0, y0, max(xs) - x0, max(ys) - y0


def _ocr_rapidocr(png_bytes: bytes, min_conf: float) -> list[OcrLine]:
    engine = _get_rapidocr()
    if engine is None:
        raise RuntimeError("rapidocr unavailable")
    scale, frame = 1.0, png_bytes
    try:
        from PIL import Image  # type: ignore
        import numpy as np  # type: ignore

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        if img.width > RAPIDOCR_MAX_WIDTH:
            scale = img.width / RAPIDOCR_MAX_WIDTH
            img = img.resize((RAPIDOCR_MAX_WIDTH, max(1, int(round(img.height / scale)))),
                             Image.Resampling.BILINEAR)
            frame = np.array(img)
    except Exception:  # PIL/numpy missing or undecodable PNG: let the engine take the raw bytes
        scale, frame = 1.0, png_bytes
    try:
        result = engine(frame)
    except Exception:
        if frame is not png_bytes:
            raise
        from PIL import Image  # type: ignore
        import numpy as np  # type: ignore

        result = engine(np.array(Image.open(io.BytesIO(png_bytes)).convert("RGB")))
    # RapidOCR returns (result, elapse); result is None when nothing is found.
    items = result[0] if isinstance(result, tuple) else result
    lines: list[OcrLine] = []
    for item in items or []:
        try:
            poly, text, conf = item[0], str(item[1]).strip(), float(item[2])
        except (IndexError, TypeError, ValueError):
            continue
        if not text or conf < min_conf:
            continue
        x, y, w, h = _polygon_to_box(poly)
        lines.append(OcrLine(text, x * scale, y * scale, w * scale, h * scale, conf))
    return lines


def _parse_tesseract_tsv(tsv: str, min_conf: float) -> list[OcrLine]:
    """Group tesseract TSV words into one OcrLine per (block, par, line)."""
    groups: dict[tuple[str, str, str], list[tuple[str, float, float, float, float, float]]] = {}
    order: list[tuple[str, str, str]] = []
    rows = tsv.splitlines()
    if not rows:
        return []
    header = rows[0].split("\t")
    try:
        idx = {name: header.index(name) for name in
               ("block_num", "par_num", "line_num", "left", "top", "width", "height", "conf", "text")}
    except ValueError:
        return []
    for row in rows[1:]:
        cols = row.split("\t")
        if len(cols) <= idx["text"]:
            continue
        text = cols[idx["text"]].strip()
        if not text:
            continue
        try:
            conf = float(cols[idx["conf"]])
            left, top = float(cols[idx["left"]]), float(cols[idx["top"]])
            width, height = float(cols[idx["width"]]), float(cols[idx["height"]])
        except ValueError:
            continue
        if conf < 0:
            continue
        key = (cols[idx["block_num"]], cols[idx["par_num"]], cols[idx["line_num"]])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((text, conf / 100.0, left, top, width, height))
    lines: list[OcrLine] = []
    for key in order:
        words = sorted(groups[key], key=lambda w: w[2])
        x0 = min(w[2] for w in words)
        y0 = min(w[3] for w in words)
        x1 = max(w[2] + w[4] for w in words)
        y1 = max(w[3] + w[5] for w in words)
        conf = sum(w[1] for w in words) / len(words)
        if conf < min_conf:
            continue
        lines.append(OcrLine(" ".join(w[0] for w in words), x0, y0, x1 - x0, y1 - y0, conf,
                             tuple((w[0], *w[2:]) for w in words), tuple(w[1] for w in words)))
    return lines


# The first one installed is used. The Spanish model reads English UI text as well as the English one does,
# for ~10 % more time on a full screen; both together ("spa+eng") cost ~50 % more.
TESSERACT_LANGS = ("spa", "eng")


@functools.lru_cache(maxsize=None)
def _installed_tesseract_langs(tesseract_bin: str) -> frozenset[str]:
    """What ``--list-langs`` reports, asked once per binary; empty if it fails or looks odd."""
    try:
        proc = subprocess.run([tesseract_bin, "--list-langs"], capture_output=True, timeout=10, check=False,
                              **_run_kwargs())
        if proc.returncode == 0:
            for stream in (proc.stdout, proc.stderr):  # tesseract 4.0 and older print to stderr
                rows = stream.decode("utf-8", errors="replace").strip().splitlines()
                if rows and rows[0].startswith("List of available languages"):
                    return frozenset(row.strip() for row in rows[1:])
    except Exception:
        pass
    return frozenset()


def _tesseract_lang_args(tesseract_bin: str) -> list[str]:
    """``-l`` for the preferred language installed, or for every installed one of ``KESSEL_OCR_LANGS=spa+eng``;
    none at all, i.e. tesseract's default, when there is nothing to pick."""
    override = os.environ.get("KESSEL_OCR_LANGS", "").strip()
    tesseract_bin = resolve_tesseract_bin(tesseract_bin)
    installed = _installed_tesseract_langs(tesseract_bin)
    langs = [lang for lang in (override.split("+") if override else TESSERACT_LANGS) if lang in installed]
    if not override:
        langs = langs[:1]
    return ["-l", "+".join(langs)] if langs else []


ENLARGE = 2  # "tesseract_x2": numbers and units ("15 %", "210 °C") are read far better on a bigger image


def _png_of(img: Any) -> bytes:
    """``img`` (RGB) as a PNG for tesseract, which reads the same pixels however they are packed: the quick way."""
    return encode_rgb_png(img.width, img.height, img.tobytes())


def _enlarged(png_bytes: bytes) -> bytes:
    from PIL import Image  # type: ignore

    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    # Bilinear is several times quicker than Lanczos on a 2x full-screen image and reads just as well.
    return _png_of(img.resize((img.width * ENLARGE, img.height * ENLARGE), Image.Resampling.BILINEAR))


def _scaled_back(line: OcrLine, k: float) -> OcrLine:
    return OcrLine(line.text, line.x / k, line.y / k, line.w / k, line.h / k, line.conf,
                   tuple((w[0], *(v / k for v in w[1:])) for w in line.words))


# ---------------------------------------------------------------------------
# Text on coloured fills (accent buttons, info bars, selected rows)
# ---------------------------------------------------------------------------
# Tesseract drops light text on a saturated background (a blue "Guardar", a red "No guardar") from a full
# screen. Those rectangles are cheap to find, so each is read again on its own, as dark text on white.

FILL_STEP = (2, 4)  # search grid (rows, columns), pixels: rows finer, so a bar stays whole around a button in it
FILL_CHROMA = 45  # max - min channel: window backgrounds, dark themes included, stay well below
FILL_W = (24, 4096)
FILL_H = (14, 130)  # a button, a row or a bar; a calculator's "=" spans two rows
FILL_MAX_REGIONS = 12
FILL_MAX_AREA = 400_000  # pixels over all regions: bounds the second read on colourful pages
FILL_MIN_CONF = 0.8  # per word: a made-up line can become a wrong click
FILL_PAD = 20
FILL_TIMEOUT_S = 2


def _colour_boxes(rgb: Any) -> list[tuple[int, int, int, int]]:
    """``(x0, y0, x1, y1)`` of the button- or bar-sized rectangles filled with a saturated colour."""
    import numpy as np  # type: ignore

    sy, sx = FILL_STEP
    a = rgb[::sy, ::sx].astype(np.int16)
    on = (a.max(2) - a.min(2)) >= FILL_CHROMA
    if not on.any():
        return []
    # runs of saturated cells along each row, cut where the colour jumps
    cut = np.abs(np.diff(a, axis=1)).max(2) > 40
    first, last = on.copy(), on.copy()
    first[:, 1:] &= ~on[:, :-1] | cut
    last[:, :-1] &= ~on[:, 1:] | cut
    (ys, x0), x1 = np.nonzero(first), np.nonzero(last)[1] + 1
    long = x1 - x0 >= 4  # drops the confetti of photos and icons
    ys, x0, x1 = ys[long], x0[long], x1[long]
    colour = a[ys, x0].tolist()
    root = list(range(len(ys)))

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = i = root[root[i]]
        return i

    above: list[int] = []
    row: list[int] = []
    at = -1
    for i, (y, lo, hi) in enumerate(zip(ys.tolist(), x0.tolist(), x1.tolist())):
        if y != at:
            above, row, at = (row if y == at + 1 else []), [], y
        row.append(i)
        for j in above:
            if x0[j] < hi and lo < x1[j] and max(abs(c - d) for c, d in zip(colour[i], colour[j])) <= 40:
                root[find(i)] = find(j)
    boxes: dict[int, list[int]] = {}
    for i, (y, lo, hi) in enumerate(zip(ys.tolist(), x0.tolist(), x1.tolist())):
        b = boxes.setdefault(find(i), [lo, y, hi, y + 1, 0])
        b[0], b[2], b[3], b[4] = min(b[0], lo), max(b[2], hi), y + 1, b[4] + hi - lo
    height, width = rgb.shape[:2]
    out = []
    for lo, top, hi, bottom, cells in boxes.values():
        w, h = (hi - lo) * sx, (bottom - top) * sy
        if (FILL_W[0] <= w <= FILL_W[1] and FILL_H[0] <= h <= FILL_H[1]
                and cells >= 0.45 * (hi - lo) * (bottom - top)):
            out.append((max(0, lo * sx - 3), max(0, top * sy - 3),
                        min(width, hi * sx + 3), min(height, bottom * sy + 3)))
    return out


def _dark_on_light(crop: Any) -> Any:
    """Grey image of a filled rectangle: the fill white, whatever is drawn on it dark, the corners and
    surroundings blanked. None when nothing is drawn on it or it is not one flat colour."""
    import numpy as np  # type: ignore

    a = crop.astype(np.int16)
    d = np.abs(a - np.median(a.reshape(-1, 3), axis=0).astype(np.int16)).max(2)
    near = d < 30
    inside = (np.logical_or.accumulate(near, 1) & np.logical_or.accumulate(near[:, ::-1], 1)[:, ::-1]
              & np.logical_or.accumulate(near, 0) & np.logical_or.accumulate(near[::-1], 0)[::-1])
    total = int(np.count_nonzero(inside))
    if not total or np.count_nonzero(near) < 0.5 * total:
        return None
    ink = d[inside & (d >= 60)]
    if ink.size < 12:
        return None
    grey = 255 - np.clip(d * (255.0 / np.percentile(ink, 99.5)), 0, 255)
    grey[~inside] = 255
    return grey.astype(np.uint8)


def _equals_sign(grey: Any) -> tuple[int, int, int, int] | None:
    """``(x, y, w, h)`` of a lone "=" (two equal bars), which tesseract does not read on its own."""
    import numpy as np  # type: ignore

    ink = grey[2:-2, 2:-2] < 128
    xs, ys = np.flatnonzero(ink.any(axis=0)), np.flatnonzero(ink.any(axis=1))
    if not xs.size:
        return None
    w, h = int(xs[-1] - xs[0] + 1), int(ys[-1] - ys[0] + 1)
    bars = np.split(ys, np.flatnonzero(np.diff(ys) > 1) + 1)
    if not (6 <= w <= 30 and h <= w and len(bars) == 2 and abs(len(bars[0]) - len(bars[1])) <= 1
            and max(map(len, bars)) * 3 <= w and ink[ys, xs[0]:xs[-1] + 1].mean() >= 0.85):
        return None
    return int(xs[0]) + 2, int(ys[0]) + 2, w, h


def _ocr_coloured(png_bytes: bytes, tesseract_bin: str) -> list[tuple[OcrLine, tuple[int, int, int, int]]]:
    """``(line, its rectangle)`` for the text on coloured fills. One tesseract run over all of them, stacked;
    none, and no run, when there are no such fills."""
    import numpy as np  # type: ignore
    from PIL import Image  # type: ignore

    rgb = np.asarray(Image.open(io.BytesIO(png_bytes)).convert("RGB"))
    found: list[tuple[OcrLine, tuple[int, int, int, int]]] = []
    slots: list[tuple[Any, tuple[int, int, int, int]]] = []
    area = 0
    for box in sorted(_colour_boxes(rgb), key=lambda b: (b[0] - b[2]) * (b[3] - b[1])):  # largest first
        x0, y0, x1, y1 = box
        size = (x1 - x0) * (y1 - y0)
        if len(slots) >= FILL_MAX_REGIONS or area + size > FILL_MAX_AREA:
            continue
        grey = _dark_on_light(rgb[y0:y1, x0:x1])
        if grey is None:
            continue
        if sign := _equals_sign(grey):
            found.append((OcrLine("=", x0 + sign[0], y0 + sign[1], sign[2], sign[3], 0.9), box))
            continue
        area += size
        img = Image.fromarray(grey)
        slots.append((img.resize((img.width * ENLARGE, img.height * ENLARGE), Image.Resampling.LANCZOS), box))
    if not slots:
        return found
    sheet = Image.new("L", (max(i.width for i, _ in slots) + 2 * FILL_PAD,
                            sum(i.height + FILL_PAD for i, _ in slots) + FILL_PAD), 255)
    tops, y = [], FILL_PAD
    for img, _ in slots:
        sheet.paste(img, (FILL_PAD, y))
        tops.append(y)
        y += img.height + FILL_PAD
    out = io.BytesIO()
    sheet.save(out, format="PNG", compress_level=1)
    for line in _ocr_tesseract_raw(out.getvalue(), 0.0, tesseract_bin, timeout=FILL_TIMEOUT_S):
        i = max(0, bisect.bisect_right(tops, line.cy) - 1)
        words: list[tuple[str, float, float, float, float]] = []
        confs: list[float] = []
        box = slots[i][1]
        for (text, x, wy, w, h), conf in zip(line.words, line.word_confs):
            if conf >= FILL_MIN_CONF and sum(c.isalnum() for c in text) >= 2:
                words.append((text, box[0] + (x - FILL_PAD) / ENLARGE, box[1] + (wy - tops[i]) / ENLARGE,
                              w / ENLARGE, h / ENLARGE))
                confs.append(conf)
        if words:
            x0, y0 = min(w[1] for w in words), min(w[2] for w in words)
            found.append((OcrLine(" ".join(w[0] for w in words), x0, y0, max(w[1] + w[3] for w in words) - x0,
                                  max(w[2] + w[4] for w in words) - y0, sum(confs) / len(confs), tuple(words)), box))
    return found


def _merge_coloured(lines: list[OcrLine], extra: list[tuple[OcrLine, tuple[int, int, int, int]]]) -> list[OcrLine]:
    """Add what the second read found and the first one missed. A first-read line in the same place is
    replaced only if it lies within that rectangle and was read with less confidence."""
    def shared(a: OcrLine, b: OcrLine) -> float:
        w = min(a.x + a.w, b.x + b.w) - max(a.x, b.x)
        h = min(a.y + a.h, b.y + b.h) - max(a.y, b.y)
        return w * h / max(1.0, min(a.w * a.h, b.w * b.h)) if w > 0 and h > 0 else 0.0

    out = list(lines)
    for new, (x0, y0, x1, y1) in extra:
        same = [old for old in out if shared(old, new) > 0.3]
        wanted = f" {textmatch.normalize_text(new.text)} "
        if any(wanted in f" {textmatch.normalize_text(old.text)} " or new.text in old.text.split() for old in same):
            continue
        out = [old for old in out if not (old in same and old.conf < new.conf
                                          and x0 <= old.cx <= x1 and y0 <= old.cy <= y1
                                          and old.w <= x1 - x0)]
        out.append(new)
    return out


_COLOURED_CACHE: OrderedDict[tuple, list[tuple[OcrLine, tuple[int, int, int, int]]]] = OrderedDict()
_COLOURED_CACHE_LOCK = threading.Lock()
_COLOURED_CACHE_MAX = 4


def _ocr_coloured_cached(png_bytes: bytes, tesseract_bin: str) -> list[tuple[OcrLine, tuple[int, int, int, int]]]:
    """``_ocr_coloured`` remembered per pixels/binary/implementation: a fallback tesseract_x2 read of the same
    frame does not scan and OCR every coloured fill a second time."""
    fn = _ocr_coloured
    key = (hashlib.sha256(png_bytes).digest(), tesseract_bin, fn)
    with _COLOURED_CACHE_LOCK:
        if key in _COLOURED_CACHE:
            _COLOURED_CACHE.move_to_end(key)
            return list(_COLOURED_CACHE[key])
    found = fn(png_bytes, tesseract_bin)
    with _COLOURED_CACHE_LOCK:
        _COLOURED_CACHE[key] = list(found)
        _COLOURED_CACHE.move_to_end(key)
        while len(_COLOURED_CACHE) > _COLOURED_CACHE_MAX:
            _COLOURED_CACHE.popitem(last=False)
    return found


def _ocr_tesseract(png_bytes: bytes, min_conf: float, tesseract_bin: str, *, enlarge: bool = False) -> list[OcrLine]:
    tesseract_bin = resolve_tesseract_bin(tesseract_bin)
    extra: list[tuple[OcrLine, tuple[int, int, int, int]]] = []

    def coloured() -> None:
        try:
            extra.extend(_ocr_coloured_cached(png_bytes, tesseract_bin))
        except Exception:  # no PIL/numpy, an odd image: the full read stands on its own
            pass

    second = threading.Thread(target=coloured)  # alongside the full read, so it adds little or no time
    second.start()
    try:
        lines = _ocr_tesseract_raw(_enlarged(png_bytes) if enlarge else png_bytes, min_conf, tesseract_bin)
    finally:
        second.join()
    if enlarge:
        lines = [_scaled_back(ln, ENLARGE) for ln in lines]
    return _merge_coloured(lines, [e for e in extra if e[0].conf >= min_conf])


def _runnable_tasks() -> int:
    """Tasks running or waiting for a core right now; 0 where the kernel does not say."""
    try:
        with open("/proc/loadavg", encoding="ascii") as f:
            return int(f.read().split()[3].split("/")[0])
    except (OSError, ValueError, IndexError):
        return 0


def _ocr_threads() -> str:
    """Tesseract's threads spin while they wait for each other: with more tasks than cores, four of them took
    two to four times as long as one for the same text. With free cores, four are ~10 % quicker."""
    return os.environ.get("KESSEL_OCR_THREADS") or ("1" if _runnable_tasks() > (os.cpu_count() or 1) else "4")


def _ocr_tesseract_raw(png_bytes: bytes, min_conf: float, tesseract_bin: str,
                       *, timeout: float = 60) -> list[OcrLine]:
    tesseract_bin = resolve_tesseract_bin(tesseract_bin)
    env = {**os.environ, "OMP_THREAD_LIMIT": _ocr_threads()}
    proc = subprocess.run(
        [tesseract_bin, "stdin", "stdout", *_tesseract_lang_args(tesseract_bin), "--psm", "11", "tsv"],
        input=png_bytes,
        capture_output=True,
        timeout=timeout,
        check=False,
        env=env,
        **_run_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"tesseract failed ({proc.returncode})")
    return _parse_tesseract_tsv(proc.stdout.decode("utf-8", errors="replace"), min_conf)


def ocr_png(
    png_bytes: bytes,
    *,
    min_conf: float = 0.4,
    engine: str = "auto",
    tesseract_bin: str | None = None,
) -> tuple[list[OcrLine], str]:
    """OCR a PNG. Returns (lines sorted by (y, x), engine name).

    In ``auto`` mode, prefers ``tesseract`` (faster on CPU, 0 MB idle RAM) and falls back to
    ``rapidocr``; override via ``KESSEL_OCR_ENGINE=rapidocr|tesseract``.
    """
    if not png_bytes:
        return [], "none"
    tesseract_bin = resolve_tesseract_bin(tesseract_bin)
    chosen = engine
    if chosen == "auto":
        env_eng = os.environ.get("KESSEL_OCR_ENGINE", "").strip().lower()
        if env_eng in ("tesseract", "rapidocr"):
            chosen = env_eng
    order = (
        ("tesseract", "rapidocr") if chosen == "auto"
        else ("tesseract",) if chosen == "tesseract"
        else ("tesseract_x2",) if chosen == "tesseract_x2"
        else ("rapidocr",) if chosen == "rapidocr"
        else ()
    )
    lines: list[OcrLine] | None = None
    used = "none"
    for candidate in order:
        try:
            if candidate in ("tesseract", "tesseract_x2"):
                lines = _ocr_tesseract(png_bytes, min_conf, tesseract_bin, enlarge=candidate == "tesseract_x2")
                used = candidate
            else:
                lines, used = _ocr_rapidocr(png_bytes, min_conf), "rapidocr"
            break
        except Exception:
            lines = None
    if lines is None:
        return [], "none"
    lines.sort(key=lambda l: (l.y, l.x))
    return lines, used


def ocr_lines_to_elements(
    lines: list[OcrLine],
    *,
    origin: tuple[float, float] | None = None,
    window_id: str = "",
) -> list[Element]:
    ox, oy = origin if origin else (0.0, 0.0)
    out: list[Element] = []
    for i, line in enumerate(lines):
        out.append(
            Element(
                index=i,
                role="ocr_text",
                label=line.text,
                rect=Rect(
                    line.x, line.y, line.w, line.h,
                    global_rect=(ox + line.x, oy + line.y, line.w, line.h),
                ),
                attributes={"source": "ocr", "conf": round(line.conf, 3), "window_id": window_id},
            )
        )
    return out


# ---------------------------------------------------------------------------
# Text matching
# ---------------------------------------------------------------------------


def _span(line: OcrLine, first: int, last: int) -> OcrLine:
    """The words ``first..last`` of a line as their own hit (the whole line is returned as is)."""
    words = line.text.split()
    if first == 0 and last >= len(words) - 1:
        return line
    boxes = [w[1:] for w in line.words] if len(line.words) == len(words) else None
    box = textmatch.span_box(line.text, (line.x, line.y, line.w, line.h), boxes, first, last)
    return OcrLine(" ".join(words[first:last + 1]), *box, line.conf, line.words[first:last + 1])


def find_text_matches(lines: list[OcrLine], query: str) -> list[OcrLine]:
    """Every equally good hit for ``query`` (more than one = ambiguous), in reading order."""
    hits = textmatch.best_hits([l.text.split() for l in lines], query)
    return [_span(lines[h.line], h.first, h.last) for h in hits]


def find_text_match(lines: list[OcrLine], query: str) -> OcrLine | None:
    """The single best hit, or None when there is none or several tie."""
    hits = find_text_matches(lines, query)
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# Visual sensors
# ---------------------------------------------------------------------------


CHANGED_PIXEL_LEVELS = 6  # of 255: dark themes highlight with ~10
CHANGED_MIN_PIXELS = 8
SMALL_CHANGE_HOLD_S = 1.0  # longer than half a caret blink, so a blinking caret never counts
SMALL_CHANGE_LIMIT_S = 2.5  # a small lasting change is taken as the result this long after the action


def frame_fingerprint(png_bytes: bytes) -> dict:
    try:
        from PIL import Image  # type: ignore
        import numpy as np  # type: ignore

        gray = Image.open(io.BytesIO(png_bytes)).convert("L")
        grid = np.asarray(gray.resize((96, 96)), dtype=np.float32)
        # background = most common (quantized) gray level
        hist = np.bincount((grid // 8).astype(np.int64).ravel(), minlength=33)
        bg = int(hist.argmax())
        non_bg = float(np.mean(np.abs(grid // 8 - bg) > 1))
        return {
            "grid": grid,
            "gray": np.asarray(gray),
            "std": float(grid.std()),
            "non_bg_ratio": non_bg,
            "bytes_len": len(png_bytes),
        }
    except Exception:
        return {
            "sha": hashlib.sha256(png_bytes).hexdigest(),
            "bytes_len": len(png_bytes),
            "std": 99.0,
            "non_bg_ratio": 1.0,
        }


def frame_diff(fp_a: dict, fp_b: dict) -> float:
    a, b = fp_a.get("grid"), fp_b.get("grid")
    if a is not None and b is not None and getattr(a, "shape", None) == getattr(b, "shape", None):
        import numpy as np  # type: ignore

        return float(np.mean(np.abs(a - b)))
    sa, sb = fp_a.get("sha"), fp_b.get("sha")
    if sa is not None and sa == sb:
        return 0.0
    return 100.0


def changed_box(fp_a: dict, fp_b: dict) -> tuple[int, int, int, int] | None:
    """``(x, y, w, h)`` around every pixel that differs, however few; None if the frames look the same.

    ``frame_diff`` averages the whole window, so a ticked checkbox or a new status label moves it by
    ~0.02 when a real transition needs > 1. Captures are lossless: a few levels are already a change.
    """
    a, b = fp_a.get("gray"), fp_b.get("gray")
    if a is None or b is None:
        return None  # no PIL/numpy: frame_diff compares hashes and already sees any difference
    if a.shape != b.shape:
        return 0, 0, int(b.shape[1]), int(b.shape[0])
    import numpy as np  # type: ignore

    mask = (np.maximum(a, b) - np.minimum(a, b)) >= CHANGED_PIXEL_LEVELS
    if int(np.count_nonzero(mask)) < CHANGED_MIN_PIXELS:
        return None
    xs, ys = np.flatnonzero(mask.any(axis=0)), np.flatnonzero(mask.any(axis=1))
    return int(xs[0]), int(ys[0]), int(xs[-1] - xs[0] + 1), int(ys[-1] - ys[0] + 1)


CONTENT_EDGE_LEVELS = 30  # of 255, between neighbours: strokes of text and icons
CONTENT_MIN_EDGES = 60  # fewer is a caret (40), a highlight band or nothing


def content_crop(png_bytes: bytes, box: tuple[int, int, int, int]) -> tuple[bytes, tuple[int, int]] | None:
    """``(png, (x, y))`` of what is drawn inside ``box`` (x, y, w, h) of a capture, cut to it; None when that
    area is uniform (or PIL/numpy is missing)."""
    try:
        from PIL import Image  # type: ignore
        import numpy as np  # type: ignore

        x, y, w, h = box
        img = Image.open(io.BytesIO(png_bytes)).convert("RGB").crop((x, y, x + w, y + h))
        edges = np.abs(np.diff(np.asarray(img.convert("L"), dtype=np.int16), axis=1)) >= CONTENT_EDGE_LEVELS
        edges[:, edges.mean(axis=0) > 0.9] = False  # a border or separator from top to bottom
        if int(np.count_nonzero(edges)) < CONTENT_MIN_EDGES:
            return None
        xs, ys = np.flatnonzero(edges.any(axis=0)), np.flatnonzero(edges.any(axis=1))
        left, top = max(0, int(xs[0]) - 8), max(0, int(ys[0]) - 8)
        part = img.crop((left, top, min(img.width, int(xs[-1]) + 10), min(img.height, int(ys[-1]) + 9)))
        return _png_of(part), (x + left, y + top)
    except Exception:
        return None


CARET_LEVELS = 40  # of 255, against the background
CARET_MAX_W = 4
CARET_H = (14, 96)
CARET_CLEAR = 12  # empty pixels on both sides: letters of a "Loading..." line stand closer than this


def is_splash_or_blank(png_bytes: bytes, *, min_non_bg: float = 0.025, min_std: float = 5.0) -> bool:
    if not png_bytes:
        return True
    fp = frame_fingerprint(png_bytes)
    if fp["non_bg_ratio"] >= min_non_bg or fp["std"] >= min_std:
        return False
    return not (_has_top_chrome(fp.get("gray")) or _has_caret(fp.get("gray")))


def _has_top_chrome(gray: Any) -> bool:
    """True if the top band has sharp detail (menu, toolbar, prompt) spread over many columns.

    The 96x96 grid averages thin text away on a large dark window, which then looks blank although it is
    ready. A loading screen draws its logo or spinner in the middle, not along the top. The outer pixels
    are left out: they are the window border.
    """
    if gray is None:
        return False
    import numpy as np  # type: ignore

    band = gray[4:min(96, gray.shape[0] // 8), 4:-4].astype(np.int16)
    if band.size == 0:
        return False
    return int(np.count_nonzero((np.abs(np.diff(band, axis=1)) >= 40).any(axis=0))) >= 80


def _has_caret(gray: Any) -> bool:
    """True if a thin upright bar stands alone: the text cursor, all an empty editor may draw."""
    if gray is None:
        return False
    import numpy as np  # type: ignore

    inner = gray[4:-4, 4:-4].astype(np.int16)  # without the window border
    if inner.size == 0:
        return False
    ink = np.abs(inner - int(np.median(inner))) >= CARET_LEVELS
    edges = np.diff(np.pad(ink, ((1, 1), (0, 0))).astype(np.int8), axis=0).T
    xs, tops = np.nonzero(edges == 1)
    bottoms = np.nonzero(edges == -1)[1]
    tall = (bottoms - tops >= CARET_H[0]) & (bottoms - tops <= CARET_H[1])
    for x, top, bottom in zip(xs[tall], tops[tall], bottoms[tall]):
        if ink[top:bottom, max(0, x - CARET_CLEAR):x].any():
            continue
        cols = ink[top:bottom, x:x + CARET_MAX_W + CARET_CLEAR].any(axis=0)
        width = int(np.argmin(cols)) if not cols.all() else len(cols)
        if width <= CARET_MAX_W and not cols[width:width + CARET_CLEAR].any():
            return True
    return False


def _only_caret_changed(fp_a: dict, fp_b: dict) -> bool:
    box = changed_box(fp_a, fp_b)
    return box is None or (box[2] <= CARET_MAX_W and box[3] <= CARET_H[1])


def _pause(poll_ms: int, stable_since: float | None, stable_ms: int, now: float) -> float:
    """Seconds until the next frame: ``poll_ms``, or less when the screen will have been stable long enough
    before that (the deciding frame was otherwise up to a whole poll late)."""
    wait = poll_ms / 1000.0
    if stable_since is None:
        return wait
    # the hair over keeps float rounding from leaving the frame a nanosecond short
    return min(wait, max(0.0, stable_since + stable_ms / 1000.0 - now) + 1e-6)


def wait_visual_ready(
    grab_png: Callable[[], bytes | None],
    *,
    stable_ms: int = 800,
    timeout_s: float = 15.0,
    poll_ms: int = 200,
    diff_threshold: float = 1.5,
    require_non_blank: bool = True,
    sleep_fn: Callable[[float], Any] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> tuple[bytes | None, dict]:
    start = clock_fn()
    last_png: bytes | None = None
    prev_fp: dict | None = None
    stable_since: float | None = None
    frames = skipped = 0
    ready = False
    prev_blank = seen_content = False
    while True:
        now = clock_fn()
        try:
            png = grab_png()
        except Exception:
            png = None
        if png:
            frames += 1
            last_png = png
            blank = require_non_blank and is_splash_or_blank(png)
            skipped += blank
            fp = frame_fingerprint(png)
            # a blank frame only belongs to a still stretch if nothing but a caret blinked
            if prev_fp is not None and (
                _only_caret_changed(prev_fp, fp) if blank or prev_blank else frame_diff(prev_fp, fp) < diff_threshold
            ):
                if stable_since is None:
                    stable_since = now
            else:
                stable_since, seen_content = None, False
            seen_content = seen_content or not blank
            prev_fp, prev_blank = fp, blank
            ready = seen_content and stable_since is not None and (now - stable_since) * 1000.0 >= stable_ms
        if ready:
            break
        if clock_fn() - start >= timeout_s:
            break
        sleep_fn(_pause(poll_ms, stable_since if seen_content else None, stable_ms, clock_fn()))
    return last_png, {
        "ready": ready,
        "elapsed_s": round(clock_fn() - start, 3),
        "frames": frames,
        "skipped_blank": skipped,
        "timed_out": not ready,
    }


def wait_repaint(
    grab_png: Callable[[], bytes | None],
    before_png: bytes,
    *,
    change_timeout_s: float = 1.2,
    timeout_s: float = 3.0,
    poll_ms: int = 30,
    sleep_fn: Callable[[float], Any] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> tuple[bytes | None, bool]:
    """Poll until the screen differs from ``before_png`` and two frames agree; ``(last frame, changed)``.

    Returns as soon as that happens. An input that changes nothing visible ends at ``change_timeout_s``.
    """

    def differs(a: dict, b: dict) -> bool:
        if a.get("gray") is None or b.get("gray") is None:
            return frame_diff(a, b) > 0
        box = changed_box(a, b)
        return box is not None and box[2] > 3  # narrower is a blinking text caret

    start = clock_fn()
    ref = frame_fingerprint(before_png)
    last_png, prev, changed = None, None, False
    while True:
        png = grab_png()
        if png:
            last_png, fp = png, frame_fingerprint(png)
            if changed and not differs(prev, fp):
                break
            changed, prev = changed or differs(ref, fp), fp
        elapsed = clock_fn() - start
        if elapsed >= (timeout_s if changed else change_timeout_s):
            break
        sleep_fn(poll_ms / 1000.0)
    return last_png, changed


def wait_visual_settled(
    grab_png: Callable[[], bytes | None],
    *,
    baseline_png: bytes | None = None,
    before_png: bytes | None = None,
    require_change: bool = True,
    stable_ms: int = 600,
    timeout_s: float = 25.0,
    change_timeout_s: float | None = None,
    small_change_limit_s: float | None = None,
    poll_ms: int = 120,
    change_threshold: float = 1.2,
    stable_threshold: float = 0.8,
    on_stable: Callable[[bytes], Any] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> tuple[bytes | None, dict]:
    """Wait for a change from ``baseline_png`` and then for a stable screen.

    A change too small for ``change_threshold`` is not taken at once, since a bigger one may be coming (echo
    first, answer later): when none has started by the limit, a small one that lasted ends the wait as
    settled, with its box in ``small_change`` (from ``small_change_limit_s`` on, a small change that
    lasted does not wait for the full limit; a caller whose action is expected to be small, like typing,
    can pass ``SMALL_CHANGE_HOLD_S``). It is measured from ``before_png`` when the baseline was taken after
    the action.

    ``on_stable(png)``: called with each candidate frame once it has become still, both after a large change
    and while a small lasting change is being held, so work on it (OCR) can overlap the wait. The frame counts
    only if it is the one returned: a caller must compare it with the final ``png`` and drop its work when
    they differ.
    """
    start = clock_fn()
    base_fp = frame_fingerprint(baseline_png) if baseline_png else None
    ref_fp = frame_fingerprint(before_png) if before_png and before_png != baseline_png else base_fp
    need_change = require_change and base_fp is not None
    small_limit = SMALL_CHANGE_LIMIT_S if small_change_limit_s is None else max(
        SMALL_CHANGE_HOLD_S, float(small_change_limit_s))
    start_limit = (
        min(timeout_s, max(5.0, stable_ms / 1000.0 * 3.0))
        if change_timeout_s is None else min(timeout_s, float(change_timeout_s))
    )
    changed = not need_change
    last_png: bytes | None = None
    prev_png: bytes | None = None
    prev_fp: dict | None = None
    stable_since: float | None = None
    notified: bytes | None = None
    frames = 0
    consec_none = 0
    settled = False
    no_change = False
    lost_window = False
    small_box: tuple[int, int, int, int] | None = None
    small_since: float | None = None

    def offer(png: bytes) -> None:
        """Give ``on_stable`` a frame once; OCR on it is keyed by its pixels, so a later different frame
        can never reuse it."""
        nonlocal notified
        if on_stable is None or png == notified:
            return
        notified = png
        try:
            on_stable(png)
        except Exception:  # only a head start: never a reason to fail the wait
            pass

    while True:
        now = clock_fn()
        try:
            png = grab_png()
        except Exception:
            png = None
        if png:
            consec_none = 0
            frames += 1
            last_png = png
            fp = frame_fingerprint(png)
            if not changed and (
                (base_fp is not None and frame_diff(base_fp, fp) >= change_threshold)
                or (ref_fp is not None and ref_fp is not base_fp and frame_diff(ref_fp, fp) >= change_threshold)
            ):
                changed, small_box = True, None
            if not changed:
                small_box = changed_box(ref_fp, fp)
                if small_box is None:
                    small_since = None
                else:
                    small_since = now if small_since is None else small_since
                    # A small change that is still too (not a blinking caret) is the likely result:
                    # offer its frame before the hold/limit wait so OCR overlaps it.
                    if prev_fp is not None and frame_diff(prev_fp, fp) < stable_threshold and prev_png == png:
                        offer(png)
            if changed:
                if prev_fp is not None and frame_diff(prev_fp, fp) < stable_threshold:
                    if stable_since is None:
                        stable_since = now
                        offer(png)
                    elif prev_png == png:
                        offer(png)  # it drifted slightly while still counted stable: offer the now-still frame
                    if (now - stable_since) * 1000.0 >= stable_ms:
                        settled = True
                else:
                    stable_since = None
            prev_fp, prev_png = fp, png
        else:
            consec_none += 1
            if consec_none >= 4:
                lost_window = True
                break
        if settled:
            break
        elapsed = clock_fn() - start
        small_ready = small_box is not None and small_since is not None and now - small_since >= SMALL_CHANGE_HOLD_S
        if need_change and not changed and (elapsed >= start_limit or (small_ready and elapsed >= small_limit)):
            if small_ready:
                changed = settled = True
                if frame_diff(ref_fp, prev_fp) >= change_threshold:
                    small_box = None  # a real transition that was over before the baseline
                elif last_png is not None:
                    offer(last_png)  # the accepted frame is still the same candidate; cached by its pixels
            else:
                small_box, no_change = None, True
            break
        if elapsed >= timeout_s:
            break
        sleep_fn(_pause(poll_ms, stable_since, stable_ms, clock_fn()))
    return last_png, {
        "settled": settled,
        "changed": changed,
        "no_change": no_change,
        "small_change": small_box if settled else None,
        "lost_window": lost_window,
        "elapsed_s": round(clock_fn() - start, 3),
        "frames": frames,
        "timed_out": not settled,
    }
