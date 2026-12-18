"""家园资产的输出布局、引用追踪和整批发布。"""

import json
import re
import shutil
from contextlib import ExitStack
from pathlib import Path

from src.data.home_buildings import BUILDING_DIR, HOME_DIR, ITEM_DIR

ITEMS = ITEM_DIR.relative_to(HOME_DIR)
TEMPLATES = BUILDING_DIR.relative_to(HOME_DIR) / "templates"
RECIPES = Path("recipes/recipes.json")
BUILDINGS = Path("buildings/buildings.json")
ORDERS = Path("orders/orders.json")

type Documents = dict[Path, dict]


def _referenced_files(documents: Documents, *, legacy: bool = False) -> set[Path]:
    """仅追踪索引中有记录的图标和模板，旧布局的路径同样限定在已知目录内。"""
    files = set()

    def item(name, old_folder):
        filename = Path(name).name
        if filename.endswith(".webp"):
            files.add(ITEMS / filename)
        if legacy:
            files.add(Path(old_folder) / filename)

    recipe_doc = documents.get(RECIPES, {})
    for recipe in recipe_doc.get("recipes", []):
        if icon := recipe.get("icon"):
            item(icon, "recipes/icons")
    for recipe in recipe_doc.get("forging_recipes", []):
        if icon := recipe.get("icon"):
            item(icon, "recipes/icons")
        for slot in recipe.get("ingredients", ()):
            for option in slot.get("options", (slot,)):
                if icon := option.get("icon"):
                    item(icon, "recipes/icons")
        for entry in (*recipe.get("targeting_cost", ()), *recipe.get("possible_outputs", ())):
            if icon := entry.get("icon"):
                item(icon, "recipes/icons")
    for record in documents.get(BUILDINGS, {}).get("buildings", {}).values():
        if template := record.get("template"):
            files.add(TEMPLATES / Path(template).name)
        if preview := record.get("preview_icon"):
            item(preview, "buildings/icons")
        if legacy:
            if icon := record.get("icon"):
                files.add(Path("buildings/icons") / Path(icon).name)
            if animation := record.get("animation"):
                files.add(Path("buildings/animations") / Path(animation["image"]).name)
    for row in documents.get(ORDERS, {}).get("items", {}).values():
        icon = Path(row["icon"])
        if icon.suffix == ".webp":
            files.add(ITEMS / icon.name)
            if legacy and icon.parent == Path("orders/icons"):
                files.add(icon)
    return {p for p in files if re.fullmatch(r"[\w-]+\.(?:png|webp|bin)", p.name)}


def _replace(source: Path, dest: Path, rollback: ExitStack) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    backup = source.with_suffix(source.suffix + ".bak")
    if dest.is_file():
        if source.read_bytes() == dest.read_bytes():
            return
        shutil.copy2(dest, backup)
    source.replace(dest)
    if backup.exists():
        rollback.callback(backup.replace, dest)
    else:
        rollback.callback(dest.unlink, missing_ok=True)


def publish(
    home: Path,
    stage: Path,
    documents: Documents,
    csv: tuple[Path, Path] | None = None,
) -> set[Path]:
    """先发布纹理，再替换索引，最后移除不再引用的文件。写入中断时恢复本次改动。"""
    previous = {
        path: json.loads((home / path).read_text(encoding="utf-8")) for path in documents if (home / path).is_file()
    }
    current = _referenced_files(documents)
    obsolete = _referenced_files(previous, legacy=True) - current
    if csv and csv[1].resolve().is_relative_to(home.resolve()):
        relative = csv[1].resolve().relative_to(home.resolve())
        if relative in documents or relative in current or relative in obsolete:
            raise ValueError(f"CSV 路径与家园资产冲突 {relative}")
    for path, document in documents.items():
        (stage / path).parent.mkdir(parents=True, exist_ok=True)
        (stage / path).write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

    with ExitStack() as rollback:
        for path in sorted(current):
            _replace(stage / path, home / path, rollback)
        for path in documents:
            _replace(stage / path, home / path, rollback)
        if csv:
            _replace(*csv, rollback)
        for path in sorted(obsolete):
            if (home / path).is_file():
                backup = stage / path
                backup.parent.mkdir(parents=True, exist_ok=True)
                (home / path).replace(backup)
                rollback.callback(backup.replace, home / path)
        legacy = home / "buildings/animations"
        if legacy.is_dir() and not any(legacy.iterdir()):
            legacy.rmdir()
        rollback.pop_all()
    return current
