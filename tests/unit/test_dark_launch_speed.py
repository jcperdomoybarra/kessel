"""A dark empty editor (omawrite) must settle quickly; a blank loading frame must not."""
import io
import unittest

from kessel import perception as P

try:
    import numpy  # noqa: F401
    from PIL import Image, ImageDraw

    HAVE_IMG = True
except ImportError:
    HAVE_IMG = False

BG, CARET = 29, 245


def _png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def frame(size=(960, 1048), *, caret=False, status=False, draw=None):
    img = Image.new("L", size, BG)
    d = ImageDraw.Draw(img)
    if caret:
        d.line([144, 56, 144, 87], fill=CARET)
    if status:  # dim icons and a word count, far too little to count as a toolbar
        for x in (20, 54, 90):
            d.rectangle([x, size[1] - 30, x + 12, size[1] - 16], outline=90)
        for x in range(size[0] - 70, size[0] - 20, 8):
            d.rectangle([x, size[1] - 28, x + 1, size[1] - 18], fill=110)
    if draw:
        draw(d)
    return _png(img)


def spinner(d):
    d.ellipse([440, 480, 520, 560], outline=215, width=4)
    for x in range(420, 540, 8):  # "Loading..."
        d.rectangle([x, 580, x + 1, 596], fill=215)


class Clock:
    t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def wait(screen, timeout_s=12.0):
    """Run wait_visual_ready against ``screen(t) -> png``."""
    clk = Clock()
    return P.wait_visual_ready(lambda: screen(clk.t), stable_ms=800, timeout_s=timeout_s,
                               sleep_fn=clk.sleep, clock_fn=clk.now)[1]


@unittest.skipUnless(HAVE_IMG, "PIL/numpy required")
class DarkEditorTests(unittest.TestCase):
    def test_empty_editor_with_caret_is_not_blank(self):
        for size in ((960, 1048), (2254, 1228)):
            with self.subTest(size=size):
                self.assertFalse(P.is_splash_or_blank(frame(size, caret=True, status=True)))

    def test_steady_caret_is_ready_quickly(self):
        png = frame(caret=True, status=True)
        info = wait(lambda t: png)
        self.assertTrue(info["ready"])
        self.assertLess(info["elapsed_s"], 1.5)

    def test_blinking_caret_is_ready_quickly_in_either_phase(self):
        on, off = frame(caret=True, status=True), frame(status=True)
        for first, second in ((on, off), (off, on)):
            with self.subTest(starts="on" if first is on else "off"):
                info = wait(lambda t: first if int(t / 0.53) % 2 == 0 else second)
                self.assertTrue(info["ready"])
                self.assertLess(info["elapsed_s"], 1.5)

    def test_blank_and_loading_frames_are_never_ready(self):
        for name, png in (("solid", frame()), ("white", _png(Image.new("L", (960, 1048), 255))),
                          ("spinner", frame(draw=spinner)),
                          ("separator", frame(draw=lambda d: d.line([480, 0, 480, 1047], fill=215))),
                          ("progress", frame(draw=lambda d: d.rectangle([380, 500, 580, 505], fill=90)))):
            with self.subTest(name):
                info = wait(lambda t: png, timeout_s=3.0)
                self.assertFalse(info["ready"])
                self.assertEqual(info["skipped_blank"], info["frames"])
                self.assertLess(info["frames"], 30)  # no busy polling on a still blank screen

    def test_waits_for_the_editor_behind_a_blank_splash(self):
        blank, editor = frame(), frame(caret=True, status=True)
        info = wait(lambda t: blank if t < 2.0 else editor)
        self.assertTrue(info["ready"])
        self.assertGreaterEqual(info["elapsed_s"], 2.0)


if __name__ == "__main__":
    unittest.main()
