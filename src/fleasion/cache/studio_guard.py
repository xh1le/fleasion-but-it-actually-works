"""Keep Roblox Studio free of replacements.

Studio gets an asset cache of its own, which it uses from its next start on. A
Studio that still shares the player's cache would load the replacements too, so
they are taken out for as long as it is open.
"""

from __future__ import annotations

from ..utils.studio_cache import studio_shares_cache


def paused_for_studio(config: object) -> bool:
    """Return whether replacements are out of the cache because of an open Studio."""
    return bool(getattr(config, 'keep_studio_unmodified', False)) and studio_shares_cache()
