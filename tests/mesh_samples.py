"""Meshes for tests."""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

import numpy as np

from fleasion.cache.mesh_restyle import Mesh

if TYPE_CHECKING:
    from numpy.typing import NDArray

_SKIN = (234, 184, 146)
_SLEEVE = (62, 88, 128)
_ARM_LENGTH = 3.2
_SLEEVE_END = 1.7


def _block(
    low: tuple[float, float, float], high: tuple[float, float, float], colour: tuple[int, int, int]
) -> Mesh:
    """Return a block in small squares, so colours can change along it."""
    start, size = np.array(low), np.array(high) - np.array(low)
    counts = np.maximum(np.round(size / 0.25).astype(int), 1)
    positions: list[NDArray[np.float64]] = []
    normals: list[NDArray[np.float64]] = []
    faces: list[NDArray[np.int64]] = []
    used = 0
    for axis in range(3):
        first, second = (axis + 1) % 3, (axis + 2) % 3
        across, down = np.meshgrid(
            np.linspace(0, 1, counts[first] + 1), np.linspace(0, 1, counts[second] + 1)
        )
        columns = counts[first] + 1
        corner = (np.arange(counts[second])[:, None] * columns + np.arange(counts[first])).ravel()
        for side in (0, 1):
            points = np.zeros((across.size, 3))
            points[:, axis] = side
            points[:, first], points[:, second] = across.ravel(), down.ravel()
            normal = np.zeros((across.size, 3))
            normal[:, axis] = side * 2 - 1
            a, b, c, d = corner, corner + 1, corner + columns, corner + columns + 1
            square = np.concatenate([np.stack([a, b, c], 1), np.stack([b, d, c], 1)])
            positions.append(start + points * size)
            normals.append(normal)
            faces.append((square if side else square[:, ::-1]) + used)
            used += across.size
    return Mesh(
        np.concatenate(positions).astype(np.float32),
        np.concatenate(normals).astype(np.float32),
        np.zeros((used, 2), np.float32),
        np.tile(np.array(colour, np.uint8), (used, 1)),
        np.concatenate(faces).astype(np.int64),
    )


@lru_cache(maxsize=1)
def example_arm() -> Mesh:
    """Return a Roblox arm with a short sleeve."""
    parts = [
        _block((-0.5, _SLEEVE_END, -0.5), (0.5, _ARM_LENGTH, 0.5), _SKIN),
        _block((-0.54, 0, -0.54), (0.54, _SLEEVE_END, 0.54), _SLEEVE),
    ]
    start = len(parts[0].positions)
    return Mesh(
        np.concatenate([part.positions for part in parts]),
        np.concatenate([part.normals for part in parts]),
        np.concatenate([part.uvs for part in parts]),
        np.concatenate([part.colours for part in parts]),
        np.concatenate([parts[0].faces, parts[1].faces + start]),
    )
