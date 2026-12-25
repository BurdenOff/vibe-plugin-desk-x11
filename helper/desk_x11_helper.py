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
focus_window, active_app, clipboard_get, clipboard_set, and for desk contract
v3 (P2-05x): session, list_windows, close_app, window_state, get, highlight
and tree (a `snapshot` with options). Nothing else is accepted, and no
operation starts a process or touches a file: `open_app` is run by the
backend, which starts only a registered desktop entry (src/apps.ts).

Contract v3 operations refuse with DESK_UNAVAILABLE while the screen is
locked. A failed target lookup carries "detail": {"matches": 0}.

Own-machine safety (BOFF-16567, S-16567), on a second X connection of its
own (the controls thread, `Controls`), so it works while a request runs:
  indicator    {"state": {"stewardName", "since", "holderKind"?} | null}: an orange,
               click-through border around the screen and a label at the
               top, "Steward <name> is in control. Stop: Ctrl+Alt+Shift+K"
               ("<name> is in control" for holderKind "workflow", whose
               name is the whole label, "FluidGrids workflow Invoices");
               null takes it down
  viewing      {"state": {"since", "viewers": ["person"|"steward"|"workflow"]} | null}:
               draws a purple click-through "being viewed" border and banner
               (BOFF-19327, DR12); combines with `indicator` when both are
               active; null clears the viewing state without hiding an active
               control indicator
  watch_input  {"on": bool}: while on, the person's own mouse and keyboard
               input is reported as events (below)
and the kill hotkey Ctrl+Alt+Shift+K, held for as long as the helper runs.

Events, sent at any time without an id:
  {"event": "kill", "source": "hotkey"}    the person pressed the kill hotkey
  {"event": "input", "kind": "pointer" | "keyboard"}
                                           the person's own input while
                                           watch_input is on: XInput2 raw
                                           events, leaving out the XTEST
                                           devices that every injected event
                                           (this helper's own included)
                                           comes from; at most one per kind
                                           every 100 ms
  {"event": "notice", "message": "..."}    something the person should know,
                                           for example a kill hotkey that
                                           another program holds

Dependencies: python3-xlib (X protocol, XTEST) and, for snapshots, refs and
secret masking, the AT-SPI GObject bindings (python3-gi, gir1.2-atspi-2.0)
with a session D-Bus. Without AT-SPI the server still starts: point and
window targets work, and screenshots say that secret fields were not masked.
"""

from __future__ import annotations

import base64
import collections
from datetime import datetime, timezone
import json
import math
import os
import re
import selectors
import queue
import struct
import sys
import threading
import time
import zlib
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

try:
    from Xlib import X, XK, Xatom
    from Xlib import display as xdisplay
    from Xlib import error as xerror
    from Xlib.ext import shape, xinput, xtest
    try:
        from Xlib.ext import res as xres
    except ImportError:
        xres = None
    from Xlib.protocol import event as xevent

    # The errors that mean a window went away between listing it and reading
    # it (BadDrawable for GetGeometry). Any other error on a live window fails
    # the scoped operation closed instead of leaving the window out
    # (BOFF-18819).
    WINDOW_GONE: Tuple[type, ...] = (xerror.BadWindow, xerror.BadDrawable)
    XLIB_ERROR: Optional[str] = None
except ImportError as exc:  # pragma: no cover - reported to the caller
    WINDOW_GONE = ()
    xres = None
    XLIB_ERROR = (
        f"python3-xlib is not installed ({exc}). "
        "Install it with `sudo apt install python3-xlib` (Debian/Ubuntu), "
        "`sudo dnf install python3-xlib` (Fedora/RHEL), or "
        "`sudo pacman -S python-xlib` (Arch)"
    )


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
# The desk meta accepts app names of up to 256 characters.
MAX_SCOPE_APP = 256
# A window target is raised through the window manager, which takes a moment:
# how long to wait for it to be on top at its centre before refusing.
WINDOW_SETTLE_S = 0.5
WINDOW_SETTLE_STEP_S = 0.05
# Viewable top-level windows looked at to tell which app owns a point, and
# root children walked to find them (unmapped ones included).
MAX_TOPLEVELS = 512
MAX_ROOT_CHILDREN = 8192
# A shaped window (XShape) with more rectangles than this in its bounding or
# input region is refused under an app scope rather than read in part
# (BOFF-18819).
MAX_SHAPE_RECTS = 4096

# Desk contract v3 (P2-05x).
MAX_WINDOWS = 200
MAX_WINDOW_TITLE = 200
DEFAULT_TREE_NODES = 2000
MAX_TREE_DEPTH = 64
MAX_ATTRIBUTES = 32
MAX_ATTRIBUTE_NAME = 100
MAX_GET_TEXT = MAX_TEXT
HIGHLIGHT_DEFAULT_MS = 1000
HIGHLIGHT_MAX_MS = 3000
HIGHLIGHT_BORDER = 3
HIGHLIGHT_COLOUR = "orange red"
# window_state waits this long for the window manager to apply a state.
STATE_SETTLE_S = 1.0

# Own-machine safety (BOFF-16567, S-16567, BOFF-19327, BOFF-19528).
INDICATOR_BORDER = 4
INDICATOR_RGB = (255, 140, 0)
# Distinct from orange ("in control") and orange-red (`highlight`).
VIEWING_RGB = (124, 58, 237)
# Distinct vivid red for active recording (BOFF-19528).
RECORDING_RGB = (220, 38, 38)
RECORDING_BUTTON_RGB = (153, 27, 27)
VIEWER_LABELS = (
    ("person", "person"),
    ("steward", "Steward"),
    ("workflow", "workflow"),
)
INDICATOR_MAX_NAME = 60
# A FluidGrids label also holds the words "FluidGrids workflow ".
INDICATOR_MAX_LABEL = 80
# The indicator is raised above other windows this often.
INDICATOR_RAISE_S = 1.0
KILL_HOTKEY_LABEL = "Ctrl+Alt+Shift+K"
# A held hotkey repeats; one kill per this many seconds is enough.
KILL_REPEAT_S = 0.5
# At most one input event per kind in this many seconds.
INPUT_REPORT_S = 0.1
# How long a request waits for the controls thread.
CONTROLS_TIMEOUT_S = 5.0
# Native recorder and click picker limits (BOFF-19528).
FIND_MAX_DEFAULT = 10
FIND_MAX = 50
MAX_REFS = 2048
MAX_EXPECTED_FIELD = 1024
MAX_COORD = 32767
PICK_TIMEOUT_MAX_MS = 119_000
PICK_RELEASE_WAIT_S = 0.5
# Bounded release-only cleanup phase on cancel/Escape/Stop/timeout (M9).
PICK_CANCEL_DRAIN_S = 1.0
XC_CROSSHAIR = 34
DOUBLE_CLICK_S = 0.4
DOUBLE_CLICK_PX = 5
MAX_FOCUS_NODES = 2000
RECORD_QUEUE_MAX = 64
RECORD_EVENT_MAX_AGE_S = 0.15
RECORD_FIELD_FRESH_S = 1.5
MAX_PROP_WORDS = 256
MAX_SCAN_WINDOWS = 512
MAX_GRAB_CHECK_S = 0.05
MAX_REQUEST_BYTES = 1_048_576
SECRET_MASK_CHAR = "\u2022"
ATSPI_LOCK = threading.RLock()
ATSPI_RECORD_TIMEOUT_S = 0.05
LABEL_FONTS = (
    "-misc-fixed-bold-r-normal--13-*-*-*-*-*-iso8859-1",
    "-*-helvetica-bold-r-normal--14-*-*-*-*-*-iso8859-1",
    "fixed",
)
# XInput2 raw event types and the bytes after the generic event header:
# deviceid (CARD16), time (CARD32), detail (CARD32), sourceid (CARD16).
GENERIC_EVENT = 35  # X.GenericEvent; older python-xlib lacks the name
XI_RAW_KEY_PRESS = 13
XI_RAW_KEY_RELEASE = 14
XI_RAW_BUTTON_PRESS = 15
XI_RAW_BUTTON_RELEASE = 16
XI_RAW_MOTION = 17
# XI_HierarchyChanged: a device was added, removed, enabled, disabled or
# moved to another master.
XI_HIERARCHY_CHANGED = 11
RAW_EVENT_HEAD = struct.Struct("=HIIH")
# The raw event header with valuators_len and flags after it; XIKeyRepeat
# marks a key press the keyboard's autorepeat made.
RAW_EVENT_FLAGS = struct.Struct("=HIIHHI")
XI_KEY_REPEAT = 1 << 16
GET_WHATS = ("text", "value", "name", "state", "bounds", "attributes")
WINDOW_STATES = ("normal", "minimized", "maximized")
# Screen lockers that draw a window over the whole screen, by WM_CLASS.
LOCKER_CLASSES = frozenset(
    {
        "xscreensaver",
        "light-locker",
        "i3lock",
        "xsecurelock",
        "slock",
        "xlock",
        "xtrlock",
        "gnome-screensaver",
        "mate-screensaver",
        "cinnamon-screensaver",
        "xfce4-screensaver",
    }
)
# A ref for a top-level window (`w<window id>`), next to the AT-SPI refs.
WINDOW_REF = re.compile(r"w([1-9][0-9]{0,9})")
# How many handed-out window refs the helper remembers (oldest dropped first).
MAX_WINDOW_REFS = 1024

SECRET_NAME = re.compile(
    r"pass(word|phrase|code)|secret|token|api.?key|otp|one.?time|"
    r"card.?(number|no)|cvv|cvc|security.?code|pin\b",
    re.IGNORECASE,
)


class OpError(Exception):
    """A request that failed for a reason the caller can act on."""

    def __init__(self, code: str, message: str, detail: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def not_found(message: str, matches: Optional[int] = None) -> OpError:
    """TARGET_NOT_FOUND. `matches` (contract v3 section 4) is how many
    elements or windows the target resolved to when that is why it failed."""
    return OpError("TARGET_NOT_FOUND", message, None if matches is None else {"matches": matches})


def unavailable(message: str, reason: str) -> OpError:
    return OpError("DESK_UNAVAILABLE", message, {"reason": reason})


def unsupported(message: str) -> OpError:
    return OpError("UNSUPPORTED_ON_DESK", message)


def offline(message: str, detail: Optional[Dict[str, Any]] = None) -> OpError:
    return OpError("DESK_OFFLINE", message, detail)


def refused(message: str) -> OpError:
    return OpError("LOCAL_CONSENT_OFF", message)


def unexpected_window(message: str, detail: Optional[Dict[str, Any]] = None) -> OpError:
    return OpError("UNEXPECTED_WINDOW", message, detail)


def unreadable_window(exc: BaseException) -> OpError:
    return refused(
        f"a window on screen could not be read ({type(exc).__name__}); the app allow list cannot be checked"
    )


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
    name = app_identity(klass or instance)
    if not name:
        return None
    app: Dict[str, str] = {"name": name}
    if instance and instance != klass:
        app["instance"] = app_identity(instance)
    return app


def wm_class_matches(wanted: str, wm_class: Any) -> bool:
    """Does an `app` selector (list_windows, window targets, focus_window,
    close_app, window_state) name this WM_CLASS? The full class or instance,
    exactly as the window sets it, case-insensitive: never a clipped or
    trimmed label, so two classes that differ only in a prefix past the
    limit or in whitespace are never both selected. A blank selector names
    nothing."""
    if not wanted.strip():
        return False
    target = wanted.lower()
    return any(c.lower() == target for c in (wm_class or ()) if isinstance(c, str))


def app_identity(value: Optional[str]) -> str:
    """A WM_CLASS value as the allow list compares it.

    Only trimmed: the allow list and the desk meta's in-front check compare
    it, lower-cased, with approved names of up to MAX_SCOPE_APP characters,
    so it is neither clipped to MAX_NAME nor has its inner whitespace
    collapsed (two different classes must never compare equal). A longer
    value is cut to MAX_SCOPE_APP characters plus an ellipsis: one character
    over the limit, so it can never match an approved name (BOFF-18648)."""
    text = (value or "").strip()
    return text if len(text) <= MAX_SCOPE_APP else text[:MAX_SCOPE_APP] + "…"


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


Rect = Tuple[int, int, int, int]
# A window's XShape region on the root window, as rectangles (x, y, w, h),
# or None when the window is not shaped there and the whole box counts.
Region = Optional[Tuple[Rect, ...]]
# One top-level window as the scope sees it: its outer box on the root
# window, the app that owns it (None when it has none), that app's
# _NET_WM_PID (None when it sets none), whether it draws (InputOutput) or
# only takes input (InputOnly), and its XShape bounding and input regions
# (BOFF-18819). A shaped window draws only inside its bounding region and
# takes pointer input only inside both regions: elsewhere in its box the
# window below shows and gets the click.
Layer = Tuple[int, int, int, int, App, Optional[int], bool, Region, Region]


def drawn(layers: List[Layer]) -> List[Layer]:
    """The layers that draw pixels. InputOnly windows take pointer input
    but show nothing, so they count for input checks only."""
    return [layer for layer in layers if layer[6]]


def in_region(region: Region, x: int, y: int) -> bool:
    """Is (x, y) inside `region`? None is the whole box, so always."""
    if region is None:
        return True
    return any(rx <= x < rx + rw and ry <= y < ry + rh for rx, ry, rw, rh in region)


def layer_at(layers: List[Layer], x: int, y: int, pointer: bool = False) -> Optional[Layer]:
    """The top-most layer at (x, y). `layers` is top first.

    A layer counts where its bounding region is, so a shaped window's
    transparent area shows the layer below. With `pointer`, its input region
    must hold the point as well, as it must for the X server to send that
    window a click there (BOFF-18819)."""
    for layer in layers:
        lx, ly, lw, lh = layer[0], layer[1], layer[2], layer[3]
        if not (lx <= x < lx + lw and ly <= y < ly + lh):
            continue
        if not in_region(layer[7], x, y):
            continue
        if pointer and not in_region(layer[8], x, y):
            continue
        return layer
    return None


def shape_region(rects: Any, origin_x: int, origin_y: int, box: Rect) -> Region:
    """A window's XShape rectangles (relative to its origin, inside the
    border) on the root window, or None when they are exactly its box.

    Raises when there are more than MAX_SHAPE_RECTS: the scope must not be
    checked against part of a region."""
    if len(rects) > MAX_SHAPE_RECTS:
        raise refused(
            f"a window has more than {MAX_SHAPE_RECTS} shape rectangles; the app allow list cannot be checked"
        )
    region = tuple(
        (origin_x + int(r.x), origin_y + int(r.y), int(r.width), int(r.height))
        for r in rects
        if int(r.width) > 0 and int(r.height) > 0
    )
    if region == (box,):
        return None
    return region


class DoubtfulRegion(tuple):
    """An input region that is either exactly these rectangles or the whole
    box (BOFF-18819). Xorg and Xvfb report an unset input region of a
    bordered window as its box without the right and bottom borders, which is
    also what an input region set to exactly that rectangle reads as. Pointer
    checks take both readings and must allow both (pointer_apps)."""


def pointer_apps(layers: List[Layer], x: int, y: int) -> List[App]:
    """Every app whose window may get pointer input at (x, y), top first
    (BOFF-18819). Walking down the stack, a window whose doubtful input
    region may or may not hold the point is a possible recipient and the walk
    goes on; it stops at the first window that certainly gets the input. None
    stands for the desktop, when no window does."""
    apps: List[App] = []
    for layer in layers:
        lx, ly, lw, lh = layer[0], layer[1], layer[2], layer[3]
        if not (lx <= x < lx + lw and ly <= y < ly + lh) or not in_region(layer[7], x, y):
            continue
        region = layer[8]
        if isinstance(region, DoubtfulRegion):
            apps.append(layer[4])
            if in_region(region, x, y):
                return apps
            continue
        if in_region(region, x, y):
            apps.append(layer[4])
            return apps
    apps.append(None)
    return apps


def is_default_shape(rects: Any, border: int, width: int, height: int) -> bool:
    """Is this ShapeGetRectangles reply a window's default (unshaped) region?

    That is its box with the border, relative to the origin inside the
    border. Xorg and Xvfb report it as (-b, -b, w + b, h + b), without the
    right and bottom borders, so both forms count (BOFF-18819)."""
    if len(rects) != 1:
        return False
    r = rects[0]
    got = (int(r.x), int(r.y), int(r.width), int(r.height))
    return got in (
        (-border, -border, width + border, height + border),
        (-border, -border, width + 2 * border, height + 2 * border),
    )


def compose_scoped(
    rgb: bytes, width: int, height: int, layers: List[Layer], apps: frozenset
) -> bytearray:
    """A copy of the screen that shows only approved apps' windows.

    `layers` is top first. Painting bottom to top, an approved window copies
    its box from the screen and any other window blacks it out, so each
    pixel ends up as the top window there decided. The desktop behind every
    window stays black."""
    out = bytearray(len(rgb))
    for layer in reversed(drawn(layers)):
        x, y, w, h, app = layer[0], layer[1], layer[2], layer[3], layer[4]
        keep = scope_allows(apps, app)
        # An approved shaped window copies only its bounding region; outside
        # it the window below shows (BOFF-18819). A window that is not
        # approved blacks out its whole box, shape or not: where it gave up
        # part of its shape, the window below may not have redrawn yet, and
        # the screen there can still hold this window's old pixels.
        parts = layer[7] if keep and layer[7] is not None else ((x, y, w, h),)
        for px, py, pw, ph in parts:
            x0, y0 = max(0, x, px), max(0, y, py)
            x1, y1 = min(width, x + w, px + pw), min(height, y + h, py + ph)
            if x1 <= x0 or y1 <= y0:
                continue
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


def _control_holder(name: Any, holder_kind: Any = None) -> str:
    """Clean printable-ASCII holder phrase for the indicator banner."""
    raw = name.strip() if isinstance(name, str) else ""
    clean = "".join(c if 32 <= ord(c) < 127 else "?" for c in raw)
    if holder_kind == "workflow":
        return clean[:INDICATOR_MAX_LABEL] or "FluidGrids"
    return f"Steward {clean[:INDICATOR_MAX_NAME] or 'A Steward'}"


def indicator_text(name: Any, holder_kind: Any = None) -> str:
    """The label: printable ASCII only (the core font has no more), clipped."""
    return f"{_control_holder(name, holder_kind)} is in control. Stop: {KILL_HOTKEY_LABEL}"


def viewing_viewers(viewers: Any) -> List[str]:
    """Allowed live-view holder kinds as printable display labels, in stable order."""
    if not isinstance(viewers, list):
        return []
    present = {v for v in viewers if isinstance(v, str)}
    return [label for kind, label in VIEWER_LABELS if kind in present]


def utc_iso_now() -> str:
    """Current UTC timestamp in strict ISO-8601 form with milliseconds."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def has_unsafe_display_char(value: str) -> bool:
    """True when `value` has ASCII/C1 controls or Unicode bidi formatting chars."""
    for ch in value:
        code = ord(ch)
        if (
            code < 32
            or 127 <= code <= 159
            or code in (0x061C, 0x200E, 0x200F)
            or 0x202A <= code <= 0x202E
            or 0x2066 <= code <= 0x2069
        ):
            return True
    return False


def clean_display_str(value: Any, limit: int = MAX_WINDOW_TITLE) -> str:
    """Strip unsafe control and bidi formatting chars, collapse whitespace, clip."""
    if not isinstance(value, str):
        return ""
    filtered = "".join(
        " " if ch in ("\r", "\n", "\t") else ("" if has_unsafe_display_char(ch) else ch)
        for ch in value
    )
    collapsed = re.sub(r" +", " ", filtered).strip()
    return collapsed if len(collapsed) <= limit else collapsed[:limit]


def read_proc_comm(pid: Optional[int]) -> Optional[str]:
    """Read `/proc/<pid>/comm` on Linux, cleaned and bounded, or None."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as fh:
            name = clean_display_str(fh.read(), 64)
            return name or None
    except OSError:
        return None


def read_bounded_property(
    window: Any, atom: Any, prop_type: Any, max_words: int = MAX_PROP_WORDS
) -> Any:
    """Read an X property capped at `max_words * 4` bytes so a hostile client cannot
    stall a server grab with an oversized property (M13)."""
    if hasattr(window, "get_property"):
        return window.get_property(atom, prop_type, 0, max_words)
    return window.get_full_property(atom, prop_type)


def read_proc_exe_info(pid: Optional[int]) -> Optional[Tuple[str, str, int, int]]:
    """Read immutable kernel executable identity `(basename, path, st_dev, st_ino)`
    from `/proc/<pid>/exe`, or None when unreadable (M1)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    exe_link = f"/proc/{pid}/exe"
    try:
        target = os.readlink(exe_link)
        st = os.stat(exe_link)
        clean_path = target.split("\x00", 1)[0]
        base = os.path.basename(clean_path).removesuffix(" (deleted)")
        name = clean_display_str(base, 256)
        if not name:
            return None
        return (name, clean_path, int(st.st_dev), int(st.st_ino))
    except OSError:
        return None


def read_proc_exe_name(pid: Optional[int]) -> Optional[str]:
    """Read kernel-resolved executable basename from `/proc/<pid>/exe`, or None (M1)."""
    info = read_proc_exe_info(pid)
    return info[0] if info is not None else None


def read_proc_starttime(pid: Optional[int]) -> Optional[int]:
    """Read process start time (field 22 of `/proc/<pid>/stat`) to prevent PID reuse races (M1)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
        end = data.rfind(")")
        if end < 0:
            return None
        fields = data[end + 2 :].split()
        if len(fields) < 20:
            return None
        return int(fields[19])
    except (OSError, ValueError):
        return None


def verified_process_name(pid: Optional[int]) -> Optional[str]:
    """Return kernel-verified executable basename from `/proc/<pid>/exe` only.

    Never falls back to mutable `/proc/<pid>/comm` (spoofable via `prctl(PR_SET_NAME)`)
    and never uses fuzzy prefix matching (M1)."""
    return read_proc_exe_name(pid)


def parse_expected_window(value: Any) -> Dict[str, str]:
    """Parse an `expectedWindow` binding (`{app, processName, windowTitle?}`).

    Raises UNEXPECTED_WINDOW fail-closed on any malformed binding."""
    if not isinstance(value, dict):
        raise unexpected_window("expectedWindow must be an object")
    app = value.get("app")
    proc = value.get("processName")
    title = value.get("windowTitle")
    if (
        not isinstance(app, str)
        or not app.strip()
        or len(app) > MAX_EXPECTED_FIELD
        or has_unsafe_display_char(app)
        or "/" in app
        or "\\" in app
        or ".." in app
    ):
        raise unexpected_window("expectedWindow.app is malformed")
    if (
        not isinstance(proc, str)
        or not proc.strip()
        or len(proc) > MAX_EXPECTED_FIELD
        or has_unsafe_display_char(proc)
        or "/" in proc
        or "\\" in proc
        or ".." in proc
    ):
        raise unexpected_window("expectedWindow.processName is malformed")
    out: Dict[str, str] = {"app": app.strip(), "processName": proc.strip()}
    if title is not None:
        if (
            not isinstance(title, str)
            or not title.strip()
            or len(title) > MAX_EXPECTED_FIELD
            or has_unsafe_display_char(title)
        ):
            raise unexpected_window("expectedWindow.windowTitle is malformed")
        out["windowTitle"] = title.strip()
    return out


def window_matches_expected(
    expected: Dict[str, str],
    actual: Optional[Dict[str, Optional[str]]],
    disclose: bool = False,
) -> Optional[str]:
    """Compare live window identity against `expectedWindow`.

    Returns None when matched, else a fixed non-disclosing mismatch reason
    (unless `disclose=True`, preventing out-of-scope window metadata leaks, M2)."""
    if actual is None:
        return "no active window"
    expected_app = expected["app"].strip().lower()
    candidates = [
        str(actual[k]).strip().lower()
        for k in ("app", "instance", "className")
        if isinstance(actual.get(k), str) and str(actual.get(k)).strip()
    ]
    if expected_app not in candidates:
        if disclose:
            got_app = actual.get("app") or "none"
            return f"expected app '{expected['app']}', found '{got_app}'"
        return "expectedWindow app mismatch"
    actual_proc = actual.get("processName")
    if not isinstance(actual_proc, str) or not actual_proc.strip():
        return "expectedWindow process could not be verified"
    if actual_proc.strip().lower() != expected["processName"].strip().lower():
        if disclose:
            return f"expected process '{expected['processName']}', found '{actual_proc}'"
        return "expectedWindow process mismatch"
    expected_title = expected.get("windowTitle")
    if expected_title is not None:
        actual_title = actual.get("title")
        if not isinstance(actual_title, str) or actual_title.strip().lower() != expected_title.strip().lower():
            if disclose:
                return f"expected window title '{expected_title}', found '{actual_title or ''}'"
            return "expectedWindow title mismatch"
    return None


def _ascii_label(raw: Any, limit: int, fallback: str) -> str:
    text = raw.strip() if isinstance(raw, str) else ""
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    clean = "".join(c if 32 <= ord(c) < 127 else "?" for c in text)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:limit] or fallback


def recording_label(state: Optional[Dict[str, Any]]) -> str:
    """Printable ASCII recording banner label, without duplicating 'Stop'."""
    raw = state.get("label") if isinstance(state, dict) else None
    text = _ascii_label(raw, INDICATOR_MAX_LABEL, "FluidGrids recording")
    text = re.sub(r"(?:\s*-\s*Stop)+$", "", text, flags=re.IGNORECASE).strip()
    return text or "FluidGrids recording"


def overlay_text(
    control: Optional[Dict[str, Any]],
    viewing: Optional[Dict[str, Any]],
    recording: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Combined banner text for control, live-view and recording states, or None when idle."""
    control_mode = control.get("mode") if isinstance(control, dict) else None
    control_recording = control_mode == "recording"
    control_viewing = control_mode == "viewing"
    if control is None and viewing is None and recording is None:
        return None
    if recording is not None:
        rec = recording_label(recording)
        parts: List[str] = [rec]
        if control is not None and not control_recording and not control_viewing:
            holder = _control_holder(control.get("stewardName"), control.get("holderKind"))
            parts.append(f"{holder} is in control")
        if viewing is not None:
            labels = viewing_viewers(viewing.get("viewers"))
            parts.append(f"being viewed ({', '.join(labels)})" if labels else "being viewed")
        elif control_viewing:
            parts.append("being viewed")
        return f"{' - '.join(parts)} - Stop ({KILL_HOTKEY_LABEL})"
    if control_recording and control is not None:
        rec = _ascii_label(control.get("stewardName"), INDICATOR_MAX_LABEL, "FluidGrids recording")
        rec = re.sub(r"(?:\s*-\s*Stop)+$", "", rec, flags=re.IGNORECASE).strip() or "FluidGrids recording"
        if viewing is not None:
            labels = viewing_viewers(viewing.get("viewers"))
            viewed = f"being viewed ({', '.join(labels)})" if labels else "being viewed"
            return f"{rec} - {viewed} - Stop ({KILL_HOTKEY_LABEL})"
        return f"{rec} - Stop ({KILL_HOTKEY_LABEL})"
    if viewing is None:
        assert control is not None
        if control_viewing:
            return f"Screen is being viewed. Stop: {KILL_HOTKEY_LABEL}"
        return indicator_text(control.get("stewardName"), control.get("holderKind"))
    labels = viewing_viewers(viewing.get("viewers"))
    viewed = f"being viewed ({', '.join(labels)})" if labels else "being viewed"
    if control is None or control_viewing:
        return f"Screen is {viewed}. Stop: {KILL_HOTKEY_LABEL}"
    holder = _control_holder(control.get("stewardName"), control.get("holderKind"))
    return f"{holder} is in control - {viewed}. Stop: {KILL_HOTKEY_LABEL}"


X11_POINTER_BUTTONS: Dict[int, str] = {1: "left", 2: "middle", 3: "right"}


def x11_button_name(detail: int) -> Optional[str]:
    """Map an X11 button detail (1/2/3) to DeskPointerButton, ignoring wheel (4..7)."""
    return X11_POINTER_BUTTONS.get(detail)


