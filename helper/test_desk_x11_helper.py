"""Unit tests for the pure parts of desk_x11_helper.py.

Run with `python3 -m unittest discover -s helper -p 'test_*.py'` (the
`test:x11` script does). They need python3-xlib for the keysym tables, but no
X display.
"""

import os
import select
import struct
import unittest
import zlib

import desk_x11_helper as h
from Xlib import XK


def x_error(cls):
    """An X error of class `cls` as the server sends it. Resource errors
    (BadWindow) parse their resource id through a live display, so the
    instance is made without the parse; only its class matters here."""
    return cls.__new__(cls)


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


class SystemShortcutTest(unittest.TestCase):
    """BOFF-18641: combinations the desktop handles are named."""

    def combo(self, text):
        names = h.split_combo(text)
        return [h.name_keysym(n) for n in names[:-1]], h.name_keysym(names[-1])

    def test_refuses_desktop_shortcuts(self):
        for text in [
            "Super",
            "Super+t",
            "Meta+e",
            "Win+r",
            "cmd+space",
            "Hyper_L+a",
            "Control+Alt+t",
            "Control+Alt+Delete",
            "Control+Alt+F2",
            "Alt+Control+Left",
            "Alt+Tab",
            "Alt+Escape",
            "Alt+grave",
            "Control+Escape",
            "Control+Shift+Escape",
            "Control+Escape+a",
            "Alt+Tab+x",
            "Alt+F1",
            "Alt+F2",
            "Alt+F3",
            "Print",
            "Alt+Print",
        ]:
            with self.subTest(text=text):
                self.assertIsNotNone(h.system_shortcut(*self.combo(text)))

    def test_refuses_keysyms_the_names_cannot_reach(self):
        # The helper does not load the XF86 or XKB keysym groups, so these
        # names are already unknown keys; the keysym check holds anyway.
        alt = h.name_keysym("Alt")
        self.assertIsNotNone(h.system_shortcut([alt], 0xFE20))  # ISO_Left_Tab
        self.assertIsNotNone(h.system_shortcut([], 0x1008FF2D))  # XF86ScreenSaver
        self.assertIsNotNone(h.system_shortcut([], 0x1008FF2E))  # XF86WWW
        with self.assertRaises(h.OpError):
            h.name_keysym("XF86Terminal")

    def test_super_keycodes_reads_mod3_and_mod4(self):
        modmap = [[50, 62], [66], [37, 105], [64, 108], [77], [], [133, 134, 135], [92]]
        self.assertEqual(h.super_keycodes(modmap), frozenset({133, 134, 135}))
        modmap[5] = [0, 191]
        self.assertEqual(h.super_keycodes(modmap), frozenset({133, 134, 135, 191}))
        self.assertEqual(h.super_keycodes([[50]]), frozenset())

    def test_allows_app_local_keys(self):
        for text in [
            "Enter",
            "a",
            "Control+c",
            "Control+Shift+t",
            "Control+Tab",
            "Alt+F4",
            "Alt+f",
            "Shift+Tab",
            "Escape",
            "F5",
            "Control+Alt",
            "ContextMenu",
        ]:
            with self.subTest(text=text):
                self.assertIsNone(h.system_shortcut(*self.combo(text)))


class ErrorsTest(unittest.TestCase):
    def test_error_helpers(self):
        self.assertEqual(h.not_found("x").code, "TARGET_NOT_FOUND")
        self.assertEqual(h.offline("y").code, "DESK_OFFLINE")
        self.assertEqual(h.offline("y").message, "y")

    def test_contract_v3_errors(self):
        self.assertIsNone(h.not_found("x").detail)
        self.assertEqual(h.not_found("x", 0).detail, {"matches": 0})
        locked = h.unavailable("the screen is locked", "locked")
        self.assertEqual((locked.code, locked.detail), ("DESK_UNAVAILABLE", {"reason": "locked"}))
        self.assertEqual(h.unsupported("no").code, "UNSUPPORTED_ON_DESK")


class ContractV3Test(unittest.TestCase):
    def test_window_refs(self):
        self.assertTrue(h.WINDOW_REF.fullmatch("w4194305"))
        for bad in ("w", "w0", "w01", "e1", "w12345678901", "w1x"):
            self.assertIsNone(h.WINDOW_REF.fullmatch(bad), bad)

    def test_the_v3_operations_are_allow_listed_and_lock_gated(self):
        for op in (
            "session",
            "find",
            "list_windows",
            "close_app",
            "window_state",
            "get",
            "highlight",
            "tree",
            "recording",
            "record_start",
            "record_stop",
            "pick_cancel",
        ):
            self.assertIn(op, h.DeskServer.OPS)
        self.assertEqual(
            h.DeskServer.V3_OPS,
            frozenset({"find", "list_windows", "close_app", "window_state", "get", "highlight", "tree"}),
        )
        # No version 2 operation is lock gated: their behaviour is unchanged.
        for op in ("screenshot", "snapshot", "click", "type", "key", "scroll", "focus_window"):
            self.assertNotIn(op, h.DeskServer.V3_OPS)

    def test_limits_follow_the_contract(self):
        self.assertEqual(h.MAX_WINDOWS, 200)
        self.assertEqual(h.HIGHLIGHT_MAX_MS, 3000)
        self.assertEqual(h.MAX_TREE_DEPTH, 64)
        self.assertEqual(h.MAX_NODES, 5000)
        self.assertEqual(h.MAX_ATTRIBUTES, 32)
        self.assertIn("xfce4-screensaver", h.LOCKER_CLASSES)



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
            # What X answers for a window destroyed while it was read.
            raise x_error(h.xerror.BadWindow)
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
        # Another client's active pointer grab (BOFF-18393).
        self.pointer_grabbed = False

    def get_full_property(self, _atom, _type):
        return None if self.active is None else FakeProp(self.active)

    def grab_pointer(self, *_args):
        return h.X.AlreadyGrabbed if self.pointer_grabbed else h.X.GrabSuccess


class FakeDisplay:
    def __init__(self, windows, focus):
        self.windows = windows
        self.focus = focus
        self.grabs = 0

    def grab_server(self):
        self.grabs += 1

    def ungrab_server(self):
        self.grabs -= 1

    def sync(self):
        pass

    def ungrab_pointer(self, _time):
        pass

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
    server.own_windows = set()
    server.hidden = {}
    server.window_refs = {}
    server.root = FakeRoot(active)
    server.atom = lambda _name: 0
    server.d = FakeDisplay({w.id: w for w in windows}, focus)
    # No SHAPE extension unless a test gives the version (BOFF-18819).
    server.shape_version = ()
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


# ---------------------------------------------------------------------------
# App scope (BOFF-18156)
# ---------------------------------------------------------------------------

MOUSEPAD = {"name": "Mousepad", "instance": "mousepad"}
XTERM = {"name": "XTerm"}
APPROVED = frozenset({"mousepad"})


class ScopeParsingTest(unittest.TestCase):
    def test_parses_and_lower_cases_the_apps(self):
        self.assertEqual(h.parse_scope({"apps": [" Mousepad ", "", "gedit"]}), {"mousepad", "gedit"})
        self.assertEqual(h.parse_scope({"apps": []}), frozenset())
        # The desk meta keeps names of up to 256 characters.
        self.assertEqual(h.parse_scope({"apps": ["a" * 256]}), {"a" * 256})

    def test_refuses_a_malformed_scope(self):
        for bad in (None, [], "x", {}, {"apps": "x"}, {"apps": [1]}, {"apps": ["a" * 257]},
                    {"apps": ["a"] * (h.MAX_SCOPE_APPS + 1)}):
            with self.assertRaises(h.OpError) as caught:
                h.parse_scope(bad)
            self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")


class AppNamesTest(unittest.TestCase):
    def test_window_selectors_match_the_exact_class(self):
        long_class = "C" * 256
        self.assertTrue(h.wm_class_matches(long_class.lower(), ("inst", long_class)))
        self.assertTrue(h.wm_class_matches("Mousepad", ("mousepad", "Mousepad")))
        # Whitespace-distinct classes stay separately selectable.
        self.assertFalse(h.wm_class_matches("Editor", ("x", "Editor ")))
        self.assertFalse(h.wm_class_matches("a b", ("a  b", "A  B")))
        self.assertTrue(h.wm_class_matches("a  b", ("a  b", "A  B")))
        self.assertFalse(h.wm_class_matches("x", ()))
        # Blank selectors name nothing, not an empty instance.
        self.assertFalse(h.wm_class_matches("  ", ("", "Editor")))
        # Over-limit classes match only in full, never by a shared prefix.
        a_class, b_class = "E" * 300 + "a", "E" * 300 + "b"
        self.assertTrue(h.wm_class_matches(a_class, ("i", a_class)))
        self.assertFalse(h.wm_class_matches(a_class, ("i", b_class)))

    def test_long_wm_class_names_match_the_scope(self):
        # Names up to the 256-character scope limit keep their full identity,
        # so a scope that names them allows their windows (BOFF-18648).
        long_class = "C" * 256
        long_instance = "i" * 201
        app = h.app_from_wm_class((long_instance, long_class))
        self.assertEqual(app, {"name": long_class, "instance": long_instance})
        self.assertTrue(h.scope_allows(h.parse_scope({"apps": [long_class]}), app))
        self.assertTrue(h.scope_allows(h.parse_scope({"apps": [long_instance]}), app))
        self.assertFalse(h.scope_allows(h.parse_scope({"apps": ["c" * 255]}), app))
        # Inner whitespace is kept, so two classes never compare equal.
        spaced = h.app_from_wm_class(("a  b", "A  B"))
        self.assertEqual(spaced, {"name": "A  B", "instance": "a  b"})
        self.assertTrue(h.scope_allows(h.parse_scope({"apps": ["a  b"]}), spaced))
        self.assertFalse(h.scope_allows(h.parse_scope({"apps": ["a b"]}), spaced))
        # A class over the limit can never match an approved name.
        over = h.app_from_wm_class(("x", "D" * 300))
        self.assertEqual(len(over["name"]), h.MAX_SCOPE_APP + 1)
        self.assertFalse(h.scope_allows(h.parse_scope({"apps": ["d" * 256]}), over))

    def test_app_from_wm_class(self):
        self.assertEqual(h.app_from_wm_class(("mousepad", "Mousepad")), MOUSEPAD)
        self.assertEqual(h.app_from_wm_class(("XTerm", "XTerm")), XTERM)
        self.assertEqual(h.app_from_wm_class(("only",)), {"name": "only", "instance": "only"})
        self.assertIsNone(h.app_from_wm_class(None))
        self.assertIsNone(h.app_from_wm_class(("", "")))

    def test_describe_matches_the_desk_meta(self):
        self.assertEqual(h.describe_app(MOUSEPAD), "Mousepad (mousepad)")
        self.assertEqual(h.describe_app(XTERM), "XTerm")
        self.assertEqual(h.describe_app(None), "none")

    def test_scope_allows_by_name_or_instance(self):
        self.assertTrue(h.scope_allows(APPROVED, MOUSEPAD))
        self.assertTrue(h.scope_allows(frozenset({"mousepad"}), {"name": "Mousepad"}))
        self.assertFalse(h.scope_allows(APPROVED, XTERM))
        self.assertFalse(h.scope_allows(APPROVED, None))

    def test_refusal_message_is_the_one_the_meta_audits(self):
        err = h.not_on_allow_list(XTERM)
        self.assertEqual((err.code, err.message), ("LOCAL_CONSENT_OFF", "app 'XTerm' is not on the allow list"))
        self.assertEqual(h.not_on_allow_list(None).message, "app 'none' is not on the allow list")


