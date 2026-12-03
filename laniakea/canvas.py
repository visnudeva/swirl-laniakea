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

# Live preview stays light; Apply/Save re-simulates at wallpaper size (p5 did
# the same). Drawing every tick into a full wallpaper buffer was freezing /
# getting killed after repeated redraws on potato CPUs.
_MAX_POINTS_LIVE = 2800
_MAX_POINTS_EXPORT = 4000
_TICK_MS = 40
_PREVIEW_EVERY_N_TICKS = 2
_REDRAW_DEBOUNCE_MS = 100
# Longest side of the live bitmap (window may be larger; we contain-scale up).
_LIVE_MAX_SIDE = 1280
# Frames to bake into the wallpaper PNG (p5 used ~240).
_EXPORT_MIN_FRAMES = 160
_EXPORT_MAX_FRAMES = 320
# Longer ribbon segments: integrate a few micro-steps, stroke once start→end.
_STEP_LEN = 1.65
_STEPS_PER_TICK = 2


def _map_range(value: float, in_min: float, in_max: float, out_min: float, out_max: float) -> float:
    if in_max == in_min:
        return out_min
    return out_min + (out_max - out_min) * ((value - in_min) / (in_max - in_min))


def _fit_max_side(width: int, height: int, max_side: int) -> tuple[int, int]:
    width = max(2, int(width))
    height = max(2, int(height))
    long_side = max(width, height)
    if long_side <= max_side:
        return width, height
    scale = max_side / long_side
    return max(2, int(round(width * scale))), max(2, int(round(height * scale)))