class DoubleClickTracker:
    """Detect double-clicks (same button within DOUBLE_CLICK_S and DOUBLE_CLICK_PX)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.last: Optional[Tuple[str, int, int, float]] = None

    def record(self, button: str, x: int, y: int) -> int:
        now = self.clock()
        if self.last is not None:
            lb, lx, ly, lt = self.last
            if (
                lb == button
                and now - lt <= DOUBLE_CLICK_S
                and abs(x - lx) <= DOUBLE_CLICK_PX
                and abs(y - ly) <= DOUBLE_CLICK_PX
            ):
                self.last = None
                return 2
        self.last = (button, x, y, now)
        return 1

    def reset(self) -> None:
        self.last = None


# Special keysyms (from X11/keysymdef.h) translated to logical DeskProviderRecordInput key names.
_SPECIAL_KEYSYM_NAMES: Dict[int, str] = {
    0xFF0D: "Enter",
    0xFF8D: "Enter",
    0xFF1B: "Escape",
    0xFF09: "Tab",
    0xFE20: "Tab",
    0xFF08: "BackSpace",
    0xFFFF: "Delete",
    0xFF9F: "Delete",
    0xFF63: "Insert",
    0xFF50: "Home",
    0xFF57: "End",
    0xFF55: "PageUp",
    0xFF56: "PageDown",
    0xFF52: "ArrowUp",
    0xFF54: "ArrowDown",
    0xFF51: "ArrowLeft",
    0xFF53: "ArrowRight",
    0xFF67: "ContextMenu",
    0xFF61: "PrintScreen",
    0xFF13: "Pause",
    **{0xFFBE + i: f"F{i + 1}" for i in range(24)},
}
_MODIFIER_KEYSYMS = frozenset(range(0xFFE1, 0xFFEF)) | frozenset({0xFE03, 0xFF7F, 0xFF14})
_RECORD_MOD_ROWS: Tuple[Tuple[int, str], ...] = (
    (2, "ctrl"),
    (3, "alt"),
    (0, "shift"),
    (6, "meta"),
)


def keysym_to_char(sym: int) -> Optional[str]:
    """Translate a printable X11 keysym to a single Unicode character, or None."""
    if 0x20 <= sym <= 0x7E or 0xA0 <= sym <= 0xFF:
        ch = chr(sym)
    elif 0x01000000 <= sym <= 0x0110FFFF:
        code = sym & 0x00FFFFFF
        if code < 0x20 or code == 0x7F or 0xD800 <= code <= 0xDFFF:
            return None
        ch = chr(code)
    else:
        return None
    if has_unsafe_display_char(ch):
        return None
    return ch


class RecordKeyTracker:
    """Classify XInput2 raw key presses into logical `key` or `text` record events.

    Always filters out XTEST devices so injected input is never recorded."""

    def __init__(
        self,
        first_keycode: int,
        keysyms: Sequence[Sequence[int]],
        modifier_rows: Sequence[Sequence[int]],
    ) -> None:
        self.first_keycode = first_keycode
        self.keysyms = [tuple(row) for row in keysyms]
        self.mod_rows: Dict[str, frozenset] = {
            name: frozenset(c for c in modifier_rows[idx] if c) if idx < len(modifier_rows) else frozenset()
            for idx, name in _RECORD_MOD_ROWS
        }
        self.all_mod_codes = frozenset().union(*self.mod_rows.values())
        self.held: set = set()
        self.caps_lock = False
        self.altgr = False
        self.seeded_mods: set = set()

    def seed_mask(self, mask: int) -> None:
        """Seed initial modifier / Caps Lock / AltGr state from `query_pointer().mask` (M11)."""
        self.caps_lock = bool(mask & X.LockMask)
        self.altgr = bool(mask & getattr(X, "Mod5Mask", 1 << 7))
        self.seeded_mods = set()
        if mask & X.ShiftMask:
            self.seeded_mods.add("shift")
        if mask & X.ControlMask:
            self.seeded_mods.add("ctrl")
        if mask & X.Mod1Mask:
            self.seeded_mods.add("alt")
        if mask & X.Mod4Mask:
            self.seeded_mods.add("meta")

    def remap(
        self,
        first_keycode: int,
        keysyms: Sequence[Sequence[int]],
        modifier_rows: Sequence[Sequence[int]],
    ) -> "RecordKeyTracker":
        tracker = RecordKeyTracker(first_keycode, keysyms, modifier_rows)
        tracker.held = {(m, s, c) for m, s, c in self.held if c in tracker.all_mod_codes}
        tracker.caps_lock = self.caps_lock
        tracker.altgr = self.altgr
        tracker.seeded_mods = set(self.seeded_mods)
        return tracker

    def forget(self) -> None:
        self.held.clear()
        self.seeded_mods.clear()

    def _keysym_for(self, keycode: int, shifted: bool, altgr: bool = False) -> int:
        idx = keycode - self.first_keycode
        if idx < 0 or idx >= len(self.keysyms):
            return 0
        row = self.keysyms[idx]
        if not row:
            return 0
        base_col = 2 if (altgr and len(row) > 2) else 0
        if shifted and len(row) > base_col + 1 and row[base_col + 1]:
            return int(row[base_col + 1])
        if len(row) > base_col and row[base_col]:
            return int(row[base_col])
        if shifted and len(row) > 1 and row[1]:
            return int(row[1])
        return int(row[0])

    def feed(
        self,
        evtype: int,
        data: Any,
        xtest_devices: frozenset,
        mask: Optional[int] = None,
    ) -> Optional[Tuple[str, Any]]:
        """Process one raw key event; returns ('key', keys), ('text', char), or None."""
        if evtype not in (XI_RAW_KEY_PRESS, XI_RAW_KEY_RELEASE):
            return None
        if not isinstance(data, (bytes, bytearray)) or len(data) < RAW_EVENT_HEAD.size:
            return None
        master, _time, detail, source = RAW_EVENT_HEAD.unpack_from(bytes(data))
        if source in xtest_devices:
            return None
        if evtype == XI_RAW_KEY_RELEASE:
            self.held.discard((master, source, detail))
            for name, codes in self.mod_rows.items():
                if detail in codes:
                    self.seeded_mods.discard(name)
            return None
        if mask is not None:
            # Drop key presses when a non-primary XKB layout group is active (bits 13..14)
            # since core keysym columns 0..1 only describe group 0 (M6).
            if ((mask >> 13) & 0x3) != 0:
                return None
            self.caps_lock = bool(mask & X.LockMask)
            self.altgr = bool(mask & getattr(X, "Mod5Mask", 1 << 7))
        if detail in self.all_mod_codes:
            self.held.add((master, source, detail))
            return None
        held_codes = frozenset(code for on, _src, code in self.held if on == master)
        mods = [
            name
            for _idx, name in _RECORD_MOD_ROWS
            if (not self.mod_rows[name].isdisjoint(held_codes)) or (name in self.seeded_mods)
        ]
        if mask is not None:
            # Prefer live XKB/core modifier mask when available (M11).
            mask_mods: List[str] = []
            if mask & X.ShiftMask:
                mask_mods.append("shift")
            if mask & X.ControlMask:
                mask_mods.append("ctrl")
            if mask & X.Mod1Mask:
                mask_mods.append("alt")
            if mask & X.Mod4Mask:
                mask_mods.append("meta")
            mods = mask_mods
        shift = "shift" in mods
        non_shift = [m for m in mods if m != "shift"]
        base_sym = self._keysym_for(detail, False, False)
        if base_sym == 0xFFE5:  # Caps_Lock toggle
            self.caps_lock = not self.caps_lock
            return None
        if base_sym in _MODIFIER_KEYSYMS or base_sym == 0:
            return None
        if non_shift:
            special = _SPECIAL_KEYSYM_NAMES.get(base_sym)
            if special:
                key_name = special
            elif base_sym == 0x20:
                key_name = "Space"
            else:
                ch = keysym_to_char(base_sym)
                if ch is None:
                    return None
                key_name = ch.lower() if len(ch) == 1 else ch
            return ("key", mods + [key_name])
        sym = self._keysym_for(detail, shift, self.altgr)
        special = _SPECIAL_KEYSYM_NAMES.get(sym) or _SPECIAL_KEYSYM_NAMES.get(base_sym)
        if special:
            return ("key", (["shift"] if shift else []) + [special])
        ch = keysym_to_char(sym)
        if ch is not None:
            if self.caps_lock and ch.isalpha():
                ch = ch.swapcase() if shift else ch.upper()
            return ("text", ch)
        return None


# Only explicitly identified non-secret text editors are eligible for plaintext
# recording; terminals and generic containers always fail closed to "unknown" (H3).
PLAIN_TEXT_ROLES = frozenset(
    {
        "text",
        "entry",
        "spin button",
        "search box",
    }
)
AMBIGUOUS_CONTAINER_ROLES = frozenset({"terminal", "document web"})


def _acc_field_key(acc: Any, pid: Optional[int], role: str, name: str) -> Tuple[Any, ...]:
    """Stable identity key for an AT-SPI accessible so same-window focus changes
    between password and plain fields are detected (H1)."""
    indices: List[int] = []
    cur = acc
    for _ in range(8):
        if cur is None:
            break
        try:
            idx = cur.get_index_in_parent() if hasattr(cur, "get_index_in_parent") else -1
            indices.append(int(idx))
            cur = cur.get_parent() if hasattr(cur, "get_parent") else None
        except Exception:  # noqa: BLE001
            break
    return (pid, role, name[:128], tuple(indices))


def _attrs_mark_secret(attrs: Optional[Dict[str, Any]]) -> bool:
    """True when AT-SPI attributes indicate a password/secret input (H3)."""
    if not isinstance(attrs, dict):
        return False
    for key in ("text-input-type", "input-type"):
        val = attrs.get(key)
        if isinstance(val, str) and val.strip().lower() == "password":
            return True
    for key in ("is-password", "secret"):
        val = attrs.get(key)
        if isinstance(val, str) and val.strip().lower() == "true":
            return True
    return False


def match_raw_button_source(
    buf: List[Tuple[int, int, int]], logical_btn: int, ev_time: Optional[int]
) -> Optional[int]:
    """Match a core button event one-to-one with a staged XI2 raw event by mapped
    logical button and X11 server timestamp (exact match preferred, <=5ms fallback
    only when unambiguous), failing closed when timestamp is missing or ambiguous (M7)."""
    if ev_time is None:
        return None
    target_t = int(ev_time)

    def delta(t1: int, t2: int) -> int:
        d = (t1 - t2) & 0xFFFFFFFF
        return abs(d - 0x100000000 if d >= 0x80000000 else d)

    exact = [i for i, (rdet, rtime, _rsrc) in enumerate(buf) if rdet == logical_btn and rtime == target_t]
    candidates = exact
    if not candidates:
        candidates = [
            i for i, (rdet, rtime, _rsrc) in enumerate(buf) if rdet == logical_btn and delta(target_t, rtime) <= 5
        ]
    if not candidates:
        return None
    sources = {buf[i][2] for i in candidates}
    if len(sources) > 1:
        # Conflicting sources (e.g. XTEST + human device at same timestamp): fail closed.
        for idx in reversed(candidates):
            buf.pop(idx)
        return None
    # Consume strictly one matching entry (one-to-one pairing).
    return buf.pop(candidates[0])[2]


def _ancestor_secret_override(acc: Any) -> Optional[str]:
    """Check ancestors up to depth 8: password ancestor -> 'secret', terminal/missing/incomplete/error -> 'unknown' (H1, H3)."""
    if not hasattr(acc, "get_parent"):
        return "unknown"
    cur = acc
    for _ in range(8):
        try:
            cur = cur.get_parent()
        except Exception:  # noqa: BLE001 - fail closed on failed ancestry read
            return "unknown"
        if cur is None:
            return None
        try:
            r = role_name(cur)
        except Exception:  # noqa: BLE001 - fail closed on unreadable ancestor role
            return "unknown"
        if r == "password text":
            return "secret"
        if r in AMBIGUOUS_CONTAINER_ROLES:
            return "unknown"
        if r in ("application", "desktop frame"):
            return None
    # Exhausted depth without reaching top of tree: fail closed (H1).
    return "unknown"


def classify_accessible_secret(
    acc: Any,
    role: str,
    name: str,
    states: Any,
    attrs: Optional[Dict[str, Any]] = None,
    atspi_mod: Any = None,
    acc_pid: Optional[int] = None,
    expected_pid: Optional[int] = None,
) -> str:
    """Classify an AT-SPI accessible for DR10 password masking (`secret` | `plain` | `unknown`).

    Always fails closed:
    - returns `secret` for `ROLE_PASSWORD_TEXT` / `"password text"`, secret-labelled value
      fields, password attributes, or password ancestors;
    - never treats terminals or generic containers as plaintext (H3);
    - queries only supported `Atspi.StateType` enums (never passing raw strings to real
      PyGObject `StateSet.contains()`, avoiding TypeError);
    - returns `unknown` whenever attributes could not be read (`attrs is None`), when the
      focused accessible's PID does not match `expected_pid`, or when AT-SPI state cannot
      verify an active, showing, enabled, sensitive, editable plain text widget."""
    if acc is None or states is None:
        return "unknown"
    mod = atspi_mod if atspi_mod is not None else Atspi

    def has_state(state_name: str) -> bool:
        if mod is not None and hasattr(mod, "StateType"):
            enum_val = getattr(mod.StateType, state_name, None)
            if enum_val is None:
                return False
            return bool(states.contains(enum_val))
        return bool(states.contains(state_name))

    if has_state("DEFUNCT"):
        return "unknown"
    if role == "password text":
        return "secret"
    if mod is not None and hasattr(mod, "Role") and hasattr(mod.Role, "PASSWORD_TEXT"):
        try:
            if acc.get_role() == mod.Role.PASSWORD_TEXT:
                return "secret"
        except Exception:  # noqa: BLE001
            return "unknown"
    if _is_secret(acc, role, name):
        return "secret"
    ancestor_override = _ancestor_secret_override(acc)
    if ancestor_override == "secret":
        return "secret"
    if attrs is None:
        return "unknown"
    if _attrs_mark_secret(attrs):
        return "secret"
    if ancestor_override == "unknown" or role in AMBIGUOUS_CONTAINER_ROLES:
        return "unknown"
    if not has_state("SENSITIVE") or not has_state("ENABLED") or not has_state("SHOWING"):
        return "unknown"
    # Require a verified expected PID matching the accessible's owning PID before allowing "plain".
    if expected_pid is None or acc_pid != expected_pid:
        return "unknown"
    if role in PLAIN_TEXT_ROLES and has_state("EDITABLE"):
        return "plain"
    return "unknown"


def focused_field_identity_and_secret(
    expected_pid: Optional[int] = None, max_nodes: int = MAX_FOCUS_NODES
) -> Tuple[Optional[Tuple[Any, ...]], str]:
    """Query AT-SPI for the currently focused accessible, returning `(field_key, fieldSecret)`.

    Never raises; fails closed to `(None, "unknown")` on any ambiguity, truncation,
    multiple focused nodes, or error (H1, H3)."""
    if Atspi is None:
        return None, "unknown"
    if not ATSPI_LOCK.acquire(timeout=ATSPI_RECORD_TIMEOUT_S):
        return None, "unknown"
    try:
        found: List[Tuple[Tuple[Any, ...], str]] = []
        same_pid_has_secret = False
        same_pid_unreadable = False
        walk_errors: List[bool] = []

        def visit(node: Any, role: str, name: str, _app: str, _title: str, pid: Optional[int]) -> bool:
            nonlocal same_pid_has_secret, same_pid_unreadable
            if expected_pid is not None and pid is not None and pid != expected_pid:
                return True
            states = _states(node)
            is_node_secret = role == "password text" or _is_secret(node, role, name)
            if not is_node_secret and Atspi is not None and hasattr(Atspi, "Role") and hasattr(Atspi.Role, "PASSWORD_TEXT"):
                try:
                    if node.get_role() == Atspi.Role.PASSWORD_TEXT:
                        is_node_secret = True
                except Exception:  # noqa: BLE001
                    same_pid_unreadable = True
            node_attrs: Optional[Dict[str, Any]] = None
            try:
                raw_attrs = node.get_attributes()
                if isinstance(raw_attrs, dict):
                    node_attrs = raw_attrs
                else:
                    # Non-dict attribute reply is malformed: fail closed instead of normalizing to {} (H3).
                    node_attrs = None
                    same_pid_unreadable = True
            except Exception:  # noqa: BLE001
                node_attrs = None
                same_pid_unreadable = True
            if _attrs_mark_secret(node_attrs):
                is_node_secret = True
            if is_node_secret:
                same_pid_has_secret = True
            if _has(states, "FOCUSED"):
                result = classify_accessible_secret(
                    node,
                    role,
                    name,
                    states,
                    node_attrs,
                    acc_pid=pid,
                    expected_pid=expected_pid,
                )
                if result == "secret":
                    same_pid_has_secret = True
                found.append((_acc_field_key(node, pid, role, name), result))
                if result == "secret":
                    return False
                if len(found) > 1:
                    return False
            return True

        truncated = walk_showing(visit, max_nodes=max_nodes, errors=walk_errors)
        if not found:
            return None, "unknown"
        if any(cls == "secret" for _, cls in found):
            key = next(k for k, cls in found if cls == "secret")
            return key, "secret"
        if len(found) > 1 or truncated or walk_errors:
            return None, "unknown"
        key, cls = found[0]
        # If any showing password/secret widget or unreadable node exists in the same process,
        # fail closed so a programmatic focus bounce or incomplete scan cannot leak text (H1, H3).
        if cls == "plain" and (same_pid_has_secret or same_pid_unreadable):
            return key, "unknown"
        return key, cls
    except Exception:  # noqa: BLE001
        return None, "unknown"
    finally:
        ATSPI_LOCK.release()


def focused_field_secret(
    expected_pid: Optional[int] = None, max_nodes: int = MAX_FOCUS_NODES
) -> str:
    """Query AT-SPI for the currently focused accessible and classify `fieldSecret`."""
    return focused_field_identity_and_secret(expected_pid=expected_pid, max_nodes=max_nodes)[1]


def indicator_strips(width: int, height: int, border: int = INDICATOR_BORDER) -> List[Tuple[int, int, int, int]]:
    """The four border strips (x, y, w, h) around a screen."""
    return [
        (0, 0, width, border),
        (0, height - border, width, border),
        (0, 0, border, height),
        (width - border, 0, border, height),
    ]


def raw_input_kind(evtype: int, data: Any, xtest_devices: frozenset) -> Optional[str]:
    """The kind of the person's own input in an XInput2 raw event, or None.

    None for other event types, for a body too short to read, and for input
    from an XTEST device: XTEST is how a program injects input, so that is
    this helper's own clicks and keys, a live-view takeover, or another
    program, never the person."""
    if evtype == XI_RAW_KEY_PRESS:
        kind = "keyboard"
    elif evtype in (XI_RAW_BUTTON_PRESS, XI_RAW_MOTION):
        kind = "pointer"
    else:
        return None
    if not isinstance(data, (bytes, bytearray)) or len(data) < RAW_EVENT_HEAD.size:
        return None
    _device, _time, _detail, source = RAW_EVENT_HEAD.unpack_from(bytes(data))
    if source in xtest_devices:
        return None
    return kind


# The modifier map rows the kill hotkey needs held: Control, Mod1 (Alt) and
# Shift (X.ControlMapIndex, X.Mod1MapIndex, X.ShiftMapIndex).
KILL_MODIFIER_ROWS = (2, 3, 0)
# The rows that must not be held, as the passive grab matches only
# Ctrl+Alt+Shift with Lock and Mod2 (NumLock) optional: Mod3, Mod4 (Super) and
# Mod5 (X.Mod3MapIndex .. X.Mod5MapIndex).
KILL_FORBIDDEN_ROWS = (5, 6, 7)


class KillChord:
    """The kill hotkey seen in XInput2 raw key events (BOFF-18819).

    The passive grab of Ctrl+Alt+Shift+K on the root window is never
    activated while another client actively grabs the keyboard (an open
    menu, a game, a screen locker in a dialog): the X server sends the keys
    to the grabbing client only. From XInput 2.1 raw key events still reach
    every client that selected them, so the chord is tracked from those as
    well. Only the person's own keys count: input from an XTEST device (this
    helper's typing, a live-view takeover, another program) neither holds a
    modifier nor presses K."""

    def __init__(self, k_code: int, modifier_rows: Sequence[Sequence[int]]) -> None:
        self.k_code = k_code
        self.rows: Tuple[frozenset, ...] = tuple(
            frozenset(code for code in modifier_rows[row] if code) if row < len(modifier_rows) else frozenset()
            for row in KILL_MODIFIER_ROWS
        )
        required = frozenset().union(*self.rows)
        # Keys on Mod3..Mod5 (Super, AltGr, ...) that are not also one of the
        # three: holding one makes it another shortcut, as for the grab.
        self.forbidden: frozenset = frozenset(
            code
            for row in KILL_FORBIDDEN_ROWS
            if row < len(modifier_rows)
            for code in modifier_rows[row]
            if code and code not in required
        )
        self.modifiers = required | self.forbidden
        # Held modifier keys as (master device, source device, keycode). With
        # two keyboards on one master, releasing a key on one leaves it held
        # on the other; keys held on another master never count towards this
        # master's chord. Keys already down when the watch starts are not
        # counted: their device cannot be told, and an XTEST client may hold
        # them, so the chord needs a fresh press of each modifier.
        self.held: set = set()

    def remap(self, k_code: int, modifier_rows: Sequence[Sequence[int]]) -> "KillChord":
        """The chord for a new keyboard or modifier map, keeping the keys
        still held that are still modifiers. The helper's own typing remaps
        spare keycodes, and that must not drop a modifier the person holds
        while another client grabs the keyboard."""
        chord = KillChord(k_code, modifier_rows)
        chord.held = {(master, source, code) for master, source, code in self.held if code in chord.modifiers}
        return chord

    def forget(self) -> None:
        """Drop every held key after a device change (BOFF-18819): a keyboard
        unplugged or moved to another master sends no release for the keys it
        held, and a stale Super would block the chord. The person presses
        the modifiers again."""
        self.held.clear()

    def feed(self, evtype: int, data: Any, xtest_devices: frozenset) -> bool:
        """Take one raw key event; True when it completes the kill chord."""
        if evtype not in (XI_RAW_KEY_PRESS, XI_RAW_KEY_RELEASE):
            return False
        if not isinstance(data, (bytes, bytearray)) or len(data) < RAW_EVENT_HEAD.size:
            return False
        master, _time, detail, source = RAW_EVENT_HEAD.unpack_from(bytes(data))
        if source in xtest_devices:
            return False
        if evtype == XI_RAW_KEY_RELEASE:
            self.held.discard((master, source, detail))
            return False
        if detail in self.modifiers:
            self.held.add((master, source, detail))
            return False
        if not self.k_code or detail != self.k_code:
            return False
        # Holding the chord makes autorepeat presses of K: one kill per press.
        if len(data) >= RAW_EVENT_FLAGS.size and RAW_EVENT_FLAGS.unpack_from(bytes(data))[5] & XI_KEY_REPEAT:
            return False
        held = frozenset(code for on, _source, code in self.held if on == master)
        if not self.forbidden.isdisjoint(held):
            return False
        return all(row and not row.isdisjoint(held) for row in self.rows)


class Throttle:
    """At most one report per key every `every` seconds."""

    def __init__(self, every: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.every = every
        self.clock = clock
        self.last: Dict[str, float] = {}

    def due(self, key: str) -> bool:
        now = self.clock()
        last = self.last.get(key)
        if last is not None and now - last < self.every:
            return False
        self.last[key] = now
        return True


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


# System shortcuts (BOFF-18641): combinations the window manager or the
# desktop handles before the app in front sees them. With an app scope (a
# Steward on a person's own machine) a `key` action holding one is refused,
# because one press could open or switch to an app outside the allow list.
# The desk meta refuses the same list first (vibe-plugin-desk shortcuts.ts);
# this is the provider's own check.
# Keysym values from X11/keysymdef.h (Xlib.XK loads only when the helper
# starts, so the table cannot use it at import time).
_SUPER_SYMS = frozenset((0xFFEB, 0xFFEC, 0xFFED, 0xFFEE, 0xFFE7, 0xFFE8))  # Super, Hyper, Meta L/R
_CTRL_SYMS = frozenset((0xFFE3, 0xFFE4))  # Control_L, Control_R
_ALT_SYMS = frozenset((0xFFE9, 0xFFEA))  # Alt_L, Alt_R
_SHIFT_SYMS = frozenset((0xFFE1, 0xFFE2))  # Shift_L, Shift_R
_MODIFIER_SYMS = _SUPER_SYMS | _CTRL_SYMS | _ALT_SYMS | _SHIFT_SYMS
_ESCAPE_SYM = 0xFF1B
_SWITCH_SYMS = frozenset((0xFF09, 0xFE20, _ESCAPE_SYM, 0x60))  # Tab, ISO_Left_Tab, Escape, grave
_LAUNCHER_FKEY_SYMS = frozenset((0xFFBE, 0xFFBF, 0xFFC0))  # F1, F2, F3
_PRINT_SYMS = frozenset((0xFF61, 0xFF15))  # Print, Sys_Req
# XF86 keysyms: launcher, browser, mail, media and power keys.
_XF86_FIRST, _XF86_LAST = 0x1008FF00, 0x1008FFFF


def system_shortcut(modifiers: List[int], main: int) -> Optional[str]:
    """If the desktop handles this combination, a short reason; else None.

    `op_key` holds every key of `modifiers` down in order and then taps
    `main`, and a shortcut fires on the key-down that completes it, so each
    prefix counts: Control+Escape+a opens the menu before `a` is pressed."""
    keys = list(modifiers) + [main]
    for i in range(len(keys)):
        reason = _chord_reason(keys[:i], keys[i])
        if reason:
            return reason
    return None


# Mod3 and Mod4 in the X modifier mapping: where XKB puts Super and Hyper.
# A layout option can move them to another key (altwin:menu_win puts Menu
# in Mod4), so the keycodes count, not only the keysym names.
_SUPER_MOD_INDEXES = (5, 6)


def super_keycodes(modmap: Any) -> frozenset:
    """The keycodes that act as Super or Hyper in a get_modifier_mapping()."""
    codes = set()
    for index in _SUPER_MOD_INDEXES:
        if index < len(modmap):
            codes.update(c for c in modmap[index] if c)
    return frozenset(codes)


def _chord_reason(modifiers: List[int], main: int) -> Optional[str]:
    """The reason the desktop handles `main` pressed with `modifiers` held."""
    keys = list(modifiers) + [main]
    if _XF86_FIRST <= main <= _XF86_LAST:
        return "a launcher or system key"
    if main in _PRINT_SYMS:
        return "the screenshot key"
    if any(k in _SUPER_SYMS for k in keys):
        return "a Super key shortcut"
    ctrl = any(k in _CTRL_SYMS for k in keys)
    alt = any(k in _ALT_SYMS for k in keys)
    if ctrl and alt and main not in _MODIFIER_SYMS:
        return "a Ctrl+Alt shortcut"
    if alt and not ctrl and main in _SWITCH_SYMS:
        return "the window switcher"
    if ctrl and main == _ESCAPE_SYM:
        return "the start menu or task manager shortcut"
    if alt and not ctrl and main in _LAUNCHER_FKEY_SYMS:
        return "a launcher shortcut"
    return None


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
    errors: Optional[List[bool]] = None,
) -> bool:
    """Visit showing accessibles depth first. `on_node` returns False to stop.

    `on_node` gets the node, its role and name, its application's name, its
    window's title and its application's process id (None when unknown).

    Returns True when the walk was cut short (node cap, or `on_node` stopped
    it), so callers know some accessibles were never seen. When `errors` is
    provided, appends True whenever a node/subtree read fails so strict callers
    can fail closed (H3)."""
    desktop = Atspi.get_desktop(0)
    visited = 0
    truncated = False
    for a in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(a)
        if app is None:
            if errors is not None:
                errors.append(True)
            continue
        try:
            app_name = clip(app.get_name(), MAX_NAME)
            pid = _process_id(app)
            win_count = app.get_child_count()
        except Exception:  # noqa: BLE001
            if errors is not None:
                errors.append(True)
            continue
        for w in range(win_count):
            window = app.get_child_at_index(w)
            if window is None:
                if errors is not None:
                    errors.append(True)
                continue
            try:
                if not _has(_states(window), "SHOWING"):
                    continue
                title = clip(window.get_name(), MAX_NAME)
            except Exception:  # noqa: BLE001 - a window closing mid-walk
                if errors is not None:
                    errors.append(True)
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
                    if any(c is None for c in children) and errors is not None:
                        errors.append(True)
                except Exception:  # noqa: BLE001 - nodes vanish while we walk
                    if errors is not None:
                        errors.append(True)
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


def kill_keycode(first: int, keysyms: Sequence[Sequence[int]]) -> int:
    """The keycode of K in a keyboard map read from `first`: the lowest
    keycode with K at the lowest index, as XKeysymToKeycode picks it; 0 when
    no key has it."""
    k = XK.string_to_keysym("k")
    best: Optional[Tuple[int, int]] = None
    for offset, row in enumerate(keysyms):
        for index, sym in enumerate(row):
            if sym == k and (best is None or index < best[0]):
                best = (index, first + offset)
                break
    return best[1] if best is not None else 0


def input_devices_of(d: Any) -> Tuple[frozenset, frozenset]:
    """The XTEST devices (one per master) on `d`'s server, whose input is
    synthetic and never the person's, and every device id it has."""
    info = d.xinput_query_device(xinput.AllDevices)
    xtest = frozenset(
        dev.deviceid
        for dev in info.devices
        if "XTEST" in (dev.name.decode("utf-8", "replace") if isinstance(dev.name, bytes) else str(dev.name))
    )
    return xtest, frozenset(dev.deviceid for dev in info.devices)


# Wait before reading the maps again after a failed read.
KEYMAP_RETRY_S = 1.0

