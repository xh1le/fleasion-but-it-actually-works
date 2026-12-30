"""Redraw a Roblox mesh: other colours, see-through, only its lines, another thickness.

Roblox multiplies a mesh's vertex colours with the part's colour and ignores
their opacity, so a see-through look is made of small pieces with gaps between
them, and an outline of thin rods along the shape.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from .arms import MAX_SIZE, MIN_SIZE, OWN_COLOR, RAINBOW

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from .arms import Look

_HEADER = struct.Struct('<HBBII')
_VERTEX = np.dtype(
    [
        ('position', '<f4', 3),
        ('normal', '<f4', 3),
        ('uv', '<f4', 2),
        ('tangent', 'i1', 4),
        ('colour', 'u1', 4),
    ]
)
# Roblox reads larger meshes, but no arm needs them
_MAX_FACES = 60_000
# Longest side of the pieces of a see-through mesh, as a share of its length
_PIECE = 0.035
_MAX_SPLITS = 6
# Rings around the shape and lines along it in an outline
_RINGS = 9
_CREASE_COSINE = 0.5
_WELD = 1e-4


@dataclass(slots=True)
class Mesh:
    """Triangles with one position, normal, texture place and colour per vertex."""

    positions: NDArray[np.float32]
    normals: NDArray[np.float32]
    uvs: NDArray[np.float32]
    colours: NDArray[np.uint8]
    faces: NDArray[np.int64]


def read_mesh(body: bytes) -> Mesh:
    """Read any mesh version Fleasion knows.

    Raises
    ------
    ValueError
        The body is not a mesh that can be read.
    """
    from .mesh_processing import convert

    text = convert(body)
    if not text:
        raise ValueError('not a readable mesh')
    rows: dict[str, list[list[str]]] = {'v': [], 'vn': [], 'vt': [], 'f': []}
    for line in text.splitlines():
        kind, *values = line.split() or ['']
        if kind in rows:
            rows[kind].append(values)
    if not rows['v'] or not rows['f']:
        raise ValueError('the mesh is empty')
    points = np.array(rows['v'], dtype=np.float32)
    corners = np.array(
        [[int(corner.split('/')[0]) - 1 for corner in face] for face in rows['f']], dtype=np.int64
    )
    count = len(points)
    if points.shape[1] >= 6:
        colours = np.clip(points[:, 3:6] * 255 + 0.5, 0, 255).astype(np.uint8)
    else:
        colours = np.full((count, 3), 255, np.uint8)
    positions = points[:, :3]
    uvs = np.array(rows['vt'], dtype=np.float32)[:, :2] if rows['vt'] else np.empty((0, 2))
    if len(uvs) == count:
        # OBJ counts from the bottom of the picture, Roblox from the top
        uvs = np.stack([uvs[:, 0], 1 - uvs[:, 1]], axis=1)
    else:
        uvs = np.zeros((count, 2), np.float32)
    normals = np.array(rows['vn'], dtype=np.float32) if rows['vn'] else np.empty((0, 3))
    if len(normals) != count:
        normals = _vertex_normals(positions, corners)
    return Mesh(positions, normals.astype(np.float32), uvs.astype(np.float32), colours, corners)


def write_mesh(mesh: Mesh) -> bytes:
    """Return a mesh as a version 2.00 file, which every Roblox client reads."""
    vertices = np.zeros(len(mesh.positions), dtype=_VERTEX)
    vertices['position'] = mesh.positions
    vertices['normal'] = mesh.normals
    vertices['uv'] = mesh.uvs
    vertices['tangent'] = (0, 0, -127, 127)
    vertices['colour'][:, :3] = mesh.colours
    vertices['colour'][:, 3] = 255
    header = _HEADER.pack(_HEADER.size, _VERTEX.itemsize, 12, len(vertices), len(mesh.faces))
    return b'version 2.00\n' + header + vertices.tobytes() + mesh.faces.astype('<u4').tobytes()


def restyle(mesh: Mesh, look: Look) -> Mesh:
    """Return a mesh redrawn the way ``look`` says."""
    axes, centre, length = _main_axes(mesh.positions)
    mesh = _resized(mesh, axes, centre, look.size)
    strength = min(max(look.strength, 1), 100) / 100
    if look.style == 'see_through':
        mesh = _shattered(mesh, length * _PIECE, 0.06 + 0.7 * strength)
    elif look.style == 'outline':
        mesh = _outlined(mesh, axes, centre, length, length * (0.0015 + 0.009 * strength))
    return _coloured(mesh, look.color, axes[0], centre)


def restyled_body(body: bytes, look: Look) -> bytes:
    """Return a mesh file redrawn the way ``look`` says.

    Raises
    ------
    ValueError
        The body is not a mesh that can be read.
    """
    return write_mesh(restyle(read_mesh(body), look))


# -- shape ---------------------------------------------------------------- #


def _vertex_normals(
    positions: NDArray[np.float32], faces: NDArray[np.int64]
) -> NDArray[np.float32]:
    normals = np.zeros_like(positions)
    flat = _face_normals(positions[faces], unit=False)
    for corner in range(3):
        np.add.at(normals, faces[:, corner], flat)
    return _unit(normals)


def _unit(vectors: NDArray[np.floating]) -> NDArray[np.float32]:
    lengths = np.linalg.norm(vectors, axis=-1, keepdims=True)
    return (vectors / np.where(lengths > 0, lengths, 1)).astype(np.float32)


def _face_normals(triangles: NDArray[np.floating], *, unit: bool = True) -> NDArray[np.float32]:
    crossed = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    return _unit(crossed) if unit else crossed.astype(np.float32)


def _main_axes(
    positions: NDArray[np.float32],
) -> tuple[NDArray[np.float32], NDArray[np.float32], float]:
    """Return three axes, the longest first, the middle, and the length along the first."""
    middle = positions.mean(axis=0)
    _, _, axes = np.linalg.svd(np.cov((positions - middle).T) + np.eye(3) * 1e-12)
    # Same way round for every mesh, so the colours of neighbouring ones agree
    largest = np.abs(axes).argmax(axis=1)
    axes = axes * np.sign(axes[np.arange(3), largest])[:, None]
    along = (positions - middle) @ axes.T
    low, high = along.min(axis=0), along.max(axis=0)
    centre = middle + ((low + high) / 2) @ axes
    return axes.astype(np.float32), centre.astype(np.float32), float((high - low).max()) or 1.0


def _resized(mesh: Mesh, axes: NDArray[np.float32], centre: NDArray[np.float32], size: int) -> Mesh:
    scale = min(max(size, MIN_SIZE), MAX_SIZE) / 100
    if scale == 1:
        return mesh
    placed = (mesh.positions - centre) @ axes.T
    placed[:, 1:] *= scale
    positions = (placed @ axes + centre).astype(np.float32)
    return Mesh(positions, mesh.normals, mesh.uvs, mesh.colours, mesh.faces)


def _shattered(mesh: Mesh, longest: float, kept: float) -> Mesh:
    """Cut a mesh into small pieces and shrink each, leaving gaps to look through."""
    corners = np.concatenate(
        [mesh.positions, mesh.normals, mesh.uvs, mesh.colours.astype(np.float32)], axis=1
    )[mesh.faces]
    for _ in range(_MAX_SPLITS):
        sides = np.linalg.norm(corners[:, [1, 2, 0], :3] - corners[:, :, :3], axis=2)
        large = sides.max(axis=1) > longest
        if not large.any() or len(corners) + large.sum() > _MAX_FACES:
            break
        # Halved across the longest side, which keeps the pieces compact
        split = corners[large]
        first = sides[large].argmax(axis=1)
        rows = np.arange(len(split))
        a, b, c = (split[rows, (first + turn) % 3] for turn in range(3))
        middle = (a + b) / 2
        halves = [np.stack([a, middle, c], axis=1), np.stack([middle, b, c], axis=1)]
        corners = np.concatenate([corners[~large], *halves])
    positions = corners[:, :, :3]
    # The share that is left is an area, so its root is the length
    positions = positions.mean(axis=1, keepdims=True) * (1 - kept**0.5) + positions * kept**0.5
    flat = corners.reshape(-1, corners.shape[2])
    return Mesh(
        positions.reshape(-1, 3).astype(np.float32),
        _unit(flat[:, 3:6]),
        flat[:, 6:8].astype(np.float32),
        np.clip(flat[:, 8:11] + 0.5, 0, 255).astype(np.uint8),
        np.arange(len(flat), dtype=np.int64).reshape(-1, 3),
    )


def _outlined(
    mesh: Mesh,
    axes: NDArray[np.float32],
    centre: NDArray[np.float32],
    length: float,
    radius: float,
) -> Mesh:
    """Draw rods along the creases of a mesh, around it and along it."""
    triangles = mesh.positions[mesh.faces]
    placed = (triangles - centre) @ axes.T
    pieces = [_creases(mesh)]
    for ring in range(_RINGS):
        # Not at the very ends, where the shape may be closed off flat
        level = length * ((ring + 0.5) / _RINGS - 0.5)
        pieces.append(_cut(triangles, placed[:, :, 0] - level))
    pieces.extend(_cut(triangles, placed[:, :, axis]) for axis in (1, 2))
    lines = np.concatenate(pieces)
    lines = lines[np.linalg.norm(lines[:, 1] - lines[:, 0], axis=1) > radius * 0.1]
    return _rods(lines[: _MAX_FACES // 6], radius)


def _cut(triangles: NDArray[np.float32], heights: NDArray[np.floating]) -> NDArray[np.float32]:
    """Return the lines where triangles pass through height zero."""
    above = heights > 0
    crossing = above.any(axis=1) & ~above.all(axis=1)
    if not crossing.any():
        return np.empty((0, 2, 3), np.float32)
    shape, heights, above = triangles[crossing], heights[crossing], above[crossing]
    rows = np.arange(len(shape))
    # The corner that is alone on its side of the cut
    alone = np.where(above.sum(axis=1) == 1, above.argmax(axis=1), (~above).argmax(axis=1))
    ends = []
    for turn in (1, 2):
        other = (alone + turn) % 3
        start, stop = heights[rows, alone], heights[rows, other]
        share = (start / (start - stop))[:, None]
        ends.append(shape[rows, alone] * (1 - share) + shape[rows, other] * share)
    return np.stack(ends, axis=1).astype(np.float32)


def _creases(mesh: Mesh) -> NDArray[np.float32]:
    """Return the edges where the surface ends or bends sharply."""
    span = float(np.ptp(mesh.positions, axis=0).max()) or 1.0
    # Vertices are doubled where the texture has a seam; those are not edges
    keys = np.round(mesh.positions / (span * _WELD)).astype(np.int64)
    _, first, welded = np.unique(keys, axis=0, return_index=True, return_inverse=True)
    faces = welded.reshape(-1)[mesh.faces]
    normals = _face_normals(mesh.positions[mesh.faces])
    edges = np.sort(np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1)
    owner = np.tile(np.arange(len(faces)), 3)
    order = np.lexsort((edges[:, 1], edges[:, 0]))
    edges, owner = edges[order], owner[order]
    starts = np.flatnonzero(np.r_[True, (edges[1:] != edges[:-1]).any(axis=1)])
    counts = np.diff(np.r_[starts, len(edges)])
    second = np.minimum(starts + 1, len(edges) - 1)
    bend = (normals[owner[starts]] * normals[owner[second]]).sum(axis=1)
    sharp = (counts == 1) | (bend < _CREASE_COSINE)
    chosen = edges[starts[sharp]]
    chosen = chosen[chosen[:, 0] != chosen[:, 1]]
    return mesh.positions[first][chosen]


def _rods(lines: NDArray[np.float32], radius: float) -> Mesh:
    """Return a three-sided rod for every line."""
    along = _unit(lines[:, 1] - lines[:, 0])
    helper = np.where(np.abs(along[:, [1]]) < 0.9, [[0.0, 1.0, 0.0]], [[1.0, 0.0, 0.0]])
    side = _unit(np.cross(along, helper))
    up = np.cross(along, side)
    normals, positions = [], []
    for corner in range(3):
        angle = corner * 2 * np.pi / 3
        out = side * np.cos(angle) + up * np.sin(angle)
        for end in range(2):
            normals.append(out)
            positions.append(lines[:, end] + out * radius)
    count = len(lines)
    points = np.stack(positions, axis=1).reshape(-1, 3)
    # Corners 0-1, 2-3 and 4-5 are the two ends of each edge of the rod
    pattern = np.array(
        [
            [a, c, b]
            for a, b, c in ((0, 1, 2), (1, 3, 2), (2, 3, 4), (3, 5, 4), (4, 5, 0), (5, 1, 0))
        ]
    )
    faces = (np.arange(count)[:, None, None] * 6 + pattern).reshape(-1, 3)
    return Mesh(
        points.astype(np.float32),
        np.stack(normals, axis=1).reshape(-1, 3).astype(np.float32),
        np.zeros((count * 6, 2), np.float32),
        np.full((count * 6, 3), 255, np.uint8),
        faces.astype(np.int64),
    )


# -- colour --------------------------------------------------------------- #


def _coloured(
    mesh: Mesh, color: str, axis: NDArray[np.float32], centre: NDArray[np.float32]
) -> Mesh:
    if color == OWN_COLOR:
        return mesh
    count = len(mesh.positions)
    if color == RAINBOW:
        along = (mesh.positions - centre) @ axis
        span = float(np.ptp(along)) or 1.0
        colours = _rainbow((along - along.min()) / span)
    else:
        colours = np.tile(np.array(parse_color(color), np.uint8), (count, 1))
    return Mesh(mesh.positions, mesh.normals, mesh.uvs, colours, mesh.faces)


def _rainbow(places: NDArray[np.floating]) -> NDArray[np.uint8]:
    # Stops at violet, so the two ends differ
    hue = (places * 0.85)[:, None] * 6
    channels = np.abs((hue + np.array([0.0, 4.0, 2.0])) % 6 - 3) - 1
    return np.clip(channels * 255, 0, 255).astype(np.uint8)


def parse_color(color: str) -> tuple[int, int, int]:
    """Read ``#rrggbb``; anything else is white."""
    try:
        red, green, blue = bytes.fromhex(color.removeprefix('#'))
    except ValueError:
        return 255, 255, 255
    return red, green, blue
