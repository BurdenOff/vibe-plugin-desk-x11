#!/usr/bin/env python3
"""desk-x11 control server (BOFF-16563).

One long-lived process per desk that keeps ONE X connection open and runs an
allow-listed set of operations on it. The `vibe-plugin-desk-x11` backend
starts it, talks to it over stdin/stdout, and restarts it if it dies.

Why a resident process: spike 1 (BOFF-16204) measured 194-372 ms per action
when `import` and `xdotool` were started once per action. Here the X
connection, the keyboard map and the AT-SPI registry are set up once.

Protocol: one JSON object per line.
  startup  -> {"ready": true, "width", "height", "atspi", "atspiError"?}
              or {"fatal": "<reason>"} and exit code 2
  request  <- {"id": <int>, "op": "<name>", ...arguments}
  reply    -> {"id": <int>, "ok": true, ...}
              {"id": <int>, "ok": false, "code": "TARGET_NOT_FOUND" | "LOCAL_CONSENT_OFF" | "DESK_OFFLINE", "message"}

App scope (BOFF-18156): a request may carry "scope": {"apps": [...]}, the
apps a Steward may touch on a person's own machine (lower-cased names). With
a scope, input goes only to an approved app's window, the app in front is
checked again before keystrokes, a snapshot holds only approved apps' visible
elements, and a screenshot shows only approved apps' windows. A refusal is
LOCAL_CONSENT_OFF with "app '<name>' is not on the allow list".

Operations: info, screenshot, snapshot, click, type, key, scroll,
focus_window, active_app, clipboard_get, clipboard_set. Nothing else is
accepted, and no operation starts a process or touches a file.

Dependencies: python3-xlib (X protocol, XTEST) and, for snapshots, refs and
secret masking, the AT-SPI GObject bindings (python3-gi, gir1.2-atspi-2.0)
with a session D-Bus. Without AT-SPI the server still starts: point and
window targets work, and screenshots say that secret fields were not masked.
"""

from __future__ import annotations

import base64
import json
import os
import re
import selectors
import struct
import sys
import time
import zlib
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    from Xlib import X, XK, Xatom
    from Xlib import display as xdisplay
    from Xlib import error as xerror
    from Xlib.ext import xtest
    from Xlib.protocol import event as xevent

    XLIB_ERROR: Optional[str] = None
except ImportError as exc:  # pragma: no cover - reported to the caller
    XLIB_ERROR = f"python3-xlib is not installed ({exc})"


# ---------------------------------------------------------------------------
# Limits (mirrored in src/backend.ts X11_LIMITS)
# ---------------------------------------------------------------------------

MAX_ELEMENTS = 500
MAX_NODES = 5000
# Masking walks a far bigger tree than a snapshot: a browser or IDE window can
# hold tens of thousands of accessibles, and every secret field must be found.
MAX_MASK_NODES = 100_000
# Children read from one accessible (a huge list or table is cut here).
MAX_CHILDREN = 2000
MAX_NAME = 120
MAX_VALUE = 200
MAX_TEXT = 20_000
MAX_CLIPBOARD = 64 * 1024
SCROLL_STEP_PIXELS = 100
MAX_SCROLL_STEPS = 100
SELECTION_TIMEOUT_S = 2.0
# Remapped keycodes need a moment before clients have read the new mapping.
REMAP_SETTLE_S = 0.03
# active_app: how far up from the focused window WM_CLASS is looked for, and
# how much of a window manager frame is searched for the client inside it.
MAX_ANCESTORS = 8
MAX_FRAME_DEPTH = 3
MAX_FRAME_WINDOWS = 64
# App scope (BOFF-18156).
MAX_SCOPE_APPS = 64
MAX_SCOPE_APP = 200
# `type` checks the app in front again before every this many keystrokes.
FRONT_CHECK_EVERY = 16
# A window target is raised through the window manager, which takes a moment:
# how long to wait for it to be on top at its centre before refusing.
WINDOW_SETTLE_S = 0.5
WINDOW_SETTLE_STEP_S = 0.05
# Viewable top-level windows looked at to tell which app owns a point, and
# root children walked to find them (unmapped ones included).
MAX_TOPLEVELS = 512
MAX_ROOT_CHILDREN = 8192

SECRET_NAME = re.compile(
    r"pass(word|phrase|code)|secret|token|api.?key|otp|one.?time|"
    r"card.?(number|no)|cvv|cvc|security.?code|pin\b",
    re.IGNORECASE,
)


class OpError(Exception):
    """A request that failed for a reason the caller can act on."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def not_found(message: str) -> OpError:
    return OpError("TARGET_NOT_FOUND", message)


def offline(message: str) -> OpError:
    return OpError("DESK_OFFLINE", message)


def refused(message: str) -> OpError:
    return OpError("LOCAL_CONSENT_OFF", message)


# ---------------------------------------------------------------------------
# App scope (BOFF-18156): pure parts, unit tested
# ---------------------------------------------------------------------------

App = Optional[Dict[str, str]]


def parse_scope(value: Any) -> frozenset:
    """The approved app names of a request's "scope", lower-cased."""
    if not isinstance(value, dict):
        raise refused("the app scope is malformed")
    apps = value.get("apps")
    if not isinstance(apps, list) or len(apps) > MAX_SCOPE_APPS:
        raise refused("the app scope is malformed")
    names = set()
    for app in apps:
        if not isinstance(app, str) or len(app) > MAX_SCOPE_APP:
            raise refused("the app scope is malformed")
        name = app.strip().lower()
        if name:
            names.add(name)
    return frozenset(names)


def app_from_wm_class(wm_class: Any) -> App:
    """{"name": class, "instance"?: instance} from a WM_CLASS pair, or None.

    The same shape `active_app` reports and the desk meta matches."""
    if not wm_class:
        return None
    instance, klass = (list(wm_class) + ["", ""])[:2]
    name = clip(klass or instance, MAX_NAME)
    if not name:
        return None
    app: Dict[str, str] = {"name": name}
    if instance and instance != klass:
        app["instance"] = clip(instance, MAX_NAME)
    return app


def describe_app(app: App) -> str:
    """How the desk meta names an app: `Name (instance)`, or "none"."""
    if app is None:
        return "none"
    instance = app.get("instance")
    return f"{app['name']} ({instance})" if instance else app["name"]


def scope_allows(apps: frozenset, app: App) -> bool:
    """Is `app` approved? Matched by name or instance, as the meta does."""
    if app is None:
        return False
    names = [app["name"]] + ([app["instance"]] if app.get("instance") else [])
    return any(n.strip().lower() in apps for n in names)