# What a keymap read hands back: the newest request it covers, K's keycode,
# the modifier map, the XTEST devices and every device id.
KeymapRead = Tuple[int, int, Sequence[Sequence[int]], frozenset, frozenset]


class KeymapReader(threading.Thread):
    """Reads the keyboard and modifier maps, and the XTEST devices, after a
    MappingNotify or an XInput hierarchy change on a
    connection and thread of its own (BOFF-18819). The replies wait while
    another connection holds the server, and the controls thread must keep
    reading the person's keys meanwhile, so it only asks for a read here and
    takes the result through `deliver` when it comes."""

    def __init__(self, deliver: Callable[["KeymapRead"], None]) -> None:
        super().__init__(name="desk-keymap", daemon=True)
        self.deliver = deliver
        self.wanted = threading.Event()
        # Requests are numbered; each read says the newest it covers.
        self.asked = 0
        self.d: Any = None
        self._table_lock = threading.Lock()
        self.tables: Dict[int, Tuple[int, Sequence[Sequence[int]]]] = {}

    def request(self) -> int:
        """Ask for a read; returns the number a read covering it carries.
        Called on the controls thread only."""
        self.asked += 1
        self.wanted.set()
        return self.asked

    def read(self) -> Tuple[int, Sequence[Sequence[int]], frozenset, frozenset]:
        if self.d is None:
            d = xdisplay.Display()
            # XI2 requests need the client's XI version announced first.
            opcode = d.query_extension("XInputExtension").major_opcode
            xinput.XIQueryVersion(display=d.display, opcode=opcode, major_version=2, minor_version=2)
            self.d = d
        info = self.d.display.info
        first = int(info.min_keycode)
        keysyms = self.d.get_keyboard_mapping(first, int(info.max_keycode) - first + 1)
        self._last_read_table = (first, keysyms)
        xtest, known = input_devices_of(self.d)
        maps = kill_keycode(first, keysyms), self.d.get_modifier_mapping(), xtest, known
        # This connection selects nothing, but X still sends it every
        # MappingNotify (the helper's own typing makes them); drop what came
        # in so the queue stays empty over a long session.
        while self.d.pending_events():
            self.d.next_event()
        return maps

    def take_table(self, ticket: int) -> Optional[Tuple[int, Sequence[Sequence[int]]]]:
        with self._table_lock:
            table = self.tables.get(ticket)
            for old in [t for t in self.tables if t <= ticket]:
                self.tables.pop(old, None)
            return table

    def run(self) -> None:
        while True:
            self.wanted.wait()
            # Changes that come while a read runs are covered by one more read.
            self.wanted.clear()
            ticket = self.asked
            try:
                self._last_read_table: Optional[Tuple[int, Sequence[Sequence[int]]]] = None
                code, rows, xtest, known = self.read()
                if self._last_read_table is not None:
                    with self._table_lock:
                        self.tables[ticket] = self._last_read_table
                        while len(self.tables) > 8:
                            self.tables.pop(next(iter(self.tables)))
                self.deliver((ticket, code, rows, xtest, known))
            except (xerror.ConnectionClosedError, BrokenPipeError, ConnectionError):
                return  # the X server went away; the main connection reports it
            except Exception as exc:  # noqa: BLE001 - the chord keeps the old maps
                emit("notice", message=f"the kill hotkey could not follow a keyboard change: {str(exc)[:160]}")
                # Read again shortly: until a read succeeds after a device
                # change, the controls thread ignores raw input.
                time.sleep(KEYMAP_RETRY_S)
                self.wanted.set()


class RecorderWorker(threading.Thread):
    """Offloads AT-SPI focus classification, lock checks, and record emission
    from the `Controls` thread so the kill hotkey and Stop button can never be
    blocked by slow D-Bus peers or root-tree scans (H4, M1). Enforces bounded
    queue, ingress-based event-age expiry, session-generation isolation (M2, M4),
    and secret redaction (H2, M2)."""

    def __init__(self, is_locked_fn: Callable[[], bool], current_focus_xid_fn: Callable[[], Optional[int]]) -> None:
        super().__init__(name="desk-recorder", daemon=True)
        self.items: "queue.Queue[Tuple[int, float, int, Dict[str, Any]]]" = queue.Queue(maxsize=RECORD_QUEUE_MAX)
        self._gen_lock = threading.Lock()
        self.generation = 0
        self.focus_seq = 0
        # Field-level sandwich observation: (focus_xid, pid, field_key, cls, observed_at) (H1).
        self.last_field: Optional[Tuple[int, int, Tuple[Any, ...], str, float]] = None
        self.is_locked_fn = is_locked_fn
        self.current_focus_xid_fn = current_focus_xid_fn

    def set_generation(self, generation: int) -> None:
        with self._gen_lock:
            self.generation = generation
            self.focus_seq += 1
        self.last_field = None
        # Drain stale queued items from previous generations immediately.
        self.drain()

    def bump_focus_seq(self) -> int:
        with self._gen_lock:
            self.focus_seq += 1
            return self.focus_seq

    def current_focus_seq(self) -> int:
        with self._gen_lock:
            return self.focus_seq

    def drain(self) -> None:
        while True:
            try:
                self.items.get_nowait()
            except queue.Empty:
                break

    def current_generation(self) -> int:
        with self._gen_lock:
            return self.generation

    def enqueue(self, generation: int, created_at: float, item: Dict[str, Any], seq: Optional[int] = None) -> None:
        with self._gen_lock:
            if generation <= 0 or generation != self.generation:
                return
            item_seq = self.focus_seq if seq is None else seq
        entry = (generation, created_at, item_seq, item)
        try:
            self.items.put_nowait(entry)
        except queue.Full:
            try:
                self.items.get_nowait()
            except queue.Empty:
                pass
            try:
                self.items.put_nowait(entry)
            except queue.Full:
                pass

    def _still_valid(self, gen: int, created_at: float) -> bool:
        return gen == self.current_generation() and (time.monotonic() - created_at) <= RECORD_EVENT_MAX_AGE_S

    def _verify_sandwich_plain(
        self,
        focus_xid: Optional[int],
        expected_pid: Optional[int],
        created_at: float,
        item_seq: int,
        field_key: Optional[Tuple[Any, ...]],
    ) -> bool:
        """Return True ONLY when the exact same verified plain accessible was already
        observed BEFORE `created_at`, is STILL focused now with unchanged focus_xid
        and focus_seq, and no newer event is queued behind it (H1)."""
        if focus_xid is None or expected_pid is None or field_key is None:
            return False
        if self.current_focus_xid_fn() != focus_xid:
            return False
        if self.current_focus_seq() != item_seq or not self.items.empty():
            return False
        prev = self.last_field
        if prev is None:
            return False
        prev_xid, prev_pid, prev_key, prev_cls, prev_at = prev
        if (
            prev_cls != "plain"
            or prev_xid != focus_xid
            or prev_pid != expected_pid
            or prev_key != field_key
        ):
            return False
        if prev_at > created_at or (created_at - prev_at) > RECORD_FIELD_FRESH_S:
            return False
        return True

    def run(self) -> None:
        while True:
            gen, created_at, item_seq, item = self.items.get()
            if not self._still_valid(gen, created_at):
                continue
            if self.is_locked_fn():
                # Invalidate any queued events and cached field on lock or active grab (H2).
                self.bump_focus_seq()
                self.last_field = None
                self.drain()
                continue
            kind = item.get("op")
            if kind == "probe_focus":
                # Proactively sample the newly focused accessible after a click/window/nav change (H1).
                expected_pid = item.get("expected_pid")
                focus_xid = item.get("focus_xid")
                if focus_xid is not None and expected_pid is not None:
                    cur_key, cur_cls = focused_field_identity_and_secret(expected_pid=expected_pid)
                    if (
                        cur_key is not None
                        and self.current_focus_xid_fn() == focus_xid
                        and self.current_focus_seq() == item_seq
                        and not self.is_locked_fn()
                    ):
                        self.last_field = (focus_xid, expected_pid, cur_key, cur_cls, time.monotonic())
                    else:
                        self.last_field = None
                else:
                    self.last_field = None
                continue
            if kind == "direct":
                payload = item["payload"]
                if self._still_valid(gen, created_at) and not self.is_locked_fn():
                    emit("record", generation=gen, input=payload)
                # Refresh focused-field observation after clicks/window switches without queuing
                # a separate probe item behind input events (H1, M9).
                if item.get("refresh_focus"):
                    self._refresh_field(item.get("focus_xid"), item.get("expected_pid"), item_seq)
            elif kind == "text":
                expected_pid = item.get("expected_pid")
                focus_xid = item.get("focus_xid")
                field_key, field_secret = focused_field_identity_and_secret(expected_pid=expected_pid)
                now = time.monotonic()
                if field_secret == "plain":
                    if not self._verify_sandwich_plain(focus_xid, expected_pid, created_at, item_seq, field_key):
                        field_secret = "unknown"
                    # Refresh pre-observation for subsequent keystrokes into this verified field.
                    if (
                        focus_xid is not None
                        and expected_pid is not None
                        and field_key is not None
                        and self.current_focus_xid_fn() == focus_xid
                        and self.current_focus_seq() == item_seq
                    ):
                        self.last_field = (focus_xid, expected_pid, field_key, "plain", now)
                    else:
                        self.last_field = None
                elif field_secret == "secret" and focus_xid is not None and expected_pid is not None and field_key is not None:
                    self.last_field = (focus_xid, expected_pid, field_key, "secret", now)
                else:
                    self.last_field = None
                if not self._still_valid(gen, created_at):
                    continue
                if self.is_locked_fn():
                    self.bump_focus_seq()
                    self.last_field = None
                    self.drain()
                    continue
                text_out = item["text"] if field_secret == "plain" else SECRET_MASK_CHAR
                emit(
                    "record",
                    generation=gen,
                    input={
                        "kind": "text",
                        "text": text_out,
                        "fieldSecret": field_secret,
                        "at": item["at"],
                    },
                )
            elif kind == "key":
                keys: List[str] = item["keys"]
                expected_pid = item.get("expected_pid")
                focus_xid = item.get("focus_xid")
                has_printable_tail = bool(keys) and len(keys[-1]) == 1
                if has_printable_tail:
                    field_key, field_secret = focused_field_identity_and_secret(expected_pid=expected_pid)
                    if field_secret != "plain" or not self._verify_sandwich_plain(
                        focus_xid, expected_pid, created_at, item_seq, field_key
                    ):
                        # Refresh observation for future shortcuts while keeping this one dropped (M9).
                        new_seq = self.bump_focus_seq()
                        self._refresh_field(focus_xid, expected_pid, new_seq)
                        continue
                if not self._still_valid(gen, created_at):
                    continue
                if self.is_locked_fn():
                    self.bump_focus_seq()
                    self.last_field = None
                    self.drain()
                    continue
                emit("record", generation=gen, input={"kind": "key", "keys": keys, "at": item["at"]})
                # A shortcut/navigation key may move focus; advance seq and refresh observation cleanly (M9).
                new_seq = self.bump_focus_seq()
                self._refresh_field(focus_xid, expected_pid, new_seq)

    def _refresh_field(self, focus_xid: Optional[int], expected_pid: Optional[int], expected_seq: int) -> None:
        if focus_xid is None or expected_pid is None:
            self.last_field = None
            return
        cur_key, cur_cls = focused_field_identity_and_secret(expected_pid=expected_pid)
        if (
            cur_key is not None
            and self.current_focus_xid_fn() == focus_xid
            and self.current_focus_seq() == expected_seq
            and not self.is_locked_fn()
        ):
            self.last_field = (focus_xid, expected_pid, cur_key, cur_cls, time.monotonic())
        else:
            self.last_field = None