# Top first: a terminal over the left half of an editor.
LAYERS = [
    (0, 0, 50, 100, XTERM, 200, True, None, None),
    (0, 0, 100, 100, MOUSEPAD, 100, True, None, None),
]


class LayersTest(unittest.TestCase):
    def test_layer_at_picks_the_top_window(self):
        self.assertEqual(h.layer_at(LAYERS, 10, 10)[4], XTERM)
        self.assertEqual(h.layer_at(LAYERS, 60, 10)[4], MOUSEPAD)
        self.assertIsNone(h.layer_at(LAYERS, 100, 10))
        self.assertIsNone(h.layer_at(LAYERS, -1, 10))

    def test_element_in_scope_needs_the_top_window_and_the_same_process(self):
        self.assertTrue(h.element_in_scope(LAYERS, APPROVED, (60, 10, 20, 10), 100))
        # Covered by the terminal: left out, although Mousepad draws it.
        self.assertFalse(h.element_in_scope(LAYERS, APPROVED, (10, 10, 20, 10), 100))
        # The terminal's own element, behind nothing.
        self.assertFalse(h.element_in_scope(LAYERS, frozenset({"xterm", "mousepad"}), (10, 10, 20, 10), 100))
        self.assertTrue(h.element_in_scope(LAYERS, frozenset({"xterm"}), (10, 10, 20, 10), 200))
        # A terminal element hidden behind the editor is not the editor's.
        self.assertFalse(h.element_in_scope(LAYERS, APPROVED, (60, 10, 20, 10), 200))
        # Unknown process, or nothing on top.
        self.assertFalse(h.element_in_scope(LAYERS, APPROVED, (60, 10, 20, 10), None))
        self.assertFalse(h.element_in_scope(LAYERS, APPROVED, (200, 10, 20, 10), 100))
        # An InputOnly window over the element does not hide it.
        glass = [(50, 0, 50, 100, XTERM, 200, False, None, None)] + LAYERS
        self.assertTrue(h.element_in_scope(glass, APPROVED, (60, 10, 20, 10), 100))
        self.assertEqual(h.layer_at(glass, 60, 10)[4], XTERM)

    def test_compose_shows_only_approved_windows(self):
        width, height = 4, 2
        rgb = bytes(range(1, 1 + width * height * 3))
        # Bottom: an approved window over the whole screen; top: a terminal
        # over column 1; an off-screen window is ignored.
        layers = [
            (1, 0, 1, 2, XTERM, 2, True, None, None),
            (50, 50, 5, 5, XTERM, 2, True, None, None),
            # An InputOnly window draws nothing, so it hides nothing.
            (2, 0, 1, 2, XTERM, 2, False, None, None),
            (0, 0, 3, 2, MOUSEPAD, 1, True, None, None),
        ]
        out = h.compose_scoped(rgb, width, height, layers, APPROVED)

        def px(buf, x, y):
            i = (y * width + x) * 3
            return bytes(buf[i : i + 3])

        for y in range(height):
            self.assertEqual(px(out, 0, y), px(rgb, 0, y))
            self.assertEqual(px(out, 1, y), b"\x00\x00\x00")
            self.assertEqual(px(out, 2, y), px(rgb, 2, y))
            # The desktop behind every window.
            self.assertEqual(px(out, 3, y), b"\x00\x00\x00")

    def test_a_shaped_window_counts_only_inside_its_regions(self):
        # XTerm is an L of two rectangles over Mousepad; its input region is
        # the top rectangle only (BOFF-18819).
        bounding = ((0, 0, 50, 10), (0, 10, 10, 90))
        pointer = ((0, 0, 50, 10),)
        layers = [(0, 0, 50, 100, XTERM, 200, True, bounding, pointer)] + LAYERS[1:]
        self.assertEqual(h.layer_at(layers, 5, 5)[4], XTERM)
        self.assertEqual(h.layer_at(layers, 5, 50)[4], XTERM)
        # Outside the bounding region the editor below shows.
        self.assertEqual(h.layer_at(layers, 30, 50)[4], MOUSEPAD)
        # A click at (5, 50) passes through to the editor: outside the input region.
        self.assertEqual(h.layer_at(layers, 5, 50, pointer=True)[4], MOUSEPAD)
        self.assertEqual(h.layer_at(layers, 5, 5, pointer=True)[4], XTERM)
        # An element of the editor in the transparent part is in scope.
        self.assertTrue(h.element_in_scope(layers, APPROVED, (20, 40, 20, 20), 100))
        self.assertFalse(h.element_in_scope(layers, APPROVED, (2, 40, 5, 5), 100))
        # An empty bounding region draws nothing anywhere.
        empty = [(0, 0, 50, 100, XTERM, 200, True, (), None)] + LAYERS[1:]
        self.assertEqual(h.layer_at(empty, 5, 5)[4], MOUSEPAD)

    def test_compose_paints_a_shaped_window_only_inside_its_bounding_region(self):
        width, height = 3, 2
        rgb = bytes(range(1, 1 + width * height * 3))
        layers = [
            # A terminal shaped to the pixel (0, 0) only, over an approved editor.
            (0, 0, 3, 2, XTERM, 2, True, ((0, 0, 1, 1),), None),
            (0, 0, 3, 2, MOUSEPAD, 1, True, None, None),
        ]
        out = h.compose_scoped(rgb, width, height, layers, APPROVED)
        # A terminal that is not approved blacks out its whole box: where it
        # gave up its shape the editor may not have redrawn yet (Codex
        # review of BOFF-18819).
        self.assertEqual(bytes(out), b"\x00" * len(rgb))
        # An approved shaped window copies only its bounding region.
        layers = [
            (0, 0, 3, 2, MOUSEPAD, 1, True, ((0, 0, 1, 1),), None),
            (0, 0, 3, 2, XTERM, 2, True, None, None),
        ]
        out = h.compose_scoped(rgb, width, height, layers, APPROVED)
        self.assertEqual(bytes(out[0:3]), rgb[0:3])
        self.assertEqual(bytes(out[3:]), b"\x00" * (len(rgb) - 3))

    def test_shape_region_on_the_root_window(self):
        box = (10, 20, 30, 40)
        self.assertIsNone(h.shape_region([FakeRect(0, 0, 30, 40)], 10, 20, box))
        self.assertEqual(
            h.shape_region([FakeRect(0, 0, 5, 5), FakeRect(5, 5, 0, 3)], 10, 20, box),
            ((10, 20, 5, 5),),
        )
        self.assertEqual(h.shape_region([], 10, 20, box), ())
        with self.assertRaises(h.OpError) as caught:
            h.shape_region([FakeRect(0, 0, 1, 1)] * (h.MAX_SHAPE_RECTS + 1), 10, 20, box)
        self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")

    def test_compose_with_nothing_approved_is_black(self):
        out = h.compose_scoped(b"\xff" * 12, 2, 2, [(0, 0, 2, 2, XTERM, 1, True, None, None)], APPROVED)
        self.assertEqual(bytes(out), b"\x00" * 12)


class FakeGeometry:
    def __init__(self, x, y, w, h, border=0):
        self.x, self.y, self.width, self.height, self.border_width = x, y, w, h, border


class FakeAttrs:
    def __init__(self, viewable=True, input_only=False):
        self.map_state = h.X.IsViewable if viewable else h.X.IsUnmapped
        self.win_class = h.X.InputOnly if input_only else h.X.InputOutput


class LayerWindow(FakeWindow):
    """A top-level window with a box, a WM_CLASS and a _NET_WM_PID."""

    def __init__(self, wid, wm_class, box, pid=None, viewable=True, input_only=False, border=0, shapes=None):
        super().__init__(wid, wm_class)
        self.box, self.pid, self.border = box, pid, border
        self.viewable, self.input_only = viewable, input_only
        # XShape rectangles by kind, relative to the window origin inside
        # the border; a missing kind is the unshaped default (BOFF-18819).
        self.shapes = shapes or {}
        # An X error class to raise from a read, for a live window the
        # server cannot answer about (BadAlloc).
        self.attrs_error = None
        self.shape_error = None

    def shape_get_rectangles(self, kind):
        if self.shape_error is not None:
            raise x_error(self.shape_error)
        class Reply:
            pass

        reply = Reply()
        x, y, w, hgt = self.box
        b = self.border
        # As Xorg and Xvfb report an unset region: without the right and
        # bottom borders.
        reply.rectangles = self.shapes.get(kind, [FakeRect(-b, -b, w + b, hgt + b)])
        return reply

    def shape_query_extents(self):
        class Reply:
            pass

        reply = Reply()
        reply.bounding_shaped = int(h.shape.SK.Bounding in self.shapes)
        return reply

    def get_attributes(self):
        if self.gone:
            raise x_error(h.xerror.BadWindow)
        if self.attrs_error is not None:
            raise x_error(self.attrs_error)
        return FakeAttrs(self.viewable, self.input_only)

    def get_geometry(self):
        return FakeGeometry(*self.box, border=self.border)

    def get_full_property(self, atom, _type):
        if atom == "_NET_WM_PID":
            return FakeProp([self.pid]) if self.pid is not None else None
        return super().get_full_property(atom, _type)


def scoped_server(stack, front=None, apps=APPROVED):
    """A server whose root holds `stack` (bottom first) and `front` in front."""
    windows = list(stack) + ([front] if front is not None and front not in stack else [])
    server = fake_server(active=[front.id] if front is not None else None, windows=windows)
    server.root.children = list(stack)
    server.atom = lambda name: name
    server.scope = apps
    return server


