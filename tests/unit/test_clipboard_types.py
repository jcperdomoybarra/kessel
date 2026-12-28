"""Typing non-ASCII text goes through the clipboard: whatever was on it must come back."""
import unittest
from unittest import mock

from kessel.drivers.x11_atspi import input_x11
from kessel.drivers.x11_atspi.input_x11 import X11Clipboard, wanted_targets

IMAGE = {"image/png": ("image/png", 8, b"PNG")}


class WantedTargetsTest(unittest.TestCase):
    def test_plain_text_needs_nothing_special(self):
        self.assertEqual(wanted_targets(["TARGETS", "UTF8_STRING", "STRING", "text/plain;charset=utf-8"]), [])

    def test_image_keeps_the_png_and_drops_its_conversions(self):
        self.assertEqual(wanted_targets(["TIMESTAMP", "TARGETS", "image/png", "image/bmp", "image/tiff"]),
                         ["image/png"])

    def test_html_and_files_keep_every_target(self):
        names = ["text/html", "UTF8_STRING", "x-special/gnome-copied-files"]
        self.assertEqual(wanted_targets(["TARGETS", *names]), names)


class RestoreTest(unittest.TestCase):
    def test_an_image_comes_back_even_with_xclip_installed(self):
        clip = X11Clipboard(which=lambda t: "/usr/bin/xclip")
        with mock.patch.object(clip, "_x11_read_rich", return_value=IMAGE), \
                mock.patch.object(clip, "_start_owner") as owner, mock.patch.object(clip, "_run") as run:
            with input_x11._swapped_clipboard(mock.MagicMock(save=clip.save, restore=clip.restore), "ñ"):
                pass
        owner.assert_called_once_with(IMAGE)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