def not_on_allow_list(app: App) -> OpError:
    return refused(f"app '{describe_app(app)}' is not on the allow list")


# One top-level window as the scope sees it: its outer box on the root
# window, the app that owns it (None when it has none), that app's
# _NET_WM_PID (None when it sets none), and whether it draws (InputOutput)
# or only takes input (InputOnly).
Layer = Tuple[int, int, int, int, App, Optional[int], bool]


def drawn(layers: List[Layer]) -> List[Layer]:
    """The layers that draw pixels. InputOnly windows take pointer input
    but show nothing, so they count for input checks only."""
    return [layer for layer in layers if layer[6]]


def layer_at(layers: List[Layer], x: int, y: int) -> Optional[Layer]:
    """The top-most layer containing (x, y). `layers` is top first."""
    for layer in layers:
        lx, ly, lw, lh = layer[0], layer[1], layer[2], layer[3]
        if lx <= x < lx + lw and ly <= y < ly + lh:
            return layer
    return None


def compose_scoped(
    rgb: bytes, width: int, height: int, layers: List[Layer], apps: frozenset
) -> bytearray:
    """A copy of the screen that shows only approved apps' windows.

    `layers` is top first. Painting bottom to top, an approved window copies
    its box from the screen and any other window blacks it out, so each
    pixel ends up as the top window there decided. The desktop behind every
    window stays black."""
    out = bytearray(len(rgb))
    for x, y, w, h, app, _pid, _draws in reversed(drawn(layers)):
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(width, x + w), min(height, y + h)
        if x1 <= x0 or y1 <= y0:
            continue
        keep = scope_allows(apps, app)
        span = bytes((x1 - x0) * 3)
        for row in range(y0, y1):
            start = (row * width + x0) * 3
            end = start + (x1 - x0) * 3
            out[start:end] = rgb[start:end] if keep else span
    return out


