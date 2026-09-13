"""Registers the extracted slash-command module with the running bot."""

from __future__ import annotations

from discord.ext import commands

import command_handlers


async def setup(bot: commands.Bot) -> None:
    """Transfer command declarations to the active application command tree."""
    declared_commands = list(command_handlers.bot.tree.get_commands())

    # Handler functions resolve this module-global name at call time. Replacing
    # it ensures all commands use main.py's MusicManager rather than the
    # disconnected declaration-only client created during import.
    command_handlers.bot = bot

    for command in declared_commands:
        bot.tree.add_command(command)
