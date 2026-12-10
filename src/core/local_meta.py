"""Read literal META labels and load one trusted local package for the duration of its use."""

import ast
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from uuid import uuid4


def literal_fields(node):
    if not isinstance(node, ast.Dict):
        return {}
    return {
        key.value: value
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def meta_label(fields, fallback):
    name = fields.get("name")
    if isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value:
        return name.value
    return fallback


def meta_fields(path: Path) -> dict:
    tree = ast.parse(path.read_bytes(), filename=str(path))
    entries = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets = [statement.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "META":
                entries = literal_fields(statement.value)
            elif (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "META"
                and isinstance(target.slice, ast.Constant)
                and isinstance(target.slice.value, str)
            ):
                entries[target.slice.value] = statement.value
    return entries


@contextmanager
def local_meta(path: Path):
    with local_package(path) as (meta, _):
        yield meta


@contextmanager
def local_package(path: Path):
    """Read companion data from the same reviewed snapshot as the running Python package."""
    from src.workshop.store import execution_path

    with execution_path(path) as source, _load(source.resolve()) as meta:
        yield meta, source.parent


@contextmanager
def _load(path: Path):
    package = f"_local_{uuid4().hex}"
    module = ModuleType(package)
    module.__file__ = str(path)
    module.__package__ = package
    module.__path__ = [str(path.parent)]
    sys.modules[package] = module
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), vars(module))
        meta = getattr(module, "META", None)
        if not isinstance(meta, dict):
            raise ValueError("META must be a dictionary")
        yield meta
    finally:
        for name in tuple(sys.modules):
            if name == package or name.startswith(package + "."):
                sys.modules.pop(name, None)
