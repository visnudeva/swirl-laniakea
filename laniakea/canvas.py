# SPDX-License-Identifier: GPL-3.0-or-later
"""Native Cairo flow-field canvas (replaces the p5.js / WebKit sketch)."""
from __future__ import annotations

import math
import random
from typing import Callable

import cairo
from gi.repository import GLib, Gtk

from laniakea.mask import is_inside_mask
from laniakea.noise import PerlinNoise


def _map_range(value: float, in_min: float, in_max: float, out_min: float, out_max: float) -> float:
    if in_max == in_min:
        return out_min
    return out_min + (out_max - out_min) * ((value - in_min) / (in_max - in_min))


class FlowCanvas(Gtk.DrawingArea):
    """Accumulating particle field drawn with Cairo; bitmap stays fixed on first size."""

    def __init__(self) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_draw_func(self._on_draw)

        self._surface: cairo.ImageSurface | None = None
        self._draw_w = 0
        self._draw_h = 0
        self._mask_mode = "circle"
        self._points: list[list[float]] = []
        self._rng = random.Random()
        self._noise = PerlinNoise()
        self._pattern_seed = 1
        self._r1 = self._r2 = self._g1 = self._g2 = self._b1 = self._b2 = 0.0
        self._mult = 0.005
        self._tick_id = 0
        self._running = False
        self._on_status: Callable[[str], None] | None = None

        click = Gtk.GestureClick()
        click.connect("pressed", self._on_pressed)
        self.add_controller(click)

    def set_status_callback(self, cb: Callable[[str], None] | None) -> None:
        self._on_status = cb

    def set_mask_mode(self, mode: str, *, redraw: bool = True) -> None:
        self._mask_mode = mode or "circle"
        if redraw:
            self.reset_drawing(keep_seed=False)

    def mask_mode(self) -> str:
        return self._mask_mode

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tick_id = GLib.timeout_add(33, self._on_tick)

    def stop(self) -> None:
        self._running = False
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0

    def ensure_surface(self, width: int, height: int) -> None:
        """Lock bitmap size from the first meaningful allocation (matches old p5 setup)."""
        width = max(320, int(width))
        height = max(240, int(height))
        if self._surface is not None and self._draw_w > 0:
            return
        self._draw_w = width
        self._draw_h = height
        self._surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self._draw_w, self._draw_h)
        self.reset_drawing(keep_seed=False)

    def reset_drawing(self, *, keep_seed: bool) -> None:
        if self._surface is None or self._draw_w <= 0:
            return
        if not keep_seed:
            self._pattern_seed = self._rng.randint(1, 1_000_000_000)
        self._rng.seed(self._pattern_seed)
        self._noise.seed(self._pattern_seed)
        ctx = cairo.Context(self._surface)
        ctx.set_source_rgb(20 / 255, 20 / 255, 20 / 255)
        ctx.paint()
        self._init_points()
        self._init_colors()
        self.queue_draw()

    def export_png_bytes(self, target_w: int | None = None, target_h: int | None = None) -> bytes:
        if self._surface is None:
            raise RuntimeError("canvas not ready")
        src_w = self._draw_w
        src_h = self._draw_h
        if not target_w or not target_h:
            target_w, target_h = src_w, src_h
        target_w = max(640, int(target_w))
        target_h = max(360, int(target_h))

        import io

        out = cairo.ImageSurface(cairo.FORMAT_ARGB32, target_w, target_h)
        ctx = cairo.Context(out)
        if src_w == target_w and src_h == target_h:
            ctx.set_source_surface(self._surface, 0, 0)
            ctx.paint()
        else:
            ctx.set_source_rgb(0x14 / 255, 0x14 / 255, 0x14 / 255)
            ctx.paint()
            scale = min(target_w / src_w, target_h / src_h)
            dx = (target_w - src_w * scale) / 2
            dy = (target_h - src_h * scale) / 2
            ctx.translate(dx, dy)
            ctx.scale(scale, scale)
            ctx.set_source_surface(self._surface, 0, 0)
            ctx.paint()

        bio = io.BytesIO()
        out.write_to_png(bio)
        return bio.getvalue()

    def _init_points(self) -> None:
        self._points = []
        density = 50
        space = self._draw_h / density
        y = 0.0
        while y < self._draw_h:
            x = 0.0
            while x < self._draw_w:
                self._points.append(
                    [
                        x + self._rng.uniform(-100, 100),
                        y + self._rng.uniform(-100, 100),
                    ]
                )
                x += space / 2
            y += space * 2

    def _init_colors(self) -> None:
        self._r1 = self._rng.uniform(0, 255)
        self._r2 = self._rng.uniform(0, 255)
        self._g1 = self._rng.uniform(0, 255)
        self._g2 = self._rng.uniform(0, 255)
        self._b1 = self._rng.uniform(0, 255)
        self._b2 = self._rng.uniform(0, 255)
        self._mult = self._rng.uniform(0.002, 0.01)

    def _particle_size(self) -> float:
        return max(0.7, min(1.25, self._draw_w / 1500))

    def _stroke_weight(self) -> float:
        return max(0.45, min(0.9, self._draw_w / 2000))

    def _step_points(self) -> None:
        if self._surface is None:
            return
        ctx = cairo.Context(self._surface)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        weight = self._stroke_weight()
        size = self._particle_size()
        w = float(self._draw_w)
        h = float(self._draw_h)

        for pt in self._points:
            ox, oy = pt[0], pt[1]
            r = _map_range(pt[0], 0, w, self._r1, self._r2)
            g = _map_range(pt[0], 0, h, self._g1, self._g2)
            b = _map_range(pt[0], 0, w, self._b1, self._b2)
            alpha = _map_range(
                math.hypot(w / 2 - pt[0], h / 2 - pt[1]),
                0,
                h / 2,
                235,
                0,
            )
            angle_deg = _map_range(
                self._noise.noise(pt[0] * self._mult, pt[1] * self._mult),
                0,
                1,
                0,
                720,
            )
            angle = math.radians(angle_deg)
            pt[0] += math.cos(angle)
            pt[1] += math.sin(angle)

            if not is_inside_mask(pt[0], pt[1], w, h, self._mask_mode):
                continue

            a_line = max(0.0, min(1.0, (alpha * 0.85) / 255.0))
            a_fill = max(0.0, min(1.0, alpha / 255.0))
            ctx.set_source_rgba(r / 255, g / 255, b / 255, a_line)
            ctx.set_line_width(weight)
            ctx.move_to(ox, oy)
            ctx.line_to(pt[0], pt[1])
            ctx.stroke()
            ctx.set_source_rgba(r / 255, g / 255, b / 255, a_fill)
            ctx.arc(pt[0], pt[1], size / 2, 0, 2 * math.pi)
            ctx.fill()

    def _contain_scale(self, view_w: int, view_h: int) -> tuple[float, float, float]:
        if self._draw_w <= 0 or self._draw_h <= 0:
            return 1.0, 0.0, 0.0
        scale = min(view_w / self._draw_w, view_h / self._draw_h)
        dw = self._draw_w * scale
        dh = self._draw_h * scale
        return scale, (view_w - dw) / 2, (view_h - dh) / 2

    def _view_to_canvas(self, vx: float, vy: float, view_w: int, view_h: int) -> tuple[float, float] | None:
        scale, dx, dy = self._contain_scale(view_w, view_h)
        if scale <= 0:
            return None
        cx = (vx - dx) / scale
        cy = (vy - dy) / scale
        if cx < 0 or cy < 0 or cx > self._draw_w or cy > self._draw_h:
            return None
        return cx, cy

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        self.ensure_surface(width, height)
        cr.set_source_rgb(0x14 / 255, 0x14 / 255, 0x14 / 255)
        cr.paint()
        if self._surface is None:
            return
        scale, dx, dy = self._contain_scale(width, height)
        cr.translate(dx, dy)
        cr.scale(scale, scale)
        cr.set_source_surface(self._surface, 0, 0)
        cr.paint()

    def _on_tick(self) -> bool:
        if not self._running:
            return False
        self._step_points()
        self.queue_draw()
        return True

    def _on_pressed(self, _gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        width = self.get_width()
        height = self.get_height()
        mapped = self._view_to_canvas(x, y, width, height)
        if mapped is None:
            return
        cx, cy = mapped
        if is_inside_mask(cx, cy, float(self._draw_w), float(self._draw_h), self._mask_mode):
            self.reset_drawing(keep_seed=False)
            if self._on_status:
                self._on_status("Redraw")
