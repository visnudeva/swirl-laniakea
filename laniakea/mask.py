# SPDX-License-Identifier: GPL-3.0-or-later
"""Shape masks for the generative canvas (ported from mask.js)."""
from __future__ import annotations

import math

MASK_MODES = {
    "CIRCLE": "circle",
    "TRIANGLE_UP": "triangle-up",
    "TRIANGLE_DOWN": "triangle-down",
    "DIAMOND": "diamond",
    "HEXAGON": "hexagon",
    "RECTANGLE_VERTICAL": "rectangle-vertical",
    "RECTANGLE_HORIZONTAL": "rectangle-horizontal",
    "WIDE": "wide",
}


def get_central_area_divisor(_width: float) -> float:
    # Always the generous desktop divisor (matches mask.js).
    return 3.0


def get_mask_radius(height: float, width: float) -> float:
    # Match the p5 mask.js formula (height / divisor), not min(h, w).
    return height / get_central_area_divisor(width)


def _sign(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    return (px - x2) * (y1 - y2) - (x1 - x2) * (py - y2)


def _point_in_triangle(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    x3: float,
    y3: float,
) -> bool:
    d1 = _sign(px, py, x1, y1, x2, y2)
    d2 = _sign(px, py, x2, y2, x3, y3)
    d3 = _sign(px, py, x3, y3, x1, y1)
    has_neg = d1 < 0 or d2 < 0 or d3 < 0
    has_pos = d1 > 0 or d2 > 0 or d3 > 0
    return not (has_neg and has_pos)


def _point_in_polygon(px: float, py: float, vertices: list[tuple[float, float]]) -> bool:
    inside = False
    j = len(vertices) - 1
    for i, (xi, yi) in enumerate(vertices):
        xj, yj = vertices[j]
        if ((yi > py) != (yj > py)) and px < (xj - xi) * (py - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _regular_polygon_vertices(
    cx: float,
    cy: float,
    radius: float,
    sides: int,
    start_angle: float = -math.pi / 2,
) -> list[tuple[float, float]]:
    vertices: list[tuple[float, float]] = []
    for i in range(sides):
        angle = start_angle + i * (2 * math.pi / sides)
        vertices.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return vertices


def _point_in_diamond(px: float, py: float, cx: float, cy: float, radius: float) -> bool:
    return abs(px - cx) + abs(py - cy) < radius


def _point_in_rectangle(
    px: float,
    py: float,
    cx: float,
    cy: float,
    half_width: float,
    half_height: float,
) -> bool:
    return abs(px - cx) <= half_width and abs(py - cy) <= half_height


def is_inside_mask(x: float, y: float, width: float, height: float, mode: str) -> bool:
    if mode in (MASK_MODES["WIDE"], "none", "wide"):
        return True

    cx = width / 2
    cy = height / 2
    radius = get_mask_radius(height, width)

    if mode == MASK_MODES["TRIANGLE_UP"]:
        return _point_in_triangle(
            x, y, cx, cy - radius, cx - radius, cy + radius, cx + radius, cy + radius
        )
    if mode == MASK_MODES["TRIANGLE_DOWN"]:
        return _point_in_triangle(
            x, y, cx, cy + radius, cx - radius, cy - radius, cx + radius, cy - radius
        )
    if mode == MASK_MODES["DIAMOND"]:
        return _point_in_diamond(x, y, cx, cy, radius)
    if mode == MASK_MODES["HEXAGON"]:
        return _point_in_polygon(x, y, _regular_polygon_vertices(cx, cy, radius, 6))
    if mode == MASK_MODES["RECTANGLE_VERTICAL"]:
        return _point_in_rectangle(x, y, cx, cy, radius * 0.5, radius)
    if mode == MASK_MODES["RECTANGLE_HORIZONTAL"]:
        return _point_in_rectangle(x, y, cx, cy, radius, radius * 0.5)
    return math.hypot(x - cx, y - cy) < radius
