#!/usr/bin/env python3
"""A small GTK 3 window for the X11 desk tests.

It prints one JSON line to stdout for every change the tests look for
(`ready`, `greeted`, `activated`, `checked`, `scrolled`, `entry`), so a test
can assert what a click, key press or scroll actually did.

Usage: gtk_app.py [<instance> <class> <title> <x> <y>]

Without arguments it is the `DeskX11Test` window at 40,40. The app scope
tests (BOFF-18156) start two with their own WM_CLASS and place. Commands on
stdin, one per line: `move <x> <y>` moves the window and `raise` puts it on
top; each answers {"event": "moved"} or {"event": "raised"}.
"""

import json
import os
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402


def emit(event, **fields):
    sys.stdout.write(json.dumps({"event": event, **fields}) + "\n")
    sys.stdout.flush()


def main():
    if len(sys.argv) > 5:
        instance, klass, title, x, y = sys.argv[1:6]
    else:
        instance, klass, title, x, y = "desk-x11-test", "DeskX11Test", "Desk X11 Test", "40", "40"
    window = Gtk.Window(title=title)
    window.set_wmclass(instance, klass)
    window.set_default_size(480, 360)
    window.move(int(x), int(y))

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_border_width(12)
    window.add(box)

    name = Gtk.Entry()
    name.get_accessible().set_name("Name")
    name.connect("activate", lambda e: emit("activated", text=e.get_text()))
    name.connect("changed", lambda e: emit("entry", text=e.get_text()))
    box.pack_start(name, False, False, 0)

    password = Gtk.Entry()
    password.set_visibility(False)
    password.get_accessible().set_name("Password")
    box.pack_start(password, False, False, 0)

    greeting = Gtk.Label(label="Nobody greeted yet")
    box.pack_start(greeting, False, False, 0)

    button = Gtk.Button(label="Greet")

    def greet(_button):
        greeting.set_text(f"Hello, {name.get_text()}")
        emit("greeted", text=name.get_text())

    button.connect("clicked", greet)
    box.pack_start(button, False, False, 0)

    remember = Gtk.CheckButton(label="Remember me")
    remember.connect("toggled", lambda c: emit("checked", value=c.get_active()))
    box.pack_start(remember, False, False, 0)

    scroller = Gtk.ScrolledWindow()
    scroller.set_size_request(-1, 120)
    lines = Gtk.Label(label="\n".join(f"Line {i}" for i in range(200)))
    scroller.add(lines)
    adjustment = scroller.get_vadjustment()
    adjustment.connect("value-changed", lambda a: emit("scrolled", value=a.get_value()))
    box.pack_start(scroller, True, True, 0)

    pending = [b""]

    def command(_source, _condition):
        # Unbuffered: two lines in one chunk must both be handled now.
        chunk = os.read(0, 4096)
        if not chunk:
            return False
        pending[0] += chunk
        *lines, pending[0] = pending[0].split(b"\n")
        for line in lines:
            parts = line.decode("utf-8", "replace").split()
            if parts[:1] == ["move"] and len(parts) == 3:
                window.move(int(parts[1]), int(parts[2]))
                GLib.timeout_add(200, lambda: emit("moved") and False)
            elif parts == ["raise"]:
                window.get_window().raise_()
                GLib.timeout_add(200, lambda: emit("raised") and False)
        return True

    GLib.io_add_watch(GLib.IOChannel.unix_new(0), GLib.IO_IN | GLib.IO_HUP, command)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    name.grab_focus()
    # Ready once the window is mapped and painted.
    GLib.timeout_add(300, lambda: emit("ready") and False)
    Gtk.main()


if __name__ == "__main__":
    main()
