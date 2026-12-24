"""/help muss jeden Slash-Command nennen, den die Cogs registrieren."""
from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

from discord import app_commands
from discord.ext import commands

from cogs.help import CATEGORIES, _category_embed


def loaded_extensions():
    """bot.COGS ohne Import: bot.py öffnet dabei die Datenbank und liest die .env."""
    source = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
    return next(ast.literal_eval(node.value) for node in ast.parse(source).body
                if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "COGS")


def registered_commands(extensions):
    """Namen aller Commands und Gruppen, direkt aus den Cog-Klassen gelesen."""
    names, groups = set(), set()
    for extension in extensions:
        module = importlib.import_module(extension)
        cogs = [value for value in vars(module).values()
                if isinstance(value, type) and issubclass(value, commands.Cog) and value.__module__ == extension]
        for command in (command for cog in cogs for command in cog.__cog_app_commands__):
            is_group = isinstance(command, app_commands.Group)
            for item in [command, *(command.walk_commands() if is_group else ())]:
                (groups if isinstance(item, app_commands.Group) else names).add(item.qualified_name)
    return names, groups


def listed_commands(groups):
    """Löst Kurzformen wie „/oaken on / off“ und „/hug · /pat“ in einzelne Commands auf."""
    listed = set()
    for text, _description in (entry for category in CATEGORIES.values() for entry in category["commands"]):
        for part in re.sub(r"<[^>]*>|\[[^\]]*\]|[@#]\w+", "", text).split("·"):
            if not part.strip().startswith("/"):
                continue  # Hinweise wie „Audit-Log“ sind keine Commands.
            name, *words = re.findall(r"[\w-]+", part)
            while words and f"{name} {words[0]}" in groups:
                name = f"{name} {words.pop(0)}"
            listed |= {f"{name} {word}" for word in words} if name in groups else {name}
    return listed


def test_help_lists_exactly_the_registered_commands():
    names, groups = registered_commands(loaded_extensions())
    assert listed_commands(groups) == names - {"help"}


def test_help_categories_fit_into_discord_limits():
    assert len(CATEGORIES) <= 25
    for key, category in CATEGORIES.items():
        assert len(_category_embed("Yamikun", key).description) <= 4096
        assert len(category["title"]) <= 100 and len(category["short"]) <= 100
