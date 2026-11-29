#!/usr/bin/env python3
"""GTK3 acceptance fixture for the desktop owner (real AT-SPI target).

An Entry (editable), a Button whose handler copies the Entry text into a Label,
and a Label that starts as "结果: ". A passing run therefore proves *both*
input injection paths: the Entry text arrives through AT-SPI EditableText and
the button activation is a real AT-SPI action, and the Label text is readable
back out of the accessibility tree (no OCR involved).
"""
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402


def on_clicked(_button):
    label.set_text("结果: " + entry.get_text())


win = Gtk.Window(title="ATLAS Desktop Fixture")
win.set_default_size(420, 180)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
box.set_border_width(12)

entry = Gtk.Entry()
entry.set_placeholder_text("type here")
entry.get_accessible().set_name("atlas-input")
entry.set_text("")

button = Gtk.Button(label="确定")
button.get_accessible().set_name("atlas-confirm")
button.connect("clicked", on_clicked)

label = Gtk.Label(label="结果: ")
label.set_xalign(0.0)

box.pack_start(entry, False, False, 0)
box.pack_start(button, False, False, 0)
box.pack_start(label, False, False, 0)
win.add(box)
win.connect("destroy", Gtk.main_quit)
win.show_all()
Gtk.main()