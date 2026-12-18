"""Read literal META labels and load a local package for the duration of its use."""

import ast
import sys
from contextlib import contextmanager
from importlib.abc import MetaPathFinder
from importlib.machinery import PathFinder, SourceFileLoader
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
    """Read companion data from the same snapshot as the running Python package."""
    from src.workshop.store import execution_path

    with execution_path(path) as source, _load(source.resolve()) as meta:
        yield meta, source.parent


@contextmanager
def strategy_package(kind: str, folder: Path, *, before_load=None):
    """Open one route/patrol snapshot, executing Python only for a custom strategy."""
    from src.core.strategies import uses_builtin
    from src.workshop.store import execution_path

    path = folder / "meta.py"
    # Check installation, revocation and file identity before classifying the snapshot.
    with execution_path(path) as source:
        scripted = not uses_builtin(kind, source.parent, managed=source != path)
        if before_load is not None:
            before_load(scripted, source.parent)
        if not scripted:
            yield None, source.parent
        else:
            with _load(source.resolve()) as meta:
                yield meta, source.parent


class _SourceLoader(SourceFileLoader):
    def get_code(self, fullname):
        # A same-second edit can have the same byte length as the cached version.
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _PackageFinder(MetaPathFinder):
    """Use current source only for relative imports in this one private package."""

    def __init__(self, package: str):
        self.prefix = package + "."

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(self.prefix):
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is not None and isinstance(spec.loader, SourceFileLoader):
            spec.loader = _SourceLoader(fullname, spec.loader.path)
        return spec


@contextmanager
def _load(path: Path):
    package = f"_local_{uuid4().hex}"
    finder = _PackageFinder(package)
    module = ModuleType(package)
    module.__file__ = str(path)
    module.__package__ = package
    module.__path__ = [str(path.parent)]
    sys.modules[package] = module
    sys.meta_path.insert(0, finder)
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), vars(module))
        meta = getattr(module, "META", None)
        if not isinstance(meta, dict):
            raise ValueError("META must be a dictionary")
        yield meta
    finally:
        sys.meta_path.remove(finder)
        for name in tuple(sys.modules):
            if name == package or name.startswith(package + "."):
                sys.modules.pop(name, None)