class ServerScopeTest(unittest.TestCase):
    def setUp(self):
        self.editor = LayerWindow(10, ("mousepad", "Mousepad"), (0, 0, 100, 100), pid=100)
        self.term = LayerWindow(11, ("xterm", "XTerm"), (0, 0, 50, 100), pid=200, border=1)

    def test_layers_are_top_first_with_their_apps(self):
        hidden = LayerWindow(12, ("x", "X"), (0, 0, 10, 10), viewable=False)
        input_only = LayerWindow(13, ("y", "Y"), (0, 0, 10, 10), input_only=True)
        gone = LayerWindow(14, ("z", "Z"), (0, 0, 10, 10))
        gone.gone = True
        server = scoped_server([self.editor, hidden, input_only, gone, self.term])
        self.assertEqual(
            server._layers(),
            [
                (0, 0, 52, 102, {"name": "XTerm", "instance": "xterm"}, 200, True, None, None),
                (0, 0, 10, 10, {"name": "Y", "instance": "y"}, None, False, None, None),
                (0, 0, 100, 100, MOUSEPAD, 100, True, None, None),
            ],
        )

    def test_layers_carry_shape_regions_when_the_server_has_shape(self):
        shaped = LayerWindow(
            16,
            ("xterm", "XTerm"),
            (10, 10, 50, 50),
            pid=200,
            border=1,
            shapes={h.shape.SK.Bounding: [FakeRect(0, 0, 10, 10)], h.shape.SK.Input: [FakeRect(0, 0, 5, 5)]},
        )
        server = scoped_server([self.editor, shaped])
        server.shape_version = (1, 1)
        top = server._layers()[0]
        self.assertEqual(top[:4], (10, 10, 52, 52))
        self.assertEqual(top[7], ((11, 11, 10, 10),))
        self.assertEqual(top[8], ((11, 11, 5, 5),))
        # Unshaped windows read back as their box: None.
        self.assertEqual(server._layers()[1][7:], (None, None))
        # SHAPE 1.0 has no input region.
        server.shape_version = (1, 0)
        self.assertEqual(server._layers()[0][8], None)

    def test_an_unshaped_bordered_window_keeps_its_whole_border(self):
        # Codex review of BOFF-18819: Xorg reports an unset region without
        # the right and bottom borders; those must still count as the window.
        plain = LayerWindow(18, ("xterm", "XTerm"), (10, 10, 50, 50), pid=200, border=3)
        server = scoped_server([self.editor, plain])
        server.shape_version = (1, 1)
        top = server._layers()[0]
        self.assertEqual(top[:4], (10, 10, 56, 56))
        # The bounding region is unshaped (ShapeQueryExtents says so); the
        # input reply is ambiguous, so it is kept as a doubtful region.
        self.assertIsNone(top[7])
        self.assertIsInstance(top[8], h.DoubtfulRegion)
        self.assertEqual(tuple(top[8]), ((10, 10, 53, 53),))
        # On the right border both readings count: the terminal (unset input
        # region) and the editor (input region set to the reported rectangle).
        apps = h.pointer_apps(server._layers(), 64, 64)
        self.assertEqual([app["name"] for app in apps], ["XTerm", "Mousepad"])
        with self.assertRaises(h.OpError):
            server._require_at(64, 64)
        # Inside the reported rectangle both readings agree on the terminal.
        self.assertEqual([app["name"] for app in h.pointer_apps(server._layers(), 20, 20)], ["XTerm"])
        # Outside the terminal's box only the editor is there.
        server._require_at(80, 80)
        # Both readings approved: allowed on the border too.
        server.scope = frozenset({"mousepad", "xterm"})
        server._require_at(64, 64)
        # But typing there is refused before the click: which app gets the
        # click, and so the focus, cannot be told.
        with self.assertRaises(h.OpError):
            server._layer_app(64, 64)
        self.assertEqual(server._layer_app(20, 20)["name"], "XTerm")
        # Two windows of one app in doubt: the app is known, so typing goes on.
        same = LayerWindow(30, ("xterm", "XTerm"), (0, 0, 100, 100), pid=201)
        server = scoped_server([same, plain], apps=frozenset({"xterm"}))
        server.shape_version = (1, 1)
        self.assertEqual(server._layer_app(64, 64)["name"], "XTerm")
        # Only the input region set: the bounding region stays the box.
        partial = LayerWindow(
            19, ("xterm", "XTerm"), (10, 10, 50, 50), pid=200, border=3,
            shapes={h.shape.SK.Input: [FakeRect(0, 0, 5, 5)]},
        )
        server = scoped_server([self.editor, partial])
        server.shape_version = (1, 1)
        self.assertEqual(server._layers()[0][7:], (None, ((13, 13, 5, 5),)))

    def test_pointer_apps_walks_down_every_doubtful_window(self):
        doubtful = h.DoubtfulRegion(((0, 0, 5, 5),))
        other = {"name": "Other"}
        layers = [
            (0, 0, 10, 10, XTERM, 1, True, None, doubtful),
            (0, 0, 10, 10, other, 3, True, None, doubtful),
            # Input set away from the point: certainly not a recipient there.
            (0, 0, 10, 10, XTERM, 4, True, None, ((0, 0, 1, 1),)),
            (0, 0, 10, 10, MOUSEPAD, 2, True, None, None),
        ]
        # On the border strip each doubtful window may get it, then the editor.
        self.assertEqual(h.pointer_apps(layers, 7, 7), [XTERM, other, MOUSEPAD])
        # Inside the reported rectangle the top window certainly gets it.
        self.assertEqual(h.pointer_apps(layers, 2, 2), [XTERM])
        # Nothing there: the desktop.
        self.assertEqual(h.pointer_apps(layers, 20, 20), [None])
        # A window not drawn there (bounding region) is skipped.
        holed = [(0, 0, 10, 10, XTERM, 1, True, ((0, 0, 1, 1),), None)] + layers[3:]
        self.assertEqual(h.pointer_apps(holed, 7, 7), [MOUSEPAD])

    def test_is_default_shape(self):
        self.assertTrue(h.is_default_shape([FakeRect(-2, -2, 12, 12)], 2, 10, 10))
        self.assertTrue(h.is_default_shape([FakeRect(-2, -2, 14, 14)], 2, 10, 10))
        self.assertFalse(h.is_default_shape([FakeRect(0, 0, 10, 10)], 2, 10, 10))
        self.assertFalse(h.is_default_shape([], 0, 10, 10))
        self.assertFalse(h.is_default_shape([FakeRect(0, 0, 10, 10)] * 2, 0, 10, 10))

    def test_a_click_through_a_shaped_window_reaches_the_window_below(self):
        # BOFF-18819: the terminal's box covers the point, but its input
        # region does not, so the X server sends the click to the editor.
        term = LayerWindow(
            17,
            ("xterm", "XTerm"),
            (0, 0, 100, 100),
            pid=200,
            shapes={h.shape.SK.Input: [FakeRect(0, 0, 10, 10)]},
        )
        server = scoped_server([self.editor, term])
        server.shape_version = (1, 1)
        server._require_at(50, 50)
        with self.assertRaises(h.OpError):
            server._require_at(5, 5)
        # Without SHAPE the whole box counts, as before.
        server.shape_version = ()
        with self.assertRaises(h.OpError):
            server._require_at(50, 50)

    def test_a_frame_shows_the_client_inside_it(self):
        frame = LayerWindow(20, None, (5, 5, 30, 30))
        client = LayerWindow(21, ("mousepad", "Mousepad"), (0, 0, 28, 28), pid=7)
        client.wm_state = True
        frame.children = [client]
        server = scoped_server([frame])
        self.assertEqual(server._layers(), [(5, 5, 30, 30, MOUSEPAD, 7, True, None, None)])
        empty = LayerWindow(22, None, (0, 0, 9, 9))
        self.assertEqual(scoped_server([empty])._layers(), [(0, 0, 9, 9, None, None, True, None, None)])

    def test_a_window_that_cannot_be_read_fails_the_check_closed(self):
        # Codex review of BOFF-18819: only BadWindow means the window went
        # away. Any other error on a live window (BadAlloc from
        # ShapeGetRectangles) refuses the check instead of leaving the
        # window out, which would show or click the window below it.
        unreadable = LayerWindow(40, ("xterm", "XTerm"), (0, 0, 50, 50), pid=200)
        unreadable.shape_error = h.xerror.BadAlloc
        server = scoped_server([self.editor, unreadable])
        server.shape_version = (1, 1)
        with self.assertRaises(h.OpError) as caught:
            server._layers()
        self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")
        self.assertIn("BadAlloc", caught.exception.message)
        with self.assertRaises(h.OpError):
            server._require_at(10, 10)
        # The same for the window's attributes.
        unreadable.shape_error = None
        unreadable.attrs_error = h.xerror.BadAlloc
        with self.assertRaises(h.OpError):
            server._layers()
        # A window destroyed during the read is left out.
        unreadable.attrs_error = None
        unreadable.shape_error = h.xerror.BadWindow
        self.assertEqual([layer[4] for layer in server._layers()], [MOUSEPAD])

    def test_too_many_windows_on_screen_is_refused(self):
        many = [LayerWindow(100 + i, ("a", "A"), (0, 0, 1, 1)) for i in range(h.MAX_TOPLEVELS + 1)]
        with self.assertRaises(h.OpError) as caught:
            scoped_server(many)._layers()
        self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")

    def test_unmapped_windows_do_not_count_against_the_cap(self):
        hidden = [
            LayerWindow(1000 + i, ("a", "A"), (0, 0, 1, 1), viewable=False)
            for i in range(h.MAX_TOPLEVELS + 10)
        ]
        self.assertEqual(len(scoped_server(hidden + [self.editor])._layers()), 1)
        too_many = [LayerWindow(i, None, (0, 0, 1, 1), viewable=False) for i in range(h.MAX_ROOT_CHILDREN + 1)]
        with self.assertRaises(h.OpError):
            scoped_server(too_many)._layers()

    def test_an_input_only_window_takes_the_click(self):
        glass = LayerWindow(15, ("xterm", "XTerm"), (60, 0, 40, 100), input_only=True)
        server = scoped_server([self.editor, glass])
        with self.assertRaises(h.OpError) as caught:
            server._require_at(80, 10)
        self.assertEqual(caught.exception.message, "app 'XTerm (xterm)' is not on the allow list")

    def test_a_window_target_outside_the_scope_is_not_focused(self):
        server = scoped_server([self.term])
        server._find_window = lambda _app, _title: self.term
        server._focus = lambda _w: self.fail("must not focus")
        with self.assertRaises(h.OpError) as caught:
            server._target_point({"by": "window", "app": "xterm"})
        self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")

    def test_grabbed_holds_the_server_only_with_a_scope(self):
        server = scoped_server([self.editor])
        with server._grabbed():
            self.assertEqual(server.d.grabs, 1)
        self.assertEqual(server.d.grabs, 0)
        server.scope = None
        with server._grabbed():
            self.assertEqual(server.d.grabs, 0)
        server.scope = APPROVED
        with self.assertRaises(RuntimeError):
            with server._grabbed():
                raise RuntimeError("boom")
        self.assertEqual(server.d.grabs, 0)

    def test_front_after_click_waits_for_the_clicked_app(self):
        server = scoped_server([self.editor], front=self.editor)
        server.scope = frozenset({"mousepad", "gedit"})
        gedit = LayerWindow(31, ("gedit", "Gedit"), (0, 0, 1, 1))
        server.d.windows[31] = gedit
        seen = {"n": 0}
        real = server._front_app

        def slow_focus():
            seen["n"] += 1
            if seen["n"] == 3:
                server.root.active = [31]
            return real()

        server._front_app = slow_focus
        self.assertEqual(server._front_after_click({"name": "Gedit", "instance": "gedit"})["name"], "Gedit")
        server.scope = None
        self.assertIsNone(server._front_after_click(None))

    def test_require_at_follows_the_window_on_top(self):
        server = scoped_server([self.editor, self.term])
        server._require_at(80, 10)
        with self.assertRaises(h.OpError) as caught:
            server._require_at(10, 10)
        self.assertEqual(caught.exception.message, "app 'XTerm (xterm)' is not on the allow list")
        with self.assertRaises(h.OpError) as caught:
            server._require_at(500, 500)
        self.assertEqual(caught.exception.message, "app 'none' is not on the allow list")

    def test_require_at_waits_for_a_window_being_raised(self):
        server = scoped_server([self.editor, self.term])
        calls = {"n": 0}
        real = server._layers

        def raised_later():
            calls["n"] += 1
            if calls["n"] > 2:
                server.root.children = [self.term, self.editor]
            return real()

        server._layers = raised_later
        server._require_at(10, 10, settle=True)
        self.assertGreater(calls["n"], 2)

    def test_require_at_refuses_while_another_client_holds_the_pointer(self):
        server = scoped_server([self.editor])
        server._require_at(10, 10)
        server.root.pointer_grabbed = True
        with self.assertRaises(h.OpError) as caught:
            server._require_at(10, 10)
        self.assertIn("another app holds the pointer", caught.exception.message)

    def test_require_at_without_a_scope_does_nothing(self):
        server = scoped_server([self.term], apps=None)
        server._require_at(10, 10)

    def test_check_front_refuses_an_unapproved_or_changed_app(self):
        server = scoped_server([self.editor], front=self.editor)
        self.assertEqual(server._check_front(None), MOUSEPAD)
        self.assertEqual(server._check_front(MOUSEPAD), MOUSEPAD)
        other = LayerWindow(30, ("gedit", "Gedit"), (0, 0, 1, 1))
        server.d.windows[30] = other
        server.root.active = [30]
        server.scope = frozenset({"mousepad", "gedit"})
        with self.assertRaises(h.OpError) as caught:
            server._check_front(MOUSEPAD)
        self.assertIn("changed from 'Mousepad (mousepad)' to 'Gedit (gedit)'", caught.exception.message)
        server.scope = APPROVED
        with self.assertRaises(h.OpError) as caught:
            server._check_front(None)
        self.assertEqual(caught.exception.message, "app 'Gedit (gedit)' is not on the allow list")
        server.scope = None
        self.assertIsNone(server._check_front(None))

    def test_check_keys_follows_the_input_focus_not_the_active_window(self):
        # The window manager still reports the approved editor as active, but
        # the input focus is on another app's window: keys would go there.
        server = scoped_server([self.editor], front=self.editor)
        other = LayerWindow(30, ("gedit", "Gedit"), (0, 0, 1, 1))
        server.d.windows[30] = other
        server.d.focus = other
        self.assertEqual(server._check_front(None), MOUSEPAD)
        with self.assertRaises(h.OpError) as caught:
            server._check_keys(None)
        self.assertEqual(caught.exception.message, "app 'Gedit (gedit)' is not on the allow list")
        # Focus on the approved app: allowed, and it must stay the same app.
        server.d.focus = self.editor
        self.assertEqual(server._check_keys(None), MOUSEPAD)
        server.scope = frozenset({"mousepad", "gedit"})
        server.d.focus = other
        with self.assertRaises(h.OpError) as caught:
            server._check_keys(MOUSEPAD)
        self.assertIn("keyboard focus changed from 'Mousepad (mousepad)' to 'Gedit (gedit)'", caught.exception.message)
        # No focus is no app; without a scope nothing is checked.
        server.scope = APPROVED
        server.d.focus = 0
        with self.assertRaises(h.OpError):
            server._check_keys(None)
        server.scope = None
        self.assertIsNone(server._check_keys(None))

    def test_focus_after_click_needs_the_clicked_app_to_hold_the_focus(self):
        server = scoped_server([self.editor], front=self.editor)
        server.d.focus = self.editor
        self.assertEqual(server._focus_after_click(MOUSEPAD), MOUSEPAD)
        other = LayerWindow(30, ("gedit", "Gedit"), (0, 0, 1, 1))
        server.d.windows[30] = other
        server.d.focus = other
        server.scope = frozenset({"mousepad", "gedit"})
        with self.assertRaises(h.OpError) as caught:
            server._focus_after_click(MOUSEPAD)
        self.assertIn("not the clicked 'Mousepad (mousepad)'", caught.exception.message)
        server.scope = None
        self.assertIsNone(server._focus_after_click(MOUSEPAD))

    def test_focus_window_refuses_an_unapproved_window(self):
        server = scoped_server([self.term])
        server._find_window = lambda _app, _title: self.term
        server._focus = lambda _w: self.fail("must not focus")
        with self.assertRaises(h.OpError) as caught:
            server.op_focus_window({"app": "xterm"})
        self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")

    def test_handle_sets_the_scope_for_one_request_only(self):
        server = scoped_server([self.term], apps=None)
        seen = []
        server.OPS = {"probe": lambda srv, _req: seen.append(srv.scope) or {}}
        server.handle({"op": "probe", "scope": {"apps": ["Mousepad"]}})
        server.handle({"op": "probe"})
        self.assertEqual(seen, [frozenset({"mousepad"}), None])
        self.assertIsNone(server.scope)
        with self.assertRaises(h.OpError) as caught:
            server.handle({"op": "probe", "scope": {"apps": 3}})
        self.assertEqual(caught.exception.code, "LOCAL_CONSENT_OFF")


