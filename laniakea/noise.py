# SPDX-License-Identifier: GPL-3.0-or-later
"""Seedable 2D Perlin noise with a p5-like 0..1 range."""
from __future__ import annotations

import math
import random


def _fade(t: float) -> float:
    return t * t * t * (t * (t * 6 - 15) + 10)


def _lerp(t: float, a: float, b: float) -> float:
    return a + t * (b - a)


class PerlinNoise:
    """Classic Perlin; ``noise(x, y)`` returns roughly 0..1 like p5.js."""

    def __init__(self, seed: int | None = None) -> None:
        self._perm = [0] * 512
        self.seed(seed if seed is not None else 0)

    def seed(self, seed: int) -> None:
        rng = random.Random(int(seed) & 0xFFFFFFFF)
        p = list(range(256))
        rng.shuffle(p)
        for i in range(512):
            self._perm[i] = p[i & 255]

    def _grad(self, hash_: int, x: float, y: float) -> float:
        h = hash_ & 7
        u = x if h < 4 else y
        v = y if h < 4 else x
        return (u if (h & 1) == 0 else -u) + (v if (h & 2) == 0 else -v)

    def noise(self, x: float, y: float = 0.0) -> float:
        # Match p5 noiseDetail(1): single octave.
        xi = int(math.floor(x)) & 255
        yi = int(math.floor(y)) & 255
        xf = x - math.floor(x)
        yf = y - math.floor(y)
        u = _fade(xf)
        v = _fade(yf)
        aa = self._perm[self._perm[xi] + yi]
        ab = self._perm[self._perm[xi] + yi + 1]
        ba = self._perm[self._perm[xi + 1] + yi]
        bb = self._perm[self._perm[xi + 1] + yi + 1]
        x1 = _lerp(u, self._grad(aa, xf, yf), self._grad(ba, xf - 1, yf))
        x2 = _lerp(u, self._grad(ab, xf, yf - 1), self._grad(bb, xf - 1, yf - 1))
        # Classic Perlin is ~[-1,1]; p5 maps toward [0,1].
        return max(0.0, min(1.0, (_lerp(v, x1, x2) + 1.0) * 0.5))
