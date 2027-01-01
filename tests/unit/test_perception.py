from __future__ import annotations

import io
import shutil
import sys
import types
import unittest
import zlib
from unittest import mock

from kessel import perception as P
from kessel.perception import OcrLine

try:  # import, not find_spec: a Pillow found on PYTHONPATH for another Python cannot load (_imaging)
    from PIL import Image

    HAVE_PIL = True
except Exception:  # pragma: no cover
    HAVE_PIL = False

try:
    from PIL import Image, ImageDraw, ImageFont
    import numpy  # noqa: F401

    HAVE_IMG = True
except Exception:  # pragma: no cover
    HAVE_IMG = False


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def unfiltered(png: bytes) -> bool:
    """Every row of the PNG has filter 0: what a fast encoder writes (adaptive filtering is the slow part)."""
    at, data = 8, b""
    while at < len(png):
        size = int.from_bytes(png[at:at + 4], "big")
        if png[at + 4:at + 8] == b"IDAT":
            data += png[at + 8:at + 8 + size]
        at += 12 + size
    raw, (w, h) = zlib.decompress(data), Image.open(io.BytesIO(png)).size
    return len(raw) == h * (w * 3 + 1) and not any(raw[::w * 3 + 1])


def solid(color: int) -> bytes:
    return _png(Image.new("RGB", (200, 150), (color, color, color)))


def content(seed: int = 0) -> bytes:
    img = Image.new("RGB", (200, 150), (240, 240, 240))
    d = ImageDraw.Draw(img)
    d.rectangle([20 + seed, 20, 120 + seed, 90], fill=(20, 40, 160))
    d.rectangle([40, 100, 180, 130], fill=(200, 30, 30))
    return _png(img)


def window(bg, box=None, fg=0, size=(1200, 800)):
    """A flat window, optionally with one filled ``(x, y, w, h)`` box."""
    img = Image.new("L", size, bg)
    if box:
        img.paste(fg, (box[0], box[1], box[0] + box[2], box[1] + box[3]))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


TSV_HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def tsv_row(block, par, line, word, left, top, w, h, conf, text):
    return f"5\t1\t{block}\t{par}\t{line}\t{word}\t{left}\t{top}\t{w}\t{h}\t{conf}\t{text}"


class TesseractParseTests(unittest.TestCase):
    def test_groups_words_and_filters_confidence(self):
        tsv = "\n".join([
            TSV_HEADER,
            "1\t1\t0\t0\t0\t0\t0\t0\t500\t500\t-1\t",
            tsv_row(1, 1, 1, 2, 60, 10, 40, 12, 90, "World"),
            tsv_row(1, 1, 1, 1, 10, 12, 40, 14, 80, "Hello"),
            tsv_row(2, 1, 1, 1, 10, 100, 50, 12, 10, "noise"),
            tsv_row(3, 1, 1, 1, 10, 200, 50, 12, 95, "Save"),
            tsv_row(3, 1, 1, 2, 70, 200, 30, 12, 95, " "),
        ])
        lines = P._parse_tesseract_tsv(tsv, 0.4)
        self.assertEqual([l.text for l in lines], ["Hello World", "Save"])
        first = lines[0]
        self.assertEqual((first.x, first.y, first.w, first.h), (10, 10, 90, 16))
        self.assertAlmostEqual(first.conf, 0.85)

    def test_ocr_png_tesseract_subprocess(self):
        tsv = "\n".join([TSV_HEADER, tsv_row(1, 1, 1, 1, 5, 5, 20, 10, 90, "OK")])
        proc = types.SimpleNamespace(returncode=0, stdout=tsv.encode())
        with mock.patch.object(P.subprocess, "run", return_value=proc) as run:
            lines, eng = P.ocr_png(b"png", engine="tesseract")
        self.assertEqual(eng, "tesseract")
        self.assertEqual(lines[0].text, "OK")
        self.assertEqual(run.call_args.kwargs["input"], b"png")


class TesseractThreadTests(unittest.TestCase):
    def _threads(self, runnable: int, env: dict) -> str:
        proc = types.SimpleNamespace(returncode=0, stdout=TSV_HEADER.encode())
        with mock.patch.dict(P.os.environ, env, clear=True), mock.patch.object(P, "_runnable_tasks",
                return_value=runnable), mock.patch.object(P.os, "cpu_count", return_value=12), \
                mock.patch.object(P, "_installed_tesseract_langs", return_value=frozenset()), \
                mock.patch.object(P.subprocess, "run", return_value=proc) as run:
            P._ocr_tesseract_raw(b"png", 0.4, "tesseract")
        return run.call_args.kwargs["env"]["OMP_THREAD_LIMIT"]

    def test_four_threads_until_there_are_more_tasks_than_cores(self):
        """Its threads spin while they wait: on a full machine four took twice as long as one, or more."""
        self.assertEqual(self._threads(3, {}), "4")
        self.assertEqual(self._threads(12, {}), "4")
        self.assertEqual(self._threads(13, {}), "1")
        self.assertEqual(self._threads(13, {"KESSEL_OCR_THREADS": "2"}), "2")

    def test_runnable_tasks_is_the_instant_count_of_loadavg(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="7.66 6.27 3.72 15/1903 4242\n")):
            self.assertEqual(P._runnable_tasks(), 15)
        with mock.patch("builtins.open", side_effect=OSError):
            self.assertEqual(P._runnable_tasks(), 0)


