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


class FakeStates:
    def __init__(self, names):
        self.names = set(names)

    def contains(self, name):
        return name in self.names


class FakeRect:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.width, self.height = x, y, w, h


class FakeComponent:
    def __init__(self, rect):
        self.rect = rect

    def get_extents(self, _coords):
        return self.rect


class FakeNode:
    def __init__(self, role="filler", name="", children=(), rect=None, showing=True):
        self.role, self.name, self.children = role, name, list(children)
        self.rect, self.showing = rect, showing

    def get_state_set(self):
        return FakeStates(["SHOWING"] if self.showing else [])

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]

    def get_component_iface(self):
        return FakeComponent(self.rect) if self.rect else None


class FakeAtspi:
    class StateType:
        SHOWING = "SHOWING"
        DEFUNCT = "DEFUNCT"

    class CoordType:
        SCREEN = 0

    def __init__(self, desktop):
        self.desktop = desktop

    def get_desktop(self, _i):
        return self.desktop


def fake_desktop(fillers, per_panel=1000):
    """One app, one window: `fillers` plain nodes in panels of `per_panel`,
    then a password field, so it is the last node the walk reaches."""
    panels = [
        FakeNode(children=[FakeNode() for _ in range(min(per_panel, fillers - i))])
        for i in range(0, fillers, per_panel)
    ]
    secret = FakeNode("password text", "Password", rect=FakeRect(1, 2, 30, 10))
    window = FakeNode("frame", "Login", children=panels + [secret])
    return FakeNode(children=[FakeNode("application", "app", children=[window])])


class RoleNameTest(unittest.TestCase):
    def test_newer_button_role_name_maps_to_push_button(self):
        self.assertEqual(h.role_name(FakeNode("button")), "push button")
        self.assertEqual(h.role_name(FakeNode("push button")), "push button")
        self.assertEqual(h.role_name(FakeNode("check box")), "check box")
        self.assertEqual(h.role_name(FakeNode(None)), "")


class SecretRectsTest(unittest.TestCase):
    def setUp(self):
        self.saved = h.Atspi

    def tearDown(self):
        h.Atspi = self.saved

    def test_finds_secret_fields_in_a_full_walk(self):
        h.Atspi = FakeAtspi(fake_desktop(10))
        rects, truncated = h.secret_rects()
        self.assertEqual(rects, [(1, 2, 30, 10)])
        self.assertFalse(truncated)

    def test_reports_a_walk_cut_short_by_the_node_cap(self):
        h.Atspi = FakeAtspi(fake_desktop(h.MAX_MASK_NODES + 5))
        rects, truncated = h.secret_rects()
        self.assertEqual(rects, [])
        self.assertTrue(truncated)

    def test_the_mask_cap_is_far_above_the_snapshot_cap(self):
        h.Atspi = FakeAtspi(fake_desktop(h.MAX_NODES + 5))
        rects, truncated = h.secret_rects()
        self.assertEqual(rects, [(1, 2, 30, 10)])
        self.assertFalse(truncated)
        self.assertTrue(h.walk_showing(lambda *_: True))

    def test_reports_children_past_the_per_node_cap(self):
        h.Atspi = FakeAtspi(fake_desktop(h.MAX_CHILDREN + 1, per_panel=h.MAX_CHILDREN + 1))
        _rects, truncated = h.secret_rects()
        self.assertTrue(truncated)

    def test_secret_named_spin_buttons_and_combo_boxes_are_masked(self):
        cvv = FakeNode("spin button", "CVV", rect=FakeRect(5, 6, 20, 8))
        otp = FakeNode("combo box", "One-time code", rect=FakeRect(7, 8, 20, 8))
        plain = FakeNode("spin button", "Quantity", rect=FakeRect(9, 9, 20, 8))
        window = FakeNode("frame", "Checkout", children=[cvv, otp, plain])
        h.Atspi = FakeAtspi(FakeNode(children=[FakeNode("application", "app", children=[window])]))
        rects, truncated = h.secret_rects()
        self.assertEqual(sorted(rects), [(5, 6, 20, 8), (7, 8, 20, 8)])
        self.assertFalse(truncated)

    def test_is_secret_covers_every_value_role(self):
        for role in ("text", "entry", "combo box", "spin button"):
            self.assertTrue(h._is_secret(None, role, "PIN"), role)
            self.assertFalse(h._is_secret(None, role, "Quantity"), role)
        self.assertTrue(h._is_secret(None, "password text", "anything"))
        self.assertFalse(h._is_secret(None, "label", "Password"))

    def test_hidden_and_stopped_walks(self):
        hidden = FakeNode("password text", "Password", rect=FakeRect(1, 2, 3, 4), showing=False)
        window = FakeNode("frame", "Login", children=[hidden])
        h.Atspi = FakeAtspi(FakeNode(children=[FakeNode("application", "app", children=[window])]))
        self.assertEqual(h.secret_rects(), ([], False))
        self.assertTrue(h.walk_showing(lambda *_: False))