class WalkPidTest(unittest.TestCase):
    def setUp(self):
        self.saved = h.Atspi

    def tearDown(self):
        h.Atspi = self.saved

    def test_walk_passes_the_application_process_id(self):
        class App(FakeNode):
            def get_process_id(self):
                return 4242

        window = FakeNode("frame", "Doc", children=[FakeNode("label", "Hi", rect=FakeRect(1, 1, 5, 5))])
        broken = FakeNode("application", "broken", children=[FakeNode("frame", "B")])
        h.Atspi = FakeAtspi(FakeNode(children=[App("application", "app", children=[window]), broken]))
        pids = []
        h.walk_showing(lambda _n, _r, _name, app, _t, pid: pids.append((app, pid)) or True)
        self.assertIn(("app", 4242), pids)
        self.assertIn(("broken", None), pids)


class WindowRefTest(unittest.TestCase):
    """A `w<id>` ref resolves only once a reply handed it out (BOFF-18577):
    a version 2 caller never receives one, so it keeps today's refusal."""

    def server_with(self, *windows):
        server = fake_server(windows=windows)
        server._client_windows = lambda: list(windows)
        return server

    def test_a_window_ref_nobody_handed_out_is_unknown(self):
        editor = FakeWindow(4194305, ("mousepad", "Mousepad"))
        server = self.server_with(editor)
        for resolve in (server._window_of_ref, server._ref_point):
            with self.assertRaises(h.OpError) as caught:
                resolve("w4194305")
            self.assertEqual(caught.exception.code, "TARGET_NOT_FOUND")
            # The version 2 message, word for word.
            self.assertEqual(caught.exception.message, "ref w4194305 is unknown; take a snapshot first")
            self.assertEqual(caught.exception.detail, {"matches": 0})

    def test_a_handed_out_window_ref_resolves_until_the_window_goes(self):
        editor = FakeWindow(4194305, ("mousepad", "Mousepad"))
        server = self.server_with(editor)
        server._issue_window_ref(editor)
        self.assertIs(server._window_of_ref("w4194305"), editor)
        server._client_windows = lambda: []
        with self.assertRaises(h.OpError) as caught:
            server._window_of_ref("w4194305")
        self.assertEqual(caught.exception.message, "ref w4194305 is no longer a window on this desk")

    def test_the_resolver_refuses_an_unissued_window_ref(self):
        editor = FakeWindow(77, ("mousepad", "Mousepad"))
        server = self.server_with(editor)
        server.scope = None
        with self.assertRaises(h.OpError) as caught:
            server._resolve({"by": "ref", "ref": "w77"})
        self.assertEqual(caught.exception.message, "ref w77 is unknown; take a snapshot first")

    def test_only_the_newest_window_refs_are_kept(self):
        server = self.server_with()
        for wid in range(1, h.MAX_WINDOW_REFS + 3):
            server._issue_window_ref(FakeWindow(wid))
        self.assertEqual(len(server.window_refs), h.MAX_WINDOW_REFS)
        self.assertNotIn(1, server.window_refs)
        self.assertNotIn(2, server.window_refs)
        self.assertIn(h.MAX_WINDOW_REFS + 2, server.window_refs)
        # Handing a ref out again makes it the newest.
        server._issue_window_ref(FakeWindow(3))
        server._issue_window_ref(FakeWindow(h.MAX_WINDOW_REFS + 3))
        self.assertIn(3, server.window_refs)
        self.assertNotIn(4, server.window_refs)


if __name__ == "__main__":
    unittest.main()


