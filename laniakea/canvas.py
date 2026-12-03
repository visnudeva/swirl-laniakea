# SPDX-License-Identifier: GPL-3.0-or-later
"""Native Cairo flow-field canvas (replaces the p5.js / WebKit sketch)."""
from __future__ import annotations

import io
import math
import random
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from laniakea.display import wallpaper_pixel_size
from laniakea.mask import is_inside_mask
from laniakea.noise import PerlinNoise

# Wallpaper-native live bitmap (sharp preview + 1:1 Apply). Cap points and
# preview blit rate so potato CPUs stay responsive — quality loss came from
# downscaling a tiny buffer with FILTER_FAST and hairline strokes, not from Cairo.
_MAX_POINTS = 3200
_TICK_MS = 40
_PREVIEW_EVERY_N_TICKS = 2
_REDRAW_DEBOUNCE_MS = 100
# Classic unit flow with a slight stretch so trails read long without skipping.
_STEP_LEN = 1.35


def _map_range(value: float, in_min: float, in_max: float, out_min: float, out_max: float) -> float:
    if in_max == in_min:
        return out_min
    return out_min + (out_max - out_min) * ((value - in_min) / (in_max - in_min))


class FlowCanvas(Gtk.DrawingArea):
    """Accumulating particle field drawn with Cairo.

    The bitmap is wallpaper-native. The widget contain-scales it into the
    window; Apply/Save copies the same buffer 1:1 (no re-sim, no upscale mush).
    """

    def __init__(self) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_content_width(640)
        self.set_content_height(400)
        self.set_draw_func(self._on_draw)
        self.connect("resize", self._on_resize)

        self._surface: cairo.ImageSurface | None = None
        self._ctx: cairo.Context | None = None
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
        self._tick_n = 0
        self._running = False
        self._redraw_timeout = 0
        self._on_status: Callable[[str], None] | None = None

        click = Gtk.GestureClick()
        click.connect("pressed", self._on_pressed)
        self.add_controller(click)

    def set_status_callback(self, cb: Callable[[str], None] | None) -> None:
        self._on_status = cb

    def set_mask_mode(self, mode: str, *, redraw: bool = True) -> None:
        self._mask_mode = mode or "circle"
        if redraw:
            self.request_redraw()

    def mask_mode(self) -> str:
        return self._mask_mode

    def _wallpaper_size(self) -> tuple[int, int]:
        return wallpaper_pixel_size()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        tw, th = self._wallpaper_size()
        self.ensure_surface(tw, th, force=self._surface is None)
        self._tick_id = GLib.timeout_add(_TICK_MS, self._on_tick)

    def stop(self) -> None:
        self._running = False
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0
        if self._redraw_timeout:
            GLib.source_remove(self._redraw_timeout)
            self._redraw_timeout = 0

    def ensure_surface(self, width: int, height: int, *, force: bool = False) -> None:
        width = max(320, int(width))
        height = max(240, int(height))
        if (
            not force
            and self._surface is not None
            and self._draw_w == width
            and self._draw_h == height
        ):
            return
        # Never shrink a wallpaper-sized buffer down to the window size.
        if (
            not force
            and self._surface is not None
            and width <= self._draw_w
            and height <= self._draw_h
        ):
            return
        if (
            not force
            and self._surface is not None
            and self._draw_w >= 320
            and abs(self._draw_w - width) < 48
            and abs(self._draw_h - height) < 48
        ):
            return
        old = self._surface
        self._draw_w = width
        self._draw_h = height
        self._surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self._draw_w, self._draw_h)
        self._ctx = cairo.Context(self._surface)
        self._ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        self._ctx.set_antialias(cairo.ANTIALIAS_DEFAULT)
        if old is not None:
            try:
                old.finish()
            except cairo.Error:
                pass
        self.reset_drawing(keep_seed=False)

    def reset_drawing(self, *, keep_seed: bool) -> None:
        if self._surface is None or self._draw_w <= 0:
            return
        if self._ctx is None:
            self._ctx = cairo.Context(self._surface)
            self._ctx.set_line_cap(cairo.LINE_CAP_ROUND)
            self._ctx.set_antialias(cairo.ANTIALIAS_DEFAULT)
        if not keep_seed:
            self._pattern_seed = self._rng.randint(1, 1_000_000_000)
        self._rng.seed(self._pattern_seed)
        self._noise.seed(self._pattern_seed)
        ctx = self._ctx
        ctx.set_operator(cairo.OPERATOR_SOURCE)
        ctx.set_source_rgb(20 / 255, 20 / 255, 20 / 255)
        ctx.paint()
        ctx.set_operator(cairo.OPERATOR_OVER)
        self._init_points()
        self._init_colors()
        self._tick_n = 0
        self.queue_draw()

    def request_redraw(self) -> None:
        """Debounced redraw — rapid clicks must not stack full resets."""
        if self._redraw_timeout:
            GLib.source_remove(self._redraw_timeout)
            self._redraw_timeout = 0

        def _fire() -> bool:
            self._redraw_timeout = 0
            try:
                self.reset_drawing(keep_seed=False)
                if self._on_status:
                    self._on_status("Redraw")
            except Exception as exc:  # noqa: BLE001 — keep UI alive
                if self._on_status:
                    self._on_status(f"Redraw failed: {exc}")
            return False

        self._redraw_timeout = GLib.timeout_add(_REDRAW_DEBOUNCE_MS, _fire)

    def export_png_bytes(self, target_w: int | None = None, target_h: int | None = None) -> bytes:
        """Copy the live wallpaper buffer (1:1 when sizes match — fast + sharp)."""
        if self._surface is None:
            raise RuntimeError("canvas not ready")
        tw, th = self._wallpaper_size()
        target_w = max(640, int(target_w or tw))
        target_h = max(360, int(target_h or th))
        src_w, src_h = self._draw_w, self._draw_h

        out = cairo.ImageSurface(cairo.FORMAT_ARGB32, target_w, target_h)
        ctx = cairo.Context(out)
        if src_w == target_w and src_h == target_h:
            ctx.set_source_surface(self._surface, 0, 0)
            ctx.paint()
        else:
            ctx.set_source_rgb(0x14 / 255, 0x14 / 255, 0x14 / 255)
            ctx.paint()
            scale = min(target_w / src_w, target_h / src_h)
            if scale > 1.0:
                scale = 1.0
            dx = (target_w - src_w * scale) / 2
            dy = (target_h - src_h * scale) / 2
            ctx.translate(dx, dy)
            ctx.scale(scale, scale)
            pattern = cairo.SurfacePattern(self._surface)
            pattern.set_filter(cairo.FILTER_BEST)
            ctx.set_source(pattern)
            ctx.paint()

        bio = io.BytesIO()
        out.write_to_png(bio)
        out.finish()
        return bio.getvalue()

    def _init_points(self) -> None:
        self._points = []
        density = 50
        space_y = max(8.0, self._draw_h / density)
        space_x = max(4.0, space_y / 2)
        cols = max(1, int(math.ceil(self._draw_w / space_x)))
        rows = max(1, int(math.ceil(self._draw_h / (space_y * 2))))
        approx = cols * rows
        if approx > _MAX_POINTS:
            grow = math.sqrt(approx / _MAX_POINTS)
            space_x *= grow
            space_y *= grow
        y = 0.0
        while y < self._draw_h and len(self._points) < _MAX_POINTS:
            x = 0.0
            while x < self._draw_w and len(self._points) < _MAX_POINTS:
                self._points.append(
                    [
                        x + self._rng.uniform(-100, 100),
                        y + self._rng.uniform(-100, 100),
                    ]
                )
                x += space_x
            y += space_y * 2

    def _init_colors(self) -> None:
        self._r1 = self._rng.uniform(0, 255)
        self._r2 = self._rng.uniform(0, 255)
        self._g1 = self._rng.uniform(0, 255)
        self._g2 = self._rng.uniform(0, 255)
        self._b1 = self._rng.uniform(0, 255)
        self._b2 = self._rng.uniform(0, 255)
        self._mult = self._rng.uniform(0.002, 0.01)

    def _particle_size(self) -> float:
        # Soft enough that layered alpha builds deep jewel tones (purples, etc.).
        return max(0.95, min(2.2, self._draw_w / 900))

    def _stroke_weight(self) -> float:
        return max(0.7, min(1.6, self._draw_w / 1300))

    def _step_points(self) -> None:
        if self._surface is None or self._ctx is None:
            return
        ctx = self._ctx
        weight = self._stroke_weight()
        size = self._particle_size()
        w = float(self._draw_w)
        h = float(self._draw_h)
        half_h = h / 2
        cx0, cy0 = w / 2, h / 2
        mult = self._mult
        mode = self._mask_mode
        noise = self._noise.noise
        r1, r2, g1, g2, b1, b2 = self._r1, self._r2, self._g1, self._g2, self._b1, self._b2

        for pt in self._points:
            ox, oy = pt[0], pt[1]
            n = noise(ox * mult, oy * mult)
            angle = math.radians(_map_range(n, 0, 1, 0, 720))
            pt[0] = ox + math.cos(angle) * _STEP_LEN
            pt[1] = oy + math.sin(angle) * _STEP_LEN
            x, y = pt[0], pt[1]

            if not is_inside_mask(x, y, w, h, mode):
                continue

            r = _map_range(x, 0, w, r1, r2)
            g = _map_range(x, 0, h, g1, g2)
            b = _map_range(x, 0, w, b1, b2)
            alpha = _map_range(math.hypot(cx0 - x, cy0 - y), 0, half_h, 235, 0)
            a_line = max(0.0, min(1.0, (alpha * 0.85) / 255.0))
            a_fill = max(0.0, min(1.0, alpha / 255.0))
            if a_fill < 0.02:
                continue

            ctx.set_source_rgba(r / 255, g / 255, b / 255, a_line)
            ctx.set_line_width(weight)
            ctx.move_to(ox, oy)
            ctx.line_to(x, y)
            ctx.stroke()
            ctx.set_source_rgba(r / 255, g / 255, b / 255, a_fill)
            ctx.arc(x, y, size / 2, 0, 2 * math.pi)
            ctx.fill()

    def _contain_scale(self, view_w: int, view_h: int) -> tuple[float, float, float]:
        if self._draw_w <= 0 or self._draw_h <= 0 or view_w <= 0 or view_h <= 0:
            return 1.0, 0.0, 0.0
        scale = min(view_w / self._draw_w, view_h / self._draw_h)
        return scale, (view_w - self._draw_w * scale) / 2, (view_h - self._draw_h * scale) / 2

    def _view_to_canvas(self, vx: float, vy: float, view_w: int, view_h: int) -> tuple[float, float] | None:
        scale, dx, dy = self._contain_scale(view_w, view_h)
        if scale <= 0:
            return None
        cx = (vx - dx) / scale
        cy = (vy - dy) / scale
        if cx < 0 or cy < 0 or cx > self._draw_w or cy > self._draw_h:
            return None
        return cx, cy

    def _on_resize(self, _area: Gtk.DrawingArea, width: int, height: int) -> None:
        if width < 2 or height < 2:
            return
        if self._surface is None:
            tw, th = self._wallpaper_size()
            self.ensure_surface(tw, th, force=True)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        if width < 2 or height < 2:
            return
        if self._surface is None:
            tw, th = self._wallpaper_size()
            self.ensure_surface(tw, th, force=True)
        cr.set_source_rgb(0x14 / 255, 0x14 / 255, 0x14 / 255)
        cr.paint()
        if self._surface is None:
            return
        scale, dx, dy = self._contain_scale(width, height)
        if scale <= 0:
            return
        cr.save()
        cr.translate(dx, dy)
        cr.scale(scale, scale)
        pattern = cairo.SurfacePattern(self._surface)
        # GOOD keeps purples/saturation; FAST was washing the preview.
        pattern.set_filter(cairo.FILTER_GOOD)
        cr.set_source(pattern)
        cr.paint()
        cr.restore()

    def _on_tick(self) -> bool:
        if not self._running:
            return False
        try:
            if self._surface is None:
                tw, th = self._wallpaper_size()
                self.ensure_surface(tw, th, force=True)
            self._step_points()
            self._tick_n += 1
            if self._tick_n % _PREVIEW_EVERY_N_TICKS == 0:
                self.queue_draw()
        except Exception as exc:  # noqa: BLE001 — never take down the app from a tick
            if self._on_status:
                self._on_status(f"Draw error: {exc}")
            return True
        return True

    def _on_pressed(self, _gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        width = max(self.get_width(), 1)
        height = max(self.get_height(), 1)
        mapped = self._view_to_canvas(x, y, width, height)
        if mapped is None:
            return
        cx, cy = mapped
        if is_inside_mask(cx, cy, float(self._draw_w), float(self._draw_h), self._mask_mode):
            self.request_redraw()