def element_in_scope(
    layers: List[Layer], apps: frozenset, box: Tuple[int, int, int, int], pid: Optional[int]
) -> bool:
    """Does a snapshot element belong to an approved app and show on screen?

    The window on top at the element's centre must be an approved app's, and
    its _NET_WM_PID must be the process the accessibility tree says the
    element belongs to. A covered element (another window on top there) or
    one whose process cannot be matched is left out."""
    if pid is None:
        return False
    x, y, w, h = box
    layer = layer_at(drawn(layers), x + w // 2, y + h // 2)
    return layer is not None and layer[5] == pid and scope_allows(apps, layer[4])


# ---------------------------------------------------------------------------
# Pure helpers (unit tested in test_desk_x11_helper.py)
# ---------------------------------------------------------------------------


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    """Encode packed 8-bit RGB rows as a PNG (filter 0, zlib level 6)."""
    if len(rgb) != width * height * 3:
        raise ValueError("rgb buffer does not match the image size")
    stride = width * 3
    raw = b"".join(
        b"\x00" + rgb[row * stride : (row + 1) * stride] for row in range(height)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def pixels_to_rgb(data: bytes, width: int, height: int, lsb_first: bool) -> bytearray:
    """32-bit TrueColor pixels (red mask 0xff0000) to packed RGB."""
    count = width * height
    if len(data) < count * 4:
        raise ValueError("short image data")
    data = data[: count * 4]
    rgb = bytearray(count * 3)
    if lsb_first:  # memory order B, G, R, X
        rgb[0::3] = data[2::4]
        rgb[1::3] = data[1::4]
        rgb[2::3] = data[0::4]
    else:  # memory order X, R, G, B
        rgb[0::3] = data[1::4]
        rgb[1::3] = data[2::4]
        rgb[2::3] = data[3::4]
    return rgb


def mask_rects(rgb: bytearray, width: int, height: int, rects: List[Tuple[int, int, int, int]]) -> int:
    """Black out each (x, y, w, h) rectangle, clipped to the image. Returns how many were drawn."""
    drawn = 0
    for x, y, w, h in rects:
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(width, x + w), min(height, y + h)
        if x1 <= x0 or y1 <= y0:
            continue
        span = bytes((x1 - x0) * 3)
        for row in range(y0, y1):
            start = (row * width + x0) * 3
            rgb[start : start + len(span)] = span
        drawn += 1
    return drawn


def clip(text: Optional[str], limit: int) -> str:
    value = re.sub(r"\s+", " ", text or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


# Names a model is likely to send (Playwright, xdotool and X keysym spellings).
KEY_ALIASES: Dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "escape": "Escape",
    "esc": "Escape",
    "backspace": "BackSpace",
    "tab": "Tab",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "Page_Up",
    "page_up": "Page_Up",
    "pagedown": "Page_Down",
    "page_down": "Page_Down",
    "arrowup": "Up",
    "up": "Up",
    "arrowdown": "Down",
    "down": "Down",
    "arrowleft": "Left",
    "left": "Left",
    "arrowright": "Right",
    "right": "Right",
    "space": "space",
    "control": "Control_L",
    "ctrl": "Control_L",
    "controlleft": "Control_L",
    "controlright": "Control_R",
    "shift": "Shift_L",
    "shiftleft": "Shift_L",
    "shiftright": "Shift_R",
    "alt": "Alt_L",
    "altleft": "Alt_L",
    "altright": "Alt_R",
    "altgraph": "ISO_Level3_Shift",
    "meta": "Super_L",
    "super": "Super_L",
    "win": "Super_L",
    "cmd": "Super_L",
    "command": "Super_L",
    "capslock": "Caps_Lock",
    "numlock": "Num_Lock",
    "scrolllock": "Scroll_Lock",
    "printscreen": "Print",
    "print": "Print",
    "pause": "Pause",
    "contextmenu": "Menu",
    "menu": "Menu",
}

MODIFIER_KEYSYM_NAMES = {
    "Control_L",
    "Control_R",
    "Shift_L",
    "Shift_R",
    "Alt_L",
    "Alt_R",
    "Super_L",
    "Super_R",
    "ISO_Level3_Shift",
}


def split_combo(combo: str) -> List[str]:
    """`Control+Shift+a` -> [Control, Shift, a]; a literal `+` key is kept."""
    if combo == "+":
        return ["+"]
    if combo.endswith("++"):
        head = combo[:-2]
        return ([p for p in head.split("+")] if head else []) + ["+"]
    parts = combo.split("+")
    if any(p == "" for p in parts):
        raise not_found(f"malformed key combination {json.dumps(combo)[:40]}")
    return parts


def char_keysym(char: str) -> int:
    """The keysym that types `char` (Latin-1 direct, Unicode otherwise)."""
    if char == "\n" or char == "\r":
        return XK.string_to_keysym("Return")
    if char == "\t":
        return XK.string_to_keysym("Tab")
    code = ord(char)
    if code < 0x20 or code == 0x7F:
        raise not_found(f"cannot type control character U+{code:04X}")
    if code < 0x100:
        return code
    return 0x01000000 | code


def name_keysym(name: str) -> int:
    """Resolve one key name to a keysym, or raise TARGET_NOT_FOUND."""
    alias = KEY_ALIASES.get(name.lower())
    if alias:
        return XK.string_to_keysym(alias)
    if re.fullmatch(r"[Ff]([1-9]|1[0-9]|2[0-4])", name):
        return XK.string_to_keysym(name.upper())
    if len(name) == 1:
        return char_keysym(name)
    keysym = XK.string_to_keysym(name)
    if keysym:
        return keysym
    raise not_found(f"unknown key {json.dumps(name)[:40]}")


# ---------------------------------------------------------------------------
# AT-SPI (optional)
# ---------------------------------------------------------------------------

Atspi: Any = None


def load_atspi() -> Optional[str]:
    """Import and initialise AT-SPI. Returns the reason it is unavailable, or None."""
    global Atspi
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi as atspi_module  # type: ignore[import-not-found]
    except (ImportError, ValueError) as exc:
        return f"AT-SPI bindings are not installed ({exc})"
    try:
        atspi_module.init()
        desktop = atspi_module.get_desktop(0)
        desktop.get_child_count()
    except Exception as exc:  # noqa: BLE001 - any D-Bus failure means "unavailable"
        return f"the AT-SPI registry is not reachable ({str(exc)[:120]})"
    Atspi = atspi_module
    try:
        # Fail fast on a hung application instead of the 25 s D-Bus default.
        Atspi.set_timeout(1500, 15000)
    except Exception:  # noqa: BLE001 - older libatspi without set_timeout
        pass
    return None


INTERACTIVE_ROLES = {
    "push button",
    "toggle button",
    "check box",
    "radio button",
    "menu item",
    "check menu item",
    "radio menu item",
    "menu",
    "combo box",
    "text",
    "entry",
    "password text",
    "link",
    "list item",
    "page tab",
    "slider",
    "spin button",
    "tree item",
    "table cell",
    "icon",
    "scroll bar",
    "toggle",
    "switch",
}
READABLE_ROLES = {"label", "heading", "paragraph", "static", "status bar", "alert", "notification"}
WINDOW_ROLES = {"frame", "window", "dialog", "alert", "file chooser"}
# AT-SPI renamed some roles between releases: at-spi2-core 2.56 (Debian 13,
# the DESKTOP image) calls ATSPI_ROLE_PUSH_BUTTON "button", 2.52 (Ubuntu 24.04)
# "push button". Snapshots always use the older names, so refs and roles do
# not change with the desk's distribution.
ROLE_ALIASES = {"button": "push button"}


def role_name(acc: Any) -> str:
    role = acc.get_role_name() or ""
    return ROLE_ALIASES.get(role, role)


def _states(acc: Any) -> Any:
    return acc.get_state_set()


def _has(states: Any, name: str) -> bool:
    return bool(states.contains(getattr(Atspi.StateType, name)))


def _extents(acc: Any) -> Optional[Tuple[int, int, int, int]]:
    component = acc.get_component_iface()
    if component is None:
        return None
    rect = component.get_extents(Atspi.CoordType.SCREEN)
    if rect.width <= 0 or rect.height <= 0:
        return None
    return (rect.x, rect.y, rect.width, rect.height)


def _text_of(acc: Any) -> Optional[str]:
    try:
        iface = acc.get_text_iface()
        if iface is None:
            return None
        count = Atspi.Text.get_character_count(iface)
        return Atspi.Text.get_text(iface, 0, min(count, MAX_VALUE + 1))
    except Exception:  # noqa: BLE001 - a value we cannot read is left out
        return None


# Roles whose value a snapshot reads; a secret-sounding name hides any of them.
# Browsers expose <input type=number> as a spin button and ARIA comboboxes as
# combo boxes, so a CVV or PIN field can have either role.
VALUE_ROLES = ("text", "entry", "password text", "combo box", "spin button")


def _is_secret(acc: Any, role: str, name: str) -> bool:
    if role == "password text":
        return True
    return role in VALUE_ROLES and bool(SECRET_NAME.search(name))


def _process_id(app: Any) -> Optional[int]:
    """The process an AT-SPI application runs in, or None."""
    try:
        pid = app.get_process_id()
    except Exception:  # noqa: BLE001 - a D-Bus failure means "unknown"
        return None
    return pid if isinstance(pid, int) and pid > 0 else None


def walk_showing(
    on_node: Callable[[Any, str, str, str, str, Optional[int]], bool],
    max_nodes: int = MAX_NODES,
) -> bool:
    """Visit showing accessibles depth first. `on_node` returns False to stop.

    `on_node` gets the node, its role and name, its application's name, its
    window's title and its application's process id (None when unknown).

    Returns True when the walk was cut short (node cap, or `on_node` stopped
    it), so callers know some accessibles were never seen."""
    desktop = Atspi.get_desktop(0)
    visited = 0
    truncated = False
    for a in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(a)
        if app is None:
            continue
        app_name = clip(app.get_name(), MAX_NAME)
        pid = _process_id(app)
        for w in range(app.get_child_count()):
            window = app.get_child_at_index(w)
            if window is None:
                continue
            try:
                if not _has(_states(window), "SHOWING"):
                    continue
                title = clip(window.get_name(), MAX_NAME)
            except Exception:  # noqa: BLE001 - a window closing mid-walk
                continue
            stack = [window]
            while stack:
                node = stack.pop()
                visited += 1
                if visited > max_nodes:
                    return True
                try:
                    states = _states(node)
                    if not _has(states, "SHOWING") or _has(states, "DEFUNCT"):
                        continue
                    role = role_name(node)
                    name = clip(node.get_name(), MAX_NAME)
                    if not on_node(node, role, name, app_name, title, pid):
                        return True
                    total = node.get_child_count()
                    if total > MAX_CHILDREN:
                        # The children past the cap are never visited.
                        truncated = True
                    count = min(total, MAX_CHILDREN)
                    children = [node.get_child_at_index(i) for i in range(count)]
                except Exception:  # noqa: BLE001 - nodes vanish while we walk
                    continue
                stack.extend(reversed([c for c in children if c is not None]))
    return truncated


TRUNCATED_MASK_REASON = (
    f"the accessibility tree has more than {MAX_MASK_NODES} nodes, "
    "so some secret fields may not be masked"
)


def secret_rects() -> Tuple[List[Tuple[int, int, int, int]], bool]:
    """Boxes of every showing secret field, plus True when the walk hit the
    node cap and some fields may have been missed."""
    rects: List[Tuple[int, int, int, int]] = []

    def visit(node: Any, role: str, name: str, _app: str, _title: str, _pid: Optional[int]) -> bool:
        if _is_secret(node, role, name):
            box = _extents(node)
            if box:
                rects.append(box)
        return True

    truncated = walk_showing(visit, MAX_MASK_NODES)
    return rects, truncated


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


class DeskServer:
    def __init__(self) -> None:
        self.d = xdisplay.Display()
        self.screen = self.d.screen()
        self.root = self.screen.root
        self.width = self.screen.width_in_pixels
        self.height = self.screen.height_in_pixels
        if not self.d.has_extension("XTEST"):
            raise RuntimeError("the X server has no XTEST extension")
        self.atspi_error = load_atspi()
        self.refs: Dict[str, Any] = {}
        # The app scope of the request being handled (BOFF-18156), else None.
        self.scope: Optional[frozenset] = None
        self.atom = self.d.intern_atom
        # An unmapped window that owns the clipboard and receives selections.
        self.win = self.root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        self.clipboard_text: Optional[str] = None
        self.selection_reply: Optional[Any] = None
        self._load_keymap()

    # -- keyboard ---------------------------------------------------------

    def _load_keymap(self) -> None:
        first = self.d.display.info.min_keycode
        count = self.d.display.info.max_keycode - first + 1
        mapping = self.d.get_keyboard_mapping(first, count)
        self.keysyms_per_code = len(mapping[0]) if mapping else 2
        self.keymap: Dict[int, Tuple[int, int]] = {}
        self.spare: List[int] = []
        for offset, syms in enumerate(mapping):
            code = first + offset
            if not any(syms):
                self.spare.append(code)
                continue
            for index, sym in enumerate(syms[:2]):
                if sym and sym not in self.keymap:
                    self.keymap[sym] = (code, index)
        self.shift_code = self.d.keysym_to_keycode(XK.string_to_keysym("Shift_L"))
        # Keep a couple of spare codes free for other tools.
        self.spare = self.spare[-16:]

    def _fake_key(self, code: int, down: bool) -> None:
        xtest.fake_input(self.d, X.KeyPress if down else X.KeyRelease, code)

    def _remap(self, keysyms: List[int]) -> Dict[int, int]:
        """Map keysyms that are not on the keyboard onto spare keycodes."""
        if not keysyms:
            return {}
        assigned = dict(zip(keysyms, self.spare))
        for keysym, code in assigned.items():
            self.d.change_keyboard_mapping(code, [(keysym,) * self.keysyms_per_code])
        self.d.sync()
        time.sleep(REMAP_SETTLE_S)
        return assigned

    def _unmap(self, assigned: Dict[int, int]) -> None:
        if not assigned:
            return
        self.d.sync()
        time.sleep(REMAP_SETTLE_S)
        for code in assigned.values():
            self.d.change_keyboard_mapping(code, [(0,) * self.keysyms_per_code])
        self.d.sync()

    def _segments(self, keysyms: List[int]) -> List[List[int]]:
        """Split keysyms so no segment needs more spare keycodes than exist."""
        segments: List[List[int]] = [[]]
        missing: set = set()
        for keysym in keysyms:
            if keysym not in self.keymap and keysym not in missing:
                if not self.spare:
                    raise not_found("the keyboard map has no spare keycode for this character")
                if len(missing) == len(self.spare):
                    segments.append([])
                    missing = set()
                missing.add(keysym)
            segments[-1].append(keysym)
        return segments

    def _tap(self, code: int, index: int, shift_held: bool) -> None:
        shift = index == 1 and not shift_held and self.shift_code
        if shift:
            self._fake_key(self.shift_code, True)
        self._fake_key(code, True)
        self._fake_key(code, False)
        if shift:
            self._fake_key(self.shift_code, False)

    def _code_of(self, keysym: int, remapped: Dict[int, int]) -> Tuple[int, int]:
        if keysym in self.keymap:
            return self.keymap[keysym]
        return remapped[keysym], 0

    # -- targets ----------------------------------------------------------

    def _in_screen(self, x: int, y: int) -> Tuple[int, int]:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise not_found(f"point {x},{y} is outside the {self.width}x{self.height} screen")
        return x, y

    def _ref_point(self, ref: str) -> Tuple[int, int]:
        acc = self.refs.get(ref)
        if acc is None:
            raise not_found(f"ref {ref} is unknown; take a snapshot first")
        try:
            states = _states(acc)
            if _has(states, "DEFUNCT") or not _has(states, "SHOWING"):
                raise not_found(f"ref {ref} is no longer on screen; take a new snapshot")
            box = _extents(acc)
        except OpError:
            raise
        except Exception:  # noqa: BLE001 - the element went away
            raise not_found(f"ref {ref} is no longer on screen; take a new snapshot") from None
        if box is None:
            raise not_found(f"ref {ref} has no position on screen")
        x, y, w, h = box
        cx = min(max(x + w // 2, 0), self.width - 1)
        cy = min(max(y + h // 2, 0), self.height - 1)
        if x + w <= 0 or y + h <= 0 or x >= self.width or y >= self.height:
            raise not_found(f"ref {ref} is outside the screen")
        return cx, cy

    def _client_windows(self) -> List[Any]:
        clients = self.root.get_full_property(self.atom("_NET_CLIENT_LIST"), Xatom.WINDOW)
        if clients is not None and len(clients.value):
            return [self.d.create_resource_object("window", wid) for wid in clients.value]
        found: List[Any] = []

        def visit(window: Any, depth: int) -> None:
            for child in window.query_tree().children:
                try:
                    attrs = child.get_attributes()
                except xerror.XError:
                    continue
                if attrs.map_state != X.IsViewable:
                    continue
                if child.get_wm_class():
                    found.append(child)
                elif depth < 2:
                    visit(child, depth + 1)

        visit(self.root, 0)
        return found

    def _title(self, window: Any) -> str:
        name = window.get_full_property(self.atom("_NET_WM_NAME"), self.atom("UTF8_STRING"))
        if name is not None:
            value = name.value
            return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        legacy = window.get_wm_name()
        return legacy.decode("latin-1") if isinstance(legacy, bytes) else (legacy or "")

    def _find_window(self, app: str, title: Optional[str]) -> Any:
        wanted = app.lower()
        for window in self._client_windows():
            try:
                wm_class = window.get_wm_class() or ()
                if wanted not in (c.lower() for c in wm_class):
                    continue
                if title is not None and title.lower() not in self._title(window).lower():
                    continue
                return window
            except xerror.XError:
                continue
        raise not_found(
            f"no window of {json.dumps(app)[:60]}"
            + (f" titled {json.dumps(title)[:60]}" if title else "")
        )

    def _window_point(self, window: Any) -> Tuple[int, int]:
        geometry = window.get_geometry()
        origin = window.translate_coords(self.root, 0, 0)
        x = -origin.x + geometry.width // 2
        y = -origin.y + geometry.height // 2
        return self._in_screen(min(max(x, 0), self.width - 1), min(max(y, 0), self.height - 1))

    def _focus(self, window: Any) -> None:
        supported = self.root.get_full_property(self.atom("_NET_SUPPORTED"), Xatom.ATOM)
        active = self.atom("_NET_ACTIVE_WINDOW")
        if supported is not None and active in supported.value:
            message = xevent.ClientMessage(
                window=window,
                client_type=active,
                data=(32, [2, X.CurrentTime, 0, 0, 0]),
            )
            self.root.send_event(
                message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask
            )
        else:
            window.configure(stack_mode=X.Above)
            window.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.d.sync()

    def _target_point(self, target: Dict[str, Any]) -> Tuple[int, int]:
        kind = target.get("by")
        if kind == "point":
            return self._in_screen(int(target["x"]), int(target["y"]))
        if kind == "ref":
            return self._ref_point(str(target["ref"]))
        if kind == "window":
            window = self._find_window(str(target["app"]), target.get("title"))
            if self.scope is not None:
                # Refused before the window is raised or focused.
                app = app_from_wm_class(window.get_wm_class())
                if not scope_allows(self.scope, app):
                    raise not_on_allow_list(app)
            self._focus(window)
            return self._window_point(window)
        raise not_found("target.by must be ref, point or window")

    # -- app scope (BOFF-18156) -------------------------------------------

    def _client_of(self, toplevel: Any) -> Any:
        """The client window a top-level window shows: itself when it has a
        WM_CLASS (a client or an override-redirect popup), else the one
        client inside a window manager frame, else None."""
        if toplevel.get_wm_class():
            return toplevel
        return self._client_in_frame(toplevel)

    def _pid_of(self, window: Any) -> Optional[int]:
        prop = window.get_full_property(self.atom("_NET_WM_PID"), Xatom.CARDINAL)
        if prop is None or not len(prop.value):
            return None
        pid = int(prop.value[0])
        return pid if pid > 0 else None

    def _layers(self) -> List[Layer]:
        """Every viewable top-level window, top first, with the app that
        owns it.

        The root's children in stacking order are what the X server shows
        and where it sends pointer input: window manager frames, clients
        without a frame, override-redirect popups, and InputOnly windows,
        which take pointer input but draw nothing. WM_CLASS and _NET_WM_PID
        are set by the client itself (README, "App allow list")."""
        children = self.root.query_tree().children
        if len(children) > MAX_ROOT_CHILDREN:
            raise refused(
                f"more than {MAX_ROOT_CHILDREN} top-level windows; the app allow list cannot be checked"
            )
        layers: List[Layer] = []
        for window in reversed(children):
            try:
                attrs = window.get_attributes()
                if attrs.map_state != X.IsViewable:
                    continue
                if len(layers) >= MAX_TOPLEVELS:
                    raise refused(
                        f"more than {MAX_TOPLEVELS} windows on screen; the app allow list cannot be checked"
                    )
                geometry = window.get_geometry()
                border = geometry.border_width
                client = self._client_of(window)
                app = app_from_wm_class(client.get_wm_class()) if client is not None else None
                pid = self._pid_of(client) if client is not None else None
            except xerror.XError:
                continue  # it went away while we looked
            layers.append(
                (
                    geometry.x,
                    geometry.y,
                    geometry.width + 2 * border,
                    geometry.height + 2 * border,
                    app,
                    pid,
                    attrs.win_class != X.InputOnly,
                )
            )
        return layers

    @contextmanager
    def _grabbed(self) -> Iterator[None]:
        """Hold the X server, so no other client can map, move or restack a
        window between a scope check and the input or image that follows."""
        if self.scope is None:
            yield
            return
        self.d.grab_server()
        try:
            yield
        finally:
            self.d.ungrab_server()
            self.d.sync()

    def _require_at(self, x: int, y: int, settle: bool = False) -> None:
        """With a scope, refuse unless an approved app's window is on top at
        (x, y): that window gets the click, the keys after it or the wheel.
        `settle` waits a moment for a window the window manager is raising;
        never settle while the server is grabbed, or the window manager
        cannot raise anything."""
        if self.scope is None:
            return
        deadline = time.monotonic() + (WINDOW_SETTLE_S if settle else 0.0)
        while True:
            layer = layer_at(self._layers(), x, y)
            app = layer[4] if layer is not None else None
            if scope_allows(self.scope, app):
                return
            if time.monotonic() >= deadline:
                raise not_on_allow_list(app)
            time.sleep(WINDOW_SETTLE_STEP_S)

    def _check_front(self, first: App) -> App:
        """With a scope, the app in front must be approved and, after the
        first check of an action, still the same app. Returns it."""
        if self.scope is None:
            return None
        app = self._front_app()
        if not scope_allows(self.scope, app):
            raise not_on_allow_list(app)
        if first is not None and app != first:
            raise refused(
                f"the app in front changed from '{describe_app(first)}' to "
                f"'{describe_app(app)}'; the action stopped"
            )
        return app

    # -- pointer ----------------------------------------------------------

    def _move(self, x: int, y: int) -> None:
        xtest.fake_input(self.d, X.MotionNotify, x=x, y=y)
        self.d.sync()

    def _button(self, button: int, times: int = 1) -> None:
        for _ in range(times):
            xtest.fake_input(self.d, X.ButtonPress, button)
            xtest.fake_input(self.d, X.ButtonRelease, button)
        self.d.sync()

    # -- operations -------------------------------------------------------

    def op_info(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "atspi": self.atspi_error is None,
            **({"atspiError": self.atspi_error} if self.atspi_error else {}),
        }

    def op_screenshot(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        depth = self.screen.root_depth
        formats = {f.depth: f.bits_per_pixel for f in self.d.display.info.pixmap_formats}
        visual = next(
            (v for d in self.screen.allowed_depths if d.depth == depth for v in d.visuals
             if v.visual_id == self.screen.root_visual),
            None,
        )
        if formats.get(depth) != 32 or visual is None or visual.red_mask != 0xFF0000:
            raise offline("only 24/32-bit TrueColor X screens are supported")
        # With a scope, the window layout and the pixels are read under one
        # server grab, so the black-out matches the image exactly.
        layers: List[Layer] = []
        with self._grabbed():
            if self.scope is not None:
                layers = self._layers()
            image = self.root.get_image(0, 0, self.width, self.height, X.ZPixmap, 0xFFFFFFFF)
        lsb_first = self.d.display.info.image_byte_order == X.LSBFirst
        rgb = pixels_to_rgb(image.data, self.width, self.height, lsb_first)
        reply: Dict[str, Any] = {"width": self.width, "height": self.height}
        if self.scope is not None:
            # Only approved apps' windows: everything else, the desktop
            # included, is black (BOFF-18156).
            rgb = compose_scoped(rgb, self.width, self.height, layers, self.scope)
            reply["scoped"] = True
        if Atspi is not None:
            try:
                rects, truncated = secret_rects()
                reply["masked"] = mask_rects(rgb, self.width, self.height, rects)
            except Exception as exc:  # noqa: BLE001 - never return an unmasked frame silently
                raise offline(f"secret fields could not be located: {str(exc)[:120]}") from None
            if truncated:
                # Fields past the cap were never checked: flag the frame so the
                # gateway runs its own PII pass instead of trusting the mask.
                reply["unmasked"] = TRUNCATED_MASK_REASON
        else:
            reply["unmasked"] = self.atspi_error or "AT-SPI is unavailable"
        reply["png"] = base64.b64encode(encode_png(self.width, self.height, bytes(rgb))).decode("ascii")
        return reply

    def op_snapshot(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        if Atspi is None:
            raise offline(f"snapshots need AT-SPI: {self.atspi_error}")
        refs: Dict[str, Any] = {}
        elements: List[Dict[str, Any]] = []
        windows: List[Dict[str, str]] = []
        texts: List[str] = []
        text_size = 0
        scope = self.scope
        # With a scope, only what an approved app shows on top (BOFF-18156).
        layers = self._layers() if scope is not None else []

        def in_scope(box: Optional[Tuple[int, int, int, int]], pid: Optional[int]) -> bool:
            return scope is None or (box is not None and element_in_scope(layers, scope, box, pid))

        def visit(node: Any, role: str, name: str, app: str, title: str, pid: Optional[int]) -> bool:
            nonlocal text_size
            if (
                role in WINDOW_ROLES
                and not any(w["title"] == title and w["app"] == app for w in windows)
                and (scope is None or in_scope(_extents(node), pid))
            ):
                windows.append({"app": app, "title": title})
            interactive = role in INTERACTIVE_ROLES
            readable = role in READABLE_ROLES and bool(name)
            if not interactive and not readable:
                return True
            box = _extents(node)
            if box is None or not in_scope(box, pid):
                return True
            if len(elements) >= MAX_ELEMENTS:
                return False
            ref = f"e{len(elements) + 1}"
            states = _states(node)
            element: Dict[str, Any] = {
                "ref": ref,
                "role": role,
                "name": name,
                "bounds": {"x": box[0], "y": box[1], "width": box[2], "height": box[3]},
                "app": app,
                "window": title,
            }
            if role in VALUE_ROLES:
                if _is_secret(node, role, name):
                    if _text_of(node):
                        element["value"] = "(hidden)"
                else:
                    value = _text_of(node)
                    if value:
                        element["value"] = clip(value, MAX_VALUE)
            if _has(states, "CHECKABLE") or role in ("check box", "radio button", "toggle button"):
                element["checked"] = _has(states, "CHECKED")
            if not _has(states, "ENABLED") or not _has(states, "SENSITIVE"):
                element["disabled"] = True
            if _has(states, "FOCUSED"):
                element["focused"] = True
            elements.append(element)
            refs[ref] = node
            if readable and text_size < MAX_TEXT:
                texts.append(name)
                text_size += len(name) + 1
            return True

        truncated = walk_showing(visit)
        self.refs = refs
        return {
            "snapshot": {
                "screen": {"width": self.width, "height": self.height},
                "windows": windows,
                "elements": elements,
                "truncated": truncated,
            },
            "text": "\n".join(texts)[:MAX_TEXT],
        }

    def _scoped_point(self, target: Dict[str, Any]) -> Tuple[int, int]:
        """The target's point, once an approved app is on top there (after a
        window target was raised). The caller checks again under the grab."""
        x, y = self._target_point(target)
        self._require_at(x, y, settle=target.get("by") == "window")
        return x, y

    def _layer_app(self, x: int, y: int) -> App:
        layer = layer_at(self._layers(), x, y)
        return layer[4] if layer is not None else None

    def op_click(self, req: Dict[str, Any]) -> Dict[str, Any]:
        x, y = self._scoped_point(req["target"])
        button = 3 if req.get("button") == "right" else 1
        count = 2 if req.get("count") == 2 else 1
        with self._grabbed():
            self._require_at(x, y)
            self._move(x, y)
            self._button(button, count)
        return {"x": x, "y": y}

    def _front_after_click(self, clicked: App) -> App:
        """The app in front once a click had time to move the focus to the
        clicked app (a window manager does that asynchronously), checked
        against the scope. Typing then holds to that app."""
        if self.scope is None:
            return None
        deadline = time.monotonic() + WINDOW_SETTLE_S
        while self._front_app() != clicked and time.monotonic() < deadline:
            time.sleep(WINDOW_SETTLE_STEP_S)
        return self._check_front(None)

    def op_type(self, req: Dict[str, Any]) -> Dict[str, Any]:
        text = str(req["text"])
        keysyms = [char_keysym(c) for c in text]
        if req.get("target"):
            x, y = self._scoped_point(req["target"])
            with self._grabbed():
                self._require_at(x, y)
                clicked = self._layer_app(x, y) if self.scope is not None else None
                self._move(x, y)
                self._button(1)
            # The click may move the focus: the keys go to the app in front
            # then, which must be approved and must not change while typing.
            front = self._front_after_click(clicked)
        else:
            front = self._check_front(None)
        typed = 0
        for segment in self._segments(keysyms):
            remapped = self._remap(list(dict.fromkeys(k for k in segment if k not in self.keymap)))
            try:
                for keysym in segment:
                    if typed and typed % FRONT_CHECK_EVERY == 0:
                        self._check_front(front)
                    code, index = self._code_of(keysym, remapped)
                    self._tap(code, index, shift_held=False)
                    self.d.sync()
                    typed += 1
            finally:
                self._unmap(remapped)
        return {"typed": len(text)}

    def op_key(self, req: Dict[str, Any]) -> Dict[str, Any]:
        shift_syms = {XK.string_to_keysym("Shift_L"), XK.string_to_keysym("Shift_R")}
        plans: List[Tuple[List[int], int]] = []
        for raw in req["keys"]:
            names = split_combo(str(raw))
            modifiers = [name_keysym(n) for n in names[:-1]]
            main_name = names[-1]
            has_shift = any(m in shift_syms for m in modifiers)
            # `Control+A` means Ctrl+a, as in Playwright: shift only when named.
            if modifiers and len(main_name) == 1 and not has_shift:
                main_name = main_name.lower()
            main = name_keysym(main_name)
            for m in modifiers:
                if m not in self.keymap:
                    raise not_found("a modifier key in the combination is not on this keyboard")
            plans.append((modifiers, main))
        front: App = None
        for modifiers, main in plans:
            front = self._check_front(front)
            codes = [self.keymap[m][0] for m in modifiers]
            shift_held = any(m in shift_syms for m in modifiers)
            remapped = self._remap([main] if main not in self.keymap else [])
            try:
                for code in codes:
                    self._fake_key(code, True)
                code, index = self._code_of(main, remapped)
                self._tap(code, index, shift_held)
            finally:
                for code in reversed(codes):
                    self._fake_key(code, False)
                self.d.sync()
                self._unmap(remapped)
        return {"pressed": len(plans)}

    def op_scroll(self, req: Dict[str, Any]) -> Dict[str, Any]:
        point = self._scoped_point(req["target"]) if req.get("target") else None
        dx, dy = int(req.get("dx", 0)), int(req.get("dy", 0))

        def steps(delta: int) -> int:
            if delta == 0:
                return 0
            return min(MAX_SCROLL_STEPS, max(1, round(abs(delta) / SCROLL_STEP_PIXELS)))

        with self._grabbed():
            if point is not None:
                self._require_at(*point)
                self._move(*point)
            elif self.scope is not None:
                # The wheel goes to the window under the pointer, wherever it is.
                pointer = self.root.query_pointer()
                self._require_at(pointer.root_x, pointer.root_y)
            if dy:
                self._button(5 if dy > 0 else 4, steps(dy))
            if dx:
                self._button(7 if dx > 0 else 6, steps(dx))
        return {"steps": steps(dx) + steps(dy)}

    def op_focus_window(self, req: Dict[str, Any]) -> Dict[str, Any]:
        window = self._find_window(str(req["app"]), req.get("title"))
        if self.scope is not None:
            app = app_from_wm_class(window.get_wm_class())
            if not scope_allows(self.scope, app):
                raise not_on_allow_list(app)
        self._focus(window)
        return {"title": clip(self._title(window), MAX_NAME)}

    def _active_window(self) -> Any:
        """The window in front: _NET_ACTIVE_WINDOW, else the input focus."""
        prop = self.root.get_full_property(self.atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW)
        if prop is not None and len(prop.value) and prop.value[0]:
            return self.d.create_resource_object("window", int(prop.value[0]))
        focus = self.d.get_input_focus().focus
        if isinstance(focus, int) or focus.id == self.root.id:
            return None  # X.NONE or X.PointerRoot: nothing has the focus
        return focus

    def _client_in_frame(self, frame: Any) -> Any:
        """The one client window inside a window manager frame, or None.

        A reparenting window manager without _NET_ACTIVE_WINDOW can leave the
        input focus on its frame, which has no WM_CLASS. The client is the
        descendant that carries WM_STATE (what XmuClientWindow looks for).
        The search is bounded, and finding none, more than one, or reaching
        the depth or window limit before the whole frame was searched gives
        None, so the desk meta refuses the action.
        """
        wm_state = self.atom("WM_STATE")
        queue: List[Tuple[Any, int]] = [(frame, 0)]
        found: List[Any] = []
        visited = 0
        while queue:
            if visited >= MAX_FRAME_WINDOWS:
                return None
            window, depth = queue.pop(0)
            visited += 1
            if window is not frame and window.get_full_property(wm_state, X.AnyPropertyType) is not None:
                found.append(window)
                continue
            children = window.query_tree().children
            if children and depth >= MAX_FRAME_DEPTH:
                return None  # windows below the depth limit could hold another client
            queue.extend((child, depth + 1) for child in children)
        return found[0] if len(found) == 1 else None

    def op_active_app(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        """The app in front, by WM_CLASS, for the desk meta's app allow list.

        The focus can sit on a child of a client window, so the WM_CLASS is
        looked up on the window and then on its ancestors. When the focus sits
        on a window manager frame instead, the client inside the frame is
        used. Only the class and instance names are returned, never the title.

        WM_CLASS is set by the client itself, so any X client on the display
        can claim any app name. The allow list keeps a Steward to the apps the
        person approved; it does not tell apart two programs that claim the
        same WM_CLASS (README, "App allow list").
        """
        return {"app": self._front_app()}

    def _front_app(self) -> App:
        """The app in front (see op_active_app), or None."""
        start = self._active_window()
        if start is None or start.id == self.root.id:
            return None
        try:
            wm_class = self._wm_class_up(start)
            if wm_class is None:
                client = self._client_in_frame(start)
                wm_class = client.get_wm_class() if client is not None else None
        except xerror.XError:
            return None  # a window went away
        return app_from_wm_class(wm_class)

    def _wm_class_up(self, window: Any) -> Any:
        """WM_CLASS of `window` or its nearest ancestor that has one, else None."""
        for _ in range(MAX_ANCESTORS):
            if window is None or window.id == self.root.id:
                return None
            wm_class = window.get_wm_class()
            if wm_class:
                return wm_class
            parent = window.query_tree().parent
            window = None if isinstance(parent, int) else parent
        return None

    # -- clipboard --------------------------------------------------------

    def op_clipboard_set(self, req: Dict[str, Any]) -> Dict[str, Any]:
        text = str(req["text"])
        if len(text.encode("utf-8")) > MAX_CLIPBOARD:
            raise not_found(f"clipboard text is larger than {MAX_CLIPBOARD} bytes")
        clipboard = self.atom("CLIPBOARD")
        self.win.set_selection_owner(clipboard, X.CurrentTime)
        self.d.sync()
        if self.d.get_selection_owner(clipboard) != self.win:
            raise offline("could not take the clipboard")
        self.clipboard_text = text
        return {"length": len(text)}

    def op_clipboard_get(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        clipboard = self.atom("CLIPBOARD")
        owner = self.d.get_selection_owner(clipboard)
        if owner == X.NONE:
            return {"text": ""}
        if owner == self.win and self.clipboard_text is not None:
            return {"text": self.clipboard_text}
        prop = self.atom("_DESK_X11_CLIPBOARD")
        for target in (self.atom("UTF8_STRING"), Xatom.STRING):
            self.selection_reply = None
            self.win.convert_selection(clipboard, target, prop, X.CurrentTime)
            self.d.flush()
            deadline = time.monotonic() + SELECTION_TIMEOUT_S
            while self.selection_reply is None and time.monotonic() < deadline:
                self.pump(timeout=max(0.0, deadline - time.monotonic()))
            reply = self.selection_reply
            if reply is None:
                raise offline("the clipboard owner did not answer")
            if reply.property == X.NONE:
                continue
            data = self.win.get_full_property(prop, X.AnyPropertyType, sizehint=MAX_CLIPBOARD)
            self.win.delete_property(prop)
            self.d.flush()
            if data is None:
                return {"text": ""}
            if data.property_type == self.atom("INCR"):
                raise not_found(f"the clipboard holds more than {MAX_CLIPBOARD} bytes")
            raw = data.value if isinstance(data.value, bytes) else bytes(data.value)
            encoding = "utf-8" if target != Xatom.STRING else "latin-1"
            return {"text": raw[:MAX_CLIPBOARD].decode(encoding, "replace")}
        return {"text": ""}

    def _serve_selection(self, ev: Any) -> None:
        prop = ev.property if ev.property != X.NONE else ev.target
        utf8 = self.atom("UTF8_STRING")
        targets = self.atom("TARGETS")
        text = self.clipboard_text
        answered = prop
        try:
            if text is None or ev.selection != self.atom("CLIPBOARD"):
                answered = X.NONE
            elif ev.target == targets:
                ev.requestor.change_property(
                    prop, Xatom.ATOM, 32, [targets, utf8, Xatom.STRING, self.atom("TEXT")]
                )
            elif ev.target in (utf8, self.atom("TEXT")):
                ev.requestor.change_property(prop, utf8, 8, text.encode("utf-8"))
            elif ev.target == Xatom.STRING:
                ev.requestor.change_property(prop, Xatom.STRING, 8, text.encode("latin-1", "replace"))
            else:
                answered = X.NONE
            notify = xevent.SelectionNotify(
                time=ev.time,
                requestor=ev.requestor,
                selection=ev.selection,
                target=ev.target,
                property=answered,
            )
            ev.requestor.send_event(notify)
            self.d.flush()
        except xerror.XError:
            pass  # the requestor went away

    def pump(self, timeout: float = 0.0) -> None:
        """Handle pending X events (clipboard traffic), waiting up to `timeout`."""
        if not self.d.pending_events() and timeout > 0:
            sel = selectors.DefaultSelector()
            sel.register(self.d.fileno(), selectors.EVENT_READ)
            sel.select(timeout)
            sel.close()
        while self.d.pending_events():
            ev = self.d.next_event()
            if ev.type == X.SelectionRequest:
                self._serve_selection(ev)
            elif ev.type == X.SelectionClear:
                if ev.window == self.win:
                    self.clipboard_text = None
            elif ev.type == X.SelectionNotify and ev.requestor == self.win:
                self.selection_reply = ev

    # -- dispatch ---------------------------------------------------------

    OPS = {
        "info": op_info,
        "screenshot": op_screenshot,
        "snapshot": op_snapshot,
        "click": op_click,
        "type": op_type,
        "key": op_key,
        "scroll": op_scroll,
        "focus_window": op_focus_window,
        "active_app": op_active_app,
        "clipboard_get": op_clipboard_get,
        "clipboard_set": op_clipboard_set,
    }

    def handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = self.OPS.get(str(req.get("op")))
        if op is None:
            raise offline(f"unknown operation {json.dumps(req.get('op'))[:40]}")
        self.scope = parse_scope(req["scope"]) if "scope" in req else None
        try:
            return op(self, req)
        except (KeyError, TypeError, ValueError) as exc:
            raise not_found(f"malformed request: {str(exc)[:120]}") from None
        finally:
            self.scope = None


def write_line(payload: Dict[str, Any]) -> None:
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    view = memoryview(data)
    while view:
        written = os.write(1, view)
        view = view[written:]


def fatal(message: str) -> None:
    write_line({"fatal": message})
    sys.exit(2)


def main() -> None:
    if XLIB_ERROR:
        fatal(XLIB_ERROR)
    display_name = os.environ.get("DISPLAY")
    if not display_name:
        fatal("no X display: DISPLAY is not set")
    try:
        server = DeskServer()
    except Exception as exc:  # noqa: BLE001 - every startup failure is fatal
        fatal(f"cannot open X display {display_name}: {str(exc)[:200]}")
        return
    write_line({"ready": True, **server.op_info({})})

    sel = selectors.DefaultSelector()
    sel.register(0, selectors.EVENT_READ, "stdin")
    sel.register(server.d.fileno(), selectors.EVENT_READ, "x")
    buffer = b""
    while True:
        server.pump()
        for key, _ in sel.select():
            if key.data == "x":
                continue  # handled by pump() on the next turn
            chunk = os.read(0, 1 << 16)
            if not chunk:
                return  # the agent went away
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    req = json.loads(line)
                    if not isinstance(req, dict):
                        raise ValueError("request is not an object")
                except ValueError:
                    write_line({"id": None, "ok": False, "code": "DESK_OFFLINE", "message": "malformed request line"})
                    continue
                rid = req.get("id")
                try:
                    reply = server.handle(req)
                    write_line({"id": rid, "ok": True, **reply})
                except OpError as exc:
                    write_line({"id": rid, "ok": False, "code": exc.code, "message": exc.message})
                except (xerror.ConnectionClosedError, BrokenPipeError, ConnectionError) as exc:
                    write_line({"id": rid, "ok": False, "code": "DESK_OFFLINE", "message": "the X connection closed"})
                    fatal(f"the X connection closed: {str(exc)[:120]}")
                except Exception as exc:  # noqa: BLE001 - keep serving after one bad request
                    write_line({"id": rid, "ok": False, "code": "DESK_OFFLINE", "message": str(exc)[:200]})


if __name__ == "__main__":
    main()