class ControlsPureTest(unittest.TestCase):
    """The pure parts of the indicator and the input watch (S-16567)."""

    def test_indicator_text_is_printable_ascii_and_clipped(self):
        self.assertEqual(
            h.indicator_text("  Ops Steward "),
            "Steward Ops Steward is in control. Stop: Ctrl+Alt+Shift+K",
        )
        self.assertEqual(h.indicator_text("Ad\u00e9\n"), "Steward Ad? is in control. Stop: Ctrl+Alt+Shift+K")
        self.assertIn("A Steward", h.indicator_text(""))
        self.assertIn("A Steward", h.indicator_text(None))
        self.assertEqual(
            h.indicator_text("FluidGrids workflow Invoices", "workflow"),
            "FluidGrids workflow Invoices is in control. Stop: Ctrl+Alt+Shift+K",
        )
        self.assertTrue(h.indicator_text("", "workflow").startswith("FluidGrids is in control"))
        self.assertIn("x" * 80 + " is in control", h.indicator_text("x" * 99, "workflow"))
        long = h.indicator_text("x" * 500)
        self.assertIn("x" * h.INDICATOR_MAX_NAME + " is in control", long)
        self.assertNotIn("x" * (h.INDICATOR_MAX_NAME + 1), long)

    def test_indicator_strips_frame_the_screen(self):
        self.assertEqual(
            h.indicator_strips(800, 600, 4),
            [(0, 0, 800, 4), (0, 596, 800, 4), (0, 0, 4, 600), (796, 0, 4, 600)],
        )

    def test_viewing_viewers_allows_only_known_holder_kinds(self):
        self.assertEqual(h.viewing_viewers(["workflow", "person", "steward"]), ["person", "Steward", "workflow"])
        self.assertEqual(h.viewing_viewers(["person", "person", "alice@example.com", 42]), ["person"])
        self.assertEqual(h.viewing_viewers([]), [])
        self.assertEqual(h.viewing_viewers(None), [])
        self.assertEqual(h.viewing_viewers("person"), [])

    def test_overlay_text_covers_idle_control_viewing_and_concurrent_states(self):
        self.assertIsNone(h.overlay_text(None, None))
        # Control only: identical to indicator_text for Steward and workflow.
        steward = {"stewardName": "Ops Steward", "since": "2026-12-07T19:00:00.000Z"}
        workflow = {
            "stewardName": "FluidGrids workflow Invoices",
            "since": "2026-12-07T19:00:00.000Z",
            "holderKind": "workflow",
        }
        self.assertEqual(
            h.overlay_text(steward, None),
            "Steward Ops Steward is in control. Stop: Ctrl+Alt+Shift+K",
        )
        self.assertEqual(
            h.overlay_text(workflow, None),
            "FluidGrids workflow Invoices is in control. Stop: Ctrl+Alt+Shift+K",
        )
        # Viewing only (idle -> viewing -> idle).
        self.assertEqual(
            h.overlay_text(None, {"since": "t", "viewers": ["person"]}),
            "Screen is being viewed (person). Stop: Ctrl+Alt+Shift+K",
        )
        self.assertEqual(
            h.overlay_text(None, {"since": "t", "viewers": ["steward", "person"]}),
            "Screen is being viewed (person, Steward). Stop: Ctrl+Alt+Shift+K",
        )
        self.assertEqual(
            h.overlay_text(None, {"since": "t", "viewers": ["secret-user"]}),
            "Screen is being viewed. Stop: Ctrl+Alt+Shift+K",
        )
        # Concurrent control + viewing.
        self.assertEqual(
            h.overlay_text(steward, {"since": "t", "viewers": ["person"]}),
            "Steward Ops Steward is in control - being viewed (person). Stop: Ctrl+Alt+Shift+K",
        )
        self.assertEqual(
            h.overlay_text(workflow, {"since": "t", "viewers": ["person", "workflow"]}),
            "FluidGrids workflow Invoices is in control - being viewed (person, workflow). Stop: Ctrl+Alt+Shift+K",
        )
        self.assertEqual(
            h.overlay_text(workflow, {"since": "t", "viewers": []}),
            "FluidGrids workflow Invoices is in control - being viewed. Stop: Ctrl+Alt+Shift+K",
        )

    def raw(self, source, device=2):
        return h.RAW_EVENT_HEAD.pack(device, 1234, 38, source) + bytes(8)

    def test_raw_input_kind_leaves_out_xtest_devices(self):
        xtest = frozenset({4, 5})
        self.assertEqual(h.raw_input_kind(h.XI_RAW_MOTION, self.raw(6), xtest), "pointer")
        self.assertEqual(h.raw_input_kind(h.XI_RAW_BUTTON_PRESS, self.raw(6), xtest), "pointer")
        self.assertEqual(h.raw_input_kind(h.XI_RAW_KEY_PRESS, self.raw(7, 3), xtest), "keyboard")
        self.assertIsNone(h.raw_input_kind(h.XI_RAW_MOTION, self.raw(4), xtest))
        self.assertIsNone(h.raw_input_kind(h.XI_RAW_KEY_PRESS, self.raw(5, 3), xtest))
        self.assertIsNone(h.raw_input_kind(14, self.raw(6), xtest))  # RawKeyRelease
        self.assertIsNone(h.raw_input_kind(h.XI_RAW_MOTION, b"\x00" * 4, xtest))
        self.assertIsNone(h.raw_input_kind(h.XI_RAW_MOTION, None, xtest))
        self.assertEqual(h.raw_input_kind(h.XI_RAW_MOTION, bytearray(self.raw(6)), xtest), "pointer")

    def test_a_keymap_change_never_holds_up_the_kill_chord(self):
        # Codex review of BOFF-18819: reading new maps waits for replies,
        # which cannot come while the main connection holds the server. The
        # controls thread only asks the keymap reader for a read, so a kill
        # press queued after the MappingNotify, or pressed while the read is
        # still waiting, is reported at once; the new maps apply when read.
        import threading

        order = []

        class Ev:
            def __init__(self, type_, detail=0):
                self.type, self.detail = type_, detail

        class Display:
            def __init__(self):
                self.events = []

            def pending_events(self):
                return len(self.events)

            def next_event(self):
                return self.events.pop(0)

            def refresh_keyboard_mapping(self, _ev):
                raise AssertionError("the controls thread must not read maps")

            def get_modifier_mapping(self):
                raise AssertionError("the controls thread must not read maps")

        release = threading.Event()
        reading = threading.Event()

        class BlockedDisplay:
            """The keymap reader's connection, held up like a grabbed server."""

            class display:
                class info:
                    min_keycode = 8
                    max_keycode = 10

            def get_keyboard_mapping(self, first, count):
                reading.set()
                release.wait(5)
                # K moves to keycode 9.
                return [[0], [XK.string_to_keysym("k")], [0]][:count]

            def get_modifier_mapping(self):
                return [[50], [], [37], [64], [], [], [], []]

            def xinput_query_device(self, _which):
                class Dev:
                    def __init__(self, deviceid, name):
                        self.deviceid, self.name = deviceid, name

                class Info:
                    devices = [Dev(4, b"Virtual core XTEST keyboard"), Dev(9, b"AT keyboard"), Dev(12, "XTEST pointer 2")]


                return Info()

            def __init__(self):
                # A MappingNotify that came in during the read is dropped.
                self.events = ["mapping-notify"]

            def pending_events(self):
                return len(self.events)

            def next_event(self):
                return self.events.pop(0)

        controls = h.Controls.__new__(h.Controls)
        controls.d = Display()
        controls.kill_code = 45
        controls.label = None
        controls.xi_opcode = None
        controls.watching = False
        controls.last_kill = -1e9
        controls.keymaps = h.queue.SimpleQueue()
        controls.wake_r, controls.wake_w = os.pipe()
        controls.chord = h.KillChord(45, [[50], [], [37], [64], [], [], [], []])
        controls.xtest_devices = frozenset()
        controls.devices_pending = 0
        controls.known_devices = frozenset()
        controls.keymap = h.KeymapReader(controls._keymap_read)
        controls.keymap.d = BlockedDisplay()
        controls.keymap.start()
        real_emit = h.emit
        h.emit = lambda kind, **fields: order.append(kind)
        try:
            controls.d.events = [Ev(h.X.MappingNotify), Ev(h.X.KeyPress, 45)]
            controls._events()
            self.assertEqual(order, ["kill"])
            # The read is still held up; a second press is seen meanwhile.
            self.assertTrue(reading.wait(5))
            controls.last_kill = -1e9
            controls.d.events = [Ev(h.X.KeyPress, 45)]
            controls._events()
            self.assertEqual(order, ["kill", "kill"])
            controls._apply_keymaps()
            self.assertEqual(controls.chord.k_code, 45)
            # Once the read completes, the new maps apply on the controls thread.
            release.set()
            readable, _, _ = select.select([controls.wake_r], [], [], 5)
            self.assertTrue(readable, "the keymap reader never handed back the new maps")
            os.read(controls.wake_r, 1)
            controls._apply_keymaps()
            self.assertEqual(controls.chord.k_code, 9)
            self.assertEqual(controls.xtest_devices, frozenset({4, 12}))
            self.assertEqual(controls.known_devices, frozenset({4, 9, 12}))
            self.assertEqual(controls.keymap.d.events, [])
        finally:
            release.set()
            h.emit = real_emit
            os.close(controls.wake_r)
            os.close(controls.wake_w)

    def test_a_device_change_forgets_held_keys_and_rereads_devices(self):
        # Codex review of BOFF-18819: a keyboard that leaves its master sends
        # no release, and a new master brings its own XTEST device.
        requested = []

        class Ev:
            type = h.GENERIC_EVENT
            extension = 131
            evtype = h.XI_HIERARCHY_CHANGED
            data = b""

        class Display:
            def __init__(self):
                self.events = [Ev()]

            def pending_events(self):
                return len(self.events)

            def next_event(self):
                return self.events.pop(0)

        class Reader:
            def request(self):
                requested.append(True)
                return len(requested)

        controls = h.Controls.__new__(h.Controls)
        controls.d = Display()
        controls.kill_code = 0
        controls.label = None
        controls.xi_opcode = 131
        controls.watching = False
        controls.xtest_devices = frozenset()
        controls.keymap = Reader()
        controls.chord = h.KillChord(45, [[50], [], [37], [64], [], [], [133], []])
        controls.chord.held = {(3, 9, 133)}  # Super held on a keyboard that left
        controls.devices_pending = 0
        controls.known_devices = frozenset({9})
        controls.keymaps = h.queue.SimpleQueue()
        controls._events()
        self.assertEqual(controls.chord.held, set())
        self.assertEqual(requested, [True])
        self.assertEqual(controls.devices_pending, 1)

        # Until the devices are read again, raw keys from any source (a new
        # master's XTEST device among them) neither hold a modifier nor kill.
        def raw(code, source):
            ev = Ev()
            ev.evtype = h.XI_RAW_KEY_PRESS
            ev.data = h.RAW_EVENT_HEAD.pack(3, 1, code, source) + bytes(8)
            return ev

        emitted = []
        real_emit = h.emit
        h.emit = lambda event, **fields: emitted.append(event)
        try:
            controls.last_kill = -1e9
            controls.d.events = [raw(37, 20), raw(64, 20), raw(50, 20), raw(45, 20)]
            controls._events()
            self.assertEqual(emitted, [])
            self.assertEqual(controls.chord.held, set())
            # The person's keyboard 9, known before the change, still stops
            # the desk while the read is pending.
            controls.d.events = [raw(37, 9), raw(64, 9), raw(50, 9), raw(45, 9)]
            controls._events()
            self.assertEqual(emitted, ["kill"])
            emitted.clear()
            controls.last_kill = -1e9
            # Modifiers held on a known keyboard survive the read completing.
            controls.chord.held = {(3, 9, 37), (3, 20, 64)}
            controls.keymaps.put((1, 45, [[50], [], [37], [64], [], [], [133], []], frozenset({20}), frozenset({9, 20})))
            controls._apply_keymaps()
            self.assertEqual(controls.chord.held, {(3, 9, 37)})
            # Back to a pending read with device 20 not yet known.
            controls.devices_pending = 1
            controls.known_devices = frozenset({9})
            controls.xtest_devices = frozenset()
            controls.chord.forget()
            # With the watch on, input from the new device pauses the
            # session (the safe reading) but never kills.
            controls.watching = True
            controls.throttle = h.Throttle(0.0)
            controls.d.events = [raw(37, 20)]
            controls._events()
            self.assertEqual(emitted, ["input"])
            emitted.clear()
            controls.watching = False
            controls.chord.forget()
            # A read older than the hierarchy change does not end the wait.
            controls.keymaps.put((0, 45, [[50], [], [37], [64], [], [], [133], []], frozenset({20}), frozenset({9, 20})))
            controls._apply_keymaps()
            self.assertEqual(controls.devices_pending, 1)
            # The read covering it does; the new master's XTEST device 20 is known.
            controls.keymaps.put((1, 45, [[50], [], [37], [64], [], [], [133], []], frozenset({20}), frozenset({9, 20})))
            controls._apply_keymaps()
            self.assertEqual(controls.devices_pending, 0)
            self.assertEqual(controls.xtest_devices, frozenset({20}))
            controls.d.events = [raw(37, 20), raw(64, 20), raw(50, 20), raw(45, 20)]
            controls._events()
            self.assertEqual(emitted, [])
            # The person's own keyboard 9 still stops the desk.
            controls.d.events = [raw(37, 9), raw(64, 9), raw(50, 9), raw(45, 9)]
            controls._events()
            self.assertEqual(emitted, ["kill"])
        finally:
            h.emit = real_emit

    def test_a_failed_keymap_read_is_tried_again(self):
        # Codex review of BOFF-18819: until a read succeeds after a device
        # change, raw input is ignored, so a failed read must not be the last.
        import threading

        delivered = []
        got = threading.Event()

        class FlakyDisplay:
            class display:
                class info:
                    min_keycode = 8
                    max_keycode = 9

            def __init__(self):
                self.calls = 0

            def get_keyboard_mapping(self, first, count):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("connection hiccup")
                return [[0], [XK.string_to_keysym("k")]]

            def get_modifier_mapping(self):
                return [[50], [], [37], [64], [], [], [], []]

            def xinput_query_device(self, _which):
                class Info:
                    devices = []

                return Info()

            def pending_events(self):
                return 0

        def deliver(read):
            delivered.append(read)
            got.set()

        real_emit, real_retry = h.emit, h.KEYMAP_RETRY_S
        h.emit = lambda kind, **fields: None
        h.KEYMAP_RETRY_S = 0.01
        try:
            reader = h.KeymapReader(deliver)
            reader.d = FlakyDisplay()
            reader.start()
            ticket = reader.request()
            self.assertTrue(got.wait(5), "the failed read was not tried again")
            self.assertEqual(delivered[0][:2], (ticket, 9))
        finally:
            h.emit, h.KEYMAP_RETRY_S = real_emit, real_retry

    def test_keys_queued_before_the_watch_starts_are_not_its_input(self):
        # Codex review of BOFF-18819: raw keys stay selected for the kill
        # chord while the watch is off; those already queued when the watch
        # starts must not pause the session.
        emitted = []

        class Ev:
            type = h.GENERIC_EVENT
            extension = 131
            evtype = h.XI_RAW_KEY_PRESS
            data = h.RAW_EVENT_HEAD.pack(3, 1, 38, 9) + bytes(8)

        class Display:
            def __init__(self):
                self.events = [Ev()]

            def pending_events(self):
                return len(self.events)

            def next_event(self):
                return self.events.pop(0)

        controls = h.Controls.__new__(h.Controls)
        controls.d = Display()
        controls.kill_code = 0
        controls.label = None
        controls.xi_opcode = 131
        controls.xi_version = (2, 2)
        controls.watching = False
        controls.devices_pending = 0
        controls.keymap = None
        controls.chord = h.KillChord(45, [[50], [], [37], [64], [], [], [], []])
        controls.throttle = h.Throttle(0.0)
        controls._query_xi = lambda: None
        controls._xtest_devices = lambda: frozenset({4})
        controls._select_raw = lambda: None
        real_emit = h.emit
        h.emit = lambda event, **fields: emitted.append(event)
        try:
            controls._watch(True)
            self.assertTrue(controls.watching)
            self.assertEqual(emitted, [])
            # A key pressed after the watch started is reported.
            controls.d.events = [Ev()]
            controls._events()
            self.assertEqual(emitted, ["input"])
        finally:
            h.emit = real_emit

    def test_kill_keycode_picks_the_lowest_index_then_keycode(self):
        k = XK.string_to_keysym("k")
        upper = XK.string_to_keysym("K")
        self.assertEqual(h.kill_keycode(8, [[0], [upper, k], [k, upper], [k]]), 10)
        self.assertEqual(h.kill_keycode(8, [[0], [upper, k]]), 9)
        self.assertEqual(h.kill_keycode(8, [[0], [upper]]), 0)

    def test_kill_chord_from_raw_key_events(self):
        # BOFF-18819. Keycodes: Shift 50, Control 37, Alt 64, K 45.
        rows = [[50, 62], [66], [37, 105], [64, 0], [], [], [], []]
        xtest = frozenset({9})
        press, release = h.XI_RAW_KEY_PRESS, h.XI_RAW_KEY_RELEASE

        def key(code, source=6):
            return h.RAW_EVENT_HEAD.pack(3, 1, code, source) + bytes(8)

        chord = h.KillChord(45, rows)
        self.assertFalse(chord.feed(press, key(45), xtest))  # K alone
        # An autorepeat press of K (XIKeyRepeat) never counts.
        repeat = h.RAW_EVENT_FLAGS.pack(3, 1, 45, 6, 0, h.XI_KEY_REPEAT)
        for code in (37, 64, 50):
            chord.feed(press, key(code), xtest)
        self.assertFalse(chord.feed(press, repeat, xtest))
        self.assertTrue(chord.feed(press, key(45), xtest))
        for code in (37, 64, 50):
            chord.feed(release, key(code), xtest)
        for code in (37, 64, 50):
            self.assertFalse(chord.feed(press, key(code), xtest))
        self.assertTrue(chord.feed(press, key(45), xtest))
        # A released modifier breaks the chord.
        self.assertFalse(chord.feed(release, key(50), xtest))
        self.assertFalse(chord.feed(press, key(45), xtest))
        # The right-hand Shift works as well.
        chord.feed(press, key(62), xtest)
        self.assertTrue(chord.feed(press, key(45), xtest))

        # XTEST input (the helper's own typing) neither holds nor presses.
        injected = h.KillChord(45, rows)
        for code in (37, 64, 50):
            injected.feed(press, key(code, source=9), xtest)
        self.assertFalse(injected.feed(press, key(45), xtest))
        for code in (37, 64, 50):
            injected.feed(press, key(code), xtest)
        self.assertFalse(injected.feed(press, key(45, source=9), xtest))
        self.assertTrue(injected.feed(press, key(45), xtest))

        # Other event types, short bodies and no K keycode are ignored.
        self.assertFalse(chord.feed(h.XI_RAW_MOTION, key(45), xtest))
        self.assertFalse(chord.feed(press, b"\x00" * 4, xtest))
        self.assertFalse(chord.feed(press, None, xtest))
        nokey = h.KillChord(0, rows)
        for code in (37, 64, 50):
            nokey.feed(press, key(code), xtest)
        self.assertFalse(nokey.feed(press, key(0), xtest))
        # Two keyboards: Shift held on both and released on one stays held.
        two = h.KillChord(45, rows)
        for code in (37, 64, 50):
            two.feed(press, key(code), xtest)
        two.feed(press, key(50, source=7), xtest)
        two.feed(release, key(50, source=7), xtest)
        self.assertTrue(two.feed(press, key(45), xtest))
        # A remap keeps held keys that are still modifiers and drops others.
        remapped = two.remap(45, rows)
        self.assertTrue(remapped.feed(press, key(45), xtest))
        no_shift = two.remap(45, [[], [66], [37, 105], [64]])
        self.assertEqual(no_shift.held, {(3, 6, 37), (3, 6, 64)})
        self.assertFalse(no_shift.feed(press, key(45), xtest))
        # Super (Mod4) held as well makes it another shortcut, as for the grab;
        # NumLock (Mod2) and CapsLock (Lock) do not.
        super_rows = [[50], [66], [37], [64], [77], [], [133], []]
        extra = h.KillChord(45, super_rows)
        for code in (37, 64, 50, 133):
            extra.feed(press, key(code), xtest)
        self.assertFalse(extra.feed(press, key(45), xtest))
        extra.feed(release, key(133), xtest)
        for code in (66, 77):
            extra.feed(press, key(code), xtest)
        self.assertTrue(extra.feed(press, key(45), xtest))
        # A key on both a required and a forbidden row stays required.
        shared = h.KillChord(45, [[50], [], [37], [64], [], [], [64], []])
        self.assertEqual(shared.forbidden, frozenset())
        # Modifiers held on another master keyboard do not count.
        def on(master, code):
            return h.RAW_EVENT_HEAD.pack(master, 1, code, 6) + bytes(8)

        masters = h.KillChord(45, rows)
        masters.feed(press, on(3, 37), xtest)
        for code in (64, 50):
            masters.feed(press, on(11, code), xtest)
        self.assertFalse(masters.feed(press, on(11, 45), xtest))
        masters.feed(press, on(11, 37), xtest)
        self.assertTrue(masters.feed(press, on(11, 45), xtest))
        self.assertFalse(masters.feed(press, on(3, 45), xtest))
        # A keyboard map without an Alt key never completes the chord.
        no_alt = h.KillChord(45, [[50], [], [37]])
        for code in (37, 50):
            no_alt.feed(press, key(code), xtest)
        self.assertFalse(no_alt.feed(press, key(45), xtest))

    def test_throttle_reports_once_per_kind_per_interval(self):
        now = [10.0]
        t = h.Throttle(0.1, clock=lambda: now[0])
        self.assertTrue(t.due("pointer"))
        self.assertFalse(t.due("pointer"))
        self.assertTrue(t.due("keyboard"))
        now[0] += 0.05
        self.assertFalse(t.due("pointer"))
        now[0] += 0.06
        self.assertTrue(t.due("pointer"))