class TesseractEnlargedTests(unittest.TestCase):
    @unittest.skipUnless(HAVE_PIL, "needs Pillow")
    def test_enlarged_read_sends_a_bigger_image_and_maps_boxes_back(self):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (100, 40), (255, 255, 255)).save(buf, "PNG")
        tsv = "\n".join([TSV_HEADER, tsv_row(1, 1, 1, 1, 40, 20, 80, 24, 90, "15%")])
        proc = types.SimpleNamespace(returncode=0, stdout=tsv.encode())
        with mock.patch.object(P.subprocess, "run", return_value=proc) as run:
            lines, eng = P.ocr_png(buf.getvalue(), engine="tesseract_x2")
        self.assertEqual(eng, "tesseract_x2")
        sent = Image.open(io.BytesIO(run.call_args.kwargs["input"]))
        self.assertEqual(sent.size, (200, 80))
        self.assertTrue(unfiltered(run.call_args.kwargs["input"]))  # encoding it took longer than a whole read
        self.assertEqual((lines[0].x, lines[0].y, lines[0].w, lines[0].h), (20, 10, 40, 12))
        self.assertEqual(lines[0].words[0][1:], (20, 10, 40, 12))


def buttons(*boxes, bg=(46, 52, 64), size=(600, 300)) -> bytes:
    """A window with filled ``(x, y, w, h, colour, text)`` buttons, white text on each."""
    img = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(img)
    for x, y, w, h, colour, text in boxes:
        d.rounded_rectangle([x, y, x + w - 1, y + h - 1], 5, fill=colour)
        if text == "=":
            for dy in (-5, 3):
                d.rectangle([x + w // 2 - 7, y + h // 2 + dy, x + w // 2 + 6, y + h // 2 + dy + 1], fill="white")
        else:
            d.text((x + w // 2, y + h // 2), text, font=ImageFont.load_default(size=16), fill="white", anchor="mm")
    return _png(img)


RED, BLUE = (214, 26, 34), (47, 129, 227)


@unittest.skipUnless(HAVE_IMG, "PIL/numpy required")
class ColouredFillTests(unittest.TestCase):
    """Light text on accent buttons (task 25b): a second read of just those rectangles."""

    def read(self, png, *tsvs, **kw):
        """``(lines, commands run)`` with tesseract answering the full read, then the second one."""
        def run(cmd, **k):
            if "--list-langs" in cmd:
                return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
            second = k["input"] != png
            seen.append(k["input"])
            rows = tsvs[second] if second < len(tsvs) else []
            return types.SimpleNamespace(returncode=0, stdout="\n".join([TSV_HEADER, *rows]).encode())

        seen = []
        with mock.patch.object(P.subprocess, "run", side_effect=run):
            return P.ocr_png(png, engine="tesseract", **kw)[0], seen

    def test_no_coloured_fill_means_no_second_read(self):
        for bg in ((245, 244, 243), (46, 52, 64), (48, 52, 70)):  # light, Nordic, Catppuccin
            lines, seen = self.read(buttons(bg=bg), [tsv_row(1, 1, 1, 1, 5, 5, 20, 10, 90, "Cancelar")])
            self.assertEqual(([l.text for l in lines], len(seen)), (["Cancelar"], 1), bg)

    def test_finds_the_filled_rectangles_only(self):
        import numpy as np
        png = buttons((40, 200, 200, 32, RED, "No guardar"), (400, 200, 150, 32, BLUE, "Guardar"))
        boxes = sorted(P._colour_boxes(np.asarray(Image.open(io.BytesIO(png)).convert("RGB"))))
        self.assertEqual(len(boxes), 2, boxes)
        for got, (x, y, w, h) in zip(boxes, ((40, 200, 200, 32), (400, 200, 150, 32))):
            for a, b in zip(got, (x, y, x + w, y + h)):
                self.assertLessEqual(abs(a - b), 6, boxes)  # padding plus the search grid

    def test_words_of_the_second_read_are_mapped_back_and_filtered(self):
        import numpy as np
        png = buttons((40, 200, 200, 32, RED, "No guardar"))
        (x0, y0, _, _), = P._colour_boxes(np.asarray(Image.open(io.BytesIO(png)).convert("RGB")))
        pad, k = P.FILL_PAD, P.ENLARGE
        second = [tsv_row(1, 1, 1, 1, pad + 60 * k, pad + 10 * k, 20 * k, 12 * k, 96, "No"),
                  tsv_row(1, 1, 1, 2, pad + 90 * k, pad + 10 * k, 60 * k, 12 * k, 95, "guardar"),
                  tsv_row(1, 1, 1, 3, pad + 160 * k, pad + 10 * k, 8 * k, 12 * k, 99, "x"),  # one character
                  tsv_row(2, 1, 1, 1, pad + 5 * k, pad + 5 * k, 20 * k, 12 * k, 60, "ruido")]  # not sure enough
        lines, seen = self.read(png, [], second)
        self.assertEqual([l.text for l in lines], ["No guardar"])
        self.assertEqual((lines[0].x, lines[0].y, lines[0].w, lines[0].h), (x0 + 60, y0 + 10, 90, 12))
        self.assertEqual(len(seen), 2)

    def test_second_read_never_duplicates_and_replaces_only_a_worse_read(self):
        box = (0, 0, 200, 40)
        def new(text, x=50.0, conf=0.95):
            return OcrLine(text, x, 10, 60, 14, conf), box
        first = [OcrLine("Guardar.", 50, 10, 62, 14, 0.9)]
        self.assertEqual(P._merge_coloured(first, [new("Guardar")]), first)
        junk = [OcrLine("Gu", 50, 10, 20, 14, 0.5)]
        self.assertEqual([l.text for l in P._merge_coloured(junk, [new("Guardar")])], ["Guardar"])
        longer = [OcrLine("Cancelar Gxqrdar", 0, 10, 400, 14, 0.5)]  # runs past the button: may hold real text
        self.assertEqual([l.text for l in P._merge_coloured(longer, [new("Guardar")])],
                         ["Cancelar Gxqrdar", "Guardar"])

    def test_a_failing_second_read_keeps_the_first(self):
        png = buttons((40, 200, 200, 32, RED, "No guardar"))
        with mock.patch.object(P, "_ocr_coloured", side_effect=RuntimeError("boom")):
            lines, _ = self.read(png, [tsv_row(1, 1, 1, 1, 5, 5, 20, 10, 90, "Cancelar")])
        self.assertEqual([l.text for l in lines], ["Cancelar"])

    @unittest.skipUnless(shutil.which("tesseract"), "needs tesseract")
    def test_real_tesseract_reads_the_buttons_and_the_equals_sign(self):
        png = buttons((40, 200, 200, 32, RED, "No guardar"), (400, 200, 150, 32, BLUE, "Guardar"),
                      (400, 40, 64, 92, BLUE, "="))
        lines = P.ocr_png(png, engine="tesseract")[0]
        for text, cx, cy in (("No guardar", 140, 216), ("Guardar", 475, 216), ("=", 432, 86)):
            hit = P.find_text_match(lines, text)
            self.assertIsNotNone(hit, (text, [l.text for l in lines]))
            self.assertTrue(abs(hit.cx - cx) < 12 and abs(hit.cy - cy) < 8, (text, hit.cx, hit.cy))


class TesseractLangTests(unittest.TestCase):
    TAIL = ["--psm", "11", "tsv"]

    def setUp(self):
        self.bin = f"tesseract-{self.id()}"  # detection is cached per binary

    def commands(self, listing, env=None, runs=1):
        """The commands run for ``runs`` OCR calls when ``--list-langs`` answers ``listing``."""
        seen = []

        def run(cmd, **kwargs):
            seen.append(cmd)
            if "--list-langs" not in cmd:
                return types.SimpleNamespace(returncode=0, stdout=TSV_HEADER.encode(), stderr=b"")
            if isinstance(listing, BaseException):
                raise listing
            return listing

        with mock.patch.dict(P.os.environ), mock.patch.object(P.subprocess, "run", side_effect=run):
            P.os.environ.pop("KESSEL_OCR_LANGS", None)
            P.os.environ.update(env or {})
            for _ in range(runs):
                self.assertEqual(P.ocr_png(b"png", engine="tesseract", tesseract_bin=self.bin), ([], "tesseract"))
        return seen

    def listing(self, *langs, code=0, stream="stdout"):
        text = "\n".join([f'List of available languages in "/usr/share/tessdata/" ({len(langs)}):', *langs, ""])
        out = {"stdout": b"", "stderr": b"", stream: text.encode()}
        return types.SimpleNamespace(returncode=code, **out)

    def ocr_command(self, listing, env=None):
        return self.commands(listing, env)[-1]

    def test_spanish_preferred_over_english_and_detected_once(self):
        seen = self.commands(self.listing("eng", "osd", "spa"), runs=2)
        ocr = [self.bin, "stdin", "stdout", "-l", "spa", *self.TAIL]
        self.assertEqual(seen, [[self.bin, "--list-langs"], ocr, ocr])

    def test_only_english_installed(self):
        self.assertEqual(self.ocr_command(self.listing("eng", "osd"))[3:], ["-l", "eng", *self.TAIL])

    def test_list_on_stderr(self):
        cmd = self.ocr_command(self.listing("eng", "spa", stream="stderr"))
        self.assertEqual(cmd[3:], ["-l", "spa", *self.TAIL])

    def test_detection_failure_keeps_plain_command(self):
        plain = ["stdin", "stdout", *self.TAIL]
        odd = types.SimpleNamespace(returncode=0, stdout=b"spa\neng\n", stderr=b"")
        for i, listing in enumerate((OSError("boom"), P.subprocess.TimeoutExpired("tesseract", 10), odd,
                                     self.listing("eng", "spa", code=1), self.listing(), self.listing("fra"))):
            with self.subTest(i=i):
                self.bin = f"tesseract-{self.id()}-{i}"
                self.assertEqual(self.ocr_command(listing), [self.bin, *plain])

    def test_env_override_ignores_missing_languages(self):
        installed = self.listing("eng", "fra", "spa")
        for wanted, args in (("spa+eng", ["-l", "spa+eng"]), ("deu+fra", ["-l", "fra"]),
                             ("deu", []), ("", ["-l", "spa"])):
            with self.subTest(wanted=wanted):
                cmd = self.ocr_command(installed, {"KESSEL_OCR_LANGS": wanted})
                self.assertEqual(cmd[3:], [*args, *self.TAIL])


class RapidOcrTests(unittest.TestCase):
    def setUp(self):
        self.poly = lambda x, y, w, h: [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]

    def test_polygons_to_lines_sorted_and_filtered(self):
        result = ([
            [self.poly(50, 100, 40, 10), "Second", 0.9],
            [self.poly(10, 10, 30, 12), "First", 0.95],
            [self.poly(10, 50, 30, 12), "Low", 0.1],
        ], [0.1])
        fake = mock.Mock(return_value=result)
        with mock.patch.object(P, "_get_rapidocr", return_value=fake):
            lines, eng = P.ocr_png(b"png", engine="rapidocr")
        self.assertEqual(eng, "rapidocr")
        self.assertEqual([l.text for l in lines], ["First", "Second"])
        self.assertEqual((lines[0].x, lines[0].y, lines[0].w, lines[0].h), (10, 10, 30, 12))

    def test_fallback_tesseract_to_rapidocr_to_none(self):
        tsv = "\n".join([TSV_HEADER, tsv_row(1, 1, 1, 1, 5, 5, 20, 10, 90, "Hi")])
        proc = types.SimpleNamespace(returncode=0, stdout=tsv.encode())
        with mock.patch.object(P, "_get_rapidocr", return_value=None), \
                mock.patch.object(P.subprocess, "run", return_value=proc):
            lines, eng = P.ocr_png(b"png")
        self.assertEqual(eng, "tesseract")
        self.assertEqual(lines[0].text, "Hi")

        result = ([[self.poly(10, 10, 30, 12), "FromRapid", 0.95]], [0.1])
        fake = mock.Mock(return_value=result)
        with mock.patch.object(P.subprocess, "run", side_effect=FileNotFoundError), \
                mock.patch.object(P, "_get_rapidocr", return_value=fake):
            lines, eng = P.ocr_png(b"png")
        self.assertEqual(eng, "rapidocr")
        self.assertEqual(lines[0].text, "FromRapid")

        with mock.patch.object(P, "_get_rapidocr", return_value=None), \
                mock.patch.object(P.subprocess, "run", side_effect=FileNotFoundError):
            lines, eng = P.ocr_png(b"png")
        self.assertEqual((lines, eng), ([], "none"))

    def test_rapidocr_exception_falls_back(self):
        boom = mock.Mock(side_effect=RuntimeError("x"))
        proc = types.SimpleNamespace(returncode=0, stdout=(TSV_HEADER + "\n" + tsv_row(1, 1, 1, 1, 0, 0, 5, 5, 99, "A")).encode())
        with mock.patch.object(P, "_get_rapidocr", return_value=boom), \
                mock.patch.object(P, "_ocr_rapidocr", side_effect=RuntimeError("x")), \
                mock.patch.object(P.subprocess, "run", return_value=proc):
            _, eng = P.ocr_png(b"png")
        self.assertEqual(eng, "tesseract")

    def test_empty_bytes(self):
        self.assertEqual(P.ocr_png(b""), ([], "none"))


class FindTextTests(unittest.TestCase):
    def setUp(self):
        self.lines = [
            OcrLine("Please click the Guardar button to continue working", 0, 0, 300, 10),
            OcrLine("Guardar", 0, 20, 50, 10),
            OcrLine("Cancelar", 0, 40, 50, 10),
            OcrLine("Nombre de usuario", 0, 60, 100, 10),
            OcrLine("Configuración avanzada", 0, 80, 100, 10),
        ]

    def test_exact_and_accents(self):
        self.assertIs(P.find_text_match(self.lines, "  cancelar "), self.lines[2])
        self.assertIs(P.find_text_match(self.lines, "configuracion avanzada"), self.lines[4])
        self.assertIs(P.find_text_match(self.lines, "Configuración   Avanzada"), self.lines[4])

    def test_shortest_substring(self):
        self.assertIs(P.find_text_match(self.lines, "guard"), self.lines[1])

    def test_multi_word_overlap(self):
        self.assertIs(P.find_text_match(self.lines, "usuario nombre"), self.lines[3])

    def test_partial_ratio_and_none(self):
        self.assertIs(P.find_text_match(self.lines, "avanzada ajustes extra"), None)
        # 2 of 3 words is another control, not this one
        self.assertIsNone(P.find_text_match(self.lines, "nombre usuario inexistente"))
        self.assertIsNone(P.find_text_match(self.lines, "zzz"))
        self.assertIsNone(P.find_text_match(self.lines, ""))
        self.assertIsNone(P.find_text_match([], "x"))

    def test_ocr_single_char_typo_and_punctuation_resilience(self):
        ocr_lines = [
            OcrLine("psk anything. @ Files, $ skills, / commands", 200, 360, 420, 20),
            OcrLine("Sale", 10, 10, 40, 12),
            OcrLine("Configuraci0n", 10, 40, 100, 14),
        ]
        hit = P.find_text_match(ocr_lines, "Ask anything")  # only the matched words, not the whole line
        self.assertEqual((hit.text, hit.x, hit.y), ("psk anything.", 200, 360))
        self.assertLess(hit.w, 140)
        self.assertIs(P.find_text_match(ocr_lines, "Configuración"), ocr_lines[2])
        # Short 4-char words must not false-match another word
        self.assertIsNone(P.find_text_match(ocr_lines, "Save"))


class ElementTests(unittest.TestCase):
    def test_origin_offset(self):
        line = OcrLine("Hola", 10, 20, 30, 8, 0.87654)
        self.assertEqual((line.cx, line.cy), (25.0, 24.0))
        els = P.ocr_lines_to_elements([line], origin=(100, 200), window_id="w1")
        e = els[0]
        self.assertEqual((e.index, e.role, e.label), (0, "ocr_text", "Hola"))
        self.assertEqual(e.rect.global_rect, (110, 220, 30, 8))
        self.assertEqual((e.rect.x, e.rect.y), (10, 20))
        self.assertEqual(e.attributes, {"source": "ocr", "conf": 0.877, "window_id": "w1"})
        e2 = P.ocr_lines_to_elements([line])[0]
        self.assertEqual(e2.rect.global_rect, (10, 20, 30, 8))
        self.assertEqual(line.to_dict()["text"], "Hola")


@unittest.skipUnless(HAVE_IMG, "PIL/numpy required")
class ContentCropTests(unittest.TestCase):
    def test_uniform_areas_borders_and_a_caret_are_nothing(self):
        for name, png in (("flat", window(255)), ("caret", window(255, (300, 300, 1, 20))),
                          ("border", window(255, (600, 0, 2, 800))), ("highlight", window(255, (0, 300, 1200, 24), 235))):
            with self.subTest(name):
                self.assertIsNone(P.content_crop(png, (0, 0, 1200, 800)))

    def test_what_is_drawn_is_cut_out_and_located(self):
        img = Image.new("RGB", (1200, 800), "white")
        d = ImageDraw.Draw(img)
        for x in range(700, 760, 8):
            d.rectangle([x, 400, x + 3, 430], fill="black")
        crop, origin = P.content_crop(_png(img), (100, 100, 1000, 600))
        self.assertEqual(origin, (691, 392))
        self.assertLess(Image.open(io.BytesIO(crop)).width, 100)
        self.assertTrue(unfiltered(crop))


@unittest.skipUnless(HAVE_IMG, "PIL/numpy required")
class VisualTests(unittest.TestCase):
    def test_splash_or_blank(self):
        self.assertTrue(P.is_splash_or_blank(b""))
        self.assertTrue(P.is_splash_or_blank(solid(0)))
        self.assertTrue(P.is_splash_or_blank(solid(255)))
        self.assertFalse(P.is_splash_or_blank(content()))

    def test_large_dark_window_with_a_menu_bar_is_not_blank(self):
        img = Image.new("L", (1600, 976), 45)
        d = ImageDraw.Draw(img)
        for x in range(10, 450, 8):  # strokes as thin as menu text
            d.rectangle([x, 8, x + 1, 18], fill=215)
        self.assertFalse(P.is_splash_or_blank(_png(img)))

    def test_dark_loading_screen_stays_blank(self):
        img = Image.new("L", (1600, 976), 45)
        d = ImageDraw.Draw(img)
        d.ellipse([760, 420, 840, 500], outline=215, width=4)  # logo / spinner
        for x in range(740, 860, 8):  # "Loading..."
            d.rectangle([x, 520, x + 1, 530], fill=215)
        self.assertTrue(P.is_splash_or_blank(_png(img)))

    def test_fingerprint_and_diff(self):
        a, b = P.frame_fingerprint(content()), P.frame_fingerprint(content())
        self.assertEqual(a["grid"].shape, (96, 96))
        self.assertEqual(P.frame_diff(a, b), 0.0)
        self.assertGreater(P.frame_diff(a, P.frame_fingerprint(solid(0))), 20.0)

    def test_diff_fallback_sha(self):
        a = {"sha": "x"}
        self.assertEqual(P.frame_diff(a, {"sha": "x"}), 0.0)
        self.assertEqual(P.frame_diff(a, {"sha": "y"}), 100.0)

    def test_fingerprint_without_pil(self):
        with mock.patch.dict(sys.modules, {"PIL": None}):
            fp = P.frame_fingerprint(b"abc")
        self.assertEqual((fp["std"], fp["non_bg_ratio"], fp["bytes_len"]), (99.0, 1.0, 3))
        self.assertIn("sha", fp)

    def test_wait_ready_skips_splash_then_stabilizes(self):
        clk = FakeClock()
        frames = iter([solid(0), solid(0), content(), content(), content(), content(), content(), content()])
        last = [None]

        def grab():
            try:
                last[0] = next(frames)
            except StopIteration:
                pass
            return last[0]

        png, info = P.wait_visual_ready(grab, stable_ms=400, poll_ms=200, timeout_s=10,
                                        sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertTrue(info["ready"])
        self.assertFalse(info["timed_out"])
        self.assertEqual(info["skipped_blank"], 2)
        self.assertFalse(P.is_splash_or_blank(png))

    def test_wait_ready_timeout_on_blank(self):
        clk = FakeClock()
        png, info = P.wait_visual_ready(lambda: solid(0), timeout_s=1.0, poll_ms=200,
                                        sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertFalse(info["ready"])
        self.assertTrue(info["timed_out"])
        self.assertGreater(info["skipped_blank"], 0)
        self.assertIsNotNone(png)

    def test_wait_settled_change_then_stable(self):
        clk = FakeClock()
        base = content(0)
        seq = [base, base, content(30), content(60), content(60), content(60), content(60), content(60)]
        it = iter(seq)
        cur = [base]

        def grab():
            cur[0] = next(it, cur[0])
            return cur[0]

        png, info = P.wait_visual_settled(grab, baseline_png=base, stable_ms=500, poll_ms=250,
                                          timeout_s=20, sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertTrue(info["changed"])
        self.assertTrue(info["settled"])
        self.assertFalse(info["timed_out"])
        self.assertEqual(png, content(60))

    def test_wait_settled_timeout_without_change(self):
        clk = FakeClock()
        base = content(0)
        png, info = P.wait_visual_settled(lambda: base, baseline_png=base, timeout_s=2.0,
                                          sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertFalse(info["changed"])
        self.assertFalse(info["settled"])
        self.assertTrue(info["timed_out"])
        self.assertEqual(png, base)

    def test_wait_settled_no_require_change(self):
        clk = FakeClock()
        png, info = P.wait_visual_settled(lambda: content(), require_change=False, stable_ms=500,
                                          poll_ms=250, sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertTrue(info["settled"])

    def test_wait_settled_aborts_early_when_no_change_starts(self):
        clk = FakeClock()
        base = content(0)
        png, info = P.wait_visual_settled(lambda: base, baseline_png=base, stable_ms=1500,
                                          timeout_s=60.0, poll_ms=250, sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertFalse(info["settled"])
        self.assertFalse(info["changed"])
        self.assertTrue(info["no_change"])
        self.assertLessEqual(info["elapsed_s"], 5.5)
        self.assertEqual(png, base)

    def _settle(self, frames, **kw):
        """Poll ``frames(t)`` against the frame at t=0- with a fake clock."""
        clk = FakeClock()
        opts = {"stable_ms": 1200, "timeout_s": 25.0, **kw}
        return P.wait_visual_settled(lambda: frames(clk.now()), sleep_fn=clk.sleep, clock_fn=clk.now, **opts)

    def test_wait_settled_accepts_a_small_lasting_change(self):
        for bg, fg in ((255, 40), (30, 220), (36, 48)):  # light theme, dark theme, dark-on-dark highlight
            base, ticked = window(bg), window(bg, (60, 200, 14, 14), fg)
            _, info = self._settle(lambda t: ticked, baseline_png=base)
            self.assertTrue(info["settled"], (bg, fg, info))
            self.assertFalse(info["no_change"])
            self.assertEqual(info["small_change"], (60, 200, 14, 14))

    def test_wait_settled_small_change_never_hides_the_big_one_behind_it(self):
        base, echo = window(255), window(255, (60, 200, 80, 14), 40)
        reply = window(255, (0, 0, 1200, 500), 90)
        png, info = self._settle(lambda t: reply if t >= 1.5 else echo, baseline_png=base)  # inside the 2.5 s limit
        self.assertTrue(info["settled"])
        self.assertIsNone(info["small_change"])
        self.assertEqual(png, reply)

    def test_wait_settled_confirms_a_small_change_without_waiting_the_full_limit(self):
        base, ticked = window(255), window(255, (60, 200, 14, 14), 40)
        _, info = self._settle(lambda t: ticked, baseline_png=base)
        self.assertTrue(info["settled"])
        self.assertLessEqual(info["elapsed_s"], P.SMALL_CHANGE_LIMIT_S + 0.5)

    def test_wait_settled_blinking_caret_is_not_a_change(self):
        off, on = window(255), window(255, (300, 200, 9, 18), 0)
        for base in (off, on):
            _, info = self._settle(lambda t: on if t % 1.2 < 0.8 else off, baseline_png=base)
            self.assertTrue(info["no_change"], info)
            self.assertFalse(info["settled"])

    def test_wait_settled_small_change_already_in_the_baseline(self):
        before, after = window(255), window(255, (60, 200, 80, 14), 40)
        _, info = self._settle(lambda t: after, baseline_png=after)
        self.assertTrue(info["no_change"])
        _, info = self._settle(lambda t: after, baseline_png=after, before_png=before)
        self.assertTrue(info["settled"])
        self.assertEqual(info["small_change"], (60, 200, 80, 14))
        big = window(255, (0, 0, 1200, 500), 90)
        _, info = self._settle(lambda t: big, baseline_png=big, before_png=before)
        self.assertTrue(info["settled"])
        self.assertIsNone(info["small_change"])

    def test_waits_end_when_the_screen_has_been_stable_long_enough_not_a_poll_later(self):
        for stable_ms in (800, 1200):
            for wait, kw in ((P.wait_visual_ready, {}), (P.wait_visual_settled, {"require_change": False})):
                clk, seen = FakeClock(), []
                shot = content()

                def grab():
                    seen.append(clk.now())
                    clk.sleep(0.05)  # a capture takes time
                    return shot

                _, info = wait(grab, stable_ms=stable_ms, poll_ms=250, sleep_fn=clk.sleep, clock_fn=clk.now, **kw)
                self.assertFalse(info["timed_out"])
                # stable is counted from the second equal frame; the deciding one is taken stable_ms after it
                self.assertAlmostEqual(seen[-1] - seen[1], stable_ms / 1000.0, delta=0.001, msg=wait.__name__)

    def test_wait_settled_aborts_immediately_when_window_not_visible(self):
        clk = FakeClock()
        png, info = P.wait_visual_settled(lambda: None, baseline_png=content(0), require_change=False,
                                          stable_ms=2500, timeout_s=120.0, poll_ms=250,
                                          sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertFalse(info["settled"])
        self.assertTrue(info["lost_window"])
        self.assertLessEqual(info["elapsed_s"], 1.5)
        self.assertIsNone(png)


@unittest.skipUnless(HAVE_IMG, "PIL/numpy required")
class RapidOcrDownscaleTests(unittest.TestCase):
    def _png(self, w, h):
        buf = io.BytesIO()
        Image.new("RGB", (w, h), "white").save(buf, format="PNG")
        return buf.getvalue()

    def test_wide_png_is_downscaled_and_coordinates_rescaled(self):
        seen = []

        def engine(arr):
            seen.append(arr.shape)
            poly = [[100, 50], [200, 50], [200, 70], [100, 70]]
            return ([[poly, "Hello", 0.9]], [0.1])

        with mock.patch.object(P, "_get_rapidocr", return_value=engine):
            lines = P._ocr_rapidocr(self._png(2560, 1440), 0.5)
        self.assertEqual(seen, [(720, P.RAPIDOCR_MAX_WIDTH, 3)])
        self.assertEqual((lines[0].x, lines[0].y, lines[0].w, lines[0].h), (200, 100, 200, 40))

    def test_narrow_png_is_not_scaled(self):
        seen = []

        def engine(arr):
            seen.append(arr.shape)
            return ([[[[10, 10], [30, 10], [30, 20], [10, 20]], "A", 0.9]], [0.1])

        with mock.patch.object(P, "_get_rapidocr", return_value=engine):
            lines = P._ocr_rapidocr(self._png(800, 600), 0.5)
        self.assertEqual(seen, [(600, 800, 3)])
        self.assertEqual((lines[0].x, lines[0].w), (10, 20))


class WindowsTesseractDiscoveryTests(unittest.TestCase):
    """Phase 1C: find tesseract on Windows when it is not on PATH; Linux is untouched."""

    def test_windows_finds_tesseract_in_each_standard_root(self):
        import tempfile
        from pathlib import Path

        for root_key, rel in (
            ("PROGRAMFILES", ("Tesseract-OCR", "tesseract.exe")),
            ("PROGRAMFILES(X86)", ("Tesseract-OCR", "tesseract.exe")),
            ("LOCALAPPDATA", ("Programs", "Tesseract-OCR", "tesseract.exe")),
        ):
            with self.subTest(root=root_key), tempfile.TemporaryDirectory() as tmp:
                roots = {
                    "PROGRAMFILES": Path(tmp) / "PF",
                    "PROGRAMFILES(X86)": Path(tmp) / "PFX",
                    "LOCALAPPDATA": Path(tmp) / "LAD",
                }
                exe = roots[root_key].joinpath(*rel)
                exe.parent.mkdir(parents=True, exist_ok=True)
                exe.write_text("", encoding="utf-8")
                env = {k: str(v) for k, v in roots.items()}
                found = P.resolve_tesseract_bin("tesseract", env=env, platform="win32",
                                                which=lambda _n: None)
                self.assertEqual(found, str(exe))

    def test_windows_prefers_path_and_handles_env_case_insensitively(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "LAD"
            exe = root / "Programs" / "Tesseract-OCR" / "tesseract.exe"
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("", encoding="utf-8")
            env = {"localappdata": str(root),
                   "PROGRAMFILES": str(Path(tmp) / "PF"),
                   "PROGRAMFILES(X86)": str(Path(tmp) / "PFX")}
            self.assertEqual(
                P.resolve_tesseract_bin("tesseract", env=env, platform="win32",
                                        which=lambda _n: None),
                str(exe),
            )
        self.assertEqual(
            P.resolve_tesseract_bin("tesseract", env={}, platform="win32",
                                    which=lambda name: r"C:\Tools\tesseract.exe"
                                    if name == "tesseract" else None),
            r"C:\Tools\tesseract.exe",
        )

    def test_explicit_tesseract_bin_is_respected(self):
        explicit = r"C:\Portable\Tesseract\tesseract.exe"
        self.assertEqual(
            P.resolve_tesseract_bin(explicit, env={}, platform="win32",
                                    which=lambda _n: r"C:\Other\tesseract.exe"),
            explicit,
        )

    def test_linux_resolution_does_not_change_behaviour(self):
        self.assertEqual(
            P.resolve_tesseract_bin("tesseract", env={"PROGRAMFILES": "/opt/pf"},
                                    platform="linux", which=lambda _n: "/usr/bin/tesseract"),
            "tesseract",
        )

    def test_resolved_binary_is_used_for_ocr_and_language_probe(self):
        resolved = f"resolved-{self.id()}"
        seen = []

        def run(cmd, **kwargs):
            seen.append(cmd)
            if "--list-langs" in cmd:
                return types.SimpleNamespace(returncode=0, stdout=b"List of available languages:\neng\nspa\n")
            return types.SimpleNamespace(returncode=0, stdout=TSV_HEADER.encode(), stderr=b"")

        with mock.patch.object(P, "resolve_tesseract_bin", return_value=resolved), \
                mock.patch.object(P.subprocess, "run", side_effect=run):
            P._installed_tesseract_langs.cache_clear()
            P._ocr_tesseract_raw(b"png", 0.4, "tesseract")
        self.assertEqual(seen[0][0], resolved)
        self.assertEqual(seen[1][0], resolved)


class WindowsNoWindowTests(unittest.TestCase):
    def test_every_tesseract_subprocess_on_windows_uses_create_no_window(self):
        seen = []

        def run(cmd, **kwargs):
            seen.append((cmd, kwargs))
            if "--list-langs" in cmd:
                return types.SimpleNamespace(returncode=0, stdout=b"List of available languages:\neng\n")
            return types.SimpleNamespace(returncode=0, stdout=TSV_HEADER.encode(), stderr=b"")

        name = f"tesseract-flags-{self.id()}"
        P._installed_tesseract_langs.cache_clear()
        with mock.patch.object(P, "_is_windows", return_value=True), \
                mock.patch.object(P, "resolve_tesseract_bin", return_value=name), \
                mock.patch.object(P.subprocess, "run", side_effect=run):
            P._ocr_tesseract_raw(b"png", 0.4, name)
        self.assertEqual(len(seen), 2)
        for _, kwargs in seen:
            self.assertEqual(kwargs.get("creationflags"), 0x08000000)

    def test_linux_subprocesses_do_not_get_creationflags(self):
        seen = []

        def run(cmd, **kwargs):
            seen.append(kwargs)
            return types.SimpleNamespace(returncode=0, stdout=TSV_HEADER.encode(), stderr=b"")

        name = f"tesseract-nix-{self.id()}"
        with mock.patch.object(P, "_is_windows", return_value=False), \
                mock.patch.object(P, "resolve_tesseract_bin", return_value=name), \
                mock.patch.object(P, "_installed_tesseract_langs", return_value=frozenset()), \
                mock.patch.object(P.subprocess, "run", side_effect=run):
            P._ocr_tesseract_raw(b"png", 0.4, name)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("creationflags", seen[0])


if __name__ == "__main__":
    unittest.main()