class FlowCanvas(Gtk.DrawingArea):
    """Accumulating particle field drawn with Cairo.

    Live preview uses a capped bitmap so redraws stay responsive. Apply/Save
    re-seeds the same pattern at wallpaper resolution (no upscale blur).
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
        self._steps_done = 0
        self._running = False
        self._redraw_timeout = 0
        self._paused_steps = 0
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

    def _preview_size(self) -> tuple[int, int]:
        """Live buffer: wallpaper aspect, capped so the UI stays responsive."""
        ww, wh = self._wallpaper_size()
        view_w = max(self.get_width(), 320)
        view_h = max(self.get_height(), 240)
        # Fit wallpaper aspect into the view, then cap the long side.
        scale = min(view_w / ww, view_h / wh)
        pw = max(320, int(round(ww * scale)))
        ph = max(240, int(round(wh * scale)))
        return _fit_max_side(pw, ph, _LIVE_MAX_SIDE)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        pw, ph = self._preview_size()
        self.ensure_surface(pw, ph, force=self._surface is None)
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
            and abs(self._draw_w - width) < 24
            and abs(self._draw_h - height) < 24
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
        self.reset_drawing(keep_seed=True)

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
        self._steps_done = 0
        # Give the UI a couple of ticks after a reset before heavy stepping.
        self._paused_steps = 2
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
        """Bake a sharp wallpaper by re-simulating at target resolution."""
        tw, th = self._wallpaper_size()
        target_w = max(640, int(target_w or tw))
        target_h = max(360, int(target_h or th))

        frames = max(_EXPORT_MIN_FRAMES, min(_EXPORT_MAX_FRAMES, self._steps_done or _EXPORT_MIN_FRAMES))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, target_w, target_h)
        ctx = cairo.Context(surface)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_antialias(cairo.ANTIALIAS_DEFAULT)

        rng = random.Random(self._pattern_seed)
        noise = PerlinNoise(self._pattern_seed)
        points = self._make_points(target_w, target_h, rng, _MAX_POINTS_EXPORT)
        r1, r2 = rng.uniform(0, 255), rng.uniform(0, 255)
        g1, g2 = rng.uniform(0, 255), rng.uniform(0, 255)
        b1, b2 = rng.uniform(0, 255), rng.uniform(0, 255)
        mult = rng.uniform(0.002, 0.01)

        ctx.set_source_rgb(20 / 255, 20 / 255, 20 / 255)
        ctx.paint()

        weight = max(0.6, min(1.35, target_w / 1500))
        size = max(0.85, min(1.8, target_w / 1100))
        mode = self._mask_mode
        half_h = target_h / 2.0
        cx0, cy0 = target_w / 2.0, target_h / 2.0

        for _ in range(frames):
            self._step_points_on(
                ctx,
                points,
                noise.noise,
                float(target_w),
                float(target_h),
                half_h,
                cx0,
                cy0,
                mult,
                mode,
                r1,
                r2,
                g1,
                g2,
                b1,
                b2,
                weight,
                size,
            )

        bio = io.BytesIO()
        surface.write_to_png(bio)
        surface.finish()
        return bio.getvalue()

    def _make_points(
        self,
        width: int,
        height: int,
        rng: random.Random,
        max_points: int,
    ) -> list[list[float]]:
        points: list[list[float]] = []
        density = 50
        space_y = max(8.0, height / density)
        space_x = max(4.0, space_y / 2)
        cols = max(1, int(math.ceil(width / space_x)))
        rows = max(1, int(math.ceil(height / (space_y * 2))))
        approx = cols * rows
        if approx > max_points:
            grow = math.sqrt(approx / max_points)
            space_x *= grow
            space_y *= grow
        y = 0.0
        while y < height and len(points) < max_points:
            x = 0.0
            while x < width and len(points) < max_points:
                points.append(
                    [
                        x + rng.uniform(-100, 100),
                        y + rng.uniform(-100, 100),
                    ]
                )
                x += space_x
            y += space_y * 2
        return points

    def _init_points(self) -> None:
        self._points = self._make_points(self._draw_w, self._draw_h, self._rng, _MAX_POINTS_LIVE)

    def _init_colors(self) -> None:
        self._r1 = self._rng.uniform(0, 255)
        self._r2 = self._rng.uniform(0, 255)
        self._g1 = self._rng.uniform(0, 255)
        self._g2 = self._rng.uniform(0, 255)
        self._b1 = self._rng.uniform(0, 255)
        self._b2 = self._rng.uniform(0, 255)
        self._mult = self._rng.uniform(0.002, 0.01)

    def _particle_size(self) -> float:
        return max(0.85, min(1.8, self._draw_w / 1100))

    def _stroke_weight(self) -> float:
        return max(0.6, min(1.35, self._draw_w / 1500))

    @staticmethod
    def _step_points_on(
        ctx: cairo.Context,
        points: list[list[float]],
        noise: Callable[[float, float], float],
        w: float,
        h: float,
        half_h: float,
        cx0: float,
        cy0: float,
        mult: float,
        mode: str,
        r1: float,
        r2: float,
        g1: float,
        g2: float,
        b1: float,
        b2: float,
        weight: float,
        size: float,
    ) -> None:
        for pt in points:
            ox, oy = pt[0], pt[1]
            x, y = ox, oy
            for _ in range(_STEPS_PER_TICK):
                n = noise(x * mult, y * mult)
                angle = math.radians(_map_range(n, 0, 1, 0, 720))
                x += math.cos(angle) * _STEP_LEN
                y += math.sin(angle) * _STEP_LEN
            pt[0], pt[1] = x, y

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

    def _step_points(self) -> None:
        if self._surface is None or self._ctx is None:
            return
        self._step_points_on(
            self._ctx,
            self._points,
            self._noise.noise,
            float(self._draw_w),
            float(self._draw_h),
            self._draw_h / 2.0,
            self._draw_w / 2.0,
            self._draw_h / 2.0,
            self._mult,
            self._mask_mode,
            self._r1,
            self._r2,
            self._g1,
            self._g2,
            self._b1,
            self._b2,
            self._stroke_weight(),
            self._particle_size(),
        )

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
        if not self._running:
            return
        pw, ph = self._preview_size()
        self.ensure_surface(pw, ph, force=False)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        if width < 2 or height < 2:
            return
        if self._surface is None:
            pw, ph = self._preview_size()
            self.ensure_surface(pw, ph, force=True)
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
        pattern.set_filter(cairo.FILTER_FAST)
        cr.set_source(pattern)
        cr.paint()
        cr.restore()

    def _on_tick(self) -> bool:
        if not self._running:
            return False
        try:
            if self._surface is None:
                pw, ph = self._preview_size()
                self.ensure_surface(pw, ph, force=True)
            if self._paused_steps > 0:
                self._paused_steps -= 1
                return True
            self._step_points()
            self._steps_done += 1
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