class FakeProp:
    def __init__(self, value):
        self.value = value


class FakeWindow:
    def __init__(self, wid, wm_class=None, parent=None, gone=False, children=(), wm_state=False):
        self.id = wid
        self.wm_class = wm_class
        self.parent = parent
        self.gone = gone
        self.children = list(children)
        self.wm_state = wm_state

    def get_full_property(self, _atom, _type):
        return FakeProp([1, 0]) if self.wm_state else None

    def get_wm_class(self):
        if self.gone:
            raise h.xerror.XError(None, b"\x00" * 32)
        return self.wm_class

    def query_tree(self):
        class Tree:
            pass

        tree = Tree()
        tree.parent = self.parent if self.parent is not None else 0
        tree.children = self.children
        return tree


class FakeRoot(FakeWindow):
    def __init__(self, active=None):
        super().__init__(1)
        self.active = active

    def get_full_property(self, _atom, _type):
        return None if self.active is None else FakeProp(self.active)


class FakeDisplay:
    def __init__(self, windows, focus):
        self.windows = windows
        self.focus = focus

    def create_resource_object(self, _kind, wid):
        return self.windows[wid]

    def get_input_focus(self):
        class Reply:
            pass

        reply = Reply()
        reply.focus = self.focus
        return reply


def fake_server(active=None, focus=0, windows=()):
    server = h.DeskServer.__new__(h.DeskServer)
    server.root = FakeRoot(active)
    server.atom = lambda _name: 0
    server.d = FakeDisplay({w.id: w for w in windows}, focus)
    return server


class ActiveAppTest(unittest.TestCase):
    def test_reads_wm_class_of_the_net_active_window(self):
        editor = FakeWindow(10, ("mousepad", "Mousepad"))
        server = fake_server(active=[10], windows=[editor])
        self.assertEqual(
            server.op_active_app({}), {"app": {"name": "Mousepad", "instance": "mousepad"}}
        )

    def test_same_class_and_instance_gives_only_the_name(self):
        term = FakeWindow(11, ("XTerm", "XTerm"))
        server = fake_server(active=[11], windows=[term])
        self.assertEqual(server.op_active_app({}), {"app": {"name": "XTerm"}})

    def test_falls_back_to_the_input_focus_and_walks_up_to_the_client(self):
        client = FakeWindow(20, ("desk-x11-test", "DeskX11Test"))
        child = FakeWindow(21, None, parent=client)
        server = fake_server(active=None, focus=child, windows=[client, child])
        self.assertEqual(
            server.op_active_app({}),
            {"app": {"name": "DeskX11Test", "instance": "desk-x11-test"}},
        )

    def test_a_zero_active_window_uses_the_focus(self):
        client = FakeWindow(22, ("gedit", "Gedit"))
        server = fake_server(active=[0], focus=client, windows=[client])
        self.assertEqual(server.op_active_app({})["app"]["name"], "Gedit")

    def test_nothing_in_front(self):
        for focus in (0, 1):  # X.NONE, X.PointerRoot
            self.assertEqual(fake_server(active=None, focus=focus).op_active_app({}), {"app": None})
        server = fake_server(active=None)
        server.d.focus = server.root
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_a_window_without_wm_class_up_to_the_root_is_none(self):
        orphan = FakeWindow(30, None)
        server = fake_server(active=[30], windows=[orphan])
        self.assertEqual(server.op_active_app({}), {"app": None})
        chain = FakeWindow(31, None, parent=server.root)
        server.d.windows[31] = chain
        server.root.active = [31]
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_a_window_that_went_away_is_none(self):
        gone = FakeWindow(40, gone=True)
        server = fake_server(active=[40], windows=[gone])
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_empty_wm_class_names_are_none(self):
        blank = FakeWindow(41, ("", ""))
        server = fake_server(active=[41], windows=[blank])
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_the_operation_is_allow_listed(self):
        self.assertIn("active_app", h.DeskServer.OPS)


