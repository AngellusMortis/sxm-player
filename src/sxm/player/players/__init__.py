"""Export the player implementations."""

from __future__ import annotations

from .base import BasePlayer, PlayerParam
from .cli import CLIPlayer

# debug.py is not included in published package
try:
    from sxm.player.debug.player import DebugPlayer
except ImportError:
    DebugPlayer = None

# discord.py is an optional dependency (`sxm-player[discord]`): the player
# is only importable when the extra is installed
try:
    from sxm.player.discord.player import DiscordPlayer
except ImportError:
    DiscordPlayer = None

__all__ = ["BasePlayer", "CLIPlayer", "DebugPlayer", "DiscordPlayer", "PlayerParam"]
