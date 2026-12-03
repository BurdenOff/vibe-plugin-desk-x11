#!/usr/bin/env python3
"""A plain X window with a chosen WM_CLASS, for the desk meta safety tests.

Usage: probe_window.py <instance> <class>

It maps one small window, prints {"event": "ready", "id": <window id>} and
then reads commands from stdin, one per line, answering each with one JSON
line:

  focus    give this window the input focus          -> {"event": "focused"}
  release  give the focus back to the pointer root   -> {"event": "released"}

Only python3-xlib is needed (no toolkit, no window manager, no AT-SPI).
"""

import json
import sys

from Xlib import X, display


def emit(event, **fields):
    sys.stdout.write(json.dumps({"event": event, **fields}) + "\n")
    sys.stdout.flush()


def main():
    instance, klass = sys.argv[1], sys.argv[2]
    d = display.Display()
    screen = d.screen()
    window = screen.root.create_window(
        20, 20, 200, 120, 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
        background_pixel=screen.white_pixel,
    )
    window.set_wm_class(instance, klass)
    window.set_wm_name(f"{klass} probe")
    window.map()
    d.sync()
    emit("ready", id=window.id)
    for line in sys.stdin:
        command = line.strip()
        if command == "focus":
            window.configure(stack_mode=X.Above)
            window.set_input_focus(X.RevertToParent, X.CurrentTime)
            d.sync()
            emit("focused")
        elif command == "release":
            d.set_input_focus(X.PointerRoot, X.RevertToPointerRoot, X.CurrentTime)
            d.sync()
            emit("released")
        elif command:
            emit("unknown", command=command[:40])


if __name__ == "__main__":
    main()