class PoliteCloseTest(unittest.TestCase):
    """BOFF-18393: only a client that takes WM_DELETE_WINDOW is closed, whoever sends the close."""

    def _server(self):
        server = h.DeskServer.__new__(h.DeskServer)
        server.atom = lambda name: name
        return server

    def test_needs_wm_delete_window_even_through_the_window_manager(self):
        class Window:
            def __init__(self, protocols):
                self.protocols = protocols

            def get_full_property(self, _atom, _type):
                return FakeProp(self.protocols) if self.protocols is not None else None

        server = self._server()
        polite = Window(["WM_DELETE_WINDOW", "WM_TAKE_FOCUS"])
        rude = Window(["WM_TAKE_FOCUS"])
        bare = Window(None)
        for via_wm in (True, False):
            self.assertTrue(server._closable(polite, via_wm))
            self.assertFalse(server._closable(rude, via_wm))
            self.assertFalse(server._closable(bare, via_wm))


@unittest.skipUnless(
    os.environ.get("DESK_X11_TEST_DISPLAY"), "needs the dedicated test X server (bun run test:x11)"
)
class RealShapeTest(unittest.TestCase):
    """XShape regions read from a real X server (Codex review of BOFF-18819):
    Xorg and Xvfb report an unset region without the right and bottom
    borders, which the fakes above cannot prove."""

    def setUp(self):
        from Xlib import display as xdisplay

        # The dedicated test server only, never the developer's DISPLAY.
        self.d = xdisplay.Display(os.environ["DESK_X11_TEST_DISPLAY"])
        root = self.d.screen().root
        self.window = root.create_window(10, 10, 50, 40, 3, self.d.screen().root_depth)
        self.window.map()
        self.d.sync()
        self.server = h.DeskServer.__new__(h.DeskServer)
        self.server.d = self.d
        self.server.shape_version = self.server._query_shape_version()

    def tearDown(self):
        self.window.destroy()
        self.d.close()

    def regions(self):
        geometry = self.window.get_geometry()
        border = geometry.border_width
        box = (geometry.x, geometry.y, geometry.width + 2 * border, geometry.height + 2 * border)
        return box, self.server._shape_regions(self.window, geometry, box)

    def test_an_unshaped_bordered_window_is_its_whole_box(self):
        self.assertGreaterEqual(self.server.shape_version, (1, 1))
        box, regions = self.regions()
        self.assertEqual(box, (10, 10, 56, 46))
        # The bounding region is known to be unshaped; the input reply is
        # the ambiguous default, kept as a doubtful region.
        self.assertIsNone(regions[0])
        self.assertIsInstance(regions[1], h.DoubtfulRegion)
        self.assertEqual(tuple(regions[1]), ((10, 10, 53, 43),))

    def test_a_set_input_region_is_read_on_the_root_window(self):
        self.window.shape_rectangles(
            h.shape.SO.Set, h.shape.SK.Input, X_UNSORTED, 0, 0, [(0, 0, 5, 5)]
        )
        self.d.sync()
        _box, regions = self.regions()
        self.assertEqual(regions, (None, ((13, 13, 5, 5),)))


