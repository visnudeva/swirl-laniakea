# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import shutil
import subprocess
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from laniakea import __version__
from laniakea.canvas import FlowCanvas
from laniakea.config import (
    MASK_MODE_LABELS,
    MASK_MODE_VALUES,
    load_config,
    save_config,
    wallpaper_output_path,
)
from laniakea.display import wallpaper_pixel_size
from laniakea.wallpaper import apply_with_swaybg, save_png_bytes

APP_ID = "io.github.visnudeva.Laniakea"


class LaniakeaWindow(Gtk.ApplicationWindow):
    """Plain Gtk window (SSD) so Swirl's border_radius clips the canvas like other apps."""

    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app, title="Laniakea")
        self.set_default_size(960, 640)
        self.set_size_request(420, 320)
        self.set_decorated(True)
        self._cfg = load_config()
        self._busy = False

        self._install_actions()

        toolbar = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            margin_start=8,
            margin_end=8,
            margin_top=6,
            margin_bottom=6,
        )
        toolbar.add_css_class("toolbar")

        self._mask = Gtk.DropDown.new_from_strings(MASK_MODE_LABELS)
        self._mask.set_tooltip_text("Shape mask")
        try:
            idx = MASK_MODE_VALUES.index(self._cfg["mask_mode"])
        except ValueError:
            idx = 0
        self._mask.set_selected(idx)
        self._mask.connect("notify::selected", self._on_mask_changed)
        toolbar.append(self._mask)

        self._status = Gtk.Label(
            label="Drawing… click the mask to redraw",
            ellipsize=Pango.EllipsizeMode.END,
            max_width_chars=18,
            hexpand=True,
            xalign=0.0,
        )
        self._status.add_css_class("dim-label")
        toolbar.append(self._status)

        menu = Gio.Menu()
        menu.append("Redraw", "win.redraw")
        menu.append("Save PNG", "win.save")
        menu.append("Apply wallpaper", "win.apply")
        menu_btn = Gtk.MenuButton(
            menu_model=menu,
            icon_name="open-menu-symbolic",
            tooltip_text="Actions",
        )
        toolbar.append(menu_btn)

        apply_btn = Gtk.Button(label="Apply")
        apply_btn.set_tooltip_text("Apply wallpaper")
        apply_btn.add_css_class("suggested-action")
        apply_btn.connect("clicked", lambda *_: self._export(apply=True))
        toolbar.append(apply_btn)

        self._canvas = FlowCanvas()
        self._canvas.set_status_callback(self._status.set_label)
        self._canvas.set_mask_mode(self._cfg["mask_mode"], redraw=False)
        self._canvas.set_hexpand(True)
        self._canvas.set_vexpand(True)

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root_box.append(toolbar)
        root_box.append(self._canvas)
        self.set_child(root_box)

        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    def _install_actions(self) -> None:
        for name, callback in (
            ("redraw", lambda *_: self._canvas.request_redraw()),
            ("save", lambda *_: self._export(apply=False)),
            ("apply", lambda *_: self._export(apply=True)),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)

    def _on_map(self, *_args) -> None:
        self._status.set_label(f"Drawing… v{__version__}")
        self._canvas.start()
        # Swirl: make sure we tile (GTK4 first map can land floating).
        GLib.timeout_add(120, self._ensure_tiled)

    def _ensure_tiled(self) -> bool:
        if shutil.which("swaymsg"):
            subprocess.run(
                [
                    "swaymsg",
                    f'[app_id="{APP_ID}"] floating disable, border pixel 2',
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return False

    def _on_unmap(self, *_args) -> None:
        self._canvas.stop()

    def _on_mask_changed(self, dropdown: Gtk.DropDown, *_args) -> None:
        idx = int(dropdown.get_selected())
        if idx < 0 or idx >= len(MASK_MODE_VALUES):
            return
        mode = MASK_MODE_VALUES[idx]
        self._cfg["mask_mode"] = mode
        save_config(self._cfg)
        self._canvas.set_mask_mode(mode, redraw=True)
        self._status.set_label(f"Mask: {MASK_MODE_LABELS[idx]}")

    def _export(self, *, apply: bool) -> None:
        if self._busy:
            return
        self._busy = True
        width, height = wallpaper_pixel_size(self)
        self._status.set_label(f"Saving {width}×{height}…")
        # Pump the UI once so the status label paints before we encode PNG.
        GLib.idle_add(self._export_finish, width, height, apply)
        
    def _export_finish(self, width: int, height: int, apply: bool) -> bool:
        dest = wallpaper_output_path()
        try:
            raw = self._canvas.export_png_bytes(width, height)
            save_png_bytes(raw, dest)
        except (OSError, RuntimeError) as exc:
            self._status.set_label(f"Save failed: {exc}")
            self._busy = False
            return False
        if apply:
            try:
                apply_with_swaybg(dest)
            except RuntimeError as exc:
                self._status.set_label(str(exc))
                self._busy = False
                return False
            self._status.set_label(f"Wallpaper applied → {dest}")
        else:
            self._status.set_label(f"Saved {dest}")
        self._busy = False
        return False


class LaniakeaApp(Gtk.Application):
    # Gtk.Application (not Adw) so the window can use Swirl server-side
    # decorations and pick up border_radius like foot/other SSD apps.
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )

    def do_activate(self) -> None:
        win = self.props.active_window
        if not win:
            win = LaniakeaWindow(self)
        win.present()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    Adw.init()
    app = LaniakeaApp()
    return app.run(argv)
