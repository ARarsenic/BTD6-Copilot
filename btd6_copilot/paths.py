from pathlib import Path


PACKAGE = Path(__file__).resolve().parent
MAPS = PACKAGE.parent / "maps"
BLOON_SPRITES = PACKAGE.parent / "bloons"
BLOON_TEMPLATES = PACKAGE / "assets" / "bloons"
HUD_TEMPLATES = PACKAGE / "assets" / "hud"
DEFAULT_CONFIG = MAPS / "monkey_meadow" / "16x9.json"


def resolve_config(path):
    # Keep explicit paths from earlier commands and saved run headers usable.
    legacy = PACKAGE
    aliases = {MAPS / "tree_stump" / "16x10-tuned.json": MAPS / "tree_stump" / "16x10.json",
               legacy / "monkey_meadow.json": DEFAULT_CONFIG,
               legacy / "monkey_meadow_16x10.json": DEFAULT_CONFIG.with_name("16x10.json")}
    return aliases.get(path.resolve(), path) if not path.exists() else path