X_UNSORTED = 0  # X.Unsorted ordering for ShapeRectangles


class Boff19528Test(unittest.TestCase):
    """BOFF-19528 Stage 2b pure unit tests: native recording, XTEST filter,
    AT-SPI password classification, recording indicator, click-swallowing
    pick_point grab/ungrab, and expectedWindow matching."""

    def test_clean_display_str_strips_controls_and_bidi(self):
        self.assertEqual(h.clean_display_str("Hello\u202eWorld\x07\nTest"), "HelloWorld Test")
        self.assertEqual(h.clean_display_str("  a   b  "), "a b")
        self.assertEqual(h.clean_display_str(None), "")

    def test_overlay_text_supports_recording_state_and_mode(self):
        rec = {"recordingId": "r1", "label": "FluidGrids recording — Stop", "since": "t", "holderKind": "workflow"}
        self.assertEqual(
            h.overlay_text(None, None, rec),
            "FluidGrids recording - Stop (Ctrl+Alt+Shift+K)",
        )
        ctrl = {"stewardName": "FluidGrids recording — Stop", "holderKind": "workflow", "mode": "recording"}
        self.assertEqual(
            h.overlay_text(ctrl, None),
            "FluidGrids recording - Stop (Ctrl+Alt+Shift+K)",
        )
        ctrl_viewing = {"stewardName": "Viewer", "mode": "viewing"}
        self.assertEqual(
            h.overlay_text(ctrl_viewing, None),
            "Screen is being viewed. Stop: Ctrl+Alt+Shift+K",
        )
        ctrl_normal = {"stewardName": "Ops", "since": "t"}
        viewing = {"since": "t", "viewers": ["person"]}
        combined = h.overlay_text(ctrl_normal, viewing, rec)
        self.assertIn("FluidGrids recording", combined)
        self.assertIn("Steward Ops is in control", combined)
        self.assertIn("being viewed (person)", combined)

    def test_record_key_tracker_filters_xtest_and_classifies_text_and_keys(self):
        # Keycodes starting at 8: 8='a'/'A', 9='s'/'S', 10=Return, 11=Control_L, 12=Shift_L
        keysyms = [
            (ord("a"), ord("A")),
            (ord("s"), ord("S")),
            (0xFF0D, 0xFF0D),
            (0xFFE3, 0xFFE3),
            (0xFFE1, 0xFFE1),
        ]
        mod_rows = [[12], [], [11], [], [], [], [], []]
        tracker = h.RecordKeyTracker(8, keysyms, mod_rows)
        xtest = frozenset({99})
        raw = lambda code, src: h.RAW_EVENT_HEAD.pack(3, 1, code, src) + bytes(8)

        # XTEST synthetic keystrokes are never recorded.
        self.assertIsNone(tracker.feed(h.XI_RAW_KEY_PRESS, raw(8, 99), xtest))
        self.assertIsNone(tracker.feed(h.XI_RAW_KEY_PRESS, raw(11, 99), xtest))
        self.assertEqual(tracker.held, set())

        # Plain character and shifted character.
        self.assertEqual(tracker.feed(h.XI_RAW_KEY_PRESS, raw(8, 7), xtest), ("text", "a"))
        self.assertIsNone(tracker.feed(h.XI_RAW_KEY_PRESS, raw(12, 7), xtest))
        self.assertEqual(tracker.feed(h.XI_RAW_KEY_PRESS, raw(8, 7), xtest), ("text", "A"))
        self.assertIsNone(tracker.feed(h.XI_RAW_KEY_RELEASE, raw(12, 7), xtest))

        # Special key and chord.
        self.assertEqual(tracker.feed(h.XI_RAW_KEY_PRESS, raw(10, 7), xtest), ("key", ["Enter"]))
        self.assertIsNone(tracker.feed(h.XI_RAW_KEY_PRESS, raw(11, 7), xtest))
        self.assertEqual(tracker.feed(h.XI_RAW_KEY_PRESS, raw(9, 7), xtest), ("key", ["ctrl", "s"]))
        self.assertIsNone(tracker.feed(h.XI_RAW_KEY_RELEASE, raw(11, 7), xtest))

        # Caps Lock via live modifier mask produces uppercase without Shift (M11).
        self.assertEqual(
            tracker.feed(h.XI_RAW_KEY_PRESS, raw(8, 7), xtest, mask=h.X.LockMask),
            ("text", "A"),
        )
        # Seeded modifier mask is respected on first press (M11).
        tracker.seed_mask(h.X.ControlMask)
        self.assertEqual(tracker.feed(h.XI_RAW_KEY_PRESS, raw(9, 7), xtest), ("key", ["ctrl", "s"]))
        tracker.forget()

    def test_double_click_tracker(self):
        now = [10.0]
        dc = h.DoubleClickTracker(clock=lambda: now[0])
        self.assertEqual(dc.record("left", 100, 100), 1)
        now[0] += 0.2
        self.assertEqual(dc.record("left", 102, 101), 2)
        now[0] += 0.1
        self.assertEqual(dc.record("left", 102, 101), 1)  # reset after double click
        self.assertIsNone(h.x11_button_name(4))
        self.assertEqual(h.x11_button_name(3), "right")

    def test_classify_accessible_secret_fails_closed(self):
        class StrictStates:
            """Emulates real PyGObject Atspi.StateSet: raises TypeError on strings (M1)."""

            def __init__(self, enums):
                self.enums = set(enums)

            def contains(self, val):
                if not isinstance(val, int):
                    raise TypeError(f"expected enum int, got {type(val).__name__}")
                return val in self.enums

        class Mod:
            class Role:
                PASSWORD_TEXT = 42
                TEXT = 60

            class StateType:
                DEFUNCT = 1
                SENSITIVE = 2
                ENABLED = 3
                SHOWING = 4
                EDITABLE = 5

        class Acc:
            def __init__(self, role_id):
                self._role = role_id

            def get_role(self):
                return self._role

            def get_parent(self):
                return None

        class NoParentAcc:
            def __init__(self, role_id):
                self._role = role_id

            def get_role(self):
                return self._role

        active_states = StrictStates([2, 3, 4, 5])
        # ROLE_PASSWORD_TEXT -> secret
        self.assertEqual(
            h.classify_accessible_secret(Acc(42), "password text", "Pass", active_states, {}, Mod),
            "secret",
        )
        # Role enum PASSWORD_TEXT even if role string differs -> secret
        self.assertEqual(
            h.classify_accessible_secret(Acc(42), "entry", "Field", active_states, {}, Mod),
            "secret",
        )
        # Secret-labelled value role -> secret
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "API Key", active_states, {}, Mod),
            "secret",
        )
        # Attribute text-input-type=password -> secret
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "Input", active_states, {"text-input-type": "password"}, Mod),
            "secret",
        )
        # Unreadable attributes (attrs=None) -> fail closed to unknown
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "Name", active_states, None, Mod),
            "unknown",
        )
        # Missing STATE_SENSITIVE -> fail closed to unknown
        insensitive = StrictStates([3, 4, 5])
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "Name", insensitive, {}, Mod),
            "unknown",
        )
        # Non-text non-editable widget -> fail closed to unknown
        non_editable = StrictStates([2, 3, 4])
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "panel", "Container", non_editable, {}, Mod),
            "unknown",
        )
        # Missing expected_pid -> fail closed to unknown
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "Name", active_states, {}, Mod, acc_pid=10, expected_pid=None),
            "unknown",
        )
        # PID mismatch -> fail closed to unknown
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "Name", active_states, {}, Mod, acc_pid=10, expected_pid=20),
            "unknown",
        )
        # Terminal role MUST fail closed to unknown even if editable + PID matched (H3).
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "terminal", "bash", active_states, {}, Mod, acc_pid=10, expected_pid=10),
            "unknown",
        )
        # Non-editable text widget fails closed to unknown (H3).
        non_editable_text = StrictStates([2, 3, 4])
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "ReadOnly", non_editable_text, {}, Mod, acc_pid=10, expected_pid=10),
            "unknown",
        )
        # Exhausted or failing ancestor walk fails closed to unknown (H1).
        class DeepAcc(Acc):
            def get_parent(self):
                return self

            def get_role_name(self):
                return "panel"

        self.assertEqual(
            h.classify_accessible_secret(DeepAcc(60), "text", "Name", active_states, {}, Mod, acc_pid=10, expected_pid=10),
            "unknown",
        )
        # Missing get_parent accessor fails closed to unknown (H3).
        self.assertEqual(
            h.classify_accessible_secret(NoParentAcc(60), "text", "Name", active_states, {}, Mod, acc_pid=10, expected_pid=10),
            "unknown",
        )
        # Verified plain active text entry with matching PID -> plain (no TypeError!)
        self.assertEqual(
            h.classify_accessible_secret(Acc(60), "text", "Name", active_states, {}, Mod, acc_pid=10, expected_pid=10),
            "plain",
        )
        # RecorderWorker sandwich check fails closed on field switch, focus_seq bump, or stale pre-check (H1).
        worker = h.RecorderWorker(lambda: False, lambda: 42)
        worker.set_generation(1)
        seq = worker.current_focus_seq()
        self.assertFalse(worker._verify_sandwich_plain(42, 10, 100.0, seq, (10, "text", "Name", (0,))))
        worker.last_field = (42, 10, (10, "password text", "Pass", (1,)), "secret", 99.9)
        self.assertFalse(worker._verify_sandwich_plain(42, 10, 100.0, seq, (10, "text", "Name", (0,))))
        worker.last_field = (42, 10, (10, "text", "Name", (0,)), "plain", 99.9)
        self.assertTrue(worker._verify_sandwich_plain(42, 10, 100.0, seq, (10, "text", "Name", (0,))))
        self.assertFalse(worker._verify_sandwich_plain(42, 10, 105.0, seq, (10, "text", "Name", (0,))))
        worker.bump_focus_seq()
        self.assertFalse(worker._verify_sandwich_plain(42, 10, 100.0, seq, (10, "text", "Name", (0,))))
        # AT-SPI unavailable -> unknown
        prev = h.Atspi
        h.Atspi = None
        try:
            self.assertEqual(h.focused_field_secret(), "unknown")
        finally:
            h.Atspi = prev

    def test_expected_window_parsing_and_matching(self):
        parsed = h.parse_expected_window(
            {"app": "Mousepad", "processName": "mousepad", "windowTitle": "Notes"}
        )
        self.assertEqual(parsed, {"app": "Mousepad", "processName": "mousepad", "windowTitle": "Notes"})
        with self.assertRaises(h.OpError) as ctx:
            h.parse_expected_window({"app": "../evil", "processName": "mousepad"})
        self.assertEqual(ctx.exception.code, "UNEXPECTED_WINDOW")

        actual = {"app": "Mousepad", "instance": "mousepad", "className": "Mousepad", "title": "Notes", "processName": "mousepad"}
        self.assertIsNone(h.window_matches_expected(parsed, actual))
        self.assertIsNotNone(h.window_matches_expected(parsed, None))
        app_err = h.window_matches_expected(parsed, {**actual, "app": "Firefox", "instance": "firefox", "className": "Firefox"})
        self.assertIsNotNone(app_err)
        self.assertNotIn("Firefox", app_err)  # non-disclosing by default (M2)
        self.assertIsNotNone(h.window_matches_expected(parsed, {**actual, "processName": None}))
        title_err = h.window_matches_expected(parsed, {**actual, "title": "SecretTitle"})
        self.assertIsNotNone(title_err)
        self.assertNotIn("SecretTitle", title_err)  # non-disclosing by default (M2)
        # verified_process_name reads /proc/<pid>/exe and never falls back to comm (M1).
        self.assertIsNotNone(h.verified_process_name(h.os.getpid()))
        self.assertIsNone(h.verified_process_name(999_999_999))

    def test_pick_point_on_display_grabs_swallows_and_always_ungrabs(self):
        import threading

        class Ev:
            def __init__(self, ev_type, detail=1, root_x=0, root_y=0):
                self.type = ev_type
                self.detail = detail
                self.root_x = root_x
                self.root_y = root_y

        class FakeRoot:
            def __init__(self, grab_status):
                self.grab_status = grab_status
                self.grabbed_keys = []
                self.ungrabbed_keys = []

            def grab_pointer(self, *args):
                return self.grab_status

            def grab_key(self, code, mod, *args, **kwargs):
                self.grabbed_keys.append((code, mod))

            def ungrab_key(self, code, mod):
                self.ungrabbed_keys.append((code, mod))

        class FakeDisplay:
            def __init__(self, events, grab_status=h.X.GrabSuccess):
                self.events = list(events)
                self._root = FakeRoot(grab_status)
                self.ungrabbed = 0
                self.synced = 0

            def screen(self):
                root = self._root

                class S:
                    pass

                s = S()
                s.root = root
                return s

            def open_font(self, _name):
                raise RuntimeError("no cursor font")

            def keysym_to_keycode(self, _sym):
                return 9

            def pending_events(self):
                return len(self.events)

            def next_event(self):
                return self.events.pop(0)

            def ungrab_pointer(self, _t):
                self.ungrabbed += 1

            def sync(self):
                self.synced += 1

        # Swallows wheel pair, rejects SendEvent, captures ButtonPress + ButtonRelease, always ungrabs.
        ev_synth = Ev(h.X.ButtonPress, detail=1, root_x=1, root_y=1)
        ev_synth.send_event = True
        d = FakeDisplay([
            ev_synth,
            Ev(h.X.ButtonPress, detail=4, root_x=1, root_y=2),
            Ev(h.X.ButtonRelease, detail=4, root_x=1, root_y=2),
            Ev(h.X.ButtonPress, detail=1, root_x=320, root_y=180),
            Ev(h.X.ButtonRelease, detail=1, root_x=320, root_y=180),
        ])
        res = h.pick_point_on_display(d, 1000, threading.Event())
        self.assertEqual(res, {"x": 320, "y": 180, "button": "left"})
        self.assertEqual(d.ungrabbed, 1)
        self.assertEqual(len(d._root.ungrabbed_keys), 4)
        self.assertEqual(d.events, [])  # ButtonRelease was consumed too

        # ButtonPress WITHOUT matching ButtonRelease must NOT return coordinates (M6).
        d_half = FakeDisplay([Ev(h.X.ButtonPress, detail=1, root_x=50, root_y=60)])
        self.assertIsNone(h.pick_point_on_display(d_half, 1000, threading.Event()))
        self.assertEqual(d_half.ungrabbed, 1)

        # Clicking the recording Stop button with primary button 1 triggers on_stop and cancels pick.
        stopped = []
        d_stop = FakeDisplay([
            Ev(h.X.ButtonPress, detail=1, root_x=510, root_y=10),
            Ev(h.X.ButtonRelease, detail=1, root_x=510, root_y=10),
        ])
        self.assertIsNone(
            h.pick_point_on_display(
                d_stop,
                1000,
                threading.Event(),
                get_stop_rect=lambda: (500, 4, 56, 24),
                on_stop=lambda: stopped.append(True),
            )
        )
        self.assertEqual(stopped, [True])
        self.assertEqual(d_stop.ungrabbed, 1)

        # Right-click (detail=3) on the Stop rectangle must NOT trigger Stop (M6).
        stopped_r = []
        d_stop_r = FakeDisplay([
            Ev(h.X.ButtonPress, detail=3, root_x=510, root_y=10),
            Ev(h.X.ButtonRelease, detail=3, root_x=510, root_y=10),
        ])
        self.assertEqual(
            h.pick_point_on_display(
                d_stop_r,
                1000,
                threading.Event(),
                get_stop_rect=lambda: (500, 4, 56, 24),
                on_stop=lambda: stopped_r.append(True),
            ),
            {"x": 510, "y": 10, "button": "right"},
        )
        self.assertEqual(stopped_r, [])

        # Multi-button press: releasing the second button before the candidate button must NOT return candidate early.
        d_multi = FakeDisplay([
            Ev(h.X.ButtonPress, detail=1, root_x=100, root_y=200),
            Ev(h.X.ButtonPress, detail=3, root_x=101, root_y=201),
            Ev(h.X.ButtonRelease, detail=3, root_x=101, root_y=201),
            Ev(h.X.ButtonRelease, detail=1, root_x=100, root_y=200),
        ])
        self.assertEqual(
            h.pick_point_on_display(d_multi, 1000, threading.Event()),
            {"x": 100, "y": 200, "button": "left"},
        )
        self.assertEqual(d_multi.events, [])
        self.assertEqual(d_multi.ungrabbed, 1)

        # Escape cancels and ungrabs.
        d_esc = FakeDisplay([Ev(h.X.KeyPress, detail=9)])
        self.assertIsNone(h.pick_point_on_display(d_esc, 1000, threading.Event()))
        self.assertEqual(d_esc.ungrabbed, 1)

        # Already cancelled returns None immediately without grabbing.
        cancel = threading.Event()
        cancel.set()
        d_cancel = FakeDisplay([])
        self.assertIsNone(h.pick_point_on_display(d_cancel, 1000, cancel))
        self.assertEqual(d_cancel.ungrabbed, 0)

        # Failed grab returns None cleanly without ungrabbing.
        d_busy = FakeDisplay([], grab_status=h.X.AlreadyGrabbed)
        self.assertIsNone(h.pick_point_on_display(d_busy, 1000, threading.Event()))
        self.assertEqual(d_busy.ungrabbed, 0)

        # Non-finite JSON constants are rejected (L2).
        with self.assertRaises(ValueError):
            h.json.loads('{"timeoutMs": NaN}', parse_constant=h._reject_json_constant)

        # Exact one-to-one raw button source matching rejects missing/ambiguous timestamps (M7).
        buf = [(1, 1000, 7), (1, 1000, 7)]
        self.assertEqual(h.match_raw_button_source(buf, 1, 1000), 7)
        self.assertEqual(len(buf), 1)  # consumed strictly one entry
        self.assertIsNone(h.match_raw_button_source(buf, 1, None))
        ambig = [(1, 2000, 7), (1, 2000, 99)]
        self.assertIsNone(h.match_raw_button_source(ambig, 1, 2000))
        self.assertEqual(ambig, [])
