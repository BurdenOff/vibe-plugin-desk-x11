"""Unit tests for the pure parts of desk_x11_helper.py.

Run with `python3 -m unittest discover -s helper -p 'test_*.py'` (the
`test:x11` script does). They need python3-xlib for the keysym tables, but no
X display.
"""

import struct
import unittest
import zlib

import desk_x11_helper as h
from Xlib import XK


def png_chunks(png: bytes):
    offset = 8
    while offset < len(png):
        (length,) = struct.unpack(">I", png[offset : offset + 4])
        kind = png[offset + 4 : offset + 8]
        data = png[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack(">I", png[offset + 8 + length : offset + 12 + length])
        yield kind, data, crc
        offset += 12 + length


class EncodePngTest(unittest.TestCase):
    def test_encodes_rgb_rows_with_valid_chunks(self):
        rgb = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 1, 2, 3])
        png = h.encode_png(2, 2, rgb)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        chunks = list(png_chunks(png))
        self.assertEqual([c[0] for c in chunks], [b"IHDR", b"IDAT", b"IEND"])
        for kind, data, crc in chunks:
            self.assertEqual(crc, zlib.crc32(kind + data) & 0xFFFFFFFF)
        self.assertEqual(struct.unpack(">IIBBBBB", chunks[0][1]), (2, 2, 8, 2, 0, 0, 0))
        raw = zlib.decompress(chunks[1][1])
        self.assertEqual(raw, b"\x00" + rgb[:6] + b"\x00" + rgb[6:])

    def test_rejects_a_buffer_of_the_wrong_size(self):
        with self.assertRaises(ValueError):
            h.encode_png(2, 2, b"\x00" * 11)


class PixelsTest(unittest.TestCase):
    def test_lsb_first_is_bgrx(self):
        data = bytes([3, 2, 1, 0, 30, 20, 10, 0])
        self.assertEqual(bytes(h.pixels_to_rgb(data, 2, 1, True)), bytes([1, 2, 3, 10, 20, 30]))

    def test_msb_first_is_xrgb(self):
        data = bytes([0, 1, 2, 3, 0, 10, 20, 30])
        self.assertEqual(bytes(h.pixels_to_rgb(data, 2, 1, False)), bytes([1, 2, 3, 10, 20, 30]))

    def test_extra_padding_is_ignored_and_short_data_refused(self):
        self.assertEqual(len(h.pixels_to_rgb(bytes(12), 1, 2, True)), 6)
        with self.assertRaises(ValueError):
            h.pixels_to_rgb(bytes(7), 1, 2, True)


class MaskTest(unittest.TestCase):
    def test_masks_and_clips_rectangles(self):
        rgb = bytearray(b"\xff" * (4 * 3 * 3))
        drawn = h.mask_rects(rgb, 4, 3, [(1, 1, 2, 1), (3, 2, 10, 10), (-5, -5, 2, 2), (10, 0, 1, 1)])
        self.assertEqual(drawn, 2)

        def px(x, y):
            return bytes(rgb[(y * 4 + x) * 3 : (y * 4 + x) * 3 + 3])

        self.assertEqual(px(1, 1), b"\x00\x00\x00")
        self.assertEqual(px(2, 1), b"\x00\x00\x00")
        self.assertEqual(px(3, 2), b"\x00\x00\x00")
        self.assertEqual(px(0, 0), b"\xff\xff\xff")
        self.assertEqual(px(3, 1), b"\xff\xff\xff")


class TextTest(unittest.TestCase):
    def test_clip_collapses_whitespace_and_cuts(self):
        self.assertEqual(h.clip("  a \n\t b  ", 10), "a b")
        self.assertEqual(h.clip(None, 10), "")
        self.assertEqual(h.clip("abcdef", 4), "abc…")

    def test_secret_names(self):
        for name in ("Password", "API key", "one-time code", "Card number", "PIN", "Access token"):
            self.assertTrue(h.SECRET_NAME.search(name), name)
        for name in ("Name", "Spinner", "Search"):
            self.assertFalse(h.SECRET_NAME.search(name), name)


class KeysTest(unittest.TestCase):
    def test_split_combo(self):
        self.assertEqual(h.split_combo("Control+Shift+a"), ["Control", "Shift", "a"])
        self.assertEqual(h.split_combo("+"), ["+"])
        self.assertEqual(h.split_combo("Control++"), ["Control", "+"])
        self.assertEqual(h.split_combo("Enter"), ["Enter"])
        with self.assertRaises(h.OpError) as ctx:
            h.split_combo("Control+")
        self.assertEqual(ctx.exception.code, "TARGET_NOT_FOUND")

    def test_char_keysym(self):
        self.assertEqual(h.char_keysym("a"), ord("a"))
        self.assertEqual(h.char_keysym("é"), 0xE9)
        self.assertEqual(h.char_keysym("✓"), 0x01000000 | 0x2713)
        self.assertEqual(h.char_keysym("\n"), XK.string_to_keysym("Return"))
        self.assertEqual(h.char_keysym("\t"), XK.string_to_keysym("Tab"))
        with self.assertRaises(h.OpError):
            h.char_keysym("\x07")

    def test_name_keysym(self):
        self.assertEqual(h.name_keysym("Enter"), XK.string_to_keysym("Return"))
        self.assertEqual(h.name_keysym("ArrowLeft"), XK.string_to_keysym("Left"))
        self.assertEqual(h.name_keysym("ctrl"), XK.string_to_keysym("Control_L"))
        self.assertEqual(h.name_keysym("f12"), XK.string_to_keysym("F12"))
        self.assertEqual(h.name_keysym("a"), ord("a"))
        self.assertEqual(h.name_keysym("BackSpace"), XK.string_to_keysym("BackSpace"))
        with self.assertRaises(h.OpError) as ctx:
            h.name_keysym("NoSuchKey")
        self.assertEqual(ctx.exception.code, "TARGET_NOT_FOUND")


class ErrorsTest(unittest.TestCase):
    def test_error_helpers(self):
        self.assertEqual(h.not_found("x").code, "TARGET_NOT_FOUND")
        self.assertEqual(h.offline("y").code, "DESK_OFFLINE")
        self.assertEqual(h.offline("y").message, "y")


if __name__ == "__main__":
    unittest.main()
