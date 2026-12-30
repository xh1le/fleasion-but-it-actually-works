"""First-person arms: which meshes they are and the ready-made looks for them."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Literal, cast

type Style = Literal['solid', 'see_through', 'outline']

STYLES: tuple[Style, ...] = ('solid', 'see_through', 'outline')
# Colour values besides '#rrggbb'
OWN_COLOR = ''
RAINBOW = 'rainbow'

MIN_SIZE, MAX_SIZE = 50, 150

# The arms are downloaded as this game, which is the only one allowed to
PHANTOM_FORCES_PLACE = 292439477
# Arms, hands, sleeves and what is worn on them in Phantom Forces
PHANTOM_FORCES_ARMS = (
    77077880424722,
    78459158577279,
    81315314410608,
    83033169369113,
    87609398036047,
    87931377896090,
    95189694288960,
    95195898102733,
    97227571258312,
    106591579144429,
    108016769059044,
    108128334741270,
    108301009265498,
    110770977399083,
    110858584893851,
    111525819308010,
    113984862329608,
    116639919259887,
    117817582853198,
    124584494443746,
    124601434644304,
    126061859441384,
    131346006514353,
    134502110888591,
    135951047174912,
    140242362964055,
)


@dataclass(frozen=True, slots=True)
class Look:
    """How a mesh is redrawn.

    Parameters
    ----------
    style:
        What is drawn of the surface.
    color:
        ``OWN_COLOR``, ``RAINBOW`` or a ``#rrggbb`` colour.
    size:
        Thickness across the length of the mesh, in percent.
    strength:
        1 to 100: how much of a see-through mesh is left, or how thick the lines
        of an outline are.
    """

    style: Style = 'solid'
    color: str = OWN_COLOR
    size: int = 100
    strength: int = 50


# Setting values besides a preset's name
NORMAL = ''
HIDDEN = 'hidden'
CUSTOM = 'custom'

PRESETS: dict[str, Look] = {
    'rainbow_clear': Look('see_through', RAINBOW, 100, 30),
    'outline': Look('outline', '#ffffff', 100, 35),
    'rainbow_outline': Look('outline', RAINBOW, 100, 35),
    'rainbow': Look('solid', RAINBOW),
    'clear': Look('see_through', OWN_COLOR, 100, 30),
    'white': Look('solid', '#ffffff'),
    'slim': Look('solid', OWN_COLOR, 65),
}
# Everything that can be chosen, in the order it is shown
CHOICES = (NORMAL, HIDDEN, *PRESETS)


@dataclass(frozen=True, slots=True)
class ArmsChoice:
    """What the player picked: a preset, or ``CUSTOM`` with a look of their own."""

    name: str = NORMAL
    look: Look = Look()

    @classmethod
    def load(cls, raw: object) -> ArmsChoice:
        """Read a saved choice; anything unknown is the normal arms."""
        if not isinstance(raw, dict):
            return cls()
        raw = cast('dict[str, Any]', raw)
        name = raw.get('name')
        if name in PRESETS:
            return cls(str(name), PRESETS[str(name)])
        if name == HIDDEN:
            return cls(HIDDEN)
        style, color = raw.get('style'), raw.get('color')
        size, strength = raw.get('size'), raw.get('strength')
        if (
            name != CUSTOM
            or style not in STYLES
            or not isinstance(color, str)
            or not isinstance(size, int)
            or not isinstance(strength, int)
        ):
            return cls()
        return cls(CUSTOM, Look(style, color, size, strength))

    def save(self) -> dict[str, str | int]:
        """Return what ``load`` reads."""
        if self.name != CUSTOM:
            return {'name': self.name}
        look = self.look
        return {
            'name': self.name,
            'style': look.style,
            'color': look.color,
            'size': look.size,
            'strength': look.strength,
        }

    def adjusted(self, **changes: str | int) -> ArmsChoice:
        """Return a look of the player's own that starts from this one."""
        look = replace(self.look, **changes)  # pyright: ignore[reportArgumentType]
        return ArmsChoice(CUSTOM, look)

    @property
    def value(self) -> str:
        """Return the part of a cache rule that tells this look from others."""
        look = self.look
        return f'{look.style}|{look.color}|{look.size}|{look.strength}'


def look_from_value(value: str) -> Look:
    """Read what ``ArmsChoice.value`` wrote."""
    style, color, size, strength = value.split('|')
    if style not in STYLES:
        raise ValueError(f'unknown style {style}')
    return Look(style, color, int(size), int(strength))
