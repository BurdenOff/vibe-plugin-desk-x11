#!/usr/bin/env python3
"""Pretend xscreensaver locked (or unlocked) the screen, for the X11 tests.

Usage: screensaver_lock.py lock|unlock

xscreensaver publishes its state in the _SCREENSAVER_STATUS property of the
root window; the first value is the atom LOCK while the screen is locked.
"""

import sys

from Xlib import X, Xatom, display


def main():
    d = display.Display()
    root = d.screen().root
    status = d.intern_atom("_SCREENSAVER_STATUS")
    if sys.argv[1:] == ["lock"]:
        root.change_property(status, Xatom.INTEGER, 32, [d.intern_atom("LOCK"), 0, 0])
    else:
        root.delete_property(status)
    d.sync()
    d.close()
    return 0 if sys.argv[1:] in (["lock"], ["unlock"]) else 2


if __name__ == "__main__":
    sys.exit(main())