class Controls(threading.Thread):
    """The indicator, the kill hotkey and the input watch (BOFF-16567,
    S-16567) on their own X connection and thread, so the hotkey and the
    person's input are seen while a request runs on the main connection.

    Requests reach the thread through a queue and a wake-up pipe and wait for
    it (`call`). The windows it creates are reported through `own`, so the
    main connection leaves them out of window layers, lock checks and app
    lookups, as it does the highlight outline."""

    def __init__(self, own: Callable[[int, bool], None]) -> None:
        super().__init__(name="desk-controls", daemon=True)
        self.own = own
        self.d = xdisplay.Display()
        self.screen = self.d.screen()
        self.root = self.screen.root
        self.width = self.screen.width_in_pixels
        self.height = self.screen.height_in_pixels
        self.commands: "queue.SimpleQueue[Tuple[Callable[[], Any], queue.SimpleQueue, threading.Event]]" = queue.SimpleQueue()
        self.wake_r, self.wake_w = os.pipe()
        self.windows: List[Any] = []
        self.label: Optional[Any] = None
        self.label_text = ""
        self.label_bg: Optional[int] = None
        self.label_has_stop = False
        self.control_state: Optional[Dict[str, Any]] = None
        self.viewing_state: Optional[Dict[str, Any]] = None
        self.recording_state: Optional[Dict[str, Any]] = None
        self.stop_button: Optional[Any] = None
        self.stop_button_gc: Optional[Any] = None
        self.stop_button_rect: Optional[Tuple[int, int, int, int]] = None
        self.font: Optional[Any] = None
        self.gc: Optional[Any] = None
        self.next_raise = 0.0
        self.watching = False
        self.recording = False
        self.record_gen = 0
        self._stop_lock = threading.Lock()
        self._pending_stop_cleanup = False
        self._retired_stop_ids: set = set()
        self._recent_raw_presses: List[Tuple[int, int, int]] = []
        self._pointer_mapping: List[int] = []
        try:
            self._pointer_mapping = [int(b) for b in self.d.get_pointer_mapping()]
        except Exception:  # noqa: BLE001
            self._pointer_mapping = []
        self.worker_d: Any = None
        self.recorder_worker = RecorderWorker(
            self._worker_locked_or_unknown, self._worker_focus_xid
        )
        self.recorder_worker.start()
        self.record_keys: Optional[RecordKeyTracker] = None
        self.last_record_window: Optional[Tuple[str, str, Optional[str]]] = None
        self.own_windows_check: Callable[[int], bool] = lambda _wid: False
        self.click_through_cb: Callable[[int, bool], None] = lambda _wid, _ct: None
        self.xi_opcode: Optional[int] = None
        self.xi_version: Tuple[int, int] = (0, 0)
        self.xtest_devices: frozenset = frozenset()
        # The kill hotkey from raw key events, seen also while another
        # client grabs the keyboard (BOFF-18819); None without XInput 2.1.
        self.chord: Optional[KillChord] = None
        # Reads changed keyboard and modifier maps off this thread.
        self.keymap: Optional["KeymapReader"] = None
        self.keymaps: "queue.SimpleQueue[KeymapRead]" = queue.SimpleQueue()
        # After an XInput hierarchy change, raw key events are not trusted
        # until a read covering it names the XTEST devices again: a new
        # master's XTEST device is not known before that. The number of that
        # request, or 0.
        self.devices_pending = 0
        # Every device id at the last read: during a pending read, input
        # from these is still classified as before.
        self.known_devices: frozenset = frozenset()
        self.throttle = Throttle(INPUT_REPORT_S)
        self.last_kill = 0.0
        self.kill_code = 0
        self.orange = self._colour(INDICATOR_RGB)
        self.purple = self._colour(VIEWING_RGB)
        self.red = self._colour(RECORDING_RGB)
        self.red_button = self._colour(RECORDING_BUTTON_RGB)
        self.atom_net_active_window = self.d.intern_atom("_NET_ACTIVE_WINDOW")
        self.atom_net_wm_name = self.d.intern_atom("_NET_WM_NAME")
        self.atom_utf8_string = self.d.intern_atom("UTF8_STRING")
        self.atom_net_wm_pid = self.d.intern_atom("_NET_WM_PID")
        self.atom_wm_state = self.d.intern_atom("WM_STATE")
        self.atom_screensaver_status = self.d.intern_atom("_SCREENSAVER_STATUS")
        self.atom_lock = self.d.intern_atom("LOCK")
        self.res_version: Tuple[int, ...] = self._query_res_version()

    # -- requests from the main thread -------------------------------------

    def call(self, fn: Callable[[], Any]) -> Any:
        """Run `fn` on the controls thread and return its result."""
        done: "queue.SimpleQueue[Tuple[bool, Any]]" = queue.SimpleQueue()
        cancelled = threading.Event()
        self.commands.put((fn, done, cancelled))
        os.write(self.wake_w, b"x")
        try:
            ok, value = done.get(timeout=CONTROLS_TIMEOUT_S)
        except queue.Empty:
            cancelled.set()
            raise offline(
                "the Steward indicator did not answer",
                {"reason": "controls_timeout"},
            ) from None
        if not ok:
            raise value
        return value

    def show(self, state: Optional[Dict[str, Any]]) -> None:
        self.call(lambda: self._set_control(state))

    def show_viewing(self, state: Optional[Dict[str, Any]]) -> None:
        self.call(lambda: self._set_viewing(state))

    def show_recording(self, state: Optional[Dict[str, Any]]) -> None:
        self.call(lambda: self._set_recording(state))

    def watch(self, on: bool) -> None:
        self.call(lambda: self._watch(on))

    def record_start(self, generation: int = 1) -> None:
        self.call(lambda: self._set_recording_input(True, generation))

    def record_stop(self, generation: Optional[int] = None) -> None:
        self.call(lambda: self._set_recording_input(False, generation))

    def cleanup(self) -> None:
        try:
            self.call(self._cleanup)
        except Exception:  # noqa: BLE001 - best-effort shutdown cleanup
            pass

    def _cleanup(self) -> None:
        if self.recording:
            try:
                self._set_recording_input(False, None)
            except Exception:  # noqa: BLE001
                self.recording = False
                self.record_gen = 0
                self.recorder_worker.set_generation(0)
        self.control_state = None
        self.viewing_state = None
        self.recording_state = None
        self._hide()

    # -- the thread ----------------------------------------------------------

    def run(self) -> None:
        # Grabbed here, not in __init__: a notice that the hotkey is taken
        # must not come before the main thread's ready line.
        try:
            self._grab_hotkey()
        except Exception as exc:  # noqa: BLE001 - the rest still works
            emit("notice", message=f"the kill hotkey could not be set up: {str(exc)[:160]}")
        try:
            self._watch_kill_chord()
        except Exception as exc:  # noqa: BLE001 - the passive grab still works
            emit(
                "notice",
                message=f"the kill hotkey is not seen while another program grabs the keyboard: {str(exc)[:160]}",
            )
        sel = selectors.DefaultSelector()
        sel.register(self.d.fileno(), selectors.EVENT_READ, "x")
        sel.register(self.wake_r, selectors.EVENT_READ, "wake")
        while True:
            try:
                self._events()
                timeout = 0.0 if self.d.pending_events() else None
                if self.windows:
                    now = time.monotonic()
                    if now >= self.next_raise:
                        self._raise()
                        self.next_raise = now + INDICATOR_RAISE_S
                    if timeout is None:
                        timeout = max(0.0, self.next_raise - time.monotonic())
                retry_at = getattr(self, "_stop_redraw_at", 0.0)
                if retry_at > 0.0:
                    rem = max(0.0, retry_at - time.monotonic())
                    timeout = rem if timeout is None else min(timeout, rem)
                for key, _ in sel.select(timeout):
                    if key.data == "wake":
                        os.read(self.wake_r, 4096)
                self._apply_keymaps()
                self._flush_pending_stop_cleanup()
                self._retry_stop_redraw()
                self._commands()
            except (xerror.ConnectionClosedError, BrokenPipeError, ConnectionError):
                return  # the X server went away; the main connection reports it
            except Exception as exc:  # noqa: BLE001 - keep the kill hotkey alive
                emit("notice", message=f"the Steward controls hit an error: {str(exc)[:160]}")

    def _commands(self) -> None:
        while True:
            try:
                fn, done, cancelled = self.commands.get_nowait()
            except queue.Empty:
                return
            if cancelled.is_set():
                continue
            try:
                done.put((True, fn()))
            except Exception as exc:  # noqa: BLE001 - handed back to the caller
                done.put((False, exc if isinstance(exc, OpError) else offline(str(exc)[:200])))

    def _map_controls_button(self, phys: int) -> int:
        mapping = getattr(self, "_pointer_mapping", None)
        if mapping and 1 <= phys <= len(mapping):
            return int(mapping[phys - 1])
        return phys

    def _verify_stop_click_source(self, ev: Any) -> bool:
        """Per-event source check for Stop button: primary button 1, no SendEvent,
        and one-to-one non-XTEST XI2 raw press match by mapped button and server timestamp (M6, M7)."""
        if getattr(ev, "send_event", False) or int(getattr(ev, "detail", 0)) != 1:
            return False
        if getattr(self, "xi_version", (0, 0)) < (2, 1):
            return True
        ev_time = getattr(ev, "time", None)
        buf = getattr(self, "_recent_raw_presses", [])
        src = match_raw_button_source(buf, 1, ev_time)
        if src is None:
            return False
        return src not in self.xtest_devices and src in self.known_devices

    def _events(self) -> None:
        # Bounded drain + priority pass: core kill hotkey, XI2 kill chord, stream-order
        # MappingNotify, and Stop button ALL run BEFORE any synchronous recording lookups (M5, M7, M8).
        batch: List[Any] = []
        while self.d.pending_events() and len(batch) < 256:
            batch.append(self.d.next_event())
        if not batch:
            if hasattr(self, "_retired_stop_ids"):
                self._retired_stop_ids.clear()
            return
        stop_button = getattr(self, "stop_button", None)
        raw_press_buf = getattr(self, "_recent_raw_presses", None)
        remaining: List[Tuple[Any, bool]] = []
        # Priority pass (zero blocking recording lookups; MappingNotify applied in stream order).
        for ev in batch:
            if ev.type == X.KeyPress and ev.detail == self.kill_code and self.kill_code:
                self._kill()
                continue
            if ev.type == X.MappingNotify:
                if hasattr(self.d, "get_pointer_mapping"):
                    try:
                        self._pointer_mapping = [int(b) for b in self.d.get_pointer_mapping()]
                    except Exception:  # noqa: BLE001
                        pass
                if raw_press_buf is not None:
                    raw_press_buf.clear()  # invalidate pre-remap raw candidates (M7)
                if self.keymap is not None:
                    self.keymap.request()
                continue
            if ev.type == GENERIC_EVENT and self.xi_opcode is not None and getattr(ev, "extension", None) == self.xi_opcode:
                evtype, data = getattr(ev, "evtype", -1), getattr(ev, "data", None)
                if evtype == XI_HIERARCHY_CHANGED:
                    if self.chord is not None:
                        self.chord.forget()
                    record_keys = getattr(self, "record_keys", None)
                    if record_keys is not None:
                        record_keys.forget()
                    if raw_press_buf is not None:
                        raw_press_buf.clear()
                    if self.keymap is not None:
                        self.devices_pending = self.keymap.request()
                    continue
                if evtype == XI_RAW_BUTTON_PRESS and raw_press_buf is not None and isinstance(data, (bytes, bytearray)) and len(data) >= RAW_EVENT_HEAD.size:
                    _m, rtime, rdet, rsrc = RAW_EVENT_HEAD.unpack_from(bytes(data))
                    if len(raw_press_buf) >= 64:
                        raw_press_buf.pop(0)
                    raw_press_buf.append((self._map_controls_button(int(rdet)), int(rtime), int(rsrc)))
                if self.devices_pending and not self._known_source(data):
                    remaining.append((ev, False))
                    continue
                # Process XI2 kill chord in the priority pass ahead of any recording work (M8).
                kill_triggered = self.chord is not None and self.chord.feed(evtype, data, self.xtest_devices)
                if kill_triggered:
                    self._kill()
                remaining.append((ev, kill_triggered))
                continue
            if ev.type == X.ButtonPress and (
                (stop_button is not None and ev.window.id == stop_button.id)
                or ev.window.id in getattr(self, "_retired_stop_ids", ())
            ):
                if self._verify_stop_click_source(ev):
                    self._stop_button_pressed()
                continue
            remaining.append((ev, False))
        # Ordinary pass: Expose, PropertyNotify, input watch, and recording.
        for idx_rem, (ev, kill_triggered) in enumerate(remaining):
            stop_button = getattr(self, "stop_button", None)
            recording = getattr(self, "recording", False)
            if ev.type == X.Expose and self.label is not None and ev.window.id == self.label.id:
                self._draw_label()
            elif ev.type == X.Expose and stop_button is not None and ev.window.id == stop_button.id:
                self._draw_stop_button()
            elif (
                recording
                and ev.type == X.PropertyNotify
                and getattr(ev, "atom", None) == getattr(self, "atom_net_active_window", None)
                and getattr(ev, "window", None) is not None
                and ev.window.id == self.root.id
            ):
                self._emit_active_window()
            elif ev.type == GENERIC_EVENT and self.xi_opcode is not None and getattr(ev, "extension", None) == self.xi_opcode:
                evtype, data = getattr(ev, "evtype", -1), getattr(ev, "data", None)
                if self.devices_pending and not self._known_source(data):
                    if self.watching and evtype in (XI_RAW_KEY_PRESS, XI_RAW_BUTTON_PRESS, XI_RAW_MOTION):
                        kind = "keyboard" if evtype == XI_RAW_KEY_PRESS else "pointer"
                        if self.throttle.due(kind):
                            emit("input", kind=kind)
                    continue
                if self.watching:
                    kind = raw_input_kind(evtype, data, self.xtest_devices)
                    if kind is not None and self.throttle.due(kind):
                        emit("input", kind=kind)
                if recording and not kill_triggered and not self.devices_pending:
                    # If subsequent raw pointer motion is already queued in this batch, skip
                    # recording stale query_pointer coordinates for this press (M7).
                    moved_after = evtype == XI_RAW_BUTTON_PRESS and any(
                        e2.type == GENERIC_EVENT
                        and getattr(e2, "extension", None) == self.xi_opcode
                        and getattr(e2, "evtype", -1) == XI_RAW_MOTION
                        for e2, _ in remaining[idx_rem + 1 :]
                    )
                    self._record_raw_event(evtype, data, moved_after=moved_after)
        if not self.d.pending_events() and hasattr(self, "_retired_stop_ids"):
            self._retired_stop_ids.clear()

    def _known_source(self, data: Any) -> bool:
        """Is a raw event's source a device known before the pending read?"""
        if not isinstance(data, (bytes, bytearray)) or len(data) < RAW_EVENT_HEAD.size:
            return False
        source = RAW_EVENT_HEAD.unpack_from(bytes(data))[3]
        return source in self.known_devices

    def _apply_keymaps(self) -> None:
        """Take the newest maps the keymap reader has read, if any."""
        latest: Optional[KeymapRead] = None
        while True:
            try:
                latest = self.keymaps.get_nowait()
            except queue.Empty:
                break
        if latest is None:
            return
        ticket, code, rows, xtest, known = latest
        self.xtest_devices = xtest
        self.known_devices = known
        if self.chord is not None:
            self.chord = self.chord.remap(code, rows)
        record_keys = getattr(self, "record_keys", None)
        table = (
            self.keymap.take_table(ticket)
            if self.keymap is not None and hasattr(self.keymap, "take_table")
            else None
        )
        if record_keys is not None and table is not None:
            self.record_keys = record_keys.remap(table[0], table[1], rows)
        if self.devices_pending and ticket >= self.devices_pending:
            self.devices_pending = 0
            # Keys held on known keyboards during the read stay held; any held
            # on a device now known to be an XTEST device are dropped.
            if self.chord is not None:
                self.chord.held = {key for key in self.chord.held if key[1] not in xtest}
            if getattr(self, "record_keys", None) is not None:
                self.record_keys.held = {key for key in self.record_keys.held if key[1] not in xtest}

    def _keymap_read(self, maps: KeymapRead) -> None:
        """From the keymap reader's thread: hand new maps to this one."""
        self.keymaps.put(maps)
        os.write(self.wake_w, b"k")

    def _kill(self, source: str = "hotkey", throttle: bool = True) -> None:
        now = time.monotonic()
        if not throttle or now - self.last_kill >= KILL_REPEAT_S:
            self.last_kill = now
            emit("kill", source=source)

    def _stop_button_pressed(self) -> None:
        """Thread-safe Stop handler: immediately invalidates capture and emits `kill`
        BEFORE any X11 or overlay work, then marshals UI teardown to the Controls thread (M5)."""
        with getattr(self, "_stop_lock", threading.Lock()):
            self.recording = False
            self.record_gen = 0
            worker = getattr(self, "recorder_worker", None)
            if worker is not None:
                worker.set_generation(0)
            self._pending_stop_cleanup = True
        self._kill("recording-stop", throttle=False)
        try:
            os.write(self.wake_w, b"s")
        except OSError:
            pass

    def _flush_pending_stop_cleanup(self) -> None:
        if not getattr(self, "_pending_stop_cleanup", False):
            return
        with getattr(self, "_stop_lock", threading.Lock()):
            if not self._pending_stop_cleanup:
                return
            self._pending_stop_cleanup = False
        try:
            self._set_recording_input(False, None)
        except Exception:  # noqa: BLE001
            pass
        self.recording_state = None
        if isinstance(self.control_state, dict) and self.control_state.get("mode") == "recording":
            self.control_state = None
        try:
            self._render()
            self._stop_redraw_retries = 0
            self._stop_redraw_at = 0.0
        except Exception:  # noqa: BLE001
            if self.viewing_state is None and self.control_state is None:
                self._stop_redraw_retries = 0
                self._stop_redraw_at = 0.0
                try:
                    self._hide()
                except Exception:  # noqa: BLE001
                    pass
            else:
                # Preserve surviving viewing/control warning and schedule bounded redraw retries.
                self._stop_redraw_retries = 1
                self._stop_redraw_at = time.monotonic() + 0.1

    def _retry_stop_redraw(self) -> None:
        retry_at = getattr(self, "_stop_redraw_at", 0.0)
        if retry_at <= 0.0 or time.monotonic() < retry_at:
            return
        self._stop_redraw_at = 0.0
        if self.recording_state is not None or (
            isinstance(self.control_state, dict) and self.control_state.get("mode") == "recording"
        ):
            self._stop_redraw_retries = 0
            return
        try:
            self._render()
            self._stop_redraw_retries = 0
        except Exception:  # noqa: BLE001
            retries = getattr(self, "_stop_redraw_retries", 0)
            if self.viewing_state is None and self.control_state is None:
                self._stop_redraw_retries = 0
                try:
                    self._hide()
                except Exception:  # noqa: BLE001
                    pass
            elif retries < 3:
                self._stop_redraw_retries = retries + 1
                self._stop_redraw_at = time.monotonic() + 0.1
            else:
                self._stop_redraw_retries = 0

    # -- the kill hotkey -----------------------------------------------------

    def _grab_hotkey(self) -> None:
        code = self.d.keysym_to_keycode(XK.string_to_keysym("k"))
        if not code:
            emit("notice", message="the kill hotkey has no key on this keyboard; stop with `vibe desk kill`")
            return
        base = X.ControlMask | X.Mod1Mask | X.ShiftMask
        catch = xerror.CatchError(xerror.BadAccess)
        # NumLock (Mod2) and CapsLock (Lock) must not stop the hotkey.
        for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
            self.root.grab_key(code, base | extra, False, X.GrabModeAsync, X.GrabModeAsync, onerror=catch)
        self.d.sync()
        if catch.get_error():
            emit(
                "notice",
                message=f"the kill hotkey {KILL_HOTKEY_LABEL} is taken by another program; stop with `vibe desk kill`",
            )
            return
        self.kill_code = code

    def _kill_chord(self) -> KillChord:
        code = self.d.keysym_to_keycode(XK.string_to_keysym("k"))
        return KillChord(code, self.d.get_modifier_mapping())

    def _record_key_tracker(self) -> RecordKeyTracker:
        info = self.d.display.info
        first = int(info.min_keycode)
        keysyms = self.d.get_keyboard_mapping(first, int(info.max_keycode) - first + 1)
        return RecordKeyTracker(first, keysyms, self.d.get_modifier_mapping())

    def _watch_kill_chord(self) -> None:
        """Select raw key events for the kill hotkey (BOFF-18819), so it is
        seen while another client actively grabs the keyboard, which the
        passive grab is not. Needs XInput 2.1; refused below that."""
        self._query_xi()
        if self.xi_version < (2, 1):
            raise RuntimeError(f"the X server's XInput is {self.xi_version[0]}.{self.xi_version[1]}, older than 2.1")
        self.xtest_devices = self._xtest_devices()
        self.chord = self._kill_chord()
        self._select_raw()
        self.keymap = KeymapReader(self._keymap_read)
        self.keymap.start()

    def _query_xi(self) -> None:
        """Find XInput and announce XI 2.2 once on this connection
        (python-xlib's own query asks for 2.0): from 2.1 the server sends raw
        events also while another client grabs the pointer or keyboard."""
        if self.xi_opcode is not None:
            return
        if not self.d.has_extension("XInputExtension"):
            raise offline("the X server has no XInput extension, so the person's input cannot be seen")
        opcode = self.d.query_extension("XInputExtension").major_opcode
        version = xinput.XIQueryVersion(display=self.d.display, opcode=opcode, major_version=2, minor_version=2)
        self.xi_version = (int(version.major_version), int(version.minor_version))
        self.xi_opcode = opcode

    def _select_raw(self, force_stop: bool = False) -> None:
        """Select the raw events the kill chord, input watch, Stop button, and recorder need (M4, M6)."""
        if self.xi_opcode is None:
            return
        mask = 0
        has_stop = bool(
            force_stop
            or getattr(self, "label_has_stop", False)
            or getattr(self, "stop_button", None) is not None
        )
        if self.chord is not None:
            mask |= xinput.RawKeyPressMask | xinput.RawKeyReleaseMask
        if self.watching:
            mask |= xinput.RawKeyPressMask | xinput.RawButtonPressMask | xinput.RawMotionMask
        if getattr(self, "recording", False):
            mask |= xinput.RawKeyPressMask | xinput.RawKeyReleaseMask | xinput.RawButtonPressMask | xinput.RawMotionMask
        if has_stop:
            mask |= xinput.RawButtonPressMask
        selections = [(xinput.AllMasterDevices, mask)]
        if self.chord is not None or getattr(self, "recording", False) or has_stop:
            selections.append((xinput.AllDevices, 1 << XI_HIERARCHY_CHANGED))
        self.root.xinput_select_events(selections)
        self.d.sync()

    # -- native recorder (BOFF-19528) ---------------------------------------

    def _query_res_version(self) -> Tuple[int, ...]:
        if xres is None or not self.d.has_extension("X-Resource"):
            return ()
        try:
            reply = self.d.res_query_version(1, 2)
            return (int(reply.server_major), int(reply.server_minor))
        except Exception:  # noqa: BLE001
            return ()

    def _controls_verified_pid(self, window: Any) -> Optional[int]:
        """Server-verified local PID via XRes 1.2 ONLY (never trusts _NET_WM_PID) (H2)."""
        if getattr(self, "res_version", ()) < (1, 2) or xres is None:
            return None
        try:
            reply = self.d.res_query_client_ids([(window.id, xres.LocalClientPIDMask)])
            for item in getattr(reply, "ids", ()):
                val = getattr(item, "value", ())
                if val and int(val[0]) > 0:
                    return int(val[0])
        except Exception:  # noqa: BLE001
            return None
        return None

    def _worker_display(self) -> Any:
        """Dedicated lazy X connection on RecorderWorker thread so Controls never scans root tree (M1)."""
        if self.worker_d is None:
            self.worker_d = xdisplay.Display()
        return self.worker_d

    def _worker_focus_xid(self) -> Optional[int]:
        try:
            wd = self._worker_display()
            root = wd.screen().root
            focus = wd.get_input_focus().focus
            if isinstance(focus, int) or focus.id == root.id:
                return None
            return int(focus.id)
        except Exception:  # noqa: BLE001
            return None

    def _worker_locked_or_unknown(self) -> bool:
        """Fail-closed lock and active-grab check on the worker's own X connection (H2, M13, L1).

        Detects XScreenSaver, fullscreen locker windows (including reparented WM frames),
        AND active keyboard grabs held by another client (such as `xtrlock`)."""
        try:
            wd = self._worker_display()
            screen = wd.screen()
            root = screen.root
            status_atom = wd.intern_atom("_SCREENSAVER_STATUS")
            lock_atom = wd.intern_atom("LOCK")
            status = read_bounded_property(root, status_atom, X.AnyPropertyType, 16)
            if status is not None and len(status.value) and int(status.value[0]) == lock_atom:
                return True
            # Probe for an active keyboard grab (e.g. xtrlock) without consuming keystrokes (H2, L1).
            grab_status = root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeSync, X.CurrentTime)
            if grab_status != X.GrabSuccess:
                return True
            try:
                wd.allow_events(X.ReplayKeyboard, X.CurrentTime)
            finally:
                wd.ungrab_keyboard(X.CurrentTime)
                wd.flush()
            children = root.query_tree().children
            if len(children) > MAX_SCAN_WINDOWS:
                return True
            deadline = time.monotonic() + MAX_GRAB_CHECK_S
            looked = 0
            for window in reversed(children):
                if time.monotonic() > deadline:
                    return True
                if self.own_windows_check(window.id):
                    continue
                try:
                    if window.get_attributes().map_state != X.IsViewable:
                        continue
                    looked += 1
                    if looked > MAX_TOPLEVELS:
                        return True
                    geometry = window.get_geometry()
                    covers = (
                        geometry.x <= 0
                        and geometry.y <= 0
                        and geometry.x + geometry.width >= screen.width_in_pixels
                        and geometry.y + geometry.height >= screen.height_in_pixels
                    )
                    if not covers:
                        continue
                    wm_class = window.get_wm_class()
                    if not wm_class:
                        for child in window.query_tree().children[:16]:
                            try:
                                wm_class = child.get_wm_class()
                                if wm_class:
                                    break
                            except xerror.XError:
                                continue
                    names = [c.lower() for c in (wm_class or ()) if isinstance(c, str) and c]
                    if any(n in LOCKER_CLASSES for n in names):
                        return True
                except WINDOW_GONE:
                    continue
                except xerror.XError:
                    return True
            return False
        except Exception:  # noqa: BLE001
            return True

    def _focused_xid_and_pid(self) -> Tuple[Optional[int], Optional[int]]:
        try:
            focus = self.d.get_input_focus().focus
            if isinstance(focus, int) or focus.id == self.root.id:
                return None, None
            return int(focus.id), self._controls_verified_pid(focus)
        except Exception:  # noqa: BLE001
            return None, None

    def _set_recording_input(self, on: bool, generation: Optional[int] = None) -> None:
        if on:
            self._query_xi()
            # XI 2.1+ is required so raw event sourceid is defined and reliable for XTEST filtering (M3).
            if self.xi_version < (2, 1):
                raise offline("the X server's XInput is older than 2.1, so local input cannot be safely recorded")
            gen = generation if isinstance(generation, int) and generation > 0 else self.record_gen + 1
            self.xtest_devices = self._xtest_devices()
            self.record_keys = self._record_key_tracker()
            try:
                self.record_keys.seed_mask(int(self.root.query_pointer().mask))
            except Exception:  # noqa: BLE001
                pass
            self.last_record_window = self._read_active_window_tuple()
            if self.keymap is None:
                self.keymap = KeymapReader(self._keymap_read)
                self.keymap.start()
            # Drain ALL pre-existing buffered events before enabling recording (M6).
            prev_recording = self.recording
            self.recording = False
            while self.d.pending_events():
                self._events()
            self.recording = True
            self.record_gen = gen
            self.recorder_worker.set_generation(gen)
            try:
                self._select_raw()
                self.root.change_attributes(event_mask=X.PropertyChangeMask)
                self.d.sync()
            except Exception:
                self.recording = prev_recording
                self.record_gen = 0
                self.recorder_worker.set_generation(0)
                raise
            # Proactively sample initial focused accessible so first plain keystroke can verify (H1).
            focus_xid, expected_pid = self._focused_xid_and_pid()
            seq = self.recorder_worker.current_focus_seq()
            self.recorder_worker.enqueue(
                gen,
                time.monotonic(),
                {"op": "probe_focus", "focus_xid": focus_xid, "expected_pid": expected_pid},
                seq=seq,
            )
            return
        # Stop recording (if a specific older generation is named and newer is active, ignore).
        if generation is not None and self.record_gen and generation < self.record_gen:
            return
        self.recording = False
        self.record_gen = 0
        self.recorder_worker.set_generation(0)
        self.record_keys = None
        self.last_record_window = None
        try:
            self._select_raw()
            self.root.change_attributes(event_mask=0)
            self.d.sync()
        except Exception:  # noqa: BLE001
            pass

    def _record_raw_event(self, evtype: int, data: Any, moved_after: bool = False) -> None:
        # Reject irrelevant event types BEFORE any X lookup (M1).
        if evtype not in (XI_RAW_BUTTON_PRESS, XI_RAW_KEY_PRESS, XI_RAW_KEY_RELEASE):
            return
        if not isinstance(data, (bytes, bytearray)) or len(data) < RAW_EVENT_HEAD.size:
            return
        _master, _time, detail, source = RAW_EVENT_HEAD.unpack_from(bytes(data))
        # Fail closed on XTEST devices AND any unknown device id (M3).
        if source in self.xtest_devices or source not in self.known_devices:
            return
        gen = self.record_gen
        if gen <= 0:
            return
        ingress_at = time.monotonic()
        if evtype == XI_RAW_BUTTON_PRESS:
            button = x11_button_name(detail)
            if button is None:
                return
            if moved_after:
                # Only after verifying non-XTEST source & valid button: invalidate focus_seq
                # and refresh focus without emitting stale query_pointer coordinates (M7).
                new_seq = self.recorder_worker.bump_focus_seq()
                focus_xid, expected_pid = self._focused_xid_and_pid()
                self.recorder_worker.enqueue(
                    gen,
                    ingress_at,
                    {"op": "probe_focus", "focus_xid": focus_xid, "expected_pid": expected_pid},
                    seq=new_seq,
                )
                return
            try:
                ptr = self.root.query_pointer()
                x = max(-MAX_COORD, min(MAX_COORD, int(ptr.root_x)))
                y = max(-MAX_COORD, min(MAX_COORD, int(ptr.root_y)))
            except xerror.XError:
                return
            btn_rect = getattr(self, "stop_button_rect", None)
            if btn_rect is not None:
                bx, by, bw, bh = btn_rect
                if bx <= x < bx + bw and by <= y < by + bh:
                    return
            # Clicks can move focus between fields: bump focus_seq and refresh in worker (H1, M9).
            new_seq = self.recorder_worker.bump_focus_seq()
            payload: Dict[str, Any] = {
                "kind": "pointer",
                "x": x,
                "y": y,
                "button": button,
                "count": 1,
                "at": utc_iso_now(),
            }
            focus_xid, expected_pid = self._focused_xid_and_pid()
            self.recorder_worker.enqueue(
                gen,
                ingress_at,
                {
                    "op": "direct",
                    "payload": payload,
                    "refresh_focus": True,
                    "focus_xid": focus_xid,
                    "expected_pid": expected_pid,
                },
                seq=new_seq,
            )
            return
        tracker = getattr(self, "record_keys", None)
        if tracker is None:
            return
        live_mask: Optional[int] = None
        if evtype == XI_RAW_KEY_PRESS:
            try:
                live_mask = int(self.root.query_pointer().mask)
            except Exception:  # noqa: BLE001
                live_mask = None
        result = tracker.feed(evtype, data, self.xtest_devices, mask=live_mask)
        if result is None:
            return
        kind, value = result
        focus_xid, expected_pid = self._focused_xid_and_pid()
        if kind == "key":
            keys = [clean_display_str(k, 32) for k in value[:8]]
            keys = [k for k in keys if k]
            if keys:
                # Pass current seq so printable chords pass sandwich check; worker bumps seq
                # and refreshes focus right after emitting without queuing a blocking probe (M9).
                cur_seq = self.recorder_worker.current_focus_seq()
                self.recorder_worker.enqueue(
                    gen,
                    ingress_at,
                    {
                        "op": "key",
                        "keys": keys,
                        "focus_xid": focus_xid,
                        "expected_pid": expected_pid,
                        "at": utc_iso_now(),
                    },
                    seq=cur_seq,
                )
        elif kind == "text" and isinstance(value, str) and value:
            cur_seq = self.recorder_worker.current_focus_seq()
            # Offload lock check, AT-SPI lookup & DR10 sandwich verification off Controls thread (H1, H2).
            self.recorder_worker.enqueue(
                gen,
                ingress_at,
                {
                    "op": "text",
                    "text": value,
                    "focus_xid": focus_xid,
                    "expected_pid": expected_pid,
                    "at": utc_iso_now(),
                },
                seq=cur_seq,
            )

    def _read_active_window_tuple(self) -> Optional[Tuple[str, str, Optional[str]]]:
        try:
            prop = self.root.get_full_property(self.atom_net_active_window, Xatom.WINDOW)
            if prop is None or not len(prop.value) or not prop.value[0]:
                return None
            window = self.d.create_resource_object("window", int(prop.value[0]))
            if window.id == self.root.id:
                return None
            wm_class = window.get_wm_class()
            app_info = app_from_wm_class(wm_class)
            if app_info is None:
                return None
            app = clean_display_str(app_info["name"], MAX_SCOPE_APP)
            if not app:
                return None
            name_prop = window.get_full_property(self.atom_net_wm_name, self.atom_utf8_string)
            if name_prop is not None:
                raw_title = name_prop.value
                title_str = raw_title.decode("utf-8", "replace") if isinstance(raw_title, bytes) else str(raw_title)
            else:
                legacy = window.get_wm_name()
                title_str = legacy.decode("latin-1") if isinstance(legacy, bytes) else (legacy or "")
            title = clean_display_str(title_str, MAX_WINDOW_TITLE)
            pid = self._controls_verified_pid(window)
            proc = read_proc_comm(pid)
            return (app, title, proc)
        except xerror.XError:
            return None

    def _emit_active_window(self) -> None:
        gen = self.record_gen
        if gen <= 0:
            return
        ingress_at = time.monotonic()
        current = self._read_active_window_tuple()
        if current is None or current == self.last_record_window:
            return
        self.last_record_window = current
        app, title, proc = current
        payload: Dict[str, Any] = {"kind": "window", "app": app, "at": utc_iso_now()}
        if title:
            payload["title"] = title
        if proc:
            payload["processName"] = proc
        new_seq = self.recorder_worker.bump_focus_seq()
        focus_xid, expected_pid = self._focused_xid_and_pid()
        self.recorder_worker.enqueue(
            gen,
            ingress_at,
            {
                "op": "direct",
                "payload": payload,
                "refresh_focus": True,
                "focus_xid": focus_xid,
                "expected_pid": expected_pid,
            },
            seq=new_seq,
        )

    # -- the indicator -------------------------------------------------------

    def _colour(self, rgb: Tuple[int, int, int]) -> int:
        try:
            r, g, b = rgb
            return self.screen.default_colormap.alloc_color(r * 257, g * 257, b * 257).pixel
        except Exception:  # noqa: BLE001 - a read-only colour map
            return self.screen.white_pixel

    def _overlay(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        bg: int,
        events: int = 0,
        click_through: bool = True,
        target_list: Optional[List[Any]] = None,
    ) -> Any:
        window = self.root.create_window(
            x, y, max(1, w), max(1, h), 0, self.screen.root_depth,
            X.InputOutput, X.CopyFromParent,
            background_pixel=bg, override_redirect=1, event_mask=events,
        )
        confirmed_click_through = False
        if click_through:
            has_shape = bool(hasattr(self.d, "has_extension") and self.d.has_extension("SHAPE"))
            try:
                from Xlib.ext import shape

                # Stock python-xlib 0.33 shape_rectangles() does NOT take `onerror`;
                # sync and read back the Input shape rectangles to verify click-through (M3).
                window.shape_rectangles(shape.SO.Set, shape.SK.Input, X.Unsorted, 0, 0, [])
                self.d.sync()
                rects = window.shape_get_rectangles(shape.SK.Input).rectangles
                confirmed_click_through = len(rects) == 0
            except Exception:  # noqa: BLE001
                confirmed_click_through = False
            if has_shape and not confirmed_click_through:
                try:
                    window.destroy()
                    self.d.flush()
                except xerror.XError:
                    pass
                raise offline("indicator click-through SHAPE region could not be verified")
        self.own(window.id, True)
        self.click_through_cb(window.id, confirmed_click_through)
        (target_list if target_list is not None else self.windows).append(window)
        return window

    def _load_font(self) -> Any:
        if self.font is None:
            for name in LABEL_FONTS:
                if self.d.list_fonts(name, 1):
                    self.font = self.d.open_font(name)
                    break
        return self.font

    def _set_control(self, state: Optional[Dict[str, Any]]) -> None:
        prev = self.control_state
        self.control_state = state
        try:
            self._render()
        except Exception:
            self.control_state = prev
            raise

    def _set_viewing(self, state: Optional[Dict[str, Any]]) -> None:
        prev = self.viewing_state
        self.viewing_state = state
        try:
            self._render()
        except Exception:
            self.viewing_state = prev
            raise

    def _set_recording(self, state: Optional[Dict[str, Any]]) -> None:
        prev = self.recording_state
        self.recording_state = state
        try:
            self._render()
        except Exception:
            self.recording_state = prev
            raise

    def _render(self) -> None:
        text = overlay_text(self.control_state, self.viewing_state, self.recording_state)
        if text is None:
            self._hide()
            return
        is_recording = self.recording_state is not None or (
            isinstance(self.control_state, dict) and self.control_state.get("mode") == "recording"
        )
        is_viewing = self.viewing_state is not None or (
            isinstance(self.control_state, dict) and self.control_state.get("mode") == "viewing"
        )
        if is_recording:
            bg = self.red
            fg = self.screen.black_pixel if bg == self.screen.white_pixel else self.screen.white_pixel
        elif is_viewing:
            bg = self.purple
            fg = self.screen.black_pixel if bg == self.screen.white_pixel else self.screen.white_pixel
        else:
            bg = self.orange
            fg = self.screen.black_pixel
        self._show(text, bg, fg, show_stop_button=is_recording)

    def _destroy_windows(self, windows: Sequence[Any]) -> None:
        for window in windows:
            self.own(window.id, False)
            try:
                window.destroy()
            except xerror.XError:
                pass
        try:
            # Round-trip sync so any in-flight ButtonPress on destroyed windows is already
            # in the client buffer before the caller clears retired Stop XIDs.
            self.d.sync()
        except xerror.XError:
            pass

    def _show(self, text: str, bg: int, fg: int, show_stop_button: bool = False) -> None:
        if (
            self.windows
            and text == self.label_text
            and bg == self.label_bg
            and show_stop_button == self.label_has_stop
        ):
            self._raise()
            return
        # Build, map, and verify replacement windows BEFORE destroying old ones so a failed
        # redraw can never drop an active recording banner (H4).
        new_windows: List[Any] = []
        new_label: Optional[Any] = None
        new_gc: Optional[Any] = None
        new_stop_button: Optional[Any] = None
        new_stop_gc: Optional[Any] = None
        new_stop_rect: Optional[Tuple[int, int, int, int]] = None
        try:
            for x, y, w, h in indicator_strips(self.width, self.height):
                self._overlay(x, y, w, h, bg, target_list=new_windows)
            font = self._load_font()
            if font is not None:
                extents = font.query_text_extents(text.encode("ascii"))
                text_w = extents.overall_width
                text_h = extents.font_ascent + extents.font_descent
            else:
                text_w, text_h = 7 * len(text), 13
            btn_w = 56 if show_stop_button else 0
            gap = 4 if show_stop_button else 0
            w = min(max(1, self.width - btn_w - gap), text_w + 24)
            h = text_h + 10
            total_w = w + gap + btn_w
            start_x = max(0, (self.width - total_w) // 2)
            new_label = self._overlay(
                start_x, INDICATOR_BORDER, w, h, bg, X.ExposureMask, target_list=new_windows
            )
            new_gc = new_label.create_gc(
                foreground=fg,
                background=bg,
                **({"font": font} if font is not None else {}),
            )
            if show_stop_button:
                # Install RawButtonPress selection BEFORE mapping Stop so clicks immediately work (M4).
                if self.xi_opcode is not None:
                    self._select_raw(force_stop=True)
                btn_x = start_x + w + gap
                btn_y = INDICATOR_BORDER
                new_stop_button = self._overlay(
                    btn_x,
                    btn_y,
                    btn_w,
                    h,
                    self.red_button,
                    X.ExposureMask | X.ButtonPressMask,
                    click_through=False,
                    target_list=new_windows,
                )
                new_stop_rect = (btn_x, btn_y, btn_w, h)
                new_stop_gc = new_stop_button.create_gc(
                    foreground=fg,
                    background=self.red_button,
                    **({"font": font} if font is not None else {}),
                )
            for window in new_windows:
                window.map()
                try:
                    window.configure(stack_mode=X.Above)
                except xerror.XError:
                    pass
            self.d.sync()
            # Verify every replacement window mapped and initial draw succeeded BEFORE swapping (M5).
            if any(w.get_attributes().map_state != X.IsViewable for w in new_windows):
                raise offline("indicator overlay window failed to map")
            if new_label is None or new_gc is None:
                raise offline("indicator banner failed to initialize")
            ascent = font.query().font_ascent if font is not None else 10
            draw_catch = xerror.CatchError()
            new_label.draw_text(new_gc, 12, 5 + ascent, text.encode("ascii"), onerror=draw_catch)
            if show_stop_button:
                if new_stop_button is None or new_stop_gc is None:
                    raise offline("recording Stop button failed to initialize")
                new_stop_button.draw_text(new_stop_gc, 12, 5 + ascent, b"Stop", onerror=draw_catch)
            self.d.sync()
            if draw_catch.get_error() is not None:
                raise offline("indicator banner failed to draw")
        except Exception:
            for gc_obj in (new_gc, new_stop_gc):
                if gc_obj is not None:
                    try:
                        gc_obj.free()
                    except xerror.XError:
                        pass
            self._destroy_windows(new_windows)
            raise
        old_windows = self.windows
        old_stop = self.stop_button
        if old_stop is not None and hasattr(self, "_retired_stop_ids"):
            # Recognize queued clicks on every retired Stop button until queue drains (M2).
            self._retired_stop_ids.add(old_stop.id)
        old_gc = self.gc
        old_stop_gc = self.stop_button_gc
        prev_has_stop = self.label_has_stop
        self.windows = new_windows
        self.label = new_label
        self.label_text = text
        self.label_bg = bg
        self.label_has_stop = show_stop_button
        self.gc = new_gc
        self.stop_button = new_stop_button
        self.stop_button_rect = new_stop_rect
        self.stop_button_gc = new_stop_gc
        if not show_stop_button and prev_has_stop:
            try:
                self._select_raw()
            except Exception:  # noqa: BLE001
                pass
        for gc_obj in (old_gc, old_stop_gc):
            if gc_obj is not None:
                try:
                    gc_obj.free()
                except xerror.XError:
                    pass
        if old_windows:
            self._destroy_windows(old_windows)

    def _draw_label(self) -> None:
        if self.label is None or self.gc is None:
            return
        font = self.font
        ascent = font.query().font_ascent if font is not None else 10
        try:
            self.label.draw_text(self.gc, 12, 5 + ascent, self.label_text.encode("ascii"))
            self.d.flush()
        except xerror.XError:
            pass

    def _draw_stop_button(self) -> None:
        if self.stop_button is None or self.stop_button_gc is None:
            return
        font = self.font
        ascent = font.query().font_ascent if font is not None else 10
        try:
            self.stop_button.draw_text(self.stop_button_gc, 12, 5 + ascent, b"Stop")
            self.d.flush()
        except xerror.XError:
            pass

    def _raise(self) -> None:
        for window in self.windows:
            try:
                window.configure(stack_mode=X.Above)
            except xerror.XError:
                pass
        self.d.flush()

    def _hide(self) -> None:
        for window in self.windows:
            self.own(window.id, False)
            self.click_through_cb(window.id, False)
            try:
                window.destroy()
            except xerror.XError:
                pass
        prev_has_stop = getattr(self, "label_has_stop", False)
        self.windows = []
        self.label = None
        self.label_text = ""
        self.label_bg = None
        self.label_has_stop = False
        self.stop_button = None
        self.stop_button_rect = None
        if prev_has_stop:
            try:
                self._select_raw()
            except Exception:  # noqa: BLE001
                pass
        if self.gc is not None:
            try:
                self.gc.free()
            except xerror.XError:
                pass
            self.gc = None
        if self.stop_button_gc is not None:
            try:
                self.stop_button_gc.free()
            except xerror.XError:
                pass
            self.stop_button_gc = None
        self.d.flush()

    # -- the input watch -----------------------------------------------------

    def _xtest_devices(self) -> frozenset:
        xtest, known = input_devices_of(self.d)
        self.known_devices = known
        return xtest

    def _watch(self, on: bool) -> None:
        if on == self.watching:
            return
        if on:
            # The person's input during a grab (an open menu, a drag) must
            # not escape the watch: raw events need XI 2.1 for that.
            self._query_xi()
            if self.xi_version < (2, 0):
                raise offline("the X server's XInput is older than 2.0, so the person's input cannot be seen")
            if self.xi_version < (2, 1):
                emit(
                    "notice",
                    message="the X server's XInput is 2.0: the person's input while a menu or drag holds a grab is not seen",
                )
            self.xtest_devices = self._xtest_devices()
            # Events already queued came before the watch: hand them to the
            # kill chord now, with the watch still off, so none of them is
            # reported as input of the new watch.
            self._events()
        self.watching = on
        try:
            self._select_raw()
        except Exception:
            self.watching = not on
            raise


class DeskServer:
    def __init__(self) -> None:
        self.d = xdisplay.Display()
        self.screen = self.d.screen()
        self.root = self.screen.root
        self.width = self.screen.width_in_pixels
        self.height = self.screen.height_in_pixels
        if not self.d.has_extension("XTEST"):
            raise RuntimeError("the X server has no XTEST extension")
        # XShape regions of top-level windows (BOFF-18819); () without SHAPE.
        self.shape_version = self._query_shape_version()
        # XRes 1.2 for server-verified local client PIDs (H2); () without XRes.
        self.res_version = self._query_res_version()
        self.atspi_error = load_atspi()
        self.refs: Dict[str, Any] = {}
        # The app scope of the request being handled (BOFF-18156), else None.
        self.scope: Optional[frozenset] = None
        self.atom = self.d.intern_atom
        # An unmapped window that owns the clipboard and receives selections.
        self.win = self.root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        self.clipboard_text: Optional[str] = None
        self.selection_reply: Optional[Any] = None
        # The highlight outline (contract v3): its windows and when it goes.
        self.outline: List[Any] = []
        self.outline_until = 0.0
        self.own_windows: set = {self.win.id}
        # Only helper windows whose empty XShape Input region was confirmed (M8).
        self.click_through_windows: set = {self.win.id}
        # Unified monotonic ref allocator across snapshot, tree, and find (M10).
        self._ref_seq = 0
        # Windows window_state minimized on a desk without a window manager
        # (unmapped), so they can still be found to restore them.
        self.hidden: Dict[int, Any] = {}
        # Size and place before window_state maximized them, without a
        # window manager (which would remember them itself).
        self.restore: Dict[int, Tuple[int, int, int, int]] = {}
        # Window ids whose `w<id>` ref a result handed to the caller, oldest
        # first. Only a window match does that (`highlight` of a window, a
        # window ref or a point); DeskWindow results carry no ref. Only these
        # resolve as ref targets: a version 2 caller never receives one, so
        # its `w<id>` refs stay unknown, as before desk contract v3 (contract
        # section 2).
        self.window_refs: Dict[int, None] = {}
        # Active pick_point worker state (BOFF-19528): at most one active grab.
        self._pick_lock = threading.Lock()
        self._pick_id: Optional[int] = None
        self._pick_cancel: Optional[threading.Event] = None
        self._pick_wake_w: Optional[int] = None
        self._pick_thread: Optional[threading.Thread] = None
        self._completed_picks: "collections.deque[int]" = collections.deque(maxlen=64)
        self._load_keymap()
        # The indicator, kill hotkey and input watch (S-16567). Without a
        # second connection the desk still works; those operations refuse.
        self.controls: Optional[Controls] = None
        self.controls_error: Optional[str] = None
        try:
            self.controls = Controls(self._own_window)
            self.controls.own_windows_check = lambda wid: wid in self.own_windows
            self.controls.click_through_cb = self._mark_click_through
            self.controls.start()
        except Exception as exc:  # noqa: BLE001 - reported per request
            self.controls_error = f"the Steward controls could not start: {str(exc)[:160]}"

    def _own_window(self, wid: int, mine: bool) -> None:
        """The controls thread's windows (indicator): left out like the outline."""
        if mine:
            self.own_windows.add(wid)
        else:
            self.own_windows.discard(wid)
            self.click_through_windows.discard(wid)

    def _mark_click_through(self, wid: int, click_through: bool) -> None:
        if click_through:
            self.click_through_windows.add(wid)
        else:
            self.click_through_windows.discard(wid)

    def _controls(self) -> "Controls":
        if self.controls is None:
            raise offline(self.controls_error or "the Steward controls are not running")
        return self.controls

    def op_indicator(self, req: Dict[str, Any]) -> Dict[str, Any]:
        state = req.get("state")
        if state is not None and not isinstance(state, dict):
            raise not_found("state must be an object or null")
        self._controls().show(state)
        return {}

    def op_viewing(self, req: Dict[str, Any]) -> Dict[str, Any]:
        state = req.get("state")
        if state is not None and not isinstance(state, dict):
            raise not_found("state must be an object or null")
        self._controls().show_viewing(state)
        return {}

    def op_watch_input(self, req: Dict[str, Any]) -> Dict[str, Any]:
        on = req.get("on")
        if not isinstance(on, bool):
            raise not_found("on must be true or false")
        self._controls().watch(on)
        return {"watching": on}

    def op_recording(self, req: Dict[str, Any]) -> Dict[str, Any]:
        state = req.get("state")
        if state is not None and not isinstance(state, dict):
            raise not_found("state must be an object or null")
        self._controls().show_recording(state)
        return {}

    def op_record_start(self, req: Dict[str, Any]) -> Dict[str, Any]:
        gen = req.get("generation")
        if gen is not None and (not isinstance(gen, int) or isinstance(gen, bool) or gen < 1):
            raise not_found("generation must be a positive integer")
        self._controls().record_start(gen if gen is not None else 1)
        return {"recording": True}

    def op_record_stop(self, req: Dict[str, Any]) -> Dict[str, Any]:
        gen = req.get("generation")
        if gen is not None and (not isinstance(gen, int) or isinstance(gen, bool) or gen < 1):
            raise not_found("generation must be a positive integer")
        self._controls().record_stop(gen)
        return {"recording": False}

    def cancel_pick(self, pick_id: Optional[int] = None, wait: bool = False) -> bool:
        """Cancel an active pick_point pointer grab; returns True when ungrab is confirmed
        or when `pick_id` already completed cleanly (M8)."""
        with self._pick_lock:
            if pick_id is not None and self._pick_id != pick_id:
                return pick_id in self._completed_picks
            cancel = self._pick_cancel
            wake_w = self._pick_wake_w
            thread = self._pick_thread
        if cancel is not None:
            cancel.set()
        if wake_w is not None:
            try:
                os.write(wake_w, b"c")
            except OSError:
                pass
        if wait and thread is not None and thread.is_alive():
            thread.join(timeout=1.2)
            return not thread.is_alive()
        return True

    def start_pick_point(self, rid: Any, req: Dict[str, Any]) -> None:
        """Run `pick_point` on a dedicated thread and X connection so `pick_cancel`
        can be read on stdin and immediately ungrab the pointer."""
        raw_timeout = req.get("timeoutMs", 60_000)
        if (
            not isinstance(raw_timeout, (int, float))
            or isinstance(raw_timeout, bool)
            or not math.isfinite(float(raw_timeout))
            or raw_timeout <= 0
            or raw_timeout > PICK_TIMEOUT_MAX_MS
        ):
            write_line({"id": rid, "ok": True, "point": None})
            return
        raw_pick_id = req.get("pickId")
        pick_id = raw_pick_id if isinstance(raw_pick_id, int) and not isinstance(raw_pick_id, bool) else None
        timeout_ms = int(min(PICK_TIMEOUT_MAX_MS, max(1, round(float(raw_timeout)))))
        deadline = time.monotonic() + max(0.001, timeout_ms / 1000.0)
        with self._pick_lock:
            if self._pick_thread is not None and self._pick_thread.is_alive():
                write_line({"id": rid, "ok": True, "point": None})
                return
            cancel = threading.Event()
            wake_r, wake_w = os.pipe()
            self._pick_id = pick_id
            self._pick_cancel = cancel
            self._pick_wake_w = wake_w

            def get_stop_rect() -> Optional[Tuple[int, int, int, int]]:
                return getattr(self.controls, "stop_button_rect", None) if self.controls is not None else None

            def on_stop() -> None:
                if self.controls is not None:
                    self.controls._stop_button_pressed()

            def worker() -> None:
                point: Optional[Dict[str, Any]] = None
                try:
                    point = pick_point_x11(
                        timeout_ms,
                        cancel,
                        wake_r,
                        deadline=deadline,
                        get_stop_rect=get_stop_rect,
                        on_stop=on_stop,
                    )
                except Exception:  # noqa: BLE001 - fail closed to null on X failure
                    point = None
                finally:
                    with self._pick_lock:
                        if pick_id is not None:
                            self._completed_picks.append(pick_id)
                        if self._pick_cancel is cancel:
                            self._pick_id = None
                            self._pick_cancel = None
                            self._pick_wake_w = None
                            self._pick_thread = None
                    for fd in (wake_r, wake_w):
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    try:
                        write_line({"id": rid, "ok": True, "point": point})
                    except OSError:
                        pass

            thread = threading.Thread(target=worker, name="desk-pick", daemon=True)
            self._pick_thread = thread
            thread.start()

    def op_pick_cancel(self, req: Dict[str, Any]) -> Dict[str, Any]:
        raw_pick_id = req.get("pickId")
        if not isinstance(raw_pick_id, int) or isinstance(raw_pick_id, bool) or raw_pick_id < 1:
            return {"cancelled": False}
        cancelled = self.cancel_pick(pick_id=raw_pick_id, wait=True)
        return {"cancelled": cancelled}

    def cleanup(self) -> None:
        """Release all active grabs, recording watches, and overlay windows on exit."""
        self.cancel_pick()
        try:
            self._clear_outline()
        except Exception:  # noqa: BLE001
            pass
        if self.controls is not None:
            self.controls.cleanup()

    # -- keyboard ---------------------------------------------------------

    def _load_keymap(self) -> None:
        first = self.d.display.info.min_keycode
        count = self.d.display.info.max_keycode - first + 1
        mapping = self.d.get_keyboard_mapping(first, count)
        self.keysyms_per_code = len(mapping[0]) if mapping else 2
        self.keymap: Dict[int, Tuple[int, int]] = {}
        self.spare: List[int] = []
        shift_l = XK.string_to_keysym("Shift_L")
        shift_r = XK.string_to_keysym("Shift_R")
        has_mod_map = hasattr(self.d, "get_modifier_mapping")
        mod_map = self.d.get_modifier_mapping() if has_mod_map else None
        shift_mod_codes = frozenset(c for c in mod_map[0] if c) if mod_map else frozenset()
        live_shift = 0
        for offset, syms in enumerate(mapping):
            code = first + offset
            if not any(syms):
                self.spare.append(code)
                continue
            for index, sym in enumerate(syms[:2]):
                if sym and sym not in self.keymap:
                    self.keymap[sym] = (code, index)
                # Require membership in the live Shift modifier row (never fall back when row is empty, M3).
                if not live_shift and sym in (shift_l, shift_r) and (not has_mod_map or code in shift_mod_codes):
                    live_shift = code
        self.shift_code = live_shift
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
            raise not_found(f"point {x},{y} is outside the {self.width}x{self.height} screen", 0)
        return x, y

    def _ref_point(self, ref: str) -> Tuple[int, int]:
        if WINDOW_REF.fullmatch(ref):
            return self._window_point(self._window_of_ref(ref))
        acc = self.refs.get(ref)
        if acc is None:
            raise not_found(f"ref {ref} is unknown; take a snapshot first", 0)
        try:
            states = _states(acc)
            if _has(states, "DEFUNCT") or not _has(states, "SHOWING"):
                raise not_found(f"ref {ref} is no longer on screen; take a new snapshot", 0)
            box = _extents(acc)
        except OpError:
            raise
        except Exception:  # noqa: BLE001 - the element went away
            raise not_found(f"ref {ref} is no longer on screen; take a new snapshot", 0) from None
        if box is None:
            raise not_found(f"ref {ref} has no position on screen")
        x, y, w, h = box
        cx = min(max(x + w // 2, 0), self.width - 1)
        cy = min(max(y + h // 2, 0), self.height - 1)
        if x + w <= 0 or y + h <= 0 or x >= self.width or y >= self.height:
            raise not_found(f"ref {ref} is outside the screen", 0)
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
        for window in list(self.hidden.values()):
            try:
                if window.get_attributes().map_state == X.IsViewable:
                    del self.hidden[window.id]  # mapped again by someone
                elif window.id not in {f.id for f in found}:
                    found.append(window)
            except xerror.XError:
                self.hidden.pop(window.id, None)  # it went away
        return found

    def _title(self, window: Any) -> str:
        name = read_bounded_property(window, self.atom("_NET_WM_NAME"), self.atom("UTF8_STRING"), MAX_PROP_WORDS)
        if name is not None:
            value = name.value
            return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        legacy_prop = read_bounded_property(window, Xatom.WM_NAME if hasattr(Xatom, "WM_NAME") else self.atom("WM_NAME"), X.AnyPropertyType, MAX_PROP_WORDS)
        if legacy_prop is not None and getattr(legacy_prop, "value", None):
            val = legacy_prop.value
            return val.decode("latin-1", "replace") if isinstance(val, bytes) else str(val)
        legacy = window.get_wm_name()
        return legacy.decode("latin-1") if isinstance(legacy, bytes) else (legacy or "")

    def _find_window(self, app: str, title: Optional[str]) -> Any:
        wanted = app.lower()
        for window in self._client_windows():
            try:
                wm_class = window.get_wm_class() or ()
                if not wm_class_matches(wanted, wm_class):
                    continue
                if title is not None and title.lower() not in self._title(window).lower():
                    continue
                return window
            except xerror.XError:
                continue
        raise not_found(
            f"no window of {json.dumps(app)[:60]}"
            + (f" titled {json.dumps(title)[:60]}" if title else ""),
            0,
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
        if self._read_wm_class_bounded(toplevel):
            return toplevel
        return self._client_in_frame(toplevel)

    def _read_wm_class_bounded(self, window: Any, strict: bool = False) -> Optional[Tuple[str, str]]:
        """Read WM_CLASS bounded to MAX_PROP_WORDS with format=8 and truncation checks.
        Never retries via unbounded `get_wm_class()` on real Xlib windows (M4)."""
        wm_class_atom = getattr(Xatom, "WM_CLASS", None) or self.atom("WM_CLASS")
        if not hasattr(window, "get_property"):
            # Unit-test mock windows lack Xlib's get_property and return WM_CLASS via get_wm_class().
            return window.get_wm_class() if (not strict and hasattr(window, "get_wm_class")) else None
        prop = window.get_property(wm_class_atom, Xatom.STRING, 0, 128)
        if prop is None:
            return None
        if getattr(prop, "bytes_after", 0) > 0:
            return None
        fmt = getattr(prop, "format", None)
        if fmt is not None and fmt != 8:
            return None
        raw = getattr(prop, "value", None)
        if isinstance(raw, bytes):
            parts = raw.split(b"\x00")
            if len(parts) >= 2:
                return (parts[0].decode("latin-1", "replace"), parts[1].decode("latin-1", "replace"))
            return None
        if isinstance(raw, str):
            parts_s = raw.split("\x00")
            if len(parts_s) >= 2:
                return (parts_s[0], parts_s[1])
            return None
        return None

    def _pid_of(self, window: Any, strict: bool = False) -> Optional[int]:
        prop = read_bounded_property(window, self.atom("_NET_WM_PID"), Xatom.CARDINAL, 4)
        if prop is None or not len(prop.value):
            return None
        if strict:
            if getattr(prop, "bytes_after", 0) > 0:
                return None
            fmt = getattr(prop, "format", None)
            if fmt is not None and fmt != 32:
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
        click_through = getattr(self, "click_through_windows", self.own_windows)
        layers: List[Layer] = []
        for window in reversed(children):
            # Exclude ONLY helper windows whose empty XShape input region was confirmed (M8).
            if window.id in click_through:
                continue  # the highlight outline: it draws nothing a scope must see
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
                app = app_from_wm_class(self._read_wm_class_bounded(client)) if client is not None else None
                pid = self._pid_of(client, strict=True) if client is not None else None
            except WINDOW_GONE:
                continue  # it went away while we looked
            except xerror.XError as exc:
                raise unreadable_window(exc) from None
            box = (geometry.x, geometry.y, geometry.width + 2 * border, geometry.height + 2 * border)
            try:
                bounding, pointer = self._shape_regions(window, geometry, box)
            except WINDOW_GONE:
                continue  # it went away while we looked
            except xerror.XError as exc:
                # A live window whose region cannot be read (BadAlloc, ...)
                # must not be left out: its pixels would be copied as the
                # window below it, or a click it takes would be allowed.
                raise unreadable_window(exc) from None
            layers.append((*box, app, pid, attrs.win_class != X.InputOnly, bounding, pointer))
        return layers

    def _shape_regions(self, window: Any, geometry: Any, box: Rect) -> Tuple[Region, Region]:
        """A top-level window's XShape bounding and input regions on the
        root window (BOFF-18819); (None, None) without the SHAPE extension.
        Without SHAPE 1.1 there is no input region, and input follows the
        bounding region, which layer_at checks anyway.

        An unshaped window's region is its box, border included, but Xorg
        and Xvfb report the default region without the right and bottom
        borders. So an unshaped bounding region is told by ShapeQueryExtents,
        and an input region that is exactly that default reply counts as
        unshaped too; reading it as a region would let a click on the border
        through to the window below, where X delivers it to this one."""
        if not self.shape_version:
            return None, None
        border = int(geometry.border_width)
        width, height = int(geometry.width), int(geometry.height)
        origin_x, origin_y = int(geometry.x) + border, int(geometry.y) + border
        bounding: Region = None
        if window.shape_query_extents().bounding_shaped:
            bounding = shape_region(
                window.shape_get_rectangles(shape.SK.Bounding).rectangles, origin_x, origin_y, box
            )
        if self.shape_version < (1, 1):
            return bounding, None
        rects = window.shape_get_rectangles(shape.SK.Input).rectangles
        if not is_default_shape(rects, border, width, height):
            return bounding, shape_region(rects, origin_x, origin_y, box)
        reported = shape_region(rects, origin_x, origin_y, box)
        if reported is None:
            return bounding, None
        # Unset, or set to exactly the reported rectangle: pointer checks
        # must allow both readings (codex review of BOFF-18819).
        return bounding, DoubtfulRegion(reported)

    def _query_shape_version(self) -> Tuple[int, ...]:
        """The SHAPE extension's version, or () when the server has none."""
        if not self.d.has_extension("SHAPE"):
            return ()
        reply = self.d.shape_query_version()
        return (int(reply.major_version), int(reply.minor_version))

    @contextmanager
    def _grabbed(self, force: bool = False) -> Iterator[None]:
        """Hold the X server, so no other client can map, move or restack a
        window between a scope or expectedWindow check and the input or image
        that follows."""
        if not force and self.scope is None:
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
        # Only at the final, server-held check right before the input; a
        # settling check runs without the server held, before it.
        if not settle:
            self._require_no_pointer_grab()
        deadline = time.monotonic() + (WINDOW_SETTLE_S if settle else 0.0)
        while True:
            refused_app: Optional[App] = None
            allowed = True
            for app in pointer_apps(self._layers(), x, y):
                if not scope_allows(self.scope, app):
                    allowed, refused_app = False, app
                    break
            if allowed:
                return
            if time.monotonic() >= deadline:
                raise not_on_allow_list(refused_app)
            time.sleep(WINDOW_SETTLE_STEP_S)

    def _require_no_pointer_grab(self) -> None:
        """Refuse while another client holds an active pointer grab (a drag,
        an open menu): X routes synthetic button and wheel events to the
        grabbing client, whatever window is at the point (BOFF-18393). The
        test is a grab of our own, released at once; with the server held by
        the caller no other client can take the pointer in between."""
        # Synchronous pointer mode: the person's own pointer events queue
        # until the grab is released, never lost to the probe.
        status = self.root.grab_pointer(
            False, 0, X.GrabModeSync, X.GrabModeAsync, X.NONE, X.NONE, X.CurrentTime
        )
        if status == X.GrabSuccess:
            self.d.ungrab_pointer(X.CurrentTime)
            self.d.sync()
            return
        raise refused(
            "another app holds the pointer (a drag or an open menu), so a click or wheel "
            "could reach it; try again when it lets go"
        )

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

    def _focus_app(self) -> App:
        """The app that holds the X input focus, where XTEST key events go.

        The window manager's _NET_ACTIVE_WINDOW (used to report the app in
        front) can lag behind the real focus, for example while a transient
        or utility window has it, so keys are authorised against the focus
        itself (BOFF-18393). A focus on a window manager frame resolves to
        the client inside it; no focus (None or PointerRoot) is no app.
        """
        focus = self.d.get_input_focus().focus
        if isinstance(focus, int) or focus.id == self.root.id:
            return None
        try:
            wm_class = self._wm_class_up(focus)
            if wm_class is None:
                client = self._client_in_frame(focus)
                wm_class = client.get_wm_class() if client is not None else None
        except xerror.XError:
            return None  # a window went away
        return app_from_wm_class(wm_class)

    def _check_keys(self, first: App) -> App:
        """With a scope, the app holding the input focus must be approved
        and, after the first check of an action, still the same app. Called
        with the server grabbed, right before each key or combination is
        injected, so the focus cannot change between the check and the key."""
        if self.scope is None:
            return None
        app = self._focus_app()
        if not scope_allows(self.scope, app):
            raise not_on_allow_list(app)
        if first is not None and app != first:
            raise refused(
                f"the app with the keyboard focus changed from '{describe_app(first)}' to "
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
                with ATSPI_LOCK:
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
            ref = self._next_ref_id()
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

        with ATSPI_LOCK:
            truncated = walk_showing(visit)
        # Cap ref cache size uniformly across all producers (M10).
        while len(refs) > MAX_REFS:
            refs.pop(next(iter(refs)), None)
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
        """The app that gets a click at (x, y). Refused when that cannot be
        told for certain (a doubtful input region, BOFF-18819): the focus
        check after the click must know which app it expects."""
        apps = pointer_apps(self._layers(), x, y)
        # The focus check after the click compares apps, so windows of one
        # app are not in doubt.
        if any(app != apps[0] for app in apps[1:]):
            raise refused("the window that gets a click at the target cannot be told for certain; aim inside the window")
        return apps[0]

    def _require_not_stop_button(self, x: int, y: int) -> None:
        """Never allow provider-generated clicks to trip the local recording Stop button (M6)."""
        rect = getattr(self.controls, "stop_button_rect", None) if self.controls is not None else None
        if rect is not None:
            bx, by, bw, bh = rect
            if bx <= x < bx + bw and by <= y < by + bh:
                raise refused("cannot click the local recording Stop button with synthetic input")

    def op_click(self, req: Dict[str, Any]) -> Dict[str, Any]:
        x, y = self._scoped_point(req["target"])
        button = 3 if req.get("button") == "right" else 1
        count = 2 if req.get("count") == 2 else 1
        with self._grabbed():
            self._require_not_stop_button(x, y)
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

    def _focus_after_click(self, clicked: App) -> App:
        """The app with the input focus once a click had time to give it the
        focus (the window manager does that asynchronously): it must be the
        clicked app, checked against the scope. Typing then holds to it."""
        if self.scope is None:
            return None
        deadline = time.monotonic() + WINDOW_SETTLE_S
        while self._focus_app() != clicked and time.monotonic() < deadline:
            time.sleep(WINDOW_SETTLE_STEP_S)
        focus = self._check_keys(None)
        if focus != clicked:
            raise refused(
                f"the keyboard focus went to '{describe_app(focus)}', not the clicked "
                f"'{describe_app(clicked)}'; the action stopped"
            )
        return focus

    def _query_res_version(self) -> Tuple[int, ...]:
        """XRes extension version for server-verified local client PIDs (H2), else ()."""
        if xres is None or not self.d.has_extension("X-Resource"):
            return ()
        try:
            reply = self.d.res_query_version(1, 2)
            return (int(reply.server_major), int(reply.server_minor))
        except Exception:  # noqa: BLE001
            return ()

    def _verified_pid_of(self, window: Any) -> Optional[int]:
        """Server-verified local client PID via XRes 1.2 (never trusts client _NET_WM_PID) (H2)."""
        if getattr(self, "res_version", ()) < (1, 2) or xres is None:
            return None
        try:
            reply = self.d.res_query_client_ids([(window.id, xres.LocalClientPIDMask)])
            for item in getattr(reply, "ids", ()):
                val = getattr(item, "value", ())
                if val and int(val[0]) > 0:
                    return int(val[0])
        except Exception:  # noqa: BLE001
            return None
        return None

    def _require_no_keyboard_grab(self) -> None:
        """Refuse while another client holds an active keyboard grab, which would
        steal XTEST keystrokes even while GetInputFocus names the expected window (H1, L1).
        Uses pointer_mode=GrabModeAsync, keyboard_mode=GrabModeSync and replays any
        buffered keyboard event before ungrabbing so real keystrokes are never lost."""
        status = self.root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeSync, X.CurrentTime)
        if status == X.GrabSuccess:
            try:
                self.d.allow_events(X.ReplayKeyboard, X.CurrentTime)
            finally:
                self.d.ungrab_keyboard(X.CurrentTime)
                self.d.sync()
            return
        raise unexpected_window(
            "another client holds an active keyboard grab, so bound keystrokes cannot be safely delivered",
            {"reason": "keyboard_grabbed"},
        )

    def _require_no_passive_key_grab(self, keycode: int, mod_mask: int, windows: Sequence[Any]) -> None:
        """Under XGrabServer, probe `GrabKey` on `root` and ancestor windows along the
        delivery path to detect any pre-existing third-party passive key grab that would
        intercept this XTEST keystroke (H3)."""
        if not keycode:
            return
        seen: set = set()
        for win in windows:
            if win is None or win.id in seen:
                continue
            seen.add(win.id)
            catch = xerror.CatchError(xerror.BadAccess)
            grabbed = False
            try:
                win.grab_key(keycode, mod_mask, False, X.GrabModeAsync, X.GrabModeAsync, onerror=catch)
                self.d.sync()
                if catch.get_error() is not None:
                    raise unexpected_window(
                        "another client holds a passive key grab for this keystroke",
                        {"reason": "passive_key_grab"},
                    )
                grabbed = True
            except OpError:
                raise
            except xerror.XError:
                raise unexpected_window(
                    "passive key grab check could not be verified",
                    {"reason": "passive_key_grab"},
                ) from None
            finally:
                if grabbed:
                    try:
                        win.ungrab_key(keycode, mod_mask)
                        self.d.sync()
                    except xerror.XError:
                        pass

    def _ancestor_windows_to_root(
        self, window: Any, deadline: Optional[float] = None
    ) -> Optional[List[Any]]:
        """Return every window from `self.root` down to `window` inclusive (for full
        X11 passive-grab path checking, H1). Returns None on error, depth limit, or deadline."""
        if window is None:
            return None
        chain: List[Any] = []
        cur = window
        try:
            for _ in range(MAX_ANCESTORS):
                if deadline is not None and time.monotonic() > deadline:
                    return None
                if cur is None:
                    return None
                chain.append(cur)
                if cur.id == self.root.id:
                    chain.reverse()
                    return chain
                parent = cur.query_tree().parent
                cur = None if isinstance(parent, int) else parent
            return None
        except xerror.XError:
            return None

    def _require_no_passive_button_grab(
        self, button: int, mod_mask: int, windows: Sequence[Any]
    ) -> None:
        """Under XGrabServer, probe `GrabButton` across every ancestor from root down to the
        target window using the live logical button and modifier state (H1)."""
        seen: set = set()
        for win in windows:
            if win is None or win.id in seen:
                continue
            seen.add(win.id)
            catch = xerror.CatchError(xerror.BadAccess)
            grabbed = False
            try:
                win.grab_button(
                    button,
                    mod_mask,
                    False,
                    X.ButtonPressMask,
                    X.GrabModeAsync,
                    X.GrabModeAsync,
                    X.NONE,
                    X.NONE,
                    onerror=catch,
                )
                self.d.sync()
                if catch.get_error() is not None:
                    raise unexpected_window(
                        "another client holds a passive button grab at the target",
                        {"reason": "passive_button_grab"},
                    )
                grabbed = True
            except OpError:
                raise
            except xerror.XError:
                raise unexpected_window(
                    "passive button grab check could not be verified",
                    {"reason": "passive_button_grab"},
                ) from None
            finally:
                if grabbed:
                    try:
                        win.ungrab_button(button, mod_mask)
                        self.d.sync()
                    except xerror.XError:
                        pass

    def _deepest_window_at(
        self, x: int, y: int, deadline: Optional[float] = None
    ) -> Tuple[str, Optional[Any]]:
        """Walk from root down to the deepest mapped child containing `(x, y)` (H2).

        Returns `("ok", leaf_or_None)` when the walk completed cleanly, or
        `("error", None)` when the walk hit an X error, depth limit, or deadline
        so callers fail closed instead of confusing lookup failure with no child."""
        cur = self.root
        cx, cy = x, y
        try:
            for _ in range(MAX_ANCESTORS):
                if deadline is not None and time.monotonic() > deadline:
                    return ("error", None)
                reply = cur.translate_coords(cur, cx, cy)
                child = getattr(reply, "child", X.NONE)
                if not child or (isinstance(child, int) and child == X.NONE):
                    return ("ok", None if cur.id == self.root.id else cur)
                next_win = self.d.create_resource_object("window", int(child)) if isinstance(child, int) else child
                # In python-xlib, receiver is destination and argument is source (H2).
                rel = next_win.translate_coords(self.root, x, y)
                cur = next_win
                cx, cy = int(rel.x), int(rel.y)
            return ("error", None)
        except xerror.XError:
            return ("error", None)

    def _verify_xres_owner_chain(
        self,
        window: Any,
        stop_xid: int,
        expected_pid: int,
        deadline: Optional[float] = None,
    ) -> bool:
        """Verify that `window` and every ancestor up to and including `stop_xid`
        belongs to `expected_pid` via XRes 1.2 (defends against foreign XEmbed / child
        windows receiving bound keystrokes or clicks, H4)."""
        if window is None or window.id == self.root.id:
            return False
        cur = window
        try:
            for _ in range(MAX_ANCESTORS):
                if deadline is not None and time.monotonic() > deadline:
                    return False
                if cur is None or cur.id == self.root.id:
                    return False
                if self._verified_pid_of(cur) != expected_pid:
                    return False
                if cur.id == stop_xid:
                    return True
                parent = cur.query_tree().parent
                cur = None if isinstance(parent, int) else parent
            return False
        except xerror.XError:
            return False

    def _is_descendant_of(self, window: Any, ancestor_xid: int, deadline: Optional[float] = None) -> bool:
        """Return True when `window` is `ancestor_xid` or a descendant of `ancestor_xid`."""
        if window is None or window.id == self.root.id:
            return False
        cur = window
        try:
            for _ in range(MAX_ANCESTORS):
                if deadline is not None and time.monotonic() > deadline:
                    return True  # fail closed: treat as descendant so owner chain must pass
                if cur is None or cur.id == self.root.id:
                    return False
                if cur.id == ancestor_xid:
                    return True
                parent = cur.query_tree().parent
                cur = None if isinstance(parent, int) else parent
            return True
        except xerror.XError:
            return True

    def _canonical_client(self, window: Any, deadline: Optional[float] = None) -> Any:
        """Resolve a window, focused child, or WM frame to its canonical top-level client X window (M10)."""
        if window is None or window.id == self.root.id:
            return None
        try:
            cur = window
            for _ in range(MAX_ANCESTORS):
                if deadline is not None and time.monotonic() > deadline:
                    return None
                if cur is None or cur.id == self.root.id:
                    break
                if self._read_wm_class_bounded(cur, strict=deadline is not None):
                    return cur
                parent = cur.query_tree().parent
                cur = None if isinstance(parent, int) else parent
            return self._client_in_frame(window)
        except xerror.XError:
            return None

    def _window_identity(
        self, window: Any, verified_pid_only: bool = False, deadline: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Live identity of an X client window.

        When `verified_pid_only=True` (used for `expectedWindow`), uses ONLY XRes 1.2
        server-verified PID, bounded property reads (rejecting truncated replies), and
        immutable `/proc/<pid>/exe` identity (H2, M1, M10)."""
        client = self._canonical_client(window, deadline=deadline)
        if client is None:
            return None
        try:
            wm_class = self._read_wm_class_bounded(client, strict=verified_pid_only)
            app_info = app_from_wm_class(wm_class)
            if app_info is None:
                return None
            if verified_pid_only:
                name_prop = read_bounded_property(
                    client, self.atom("_NET_WM_NAME"), self.atom("UTF8_STRING"), MAX_PROP_WORDS
                )
                if name_prop is not None:
                    if getattr(name_prop, "bytes_after", 0) > 0:
                        return None
                    val = name_prop.value
                    raw_title = val.decode("utf-8", "replace") if isinstance(val, bytes) else str(val)
                else:
                    wm_name_atom = getattr(Xatom, "WM_NAME", None) or self.atom("WM_NAME")
                    legacy_prop = read_bounded_property(client, wm_name_atom, X.AnyPropertyType, MAX_PROP_WORDS)
                    if legacy_prop is not None:
                        if getattr(legacy_prop, "bytes_after", 0) > 0:
                            return None
                        lval = legacy_prop.value
                        raw_title = lval.decode("latin-1", "replace") if isinstance(lval, bytes) else str(lval)
                    else:
                        raw_title = ""
            else:
                raw_title = self._title(client)
            pid = self._verified_pid_of(client) if verified_pid_only else (self._verified_pid_of(client) or self._pid_of(client))
            exe_info = read_proc_exe_info(pid) if verified_pid_only else None
            proc = exe_info[0] if exe_info is not None else (None if verified_pid_only else read_proc_comm(pid))
            starttime = read_proc_starttime(pid) if verified_pid_only else None
            raw_class = wm_class[-1].strip() if wm_class and isinstance(wm_class[-1], str) else ""
            raw_inst = wm_class[0].strip() if wm_class and isinstance(wm_class[0], str) else ""
            raw_app = raw_class or raw_inst
            return {
                "xid": client.id,
                "pid": pid,
                "starttime": starttime,
                "exeKey": (exe_info[1], exe_info[2], exe_info[3]) if exe_info is not None else None,
                "app": raw_app or None,
                "instance": raw_inst or None,
                "className": raw_class or None,
                "title": raw_title.strip() or None,
                "processName": proc,
            }
        except xerror.XError:
            return None

    def _active_window_identity(
        self, verified_pid_only: bool = False, deadline: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Identity of EWMH _NET_ACTIVE_WINDOW (or input focus when no WM sets it)."""
        return self._window_identity(
            self._active_window(strict=verified_pid_only),
            verified_pid_only=verified_pid_only,
            deadline=deadline,
        )

    def _focus_window_identity(self, verified_pid_only: bool = False) -> Optional[Dict[str, Any]]:
        """Identity of the real X input focus window (where XTEST keystrokes go)."""
        focus = self.d.get_input_focus().focus
        if isinstance(focus, int) or focus.id == self.root.id:
            return None
        return self._window_identity(focus, verified_pid_only=verified_pid_only)

    def _lock_state(self, deadline: Optional[float] = None) -> Tuple[str, Optional[str]]:
        """Fail-closed screen-lock status: ('unlocked', None) | ('locked', name) | ('unknown', reason) (M11, M13)."""
        try:
            status = read_bounded_property(self.root, self.atom("_SCREENSAVER_STATUS"), X.AnyPropertyType, 16)
            if status is not None and len(status.value) and int(status.value[0]) == self.atom("LOCK"):
                return ("locked", "xscreensaver")
            children = self.root.query_tree().children
            if len(children) > MAX_SCAN_WINDOWS:
                return ("unknown", "too many windows to verify lock state")
            looked = 0
            for window in reversed(children):
                if deadline is not None and time.monotonic() > deadline:
                    return ("unknown", "lock check time budget exceeded")
                if window.id in self.own_windows:
                    continue
                try:
                    if window.get_attributes().map_state != X.IsViewable:
                        continue
                    looked += 1
                    if looked > MAX_TOPLEVELS:
                        return ("unknown", "too many windows to verify lock state")
                    geometry = window.get_geometry()
                    covers = (
                        geometry.x <= 0
                        and geometry.y <= 0
                        and geometry.x + geometry.width >= self.width
                        and geometry.y + geometry.height >= self.height
                    )
                    if not covers:
                        continue
                    client = self._client_of(window)
                    wm_class = self._read_wm_class_bounded(client, strict=True) if client is not None else None
                except WINDOW_GONE:
                    continue
                except xerror.XError:
                    return ("unknown", "a top-level window could not be read")
                names = [c.lower() for c in (wm_class or ()) if isinstance(c, str) and c]
                locker = next((n for n in names if n in LOCKER_CLASSES), None)
                if locker is not None:
                    return ("locked", locker)
            return ("unlocked", None)
        except Exception:  # noqa: BLE001
            return ("unknown", "lock state could not be verified")

    def _require_unlocked_for_expected(self, deadline: Optional[float] = None) -> None:
        state, detail = self._lock_state(deadline=deadline)
        if state == "locked":
            raise unexpected_window("the screen is locked", {"reason": "locked"})
        if state != "unlocked":
            raise unexpected_window(
                "screen lock state cannot be verified",
                {"reason": "lock_unknown"},
            )

    def _pointer_clients(
        self, x: int, y: int, deadline: Optional[float] = None
    ) -> List[Optional[Any]]:
        """Every client window that could receive a pointer click at `(x, y)` (M9, M10),
        respecting InputOnly windows, XShape bounding/input regions, and DoubtfulRegion.
        None stands for a non-client window or the desktop."""
        children = self.root.query_tree().children
        if len(children) > MAX_SCAN_WINDOWS:
            raise unexpected_window("too many windows on screen to verify pointer recipient")
        click_through = getattr(self, "click_through_windows", self.own_windows)
        clients: List[Optional[Any]] = []
        looked = 0
        for window in reversed(children):
            if deadline is not None and time.monotonic() > deadline:
                raise unexpected_window("pointer recipient verification exceeded time budget")
            # Exclude ONLY helper windows whose empty XShape input region was confirmed (M8).
            if window.id in click_through:
                continue
            try:
                attrs = window.get_attributes()
                if attrs.map_state != X.IsViewable:
                    continue
                looked += 1
                if looked > MAX_TOPLEVELS:
                    raise unexpected_window("too many viewable windows on screen to verify pointer recipient")
                geometry = window.get_geometry()
                border = geometry.border_width
                box = (geometry.x, geometry.y, geometry.width + 2 * border, geometry.height + 2 * border)
                lx, ly, lw, lh = box
                if not (lx <= x < lx + lw and ly <= y < ly + lh):
                    continue
                bounding, pointer = self._shape_regions(window, geometry, box)
                if not in_region(bounding, x, y):
                    continue
                client = self._client_of(window)
            except WINDOW_GONE:
                continue
            except xerror.XError:
                raise unexpected_window("a window at the target point could not be read") from None
            if isinstance(pointer, DoubtfulRegion):
                clients.append(client)
                if in_region(pointer, x, y):
                    return clients
                continue
            if in_region(pointer, x, y):
                clients.append(client)
                return clients
        clients.append(None)
        return clients

    def _require_expected_window(
        self,
        expected: Dict[str, str],
        pinned_xid: Optional[int] = None,
        pinned_proc: Optional[Tuple[Any, ...]] = None,
        keysym: Optional[int] = None,
    ) -> Tuple[int, Tuple[Any, ...], Optional[Tuple[int, int]]]:
        """Verify unlock state, no active or passive keyboard grab across the full delivery
        window chain (including Shift press when needed), no held interfering modifiers, live
        keymap resolution under the same grab, canonical active == focus (== pinned XID),
        immutable process+executable identity `(pid, starttime, exeKey)`, AND XRes owner
        chains for raw focus and pointer-descendant propagation path (H1, H2, H4, M4, M10)."""
        grab_deadline = time.monotonic() + MAX_GRAB_CHECK_S
        self._require_unlocked_for_expected(deadline=grab_deadline)
        self._require_no_keyboard_grab()
        active = self._active_window_identity(verified_pid_only=True, deadline=grab_deadline)
        active_reason = window_matches_expected(expected, active, disclose=False)
        if active_reason is not None or active is None:
            raise unexpected_window(f"active window mismatch: {active_reason or 'no active window'}")
        raw_focus = self.d.get_input_focus().focus
        if isinstance(raw_focus, int) or raw_focus.id == self.root.id:
            raise unexpected_window("focused window mismatch: no focused window")
        focus = self._window_identity(raw_focus, verified_pid_only=True, deadline=grab_deadline)
        focus_reason = window_matches_expected(expected, focus, disclose=False)
        if focus_reason is not None or focus is None:
            raise unexpected_window(f"focused window mismatch: {focus_reason or 'no focused window'}")
        if active["xid"] != focus["xid"]:
            raise unexpected_window("active window and keyboard focus belong to different windows")
        if pinned_xid is not None and focus["xid"] != pinned_xid:
            raise unexpected_window("focused window changed away from the bound window")
        pid = focus.get("pid")
        starttime = focus.get("starttime")
        exe_key = focus.get("exeKey")
        if pid is None or starttime is None or exe_key is None:
            raise unexpected_window("focused window process executable could not be verified")
        proc_sig = (pid, starttime, exe_key)
        if pinned_proc is not None and proc_sig != pinned_proc:
            raise unexpected_window("focused window process or executable changed mid-action")
        canonical_xid = int(focus["xid"])
        if not self._verify_xres_owner_chain(raw_focus, canonical_xid, int(pid), deadline=grab_deadline):
            raise unexpected_window("focused child window ownership could not be verified")
        try:
            ptr = self.root.query_pointer()
            live_mask = int(ptr.mask)
            ptr_status, ptr_leaf = self._deepest_window_at(int(ptr.root_x), int(ptr.root_y), deadline=grab_deadline)
        except xerror.XError:
            raise unexpected_window("pointer recipient window could not be verified") from None
        if ptr_status != "ok":
            raise unexpected_window("pointer descendant lookup could not be verified")
        delivery_windows = self._ancestor_windows_to_root(raw_focus, deadline=grab_deadline)
        if delivery_windows is None:
            raise unexpected_window("focused window ancestor chain could not be verified")
        if ptr_leaf is not None and self._is_descendant_of(ptr_leaf, raw_focus.id, deadline=grab_deadline):
            if not self._verify_xres_owner_chain(ptr_leaf, raw_focus.id, int(pid), deadline=grab_deadline):
                raise unexpected_window("pointer descendant inside focused window belongs to another client")
            ptr_chain = self._ancestor_windows_to_root(ptr_leaf, deadline=grab_deadline)
            if ptr_chain is None:
                raise unexpected_window("pointer descendant ancestor chain could not be verified")
            delivery_windows = ptr_chain
        resolved_key: Optional[Tuple[int, int]] = None
        if keysym is not None:
            # Refuse any held modifier that could change delivered output (only NumLock Mod2 tolerated, M4).
            blocking_mods = (
                X.ShiftMask
                | X.ControlMask
                | X.Mod1Mask
                | getattr(X, "Mod3Mask", 1 << 5)
                | X.Mod4Mask
                | getattr(X, "Mod5Mask", 1 << 7)
                | X.LockMask
            )
            if live_mask & blocking_mods:
                raise unexpected_window(
                    "modifier keys are currently held, so bound keystrokes cannot be delivered accurately",
                    {"reason": "modifiers_held"},
                )
            # XKB encodes the active keyboard group (0..3) in core QueryPointer.mask bits 13..14 (M2).
            if ((live_mask >> 13) & 0x3) != 0:
                raise unexpected_window(
                    "a non-primary keyboard layout group is active, so bound keystrokes cannot be delivered accurately",
                    {"reason": "non_primary_xkb_group"},
                )
            # Refresh live keymap + Shift keycode under the SAME server grab as injection (M4).
            self._load_keymap()
            entry = self.keymap.get(keysym)
            if entry is None:
                raise unsupported(
                    "bound typing refuses characters not present in the live X11 keyboard map"
                )
            code, index = entry
            mod2 = live_mask & X.Mod2Mask
            if index:
                if not self.shift_code:
                    raise unexpected_window("Shift keycode is unavailable in live keyboard map")
                # Probe passive grabs for BOTH the Shift press AND the shifted key press across every eligible window (H1).
                self._require_no_passive_key_grab(self.shift_code, mod2, delivery_windows)
                self._require_no_passive_key_grab(code, X.ShiftMask | mod2, delivery_windows)
            else:
                self._require_no_passive_key_grab(code, mod2, delivery_windows)
            resolved_key = (code, index)
        if time.monotonic() > grab_deadline:
            raise unexpected_window("bound window verification exceeded time budget")
        return canonical_xid, proc_sig, resolved_key

    def _require_pointer_expected(
        self,
        expected: Dict[str, str],
        point: Tuple[int, int],
        pinned_xid: Optional[int] = None,
        expected_acc_pid: Optional[int] = None,
    ) -> int:
        """Verify inside XGrabServer (with zero D-Bus calls!) that no client holds an active
        or passive pointer grab across the full ancestor chain, every top-level recipient AND
        the deepest child at `point` match `expectedWindow`, `pinned_xid`, and `expected_acc_pid`
        (H1, H2, H4, M2, M10)."""
        grab_deadline = time.monotonic() + MAX_GRAB_CHECK_S
        self._require_unlocked_for_expected(deadline=grab_deadline)
        try:
            self._require_no_pointer_grab()
        except OpError as exc:
            raise unexpected_window(exc.message, {"reason": "pointer_grabbed"}) from None
        recipients = self._pointer_clients(*point, deadline=grab_deadline)
        resolved_xid: Optional[int] = None
        resolved_pid: Optional[int] = None
        for client in recipients:
            ident = self._window_identity(client, verified_pid_only=True, deadline=grab_deadline)
            reason = window_matches_expected(expected, ident, disclose=False)
            if reason is not None or ident is None:
                raise unexpected_window(f"target window mismatch: {reason or 'no window at target'}")
            xid = int(ident["xid"])
            pid = ident.get("pid")
            if pid is None or ident.get("exeKey") is None:
                raise unexpected_window("target window executable could not be verified")
            if resolved_xid is None:
                resolved_xid = xid
                resolved_pid = int(pid)
            elif resolved_xid != xid:
                raise unexpected_window("pointer target sits on an ambiguous window boundary")
            if pinned_xid is not None and xid != pinned_xid:
                raise unexpected_window("target window is covered by another window")
            if expected_acc_pid is not None and int(pid) != expected_acc_pid:
                raise unexpected_window("target element is covered by another process")
        if resolved_xid is None or resolved_pid is None:
            raise unexpected_window("no verified window at target point")
        deep_status, deepest = self._deepest_window_at(point[0], point[1], deadline=grab_deadline)
        if deep_status != "ok" or deepest is None or not self._verify_xres_owner_chain(
            deepest, resolved_xid, resolved_pid, deadline=grab_deadline
        ):
            raise unexpected_window("target child window ownership could not be verified")
        # Probe passive button grab across every ancestor from root to deepest using live mapping & modifiers (H1).
        target_chain = self._ancestor_windows_to_root(deepest, deadline=grab_deadline)
        if target_chain is None:
            raise unexpected_window("target window ancestor chain could not be verified")
        try:
            live_mask = int(self.root.query_pointer().mask)
            pmap = [int(b) for b in self.d.get_pointer_mapping()] if hasattr(self.d, "get_pointer_mapping") else [1]
        except xerror.XError:
            raise unexpected_window("pointer mapping or modifier state could not be verified") from None
        logical_btn = pmap[0] if pmap else 1
        if logical_btn <= 0:
            raise unexpected_window("physical button 1 is disabled in the pointer mapping")
        self._require_no_passive_button_grab(logical_btn, live_mask & 0xFF, target_chain)
        if time.monotonic() > grab_deadline:
            raise unexpected_window("pointer target verification exceeded time budget")
        return resolved_xid

    def op_type(self, req: Dict[str, Any]) -> Dict[str, Any]:
        text = str(req["text"])
        keysyms = [char_keysym(c) for c in text]
        expected = parse_expected_window(req["expectedWindow"]) if "expectedWindow" in req else None
        pinned_xid: Optional[int] = None
        pinned_proc: Optional[Tuple[Any, ...]] = None
        if expected is not None:
            # Authorize named expectedWindow app against scope BEFORE any lookup (M2).
            if self.scope is not None:
                self._require_app_in_scope(expected["app"])
            # Refresh live keyboard mapping before checking bound characters (M11).
            self._load_keymap()
            # Bound typing refuses characters that would mutate the global X11 keyboard map (M12).
            if any(k not in self.keymap for k in keysyms):
                raise unsupported(
                    "bound typing refuses characters that require mutating the shared X11 keyboard map"
                )
            self._require_unlocked_for_expected()
        if req.get("target"):
            target = req["target"]
            expected_acc_pid: Optional[int] = None
            target_xid: Optional[int] = None
            if expected is not None:
                # Resolve target ownership BEFORE taking XGrabServer (zero D-Bus inside grab).
                kind = target.get("by")
                if kind == "window":
                    if self.scope is not None:
                        self._require_app_in_scope(str(target["app"]))
                    win = self._find_window(str(target["app"]), target.get("title"))
                    if self.scope is not None:
                        self._require_window_in_scope(win)
                    ident = self._window_identity(win, verified_pid_only=True)
                    reason = window_matches_expected(expected, ident, disclose=False)
                    if reason is not None or ident is None:
                        raise unexpected_window(f"target window mismatch: {reason or 'no window'}")
                    target_xid = int(ident["xid"])
                    x, y = self._window_point(win)
                elif kind == "ref":
                    ref = str(target["ref"])
                    if WINDOW_REF.fullmatch(ref):
                        win = self._window_of_ref(ref)
                        if self.scope is not None:
                            self._require_window_in_scope(win)
                        ident = self._window_identity(win, verified_pid_only=True)
                        reason = window_matches_expected(expected, ident, disclose=False)
                        if reason is not None or ident is None:
                            raise unexpected_window(f"target window mismatch: {reason or 'no window'}")
                        target_xid = int(ident["xid"])
                        x, y = self._window_point(win)
                    else:
                        acc = self.refs.get(ref)
                        if acc is None:
                            raise not_found(f"ref {ref} is unknown; take a snapshot first", 0)
                        with ATSPI_LOCK:
                            try:
                                expected_acc_pid = _process_id(acc.get_application())
                                acc_box = _extents(acc)
                                owner_win = self._window_for_acc(acc, acc_box, verified_only=True)
                            except Exception:  # noqa: BLE001
                                expected_acc_pid = None
                                owner_win = None
                        if expected_acc_pid is None or owner_win is None:
                            raise unexpected_window("target element owning window could not be verified")
                        if self.scope is not None:
                            self._require_window_in_scope(owner_win)
                        owner_ident = self._window_identity(owner_win, verified_pid_only=True)
                        reason = window_matches_expected(expected, owner_ident, disclose=False)
                        if reason is not None or owner_ident is None:
                            raise unexpected_window(f"target window mismatch: {reason or 'no window'}")
                        target_xid = int(owner_ident["xid"])
                        x, y = self._scoped_point(target)
                else:
                    x, y = self._scoped_point(target)
            else:
                x, y = self._scoped_point(target)
            with self._grabbed(force=expected is not None):
                self._require_not_stop_button(x, y)
                if expected is not None:
                    pinned_xid = self._require_pointer_expected(
                        expected, (x, y), pinned_xid=target_xid, expected_acc_pid=expected_acc_pid
                    )
                self._require_at(x, y)
                clicked = self._layer_app(x, y) if self.scope is not None else None
                self._move(x, y)
                if expected is not None:
                    # Recheck actual pointer destination after warp under the same server grab (H4).
                    ptr = self.root.query_pointer()
                    pinned_xid = self._require_pointer_expected(
                        expected,
                        (int(ptr.root_x), int(ptr.root_y)),
                        pinned_xid=pinned_xid,
                        expected_acc_pid=expected_acc_pid,
                    )
                self._button(1)
            # The click may move the focus: the keys go to the app in front
            # then, which must be approved and must not change while typing.
            if expected is not None:
                deadline = time.monotonic() + WINDOW_SETTLE_S
                while time.monotonic() < deadline:
                    if self._lock_state()[0] != "unlocked":
                        break
                    act_id = self._active_window_identity(verified_pid_only=True)
                    foc_id = self._focus_window_identity(verified_pid_only=True)
                    if (
                        act_id is not None
                        and foc_id is not None
                        and act_id["xid"] == foc_id["xid"] == pinned_xid
                        and window_matches_expected(expected, foc_id) is None
                    ):
                        break
                    time.sleep(WINDOW_SETTLE_STEP_S)
                with self._grabbed(force=True):
                    pinned_xid, pinned_proc, _ = self._require_expected_window(expected, pinned_xid=pinned_xid)
            self._front_after_click(clicked)
            focus = self._focus_after_click(clicked)
        else:
            if expected is not None:
                with self._grabbed(force=True):
                    pinned_xid, pinned_proc, _ = self._require_expected_window(expected)
            self._check_front(None)
            focus = self._check_keys(None)
        # The recipient is fixed before any remap. Every character is then
        # checked against it with the server held, after its keys were
        # remapped, and injected before the server is let go: no focus change
        # or keyboard grab can slip between check and key.
        if not keysyms:
            return {"typed": 0}
        for segment in self._segments(keysyms):
            remapped = (
                {}
                if expected is not None
                else self._remap(list(dict.fromkeys(k for k in segment if k not in self.keymap)))
            )
            try:
                for keysym in segment:
                    with self._grabbed(force=expected is not None):
                        if expected is not None:
                            # Lock + active/passive grab + live keymap + modifiers + owner-chain check under ONE grab (H1, M4).
                            pinned_xid, pinned_proc, live_key = self._require_expected_window(
                                expected,
                                pinned_xid=pinned_xid,
                                pinned_proc=pinned_proc,
                                keysym=keysym,
                            )
                            assert live_key is not None
                            code, index = live_key
                        else:
                            code, index = self._code_of(keysym, remapped)
                        focus = self._check_keys(focus)
                        self._tap(code, index, shift_held=False)
                        self.d.sync()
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
            if self.scope is not None:
                reason = system_shortcut(modifiers, main)
                if reason:
                    raise refused(
                        f"key combination {json.dumps(str(raw))[:66]} is {reason} that the system handles, not the app in front"
                    )
        if self.scope is not None:
            supers = super_keycodes(self.d.get_modifier_mapping())
            for raw, (modifiers, main) in zip(req["keys"], plans):
                codes = [self.keymap[k][0] for k in modifiers + [main] if k in self.keymap]
                if any(code in supers for code in codes):
                    raise refused(
                        f"key combination {json.dumps(str(raw))[:66]} is a Super key shortcut that the system handles, not the app in front"
                    )
        self._check_front(None)
        # The recipient is fixed before any remap, and every combination holds to it.
        focus = self._check_keys(None)
        for modifiers, main in plans:
            codes = [self.keymap[m][0] for m in modifiers]
            shift_held = any(m in shift_syms for m in modifiers)
            remapped = self._remap([main] if main not in self.keymap else [])
            try:
                # Checked against the input focus with the server held, and
                # the whole combination injected before it is let go.
                with self._grabbed():
                    focus = self._check_keys(focus)
                    try:
                        for code in codes:
                            self._fake_key(code, True)
                        code, index = self._code_of(main, remapped)
                        self._tap(code, index, shift_held)
                    finally:
                        for code in reversed(codes):
                            self._fake_key(code, False)
                        self.d.sync()
            finally:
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

    def _active_window(self, strict: bool = False) -> Any:
        """The window in front: _NET_ACTIVE_WINDOW, else the input focus."""
        prop = read_bounded_property(self.root, self.atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW, 4)
        if prop is not None:
            if strict:
                if getattr(prop, "bytes_after", 0) > 0:
                    return None
                fmt = getattr(prop, "format", None)
                if fmt is not None and fmt != 32:
                    return None
            if len(prop.value) and prop.value[0]:
                return self.d.create_resource_object("window", int(prop.value[0]))
        focus = self.d.get_input_focus().focus
        if isinstance(focus, int) or focus.id == self.root.id:
            return None  # X.NONE or X.PointerRoot: nothing has the focus
        return focus

    def _client_in_frame_status(self, frame: Any) -> Tuple[str, Any]:
        """Search inside a WM frame for a single client carrying WM_STATE.

        Returns `("ok", client_or_None)` when the entire frame was inspected cleanly
        (0 or 1 client), or `("incomplete", None)` when limits or ambiguity prevented
        proving completeness (M5)."""
        wm_state = self.atom("WM_STATE")
        queue: List[Tuple[Any, int]] = [(frame, 0)]
        found: List[Any] = []
        visited = 0
        while queue:
            if visited >= MAX_FRAME_WINDOWS:
                return ("incomplete", None)
            window, depth = queue.pop(0)
            visited += 1
            if window is not frame and read_bounded_property(window, wm_state, X.AnyPropertyType, 4) is not None:
                found.append(window)
                if len(found) > 1:
                    return ("incomplete", None)
                continue
            children = window.query_tree().children
            if children and depth >= MAX_FRAME_DEPTH:
                return ("incomplete", None)
            queue.extend((child, depth + 1) for child in children)
        return ("ok", found[0] if len(found) == 1 else None)

    def _client_in_frame(self, frame: Any) -> Any:
        """The one client window inside a window manager frame, or None."""
        return self._client_in_frame_status(frame)[1]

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
                wm_class = self._read_wm_class_bounded(client) if client is not None else None
        except xerror.XError:
            return None  # a window went away
        return app_from_wm_class(wm_class)

    def _wm_class_up(self, window: Any) -> Any:
        """WM_CLASS of `window` or its nearest ancestor that has one, else None."""
        for _ in range(MAX_ANCESTORS):
            if window is None or window.id == self.root.id:
                return None
            wm_class = self._read_wm_class_bounded(window)
            if wm_class:
                return wm_class
            parent = window.query_tree().parent
            window = None if isinstance(parent, int) else parent
        return None

    # -- desk contract v3 (P2-05x) -----------------------------------------

    def _supported(self, name: str) -> bool:
        """Does the window manager list `name` in _NET_SUPPORTED?"""
        supported = self.root.get_full_property(self.atom("_NET_SUPPORTED"), Xatom.ATOM)
        return supported is not None and self.atom(name) in supported.value

    def _wm_running(self) -> bool:
        """Is an EWMH window manager running (_NET_SUPPORTING_WM_CHECK)?"""
        check = self.root.get_full_property(self.atom("_NET_SUPPORTING_WM_CHECK"), Xatom.WINDOW)
        return check is not None and len(check.value) > 0 and int(check.value[0]) != 0

    def _locked(self) -> Optional[str]:
        """Why the screen counts as locked, or None.

        xscreensaver says LOCK in _SCREENSAVER_STATUS on the root window, and
        the other lockers put a window of their own over the whole screen on
        top of everything. A blanked screen without a locker is not locked:
        input wakes it. Windows that do not cover the whole screen (a
        notification above the locker) are looked past."""
        status = self.root.get_full_property(self.atom("_SCREENSAVER_STATUS"), X.AnyPropertyType)
        if status is not None and len(status.value) and int(status.value[0]) == self.atom("LOCK"):
            return "xscreensaver"
        looked = 0
        for window in reversed(self.root.query_tree().children):
            if window.id in self.own_windows:
                continue
            try:
                if window.get_attributes().map_state != X.IsViewable:
                    continue
                looked += 1
                if looked > MAX_TOPLEVELS:
                    return None  # bounded: a locker sits near the top anyway
                geometry = window.get_geometry()
                client = self._client_of(window)
                wm_class = client.get_wm_class() if client is not None else None
            except xerror.XError:
                continue
            covers = (
                geometry.x <= 0
                and geometry.y <= 0
                and geometry.x + geometry.width >= self.width
                and geometry.y + geometry.height >= self.height
            )
            if not covers:
                continue  # a popup or notification above the locker
            names = [c.lower() for c in (wm_class or ()) if c]
            locker = next((n for n in names if n in LOCKER_CLASSES), None)
            # The top-most window that covers the whole screen decides.
            return locker
        return None

    def _require_unlocked(self) -> None:
        locker = self._locked()
        if locker is not None:
            raise unavailable(f"the screen is locked ({clip(locker, 60)})", "locked")

    def _scale(self) -> float:
        """Xft.dpi / 96 from RESOURCE_MANAGER, else 1."""
        prop = self.root.get_full_property(self.atom("RESOURCE_MANAGER"), Xatom.STRING)
        if prop is None:
            return 1.0
        raw = prop.value if isinstance(prop.value, bytes) else bytes(prop.value)
        match = re.search(rb"^Xft\.dpi:\s*([0-9]+(?:\.[0-9]+)?)\s*$", raw, re.MULTILINE)
        if match is None:
            return 1.0
        dpi = float(match.group(1))
        return round(dpi / 96.0, 3) if 24.0 <= dpi <= 960.0 else 1.0

    def op_session(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        locker = self._locked()
        return {
            "display": os.environ.get("DISPLAY", ""),
            "width": self.width,
            "height": self.height,
            "scale": self._scale(),
            "locked": locker is not None,
            **({"lockedBy": clip(locker, 60)} if locker else {}),
            "atspi": self.atspi_error is None,
        }

    # Windows ---------------------------------------------------------------

    def _issue_window_ref(self, window: Any) -> None:
        """Remember that a reply hands out `window`'s `w<id>` ref."""
        self.window_refs.pop(window.id, None)
        self.window_refs[window.id] = None
        while len(self.window_refs) > MAX_WINDOW_REFS:
            del self.window_refs[next(iter(self.window_refs))]

    def _window_of_ref(self, ref: str) -> Any:
        """The client window a `w<id>` ref names, if this helper handed the
        ref out and the window is still a client. Any other `w<id>` is
        unknown, with the message a version 2 caller always got for it."""
        match = WINDOW_REF.fullmatch(ref)
        wid = int(match.group(1)) if match else -1
        if wid not in self.window_refs:
            raise not_found(f"ref {ref} is unknown; take a snapshot first", 0)
        for window in self._client_windows():
            if window.id == wid:
                return window
        raise not_found(f"ref {ref} is no longer a window on this desk", 0)

    def _matching_windows(self, app: str, title: Optional[str]) -> List[Any]:
        """Client windows whose WM_CLASS names `app` and whose title holds
        `title` (both case-insensitive), as `focus_window` matches them."""
        wanted = app.lower()
        found: List[Any] = []
        for window in self._client_windows():
            try:
                wm_class = window.get_wm_class() or ()
                if not wm_class_matches(wanted, wm_class):
                    continue
                if title is not None and title.lower() not in self._title(window).lower():
                    continue
            except xerror.XError:
                continue
            found.append(window)
        return found

    def _front_client_id(self) -> Optional[int]:
        """The id of the client window in front, or None."""
        start = self._active_window()
        if start is None:
            return None
        try:
            window = start
            for _ in range(MAX_ANCESTORS):
                if window is None or window.id == self.root.id:
                    break
                if window.get_wm_class():
                    return window.id
                parent = window.query_tree().parent
                window = None if isinstance(parent, int) else parent
            client = self._client_in_frame(start)
        except xerror.XError:
            return None
        return client.id if client is not None else None

    def _net_states(self, window: Any) -> set:
        prop = window.get_full_property(self.atom("_NET_WM_STATE"), Xatom.ATOM)
        return set(prop.value) if prop is not None else set()

    def _window_state(self, window: Any) -> str:
        states = self._net_states(window)
        wm_state = window.get_full_property(self.atom("WM_STATE"), X.AnyPropertyType)
        iconic = wm_state is not None and len(wm_state.value) and int(wm_state.value[0]) == 3
        if iconic or self.atom("_NET_WM_STATE_HIDDEN") in states:
            return "minimized"
        if window.get_attributes().map_state != X.IsViewable and not self._wm_running():
            return "minimized"  # unmapped by window_state on a desk without a window manager
        maximized = {self.atom("_NET_WM_STATE_MAXIMIZED_VERT"), self.atom("_NET_WM_STATE_MAXIMIZED_HORZ")}
        if maximized <= states:
            return "maximized"
        return "normal"

    def _window_bounds(self, window: Any) -> Dict[str, int]:
        """The window's box on the root window, window manager frame included
        when the window manager says how big it is (_NET_FRAME_EXTENTS)."""
        geometry = window.get_geometry()
        origin = window.translate_coords(self.root, 0, 0)
        x, y, w, h = -origin.x, -origin.y, geometry.width, geometry.height
        extents = window.get_full_property(self.atom("_NET_FRAME_EXTENTS"), Xatom.CARDINAL)
        if extents is not None and len(extents.value) == 4:
            left, right, top, bottom = (int(v) for v in extents.value)
            x, y, w, h = x - left, y - top, w + left + right, h + top + bottom
        return {"x": x, "y": y, "w": w, "h": h}

    def _window_info(self, window: Any, front: Optional[int]) -> Optional[Dict[str, Any]]:
        """One window as list_windows reports it, or None without WM_CLASS."""
        app = app_from_wm_class(window.get_wm_class())
        if app is None:
            return None
        info: Dict[str, Any] = {
            "ref": f"w{window.id}",
            "app": app["name"],
            "title": clip(self._title(window), MAX_WINDOW_TITLE),
            "bounds": self._window_bounds(window),
            "state": self._window_state(window),
            "focused": front is not None and window.id == front,
        }
        if app.get("instance"):
            info["instance"] = app["instance"]
        pid = self._pid_of(window)
        if pid is not None:
            info["pid"] = pid
        return info

    def _require_app_in_scope(self, app: str) -> None:
        """With a scope, refuse an `app` argument outside it before any window
        is looked up, so the answer never tells whether another app has a
        window with a given title."""
        if self.scope is not None and app.strip().lower() not in self.scope:
            raise refused(f"app '{clip(app, MAX_NAME)}' is not on the allow list")

    def _require_window_in_scope(self, window: Any) -> None:
        if self.scope is None:
            return
        app = app_from_wm_class(window.get_wm_class())
        if not scope_allows(self.scope, app):
            raise not_on_allow_list(app)

    def op_list_windows(self, req: Dict[str, Any]) -> Dict[str, Any]:
        wanted = req.get("app")
        if wanted is not None and (not isinstance(wanted, str) or not wanted.strip() or len(wanted) > MAX_SCOPE_APP):
            raise not_found(f"app must be a WM_CLASS name of 1 to {MAX_SCOPE_APP} characters")
        front = self._front_client_id()
        windows: List[Dict[str, Any]] = []
        truncated = False
        for window in self._client_windows():
            try:
                wm_class = window.get_wm_class() or ()
                if wanted is not None and not wm_class_matches(wanted, wm_class):
                    continue
                info = self._window_info(window, front)
            except xerror.XError:
                continue  # it went away while we looked
            if info is None:
                continue
            if self.scope is not None and not scope_allows(self.scope, app_from_wm_class(wm_class)):
                continue  # windows of other apps are not shown (BOFF-18156)
            if len(windows) >= MAX_WINDOWS:
                truncated = True
                break
            windows.append(info)
        return {"windows": windows, "truncated": truncated}

    def _send_root_message(self, window: Any, kind: str, data: List[int]) -> None:
        message = xevent.ClientMessage(
            window=window, client_type=self.atom(kind), data=(32, (data + [0] * 5)[:5])
        )
        self.root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)

    def _closable(self, window: Any, via_wm: bool) -> bool:
        """Can `window` be closed politely? Only a client that takes
        WM_DELETE_WINDOW can, whoever sends the close: a window manager
        that supports _NET_CLOSE_WINDOW may still disconnect a client that
        lacks the protocol, losing its unsaved work (BOFF-18393)."""
        del via_wm  # the client's protocol decides, not the route
        protocols = window.get_full_property(self.atom("WM_PROTOCOLS"), Xatom.ATOM)
        return protocols is not None and self.atom("WM_DELETE_WINDOW") in protocols.value

    def _close(self, window: Any, via_wm: bool) -> None:
        """A polite close: _NET_CLOSE_WINDOW through the window manager, else
        WM_DELETE_WINDOW to the client. Never a forced kill."""
        if via_wm:
            self._send_root_message(window, "_NET_CLOSE_WINDOW", [X.CurrentTime, 2])
            return
        delete = self.atom("WM_DELETE_WINDOW")
        message = xevent.ClientMessage(
            window=window,
            client_type=self.atom("WM_PROTOCOLS"),
            data=(32, [delete, X.CurrentTime, 0, 0, 0]),
        )
        window.send_event(message, event_mask=0)

    def op_close_app(self, req: Dict[str, Any]) -> Dict[str, Any]:
        app = str(req["app"])
        title = req.get("title")
        self._require_app_in_scope(app)
        windows = self._matching_windows(app, None if title is None else str(title))
        if not windows:
            raise not_found(
                f"no window of {json.dumps(app)[:60]}"
                + (f" titled {json.dumps(title)[:60]}" if title else ""),
                0,
            )
        # Every window is checked (scope, a polite way to close it) before any
        # is closed, so the action never stops half way.
        via_wm = self._supported("_NET_CLOSE_WINDOW")
        survivors = []
        for window in windows:
            self._require_window_in_scope(window)
            try:
                closable = self._closable(window, via_wm)
            except xerror.XError:
                continue  # it closed on its own meanwhile
            if not closable:
                raise unsupported(
                    "a window of the app does not accept a polite close, and there is no forced close"
                )
            survivors.append(window)
        windows = survivors
        for window in windows:
            try:
                self._close(window, via_wm)
            except xerror.XError:
                continue  # it closed on its own
        self.d.sync()
        return {"closed": len(windows)}

    def _set_state(self, window: Any, state: str) -> None:
        wm = self._wm_running()
        current = self._window_state(window)
        maximized = [self.atom("_NET_WM_STATE_MAXIMIZED_VERT"), self.atom("_NET_WM_STATE_MAXIMIZED_HORZ")]
        if state == "minimized":
            if wm:
                # ICCCM 4.1.4: ask the window manager to iconify it.
                self._send_root_message(window, "WM_CHANGE_STATE", [3])
            else:
                self.hidden[window.id] = window
                window.unmap()
            return
        if current == "minimized":
            # Mapping an iconic window asks for the normal state (ICCCM 4.1.4).
            self.hidden.pop(window.id, None)
            window.map()
        if not wm:
            # Nobody else keeps _NET_WM_STATE, so the desk keeps it itself.
            states = self._net_states(window)
            if state == "maximized" and not set(maximized) <= states:
                bounds = self._window_bounds(window)
                self.restore[window.id] = (bounds["x"], bounds["y"], bounds["w"], bounds["h"])
                window.configure(x=0, y=0, width=self.width, height=self.height)
                states |= set(maximized)
            elif state == "normal" and set(maximized) <= states:
                saved = self.restore.pop(window.id, None)
                if saved is not None:
                    window.configure(x=saved[0], y=saved[1], width=saved[2], height=saved[3])
                states -= set(maximized)
            window.change_property(self.atom("_NET_WM_STATE"), Xatom.ATOM, 32, sorted(states))
            return
        if self._supported("_NET_WM_STATE"):
            action = 1 if state == "maximized" else 0  # _NET_WM_STATE_ADD / _REMOVE
            self._send_root_message(window, "_NET_WM_STATE", [action, maximized[0], maximized[1], 2])
        elif state == "maximized":
            raise unsupported("the window manager cannot maximize windows (_NET_WM_STATE)")

    def op_window_state(self, req: Dict[str, Any]) -> Dict[str, Any]:
        state = req["state"]
        if state not in WINDOW_STATES:
            raise not_found("state must be normal, minimized or maximized")
        title = req.get("title")
        self._require_app_in_scope(str(req["app"]))
        window = self._find_window(str(req["app"]), None if title is None else str(title))
        self._require_window_in_scope(window)
        self._set_state(window, state)
        self.d.sync()
        deadline = time.monotonic() + STATE_SETTLE_S
        while self._window_state(window) != state and time.monotonic() < deadline:
            time.sleep(WINDOW_SETTLE_STEP_S)
        info = self._window_info(window, self._front_client_id())
        return {"windows": [info] if info is not None else []}

    # Elements: get and highlight ----------------------------------------------

    def _client_at(self, x: int, y: int) -> Any:
        """The client window of the top-most viewable window at (x, y)."""
        self._in_screen(x, y)
        for window in reversed(self.root.query_tree().children):
            if window.id in self.own_windows:
                continue
            try:
                attrs = window.get_attributes()
                if attrs.map_state != X.IsViewable or attrs.win_class == X.InputOnly:
                    continue
                g = window.get_geometry()
                if not (g.x <= x < g.x + g.width + 2 * g.border_width and g.y <= y < g.y + g.height + 2 * g.border_width):
                    continue
                client = self._client_of(window)
            except xerror.XError:
                continue
            if client is None:
                raise not_found(f"no app window at {x},{y}", 0)
            return client
        raise not_found(f"no window at {x},{y}", 0)

    def _resolve(self, target: Dict[str, Any]) -> Tuple[str, Any]:
        """("acc", accessible) or ("window", client window) for a target,
        without acting on it (no focus, no raise), checked against the scope."""
        kind = target.get("by")
        if kind == "ref":
            ref = str(target["ref"])
            if WINDOW_REF.fullmatch(ref):
                window = self._window_of_ref(ref)
                self._require_window_in_scope(window)
                return "window", window
            acc = self.refs.get(ref)
            if acc is None:
                raise not_found(f"ref {ref} is unknown; take a snapshot first", 0)
            try:
                with ATSPI_LOCK:
                    states = _states(acc)
                    if _has(states, "DEFUNCT"):
                        raise not_found(f"ref {ref} is gone; take a new snapshot", 0)
            except OpError:
                raise
            except Exception:  # noqa: BLE001 - the element went away
                raise not_found(f"ref {ref} is gone; take a new snapshot", 0) from None
            if self.scope is not None:
                with ATSPI_LOCK:
                    self._require_acc_in_scope(acc)
            return "acc", acc
        if kind == "window":
            title = target.get("title")
            self._require_app_in_scope(str(target["app"]))
            window = self._find_window(str(target["app"]), None if title is None else str(title))
            self._require_window_in_scope(window)
            return "window", window
        if kind == "point":
            window = self._client_at(int(target["x"]), int(target["y"]))
            self._require_window_in_scope(window)
            return "window", window
        raise unsupported("this desk resolves ref, point and window targets only")

    def _acc_top_frame_title(self, acc: Any) -> Optional[str]:
        """Title of `acc`'s owning AT-SPI top-level frame/window, or None."""
        cur = acc
        for _ in range(MAX_TREE_DEPTH):
            if cur is None:
                return None
            try:
                if role_name(cur) in WINDOW_ROLES:
                    return (cur.get_name() or "").strip() or None
                cur = cur.get_parent()
            except Exception:  # noqa: BLE001
                return None
        return None

    def _next_ref_id(self) -> str:
        """Unified monotonic ref allocator across snapshot, tree, and find (M10)."""
        self._ref_seq = getattr(self, "_ref_seq", 0) + 1
        return f"e{self._ref_seq}"

    def _all_viewable_clients(self) -> Optional[List[Any]]:
        """Enumerate ALL viewable top-level client windows (including unmanaged/override-redirect
        windows omitted from `_NET_CLIENT_LIST`), returning None when enumeration is incomplete (M11)."""
        try:
            children = self.root.query_tree().children
        except xerror.XError:
            return None
        if len(children) > MAX_SCAN_WINDOWS:
            return None
        clients: List[Any] = []
        seen: set = set()
        for win in children:
            if win.id in self.own_windows:
                continue
            try:
                if win.get_attributes().map_state != X.IsViewable:
                    continue
                if self._read_wm_class_bounded(win):
                    client = win
                else:
                    # An unframed window with WM_STATE whose WM_CLASS was rejected/missing
                    # is still a live client: treat enumeration as incomplete (M5).
                    if read_bounded_property(win, self.atom("WM_STATE"), X.AnyPropertyType, 4) is not None:
                        return None
                    status, client = self._client_in_frame_status(win)
                    if status != "ok":
                        # Incomplete or ambiguous frame traversal: fail closed (M5).
                        return None
                    if client is None:
                        # Proven non-client window (e.g. InputOnly leaf): skip cleanly (M5).
                        continue
            except WINDOW_GONE:
                continue
            except xerror.XError:
                return None
            if client.id not in seen:
                seen.add(client.id)
                clients.append(client)
        return clients

    def _window_for_acc(
        self, acc: Any, box: Optional[Tuple[int, int, int, int]] = None, verified_only: bool = False
    ) -> Any:
        """Correlate an AT-SPI accessible to ONE verified owning X client window (M8, M11).

        Returns None when window enumeration is incomplete or ownership is ambiguous."""
        try:
            pid = _process_id(acc.get_application())
        except Exception:  # noqa: BLE001
            pid = None
        if pid is None:
            return None
        frame_title = self._acc_top_frame_title(acc)
        pid_of = self._verified_pid_of if verified_only else (lambda w: self._verified_pid_of(w) or self._pid_of(w))
        all_clients = self._all_viewable_clients()
        if all_clients is None:
            return None
        same_pid = []
        for window in all_clients:
            try:
                if pid_of(window) == pid:
                    same_pid.append(window)
            except xerror.XError:
                continue
        if frame_title is not None:
            exact = [w for w in same_pid if self._title(w).strip() == frame_title]
            if len(exact) != 1:
                return None
            return exact[0]
        if len(same_pid) == 1:
            return same_pid[0]
        return None

    def _require_acc_in_scope(self, acc: Any) -> None:
        """An element may be read or outlined only when its correlated owning window
        belongs to an approved app (BOFF-18156, M12)."""
        assert self.scope is not None
        try:
            box = _extents(acc)
        except Exception:  # noqa: BLE001
            box = None
        owner = self._window_for_acc(acc, box)
        if owner is not None:
            self._require_window_in_scope(owner)
            return
        raise refused(f"app '{describe_app(None)}' is not on the allow list")

    def _match_window_meta(self, window: Any) -> Optional[Dict[str, str]]:
        """Verified EWMH / WM_CLASS / `/proc/<pid>/exe` metadata for `DeskMatch.window` (M10).

        Uses the exact same verified identity path as `op_type(expectedWindow)` so
        bindings round-trip accurately; omits any field that contains unsafe chars
        or exceeds length limits rather than mutating it into a non-matching string."""
        ident = self._window_identity(window, verified_pid_only=True)
        if ident is None:
            return None
        limits = {"app": MAX_SCOPE_APP, "title": MAX_WINDOW_TITLE, "processName": 256, "className": 256}
        meta: Dict[str, str] = {}
        for key, limit in limits.items():
            val = ident.get(key)
            if (
                isinstance(val, str)
                and val.strip()
                and len(val.strip()) <= limit
                and not has_unsafe_display_char(val.strip())
            ):
                meta[key] = val.strip()
        if "app" not in meta or "processName" not in meta:
            return None
        return meta

    def _acc_match(self, ref: str, acc: Any, window: Any = None) -> Dict[str, Any]:
        states = _states(acc)
        box = _extents(acc)
        if box is None:
            raise not_found(f"ref {ref} has no position on screen")
        match: Dict[str, Any] = {
            "ref": ref,
            "role": role_name(acc),
            "enabled": _has(states, "ENABLED") and _has(states, "SENSITIVE"),
            "visible": _has(states, "SHOWING"),
            "bounds": {"x": box[0], "y": box[1], "w": box[2], "h": box[3]},
        }
        name = clip(acc.get_name(), MAX_NAME)
        if name:
            match["name"] = name
        owner = window if window is not None else self._window_for_acc(acc, box)
        if owner is not None:
            if self.scope is not None:
                self._require_window_in_scope(owner)
            meta = self._match_window_meta(owner)
            if meta:
                match["window"] = meta
        return match

    def _window_match(self, window: Any) -> Dict[str, Any]:
        match: Dict[str, Any] = {
            "ref": f"w{window.id}",
            "role": "frame",
            "enabled": True,
            "visible": window.get_attributes().map_state == X.IsViewable,
            "bounds": self._window_bounds(window),
        }
        title = clip(self._title(window), MAX_NAME)
        if title:
            match["name"] = title
        wm_class = window.get_wm_class()
        if wm_class and wm_class[-1]:
            match["className"] = clip(wm_class[-1], MAX_NAME)
        meta = self._match_window_meta(window)
        if meta:
            match["window"] = meta
        return match

    def _register_ref(self, acc: Any) -> str:
        """Store `acc` in the bounded ref cache (`MAX_REFS`), evicting oldest entries (M10, M13)."""
        existing = self._ref_for(acc, {})
        if existing:
            return existing
        ref = self._next_ref_id()
        self.refs[ref] = acc
        while len(self.refs) > MAX_REFS:
            self.refs.pop(next(iter(self.refs)), None)
        return ref

    def _acc_at_point(
        self, x: int, y: int, pid: Optional[int], window_title: Optional[str] = None
    ) -> Optional[Any]:
        """Deepest showing AT-SPI accessible containing `(x, y)` inside `pid`'s
        matching window frame (M12), if any."""
        if Atspi is None or pid is None:
            return None
        best: Optional[Tuple[int, Any]] = None
        wanted_title = window_title.strip() if isinstance(window_title, str) and window_title.strip() else None

        def visit(node: Any, role: str, _name: str, _app: str, title: str, npid: Optional[int]) -> bool:
            nonlocal best
            if npid != pid:
                return True
            if wanted_title is not None and title.strip() != wanted_title:
                return True
            if role not in INTERACTIVE_ROLES and role not in READABLE_ROLES:
                return True
            box = _extents(node)
            if box is None:
                return True
            bx, by, bw, bh = box
            if bx <= x < bx + bw and by <= y < by + bh:
                area = bw * bh
                if best is None or area <= best[0]:
                    best = (area, node)
            return True

        with ATSPI_LOCK:
            walk_showing(visit, max_nodes=MAX_NODES)
        return best[1] if best is not None else None

    def op_find(self, req: Dict[str, Any]) -> Dict[str, Any]:
        max_matches = req.get("max", FIND_MAX_DEFAULT)
        if (
            not isinstance(max_matches, int)
            or isinstance(max_matches, bool)
            or not 1 <= max_matches <= FIND_MAX
        ):
            raise not_found(f"max must be 1 to {FIND_MAX}")
        target = req["target"]
        kind = target.get("by")
        if kind == "window":
            app = str(target["app"])
            title = target.get("title")
            self._require_app_in_scope(app)
            windows = self._matching_windows(app, None if title is None else str(title))
            allowed = []
            for window in windows:
                self._require_window_in_scope(window)
                allowed.append(window)
            truncated = len(allowed) > max_matches
            chosen = allowed[:max_matches]
            matches = [self._window_match(w) for w in chosen]
            for w in chosen:
                self._issue_window_ref(w)
            return {"matches": matches, "truncated": truncated}
        if kind == "ref":
            try:
                resolved_kind, found = self._resolve(target)
            except OpError as exc:
                if exc.code == "TARGET_NOT_FOUND":
                    return {"matches": [], "truncated": False}
                raise
            if resolved_kind == "acc":
                try:
                    with ATSPI_LOCK:
                        match = self._acc_match(self._ref_for(found, target), found)
                except OpError as exc:
                    if exc.code == "TARGET_NOT_FOUND":
                        return {"matches": [], "truncated": False}
                    raise
                except Exception:  # noqa: BLE001 - element went away
                    return {"matches": [], "truncated": False}
                return {"matches": [match], "truncated": False}
            self._issue_window_ref(found)
            return {"matches": [self._window_match(found)], "truncated": False}
        if kind == "point":
            x, y = int(target["x"]), int(target["y"])
            try:
                # Use XShape-aware pointer_clients instead of rectangular _client_at (M8).
                candidates = self._pointer_clients(x, y)
            except OpError:
                return {"matches": [], "truncated": False}
            unique_clients = [c for c in candidates if c is not None]
            if not unique_clients or len({c.id for c in unique_clients}) != 1 or any(c is None for c in candidates):
                return {"matches": [], "truncated": False}
            window = unique_clients[0]
            self._require_window_in_scope(window)
            pid = self._verified_pid_of(window)
            win_title = self._title(window)
            # Only associate an AT-SPI element when complete root-tree enumeration proves `window`
            # itself (exact XID equality!) is the unique viewable client of `pid` with this title (M8, M11).
            all_clients = self._all_viewable_clients()
            same_pid_windows = (
                [
                    w for w in all_clients
                    if pid is not None and self._verified_pid_of(w) == pid and (
                        not win_title.strip() or self._title(w).strip() == win_title.strip()
                    )
                ]
                if all_clients is not None
                else None
            )
            acc = (
                self._acc_at_point(x, y, pid, window_title=win_title)
                if same_pid_windows is not None and len(same_pid_windows) == 1 and same_pid_windows[0].id == window.id
                else None
            )
            if acc is not None:
                try:
                    with ATSPI_LOCK:
                        frame_title = self._acc_top_frame_title(acc)
                        if win_title.strip() and frame_title != win_title.strip():
                            owner = None
                        else:
                            owner = window
                        if owner is not None:
                            ref = self._register_ref(acc)
                            match = self._acc_match(ref, acc, window=owner)
                            return {"matches": [match], "truncated": False}
                except Exception:  # noqa: BLE001 - fall back to window match
                    pass
            self._issue_window_ref(window)
            return {"matches": [self._window_match(window)], "truncated": False}
        raise unsupported("this desk resolves ref, point and window targets only")

    def _ref_for(self, acc: Any, target: Dict[str, Any]) -> str:
        if target.get("by") == "ref":
            return str(target["ref"])
        for ref, known in self.refs.items():
            if known == acc:
                return ref
        return ""

    def _acc_state(self, acc: Any) -> Dict[str, str]:
        states = _states(acc)
        out = {
            "enabled": "true" if _has(states, "ENABLED") and _has(states, "SENSITIVE") else "false",
            "visible": "true" if _has(states, "SHOWING") else "false",
            "focused": "true" if _has(states, "FOCUSED") else "false",
        }
        if _has(states, "CHECKABLE") or role_name(acc) in ("check box", "radio button", "toggle button"):
            out["checked"] = "true" if _has(states, "CHECKED") else "false"
        if _has(states, "EXPANDABLE"):
            out["expanded"] = "true" if _has(states, "EXPANDED") else "false"
        if _has(states, "SELECTABLE"):
            out["selected"] = "true" if _has(states, "SELECTED") else "false"
        if _has(states, "EDITABLE"):
            out["editable"] = "true"
        return out

    def _acc_attributes(self, acc: Any, names: Optional[List[str]]) -> Dict[str, str]:
        try:
            raw = acc.get_attributes() or {}
        except Exception:  # noqa: BLE001 - an element without attributes
            raw = {}
        out: Dict[str, str] = {}
        for key in sorted(raw):
            if names is not None and key not in names:
                continue
            if len(out) >= MAX_ATTRIBUTES:
                break
            out[clip(str(key), MAX_ATTRIBUTE_NAME)] = clip(str(raw[key]), MAX_VALUE)
        return out

    def _get_acc(self, acc: Any, what: str, names: Optional[List[str]]) -> Any:
        role = role_name(acc)
        name = clip(acc.get_name(), MAX_VALUE)
        secret = _is_secret(acc, role, name)
        if what == "name":
            return name
        if what == "bounds":
            box = _extents(acc)
            if box is None:
                raise not_found("the element has no position on screen")
            return {"x": box[0], "y": box[1], "w": box[2], "h": box[3]}
        if what == "state":
            return self._acc_state(acc)
        if what == "attributes":
            return self._acc_attributes(acc, names)
        if secret:
            return None  # never a secret field's value (contract v3 section 5.1)
        if what == "value":
            if role in VALUE_ROLES:
                return clip(_text_of(acc), MAX_VALUE)
            try:
                iface = acc.get_value_iface()
                if iface is not None:
                    return float(Atspi.Value.get_current_value(iface))
            except Exception:  # noqa: BLE001 - no value
                pass
            return None
        # what == "text"
        try:
            iface = acc.get_text_iface()
            if iface is not None:
                count = Atspi.Text.get_character_count(iface)
                return Atspi.Text.get_text(iface, 0, min(count, MAX_GET_TEXT))
        except Exception:  # noqa: BLE001 - fall back to the name
            pass
        return name

    def _get_window(self, window: Any, what: str, names: Optional[List[str]]) -> Any:
        if what in ("name", "text"):
            return clip(self._title(window), MAX_WINDOW_TITLE)
        if what == "value":
            return None
        if what == "state":
            return self._window_state(window)
        if what == "bounds":
            return self._window_bounds(window)
        app = app_from_wm_class(window.get_wm_class())
        attrs: Dict[str, str] = {"app": app["name"] if app else "", "title": clip(self._title(window), MAX_VALUE)}
        if app and app.get("instance"):
            attrs["instance"] = app["instance"]
        pid = self._pid_of(window)
        if pid is not None:
            attrs["pid"] = str(pid)
        return {k: v for k, v in attrs.items() if names is None or k in names}

    @staticmethod
    def _attribute_names(req: Dict[str, Any]) -> Optional[List[str]]:
        names = req.get("attributes")
        if names is None:
            return None
        if (
            not isinstance(names, list)
            or len(names) > MAX_ATTRIBUTES
            or not all(isinstance(n, str) and 0 < len(n) <= MAX_ATTRIBUTE_NAME for n in names)
        ):
            raise not_found(f"attributes must be at most {MAX_ATTRIBUTES} names")
        return names

    def op_get(self, req: Dict[str, Any]) -> Dict[str, Any]:
        what = req["what"]
        if what not in GET_WHATS:
            raise not_found("what must be text, value, name, state, bounds or attributes")
        names = self._attribute_names(req)
        kind, found = self._resolve(req["target"])
        if kind == "acc":
            if Atspi is None:
                raise offline(f"elements need AT-SPI: {self.atspi_error}")
            try:
                with ATSPI_LOCK:
                    return {"value": self._get_acc(found, what, names)}
            except OpError:
                raise
            except Exception:  # noqa: BLE001 - the element went away
                raise not_found("the element is gone; take a new snapshot", 0) from None
        return {"value": self._get_window(found, what, names)}

    def _clear_outline(self) -> None:
        for window in self.outline:
            self.own_windows.discard(window.id)
            try:
                window.destroy()
            except xerror.XError:
                pass
        self.outline = []
        self.outline_until = 0.0
        self.d.flush()

    def expire_outline(self) -> Optional[float]:
        """Remove the outline once its time is up. Returns the seconds left,
        or None when there is no outline."""
        if not self.outline:
            return None
        left = self.outline_until - time.monotonic()
        if left <= 0:
            self._clear_outline()
            return None
        return left

    def _draw_outline(self, box: Dict[str, int], duration_ms: int) -> None:
        """Four click-through, override-redirect strips around `box`."""
        self._clear_outline()
        b = HIGHLIGHT_BORDER
        x, y, w, h = box["x"], box["y"], max(1, box["w"]), max(1, box["h"])
        strips = [
            (x - b, y - b, w + 2 * b, b),
            (x - b, y + h, w + 2 * b, b),
            (x - b, y, b, h),
            (x + w, y, b, h),
        ]
        try:
            pixel = self.screen.default_colormap.alloc_named_color(HIGHLIGHT_COLOUR).pixel
        except Exception:  # noqa: BLE001 - a colour map without that name
            pixel = self.screen.black_pixel
        for sx, sy, sw, sh in strips:
            window = self.root.create_window(
                sx, sy, sw, sh, 0, self.screen.root_depth,
                X.InputOutput, X.CopyFromParent,
                background_pixel=pixel, override_redirect=1,
            )
            self.own_windows.add(window.id)
            self.outline.append(window)
            try:
                from Xlib.ext import shape

                # An empty input region: clicks go through to the app below.
                window.shape_rectangles(shape.SO.Set, shape.SK.Input, X.Unsorted, 0, 0, [])
            except Exception:  # noqa: BLE001 - no SHAPE: the strips sit outside the box anyway
                pass
            window.map()
        self.outline_until = time.monotonic() + duration_ms / 1000.0
        self.d.sync()

    def op_highlight(self, req: Dict[str, Any]) -> Dict[str, Any]:
        duration = req.get("durationMs", HIGHLIGHT_DEFAULT_MS)
        if not isinstance(duration, int) or isinstance(duration, bool) or not 1 <= duration <= HIGHLIGHT_MAX_MS:
            raise not_found(f"durationMs must be 1 to {HIGHLIGHT_MAX_MS}")
        target = req["target"]
        kind, found = self._resolve(target)
        if kind == "acc":
            try:
                with ATSPI_LOCK:
                    match = self._acc_match(self._ref_for(found, target), found)
            except OpError:
                raise
            except Exception:  # noqa: BLE001 - the element went away
                raise not_found("the element is gone; take a new snapshot", 0) from None
        else:
            match = self._window_match(found)
        self._draw_outline(match["bounds"], duration)
        if kind == "window":
            self._issue_window_ref(found)  # the reply hands its `w<id>` out
        return {"matches": [match]}

    # Tree snapshot (snapshot with options) ---------------------------------------

    def _tree_roots(self, req: Dict[str, Any]) -> Tuple[List[Tuple[Any, Optional[int]]], Optional[Any]]:
        """The accessibles a tree snapshot starts from, each with its process
        id, and the X window when the scope names exactly one."""
        # The snapshot's own scope travels as "within": "scope" is the app scope.
        scope_arg = req.get("within")
        desktop = Atspi.get_desktop(0)

        def showing_windows() -> Iterator[Tuple[Any, Any, Optional[int]]]:
            for a in range(desktop.get_child_count()):
                app = desktop.get_child_at_index(a)
                if app is None:
                    continue
                pid = _process_id(app)
                for w in range(app.get_child_count()):
                    window = app.get_child_at_index(w)
                    try:
                        if window is not None and _has(_states(window), "SHOWING"):
                            yield app, window, pid
                    except Exception:  # noqa: BLE001 - a window closing mid-walk
                        continue

        def for_x_window(xwin: Any) -> Tuple[List[Tuple[Any, Optional[int]]], Optional[Any]]:
            """The AT-SPI frame of an X window: same process and the same
            title, else the one showing frame of that process whose name and
            the title contain one another, else that process's only frame."""
            pid = self._pid_of(xwin)
            if pid is None:
                return [], xwin
            title = self._title(xwin)
            frames = [(window, wpid) for _app, window, wpid in showing_windows() if wpid == pid]
            names = [(f, (f[0].get_name() or "")) for f in frames]
            exact = [f for f, name in names if name == title]
            if exact:
                return exact, xwin
            near = [f for f, name in names if name and title and (name in title or title in name)]
            if len(near) == 1:
                return near, xwin
            return (frames if len(frames) == 1 else []), xwin

        if isinstance(scope_arg, dict) and "target" in scope_arg:
            kind, found = self._resolve(scope_arg["target"])
            if kind == "acc":
                try:
                    pid = _process_id(found.get_application())
                except Exception:  # noqa: BLE001
                    pid = None
                return [(found, pid)], None
            return for_x_window(found)
        app = scope_arg.get("app") if isinstance(scope_arg, dict) else None
        title = scope_arg.get("title") if isinstance(scope_arg, dict) else None
        if app is not None or title is not None:
            if app is not None:
                self._require_app_in_scope(str(app))
                windows = self._matching_windows(str(app), None if title is None else str(title))
            else:
                # Only approved apps' windows are searched by title.
                windows = [
                    w
                    for w in self._client_windows()
                    if (self.scope is None or scope_allows(self.scope, app_from_wm_class(w.get_wm_class())))
                    and str(title).lower() in self._title(w).lower()
                ]
            if not windows:
                raise not_found(
                    "no window"
                    + (f" of {json.dumps(str(app))[:60]}" if app is not None else "")
                    + (f" titled {json.dumps(str(title))[:60]}" if title is not None else ""),
                    0,
                )
            for window in windows:
                self._require_window_in_scope(window)
            roots: List[Tuple[Any, Optional[int]]] = []
            for window in windows:
                roots.extend(for_x_window(window)[0])
            return roots, windows[0] if len(windows) == 1 else None
        return [(window, pid) for _app, window, pid in showing_windows()], None

    def op_tree(self, req: Dict[str, Any]) -> Dict[str, Any]:
        if Atspi is None:
            raise offline(f"snapshots need AT-SPI: {self.atspi_error}")
        max_nodes = req.get("maxNodes", DEFAULT_TREE_NODES)
        depth_limit = req.get("depth", MAX_TREE_DEPTH)
        for value, top, label in ((max_nodes, MAX_NODES, "maxNodes"), (depth_limit, MAX_TREE_DEPTH, "depth")):
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= top:
                raise not_found(f"{label} must be 1 to {top}")
        names = self._attribute_names(req)
        scope = self.scope
        layers = self._layers() if scope is not None else []
        refs: Dict[str, Any] = {}
        nodes: List[Dict[str, Any]] = []
        truncated = False
        visited = 0
        with ATSPI_LOCK:
            roots, xwin = self._tree_roots(req)
            for root, pid in roots:
                # (node, depth, nearest included ancestor's ref)
                stack: List[Tuple[Any, int, Optional[str]]] = [(root, 0, None)]
                while stack:
                    node, depth, parent_ref = stack.pop()
                    visited += 1
                    if visited > MAX_MASK_NODES:
                        truncated = True
                        break
                    try:
                        states = _states(node)
                        if not _has(states, "SHOWING") or _has(states, "DEFUNCT"):
                            continue
                        box = _extents(node)
                        ref = parent_ref
                        if box is not None and (scope is None or element_in_scope(layers, scope, box, pid)):
                            if len(nodes) >= max_nodes:
                                truncated = True
                                break
                            ref = self._next_ref_id()
                            role = role_name(node)
                            name = clip(node.get_name(), MAX_NAME)
                            entry: Dict[str, Any] = {
                                "ref": ref,
                                "role": role,
                                "enabled": _has(states, "ENABLED") and _has(states, "SENSITIVE"),
                                "visible": True,
                                "bounds": {"x": box[0], "y": box[1], "w": box[2], "h": box[3]},
                                "depth": depth,
                            }
                            if name:
                                entry["name"] = name
                            if parent_ref is not None:
                                entry["parentRef"] = parent_ref
                            if role in VALUE_ROLES and not _is_secret(node, role, name):
                                value = _text_of(node)
                                if value:
                                    entry["value"] = clip(value, MAX_VALUE)
                            if names is not None:
                                # Only the asked-for AT-SPI attributes (contract v3 section 5.2).
                                entry["attributes"] = self._acc_attributes(node, names)
                            nodes.append(entry)
                            refs[ref] = node
                        if depth >= depth_limit - 1:
                            continue
                        total = node.get_child_count()
                        if total > MAX_CHILDREN:
                            truncated = True
                        children = [node.get_child_at_index(i) for i in range(min(total, MAX_CHILDREN))]
                    except Exception:  # noqa: BLE001 - nodes vanish while we walk
                        continue
                    stack.extend((c, depth + 1, ref) for c in reversed(children) if c is not None)
                if truncated:
                    break
        # Cap ref cache size uniformly across all producers (M10).
        while len(refs) > MAX_REFS:
            refs.pop(next(iter(refs)), None)
        self.refs = refs
        reply: Dict[str, Any] = {"nodes": nodes, "truncated": truncated}
        if xwin is not None:
            try:
                info = self._window_info(xwin, self._front_client_id())
            except xerror.XError:
                info = None
            if info is not None:
                reply["window"] = info
        return reply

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
            elif ev.type == getattr(X, "MappingNotify", 34):
                try:
                    self._load_keymap()
                except xerror.XError:
                    pass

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
        "session": op_session,
        "list_windows": op_list_windows,
        "close_app": op_close_app,
        "window_state": op_window_state,
        "find": op_find,
        "get": op_get,
        "highlight": op_highlight,
        "tree": op_tree,
        "indicator": op_indicator,
        "viewing": op_viewing,
        "recording": op_recording,
        "watch_input": op_watch_input,
        "record_start": op_record_start,
        "record_stop": op_record_stop,
        "pick_cancel": op_pick_cancel,
    }

    # Contract v3 operations: refused while the screen is locked (section 9).
    # The version 2 operations keep their behaviour.
    V3_OPS = frozenset({"find", "list_windows", "close_app", "window_state", "get", "highlight", "tree"})

    def handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        name = str(req.get("op"))
        op = self.OPS.get(name)
        if op is None:
            raise offline(f"unknown operation {json.dumps(req.get('op'))[:40]}")
        if name in ("click", "type", "key", "scroll"):
            with self._pick_lock:
                picking = self._pick_thread is not None and self._pick_thread.is_alive()
            if picking:
                raise unavailable("cannot inject input while pick_point is active", "picking")
        self.scope = parse_scope(req["scope"]) if "scope" in req else None
        try:
            if name in self.V3_OPS:
                self._require_unlocked()
            return op(self, req)
        except (KeyError, TypeError, ValueError) as exc:
            raise not_found(f"malformed request: {str(exc)[:120]}") from None
        finally:
            self.scope = None


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def pick_point_on_display(
    d: Any,
    timeout_ms: int,
    cancel: threading.Event,
    wake_r: Optional[int] = None,
    clock: Callable[[], float] = time.monotonic,
    deadline: Optional[float] = None,
    get_stop_rect: Optional[Callable[[], Optional[Tuple[int, int, int, int]]]] = None,
    on_stop: Optional[Callable[[], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Active pointer grab (`XGrabPointer`) with crosshair cursor that swallows
    the next physical click (`ButtonPress` + matching `ButtonRelease`) so the
    target X11 app never receives either event (M6, M7, M8).

    - Ignores XTEST synthetic clicks when XI2 is available.
    - Clicking the recording Stop button triggers `on_stop()` and cancels the pick.
    - Returns coordinates ONLY after consuming the matching `ButtonRelease` (and
      drains any pressed buttons briefly on Escape/cancel/timeout before ungrabbing).
    - ALWAYS calls `XUngrabPointer` in `finally`."""
    end_at = deadline if deadline is not None else clock() + max(0.001, timeout_ms / 1000.0)
    if cancel.is_set() or clock() >= end_at:
        return None
    root = d.screen().root
    cursor_font: Any = None
    cursor: Any = X.NONE
    grabbed_pointer = False
    grabbed_esc = False
    esc_code = 0
    xi_opcode: Optional[int] = None
    xtest_devices: frozenset = frozenset()
    known_devices: frozenset = frozenset()
    require_xi2 = False
    try:
        if hasattr(d, "has_extension"):
            require_xi2 = True
            try:
                if not d.has_extension("XInputExtension"):
                    return None
                op = d.query_extension("XInputExtension").major_opcode
                ver = xinput.XIQueryVersion(display=d.display, opcode=op, major_version=2, minor_version=2)
                if (int(ver.major_version), int(ver.minor_version)) < (2, 1):
                    return None
                xi_opcode = op
                xtest_devices, known_devices = input_devices_of(d)
                raw_btn_mask = (
                    getattr(xinput, "RawButtonPressMask", 1 << XI_RAW_BUTTON_PRESS)
                    | getattr(xinput, "RawButtonReleaseMask", 1 << XI_RAW_BUTTON_RELEASE)
                )
                root.xinput_select_events(
                    [
                        (xinput.AllMasterDevices, raw_btn_mask),
                        (xinput.AllDevices, 1 << XI_HIERARCHY_CHANGED),
                    ]
                )
            except Exception:  # noqa: BLE001 - fail closed on real display without XI 2.1 (M7)
                return None
        try:
            cursor_font = d.open_font("cursor")
            cursor = cursor_font.create_glyph_cursor(
                cursor_font,
                XC_CROSSHAIR,
                XC_CROSSHAIR + 1,
                (0, 0, 0),
                (65535, 65535, 65535),
            )
        except Exception:  # noqa: BLE001 - minimal X server without cursor font
            cursor = X.NONE
        # Recheck cancel/deadline right before acquiring the active pointer grab (M12).
        if cancel.is_set() or clock() >= end_at:
            return None
        status = root.grab_pointer(
            False,
            X.ButtonPressMask | X.ButtonReleaseMask,
            X.GrabModeAsync,
            X.GrabModeAsync,
            X.NONE,
            cursor,
            X.CurrentTime,
        )
        if status != X.GrabSuccess:
            return None
        grabbed_pointer = True
        try:
            esc_code = d.keysym_to_keycode(XK.string_to_keysym("Escape"))
            if esc_code:
                catch = xerror.CatchError(xerror.BadAccess)
                for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
                    root.grab_key(esc_code, extra, False, X.GrabModeAsync, X.GrabModeAsync, onerror=catch)
                d.sync()
                if not catch.get_error():
                    grabbed_esc = True
        except Exception:  # noqa: BLE001 - escape grab optional if taken
            grabbed_esc = False
        d.sync()

        candidate: Optional[Dict[str, Any]] = None
        candidate_detail: Optional[int] = None
        candidate_source: Optional[int] = None
        candidate_released = False
        release_deadline = 0.0
        # Track every swallowed button (including wheel buttons) for bounded release-only cleanup (M9).
        down_buttons: set = set()
        raw_press_sources: List[Tuple[int, int, int]] = []
        raw_release_sources: List[Tuple[int, int, int]] = []
        aborted = False
        pointer_mapping: List[int] = []
        if hasattr(d, "get_pointer_mapping"):
            try:
                pointer_mapping = [int(b) for b in d.get_pointer_mapping()]
            except Exception:  # noqa: BLE001
                pointer_mapping = []

        def map_physical_button(phys: int) -> int:
            if pointer_mapping and 1 <= phys <= len(pointer_mapping):
                return int(pointer_mapping[phys - 1])
            return phys

        def time_delta_ms(t1: int, t2: int) -> int:
            diff = (int(t1) - int(t2)) & 0xFFFFFFFF
            if diff >= 0x80000000:
                diff -= 0x100000000
            return abs(diff)

        sel: Optional[selectors.BaseSelector] = None
        try:
            x_fd = d.fileno()
        except Exception:  # noqa: BLE001 - fake display in unit tests
            x_fd = None
        if isinstance(x_fd, int) and x_fd >= 0:
            sel = selectors.DefaultSelector()
            sel.register(x_fd, selectors.EVENT_READ, "x")
            if wake_r is not None:
                sel.register(wake_r, selectors.EVENT_READ, "wake")

        def drain_releases() -> None:
            """Bounded release-only cleanup phase: ALWAYS inspects any already-buffered presses
            on the grab connection before deciding whether buttons remain down, then swallows
            releases until all swallowed buttons are released or PICK_CANCEL_DRAIN_S expires (M7, M12)."""
            drain_end = clock() + PICK_CANCEL_DRAIN_S
            scanned_once = False
            while (down_buttons or not scanned_once) and clock() < drain_end:
                scanned_once = True
                while d.pending_events() and clock() < drain_end:
                    ev2 = d.next_event()
                    if getattr(ev2, "send_event", False):
                        continue
                    if ev2.type == X.ButtonPress:
                        down_buttons.add(int(ev2.detail))
                    elif ev2.type == X.ButtonRelease:
                        down_buttons.discard(int(ev2.detail))
                if not down_buttons or sel is None:
                    break
                rem = drain_end - clock()
                if rem > 0:
                    sel.select(min(rem, 0.02))

        try:
            while not cancel.is_set() and not aborted:
                while d.pending_events():
                    limit_now = release_deadline if candidate is not None else end_at
                    if cancel.is_set() or clock() >= limit_now:
                        aborted = True
                        break
                    ev = d.next_event()
                    if ev.type == getattr(X, "MappingNotify", 34) and hasattr(d, "get_pointer_mapping"):
                        try:
                            pointer_mapping = [int(b) for b in d.get_pointer_mapping()]
                        except Exception:  # noqa: BLE001
                            pass
                        # Invalidate pre-remap raw button candidates in stream order (M7).
                        raw_press_sources.clear()
                        raw_release_sources.clear()
                        continue
                    if (
                        xi_opcode is not None
                        and ev.type == GENERIC_EVENT
                        and getattr(ev, "extension", None) == xi_opcode
                    ):
                        revtype = getattr(ev, "evtype", -1)
                        if revtype == XI_HIERARCHY_CHANGED:
                            aborted = True
                            break
                        raw_data = getattr(ev, "data", None)
                        if isinstance(raw_data, (bytes, bytearray)) and len(raw_data) >= RAW_EVENT_HEAD.size:
                            _m, rtime, rdetail, rsource = RAW_EVENT_HEAD.unpack_from(bytes(raw_data))
                            logical_detail = map_physical_button(int(rdetail))
                            if revtype == XI_RAW_BUTTON_PRESS:
                                if len(raw_press_sources) >= 64:
                                    raw_press_sources.pop(0)
                                raw_press_sources.append((logical_detail, int(rtime), int(rsource)))
                            elif revtype == XI_RAW_BUTTON_RELEASE:
                                if len(raw_release_sources) >= 64:
                                    raw_release_sources.pop(0)
                                raw_release_sources.append((logical_detail, int(rtime), int(rsource)))
                        continue
                    if getattr(ev, "send_event", False):
                        continue
                    if ev.type == X.KeyPress and esc_code and ev.detail == esc_code:
                        aborted = True
                        break
                    if ev.type == X.ButtonPress:
                        detail = int(ev.detail)
                        down_buttons.add(detail)
                        button = x11_button_name(detail)
                        if button is None:
                            continue  # wheel button tracked for release drain, not a pick target
                        ev_time = getattr(ev, "time", None)
                        src: Optional[int] = None
                        if require_xi2:
                            src = match_raw_button_source(raw_press_sources, detail, ev_time)
                            if src is None or src in xtest_devices or src not in known_devices:
                                continue  # ignore XTEST, unknown, or ambiguous presses (M7)
                        x = max(-MAX_COORD, min(MAX_COORD, int(ev.root_x)))
                        y = max(-MAX_COORD, min(MAX_COORD, int(ev.root_y)))
                        stop_rect = get_stop_rect() if get_stop_rect is not None else None
                        # Consistent primary-button Stop policy matching normal Controls handler (M6).
                        if stop_rect is not None and detail == 1:
                            bx, by, bw, bh = stop_rect
                            if bx <= x < bx + bw and by <= y < by + bh:
                                if on_stop is not None:
                                    on_stop()
                                aborted = True
                                break
                        if candidate is None:
                            candidate = {"x": x, "y": y, "button": button}
                            candidate_detail = detail
                            candidate_source = src
                            release_deadline = min(end_at, clock() + PICK_RELEASE_WAIT_S)
                    elif ev.type == X.ButtonRelease:
                        detail = int(ev.detail)
                        down_buttons.discard(detail)
                        ev_time = getattr(ev, "time", None)
                        rsrc = match_raw_button_source(raw_release_sources, detail, ev_time) if require_xi2 else None
                        if candidate is not None and detail == candidate_detail:
                            if not require_xi2 or (rsrc is not None and rsrc == candidate_source):
                                candidate_released = True
                # Recheck deadline after draining the queue before returning candidate (M7, M12).
                limit_after = release_deadline if candidate is not None else end_at
                if (
                    candidate is not None
                    and candidate_released
                    and not down_buttons
                    and not aborted
                    and not cancel.is_set()
                    and clock() < limit_after
                ):
                    return candidate
                if aborted or cancel.is_set():
                    break
                now = clock()
                limit = release_deadline if candidate is not None else end_at
                remaining = limit - now
                if remaining <= 0:
                    # Never return coordinates without consuming the matching ButtonRelease (M6).
                    break
                if sel is not None:
                    for key, _ in sel.select(min(remaining, 0.05)):
                        if key.data == "wake" and wake_r is not None:
                            try:
                                os.read(wake_r, 4096)
                            except OSError:
                                pass
                else:
                    # Unit-test path without a real X socket fd.
                    if not d.pending_events():
                        break
            drain_releases()
            return None
        finally:
            if sel is not None:
                sel.close()
    finally:
        if grabbed_pointer:
            try:
                d.ungrab_pointer(X.CurrentTime)
            except Exception:  # noqa: BLE001
                pass
        if grabbed_esc and esc_code:
            try:
                for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
                    root.ungrab_key(esc_code, extra)
            except Exception:  # noqa: BLE001
                pass
        if cursor != X.NONE:
            try:
                cursor.free()
            except Exception:  # noqa: BLE001
                pass
        if cursor_font is not None:
            try:
                cursor_font.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            d.sync()
        except Exception:  # noqa: BLE001
            pass


def pick_point_x11(
    timeout_ms: int,
    cancel: threading.Event,
    wake_r: Optional[int] = None,
    deadline: Optional[float] = None,
    get_stop_rect: Optional[Callable[[], Optional[Tuple[int, int, int, int]]]] = None,
    on_stop: Optional[Callable[[], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Open a dedicated X connection for `pick_point_on_display` and close it in `finally`."""
    pick_d = xdisplay.Display()
    try:
        return pick_point_on_display(
            pick_d,
            timeout_ms,
            cancel,
            wake_r,
            deadline=deadline,
            get_stop_rect=get_stop_rect,
            on_stop=on_stop,
        )
    finally:
        try:
            pick_d.close()
        except Exception:  # noqa: BLE001
            pass


# Replies (main thread) and events (controls thread) share stdout.
WRITE_LOCK = threading.Lock()


def write_line(payload: Dict[str, Any]) -> None:
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    view = memoryview(data)
    with WRITE_LOCK:
        while view:
            written = os.write(1, view)
            view = view[written:]


def emit(event: str, **fields: Any) -> None:
    """Send an event line (no id). Never raises: stdout may be gone."""
    try:
        write_line({"event": event, **fields})
    except OSError:
        pass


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

    # Keep default SIGTERM termination so aborted input actions stop immediately
    # and X connection teardown releases server-side grabs and overlay windows (H3).
    sel = selectors.DefaultSelector()
    sel.register(0, selectors.EVENT_READ, "stdin")
    sel.register(server.d.fileno(), selectors.EVENT_READ, "x")
    buffer = b""
    discarding_oversized = False
    try:
        while True:
            server.pump()
            # Wake up to take a highlight outline down when its time is up.
            for key, _ in sel.select(server.expire_outline()):
                if key.data == "x":
                    continue  # handled by pump() on the next turn
                chunk = os.read(0, 1 << 16)
                if not chunk:
                    return  # the agent went away
                if discarding_oversized:
                    nl = chunk.find(b"\n")
                    if nl == -1:
                        continue
                    discarding_oversized = False
                    chunk = chunk[nl + 1 :]
                if len(buffer) + len(chunk) > MAX_REQUEST_BYTES:
                    nl = chunk.find(b"\n")
                    buffer = b""
                    write_line({"id": None, "ok": False, "code": "DESK_OFFLINE", "message": "request line too large"})
                    if nl == -1:
                        discarding_oversized = True
                        continue
                    chunk = chunk[nl + 1 :]
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        req = json.loads(line, parse_constant=_reject_json_constant)
                        if not isinstance(req, dict):
                            raise ValueError("request is not an object")
                    except (ValueError, RecursionError):
                        write_line({"id": None, "ok": False, "code": "DESK_OFFLINE", "message": "malformed request line"})
                        continue
                    raw_rid = req.get("id")
                    if raw_rid is not None and (
                        isinstance(raw_rid, bool) or not isinstance(raw_rid, (int, str))
                    ):
                        write_line({"id": None, "ok": False, "code": "DESK_OFFLINE", "message": "malformed request id"})
                        continue
                    rid = raw_rid
                    try:
                        if req.get("op") == "pick_point":
                            server.start_pick_point(rid, req)
                            continue
                        reply = server.handle(req)
                        write_line({"id": rid, "ok": True, **reply})
                    except OpError as exc:
                        write_line(
                            {
                                "id": rid,
                                "ok": False,
                                "code": exc.code,
                                "message": exc.message,
                                **({"detail": exc.detail} if exc.detail else {}),
                            }
                        )
                    except (xerror.ConnectionClosedError, BrokenPipeError, ConnectionError) as exc:
                        write_line({"id": rid, "ok": False, "code": "DESK_OFFLINE", "message": "the X connection closed"})
                        fatal(f"the X connection closed: {str(exc)[:120]}")
                    except Exception as exc:  # noqa: BLE001 - keep serving after one bad request
                        write_line({"id": rid, "ok": False, "code": "DESK_OFFLINE", "message": str(exc)[:200]})
    finally:
        sel.close()
        server.cleanup()


if __name__ == "__main__":
    main()