def framed(server, client_classes, depth=1, extra=0):
    """A window manager frame (no WM_CLASS) holding clients `depth` levels down."""
    clients = [
        FakeWindow(100 + i, wm_class, wm_state=True) for i, wm_class in enumerate(client_classes)
    ]
    inner = clients + [FakeWindow(200 + i) for i in range(extra)]
    for level in range(depth - 1):
        inner = [FakeWindow(300 + level, children=inner)]
    frame = FakeWindow(50, None, parent=server.root, children=inner)
    for w in clients:
        w.parent = frame
    return frame


class FrameFocusTest(unittest.TestCase):
    """The input focus on a reparenting window manager's frame (no _NET_ACTIVE_WINDOW)."""

    def test_finds_the_client_inside_the_frame(self):
        server = fake_server(active=None)
        server.d.focus = framed(server, [("mousepad", "Mousepad")])
        self.assertEqual(
            server.op_active_app({}), {"app": {"name": "Mousepad", "instance": "mousepad"}}
        )

    def test_finds_a_client_a_few_levels_down(self):
        server = fake_server(active=None)
        server.d.focus = framed(server, [("gedit", "Gedit")], depth=3)
        self.assertEqual(server.op_active_app({})["app"]["name"], "Gedit")

    def test_a_client_deeper_than_the_limit_is_none(self):
        server = fake_server(active=None)
        server.d.focus = framed(server, [("gedit", "Gedit")], depth=h.MAX_FRAME_DEPTH + 1)
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_a_second_client_below_the_depth_limit_is_none(self):
        server = fake_server(active=None)
        frame = framed(server, [("mousepad", "Mousepad")])
        deep = FakeWindow(400, ("xterm", "XTerm"), wm_state=True)
        # Wrapped so the second client sits one level below the depth limit.
        for level in range(h.MAX_FRAME_DEPTH):
            deep = FakeWindow(410 + level, children=[deep])
        frame.children.append(deep)
        server.d.focus = frame
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_two_clients_in_one_frame_is_none(self):
        server = fake_server(active=None)
        server.d.focus = framed(server, [("a", "A"), ("b", "B")])
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_a_frame_without_a_client_is_none(self):
        server = fake_server(active=None)
        server.d.focus = framed(server, [], extra=3)
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_a_frame_larger_than_the_budget_is_none(self):
        server = fake_server(active=None)
        server.d.focus = framed(server, [("mousepad", "Mousepad")], extra=h.MAX_FRAME_WINDOWS)
        # Breadth first: the client comes first, but the search must finish to
        # know it is the only one, and the budget runs out before that.
        self.assertEqual(server.op_active_app({}), {"app": None})

    def test_a_client_that_went_away_is_none(self):
        server = fake_server(active=None)
        frame = framed(server, [("mousepad", "Mousepad")])
        frame.children[0].gone = True
        server.d.focus = frame
        self.assertEqual(server.op_active_app({}), {"app": None})
