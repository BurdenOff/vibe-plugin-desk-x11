#!/usr/bin/env python3
"""A small GTK 3 window for the X11 desk tests.

It prints one JSON line to stdout for every change the tests look for
(`ready`, `greeted`, `activated`, `checked`, `scrolled`, `entry`), so a test
can assert what a click, key press or scroll actually did.
"""

import json
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402


def emit(event, **fields):
    sys.stdout.write(json.dumps({"event": event, **fields}) + "\n")
    sys.stdout.flush()


def main():
    window = Gtk.Window(title="Desk X11 Test")
    window.set_wmclass("desk-x11-test", "DeskX11Test")
    window.set_default_size(480, 360)
    window.move(40, 40)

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

    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    name.grab_focus()
    # Ready once the window is mapped and painted.
    GLib.timeout_add(300, lambda: emit("ready") and False)
    Gtk.main()


if __name__ == "__main__":
    main()
