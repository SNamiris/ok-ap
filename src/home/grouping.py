"""Stable building order shared by the terminal view and its production runner."""

from collections import Counter
from collections.abc import Callable, Collection, Iterable

from src.data.home_orders import TERMINAL_RECIPES


def compatible_buildings(item: int, preferred: str = "") -> tuple[str, ...]:
    buildings = tuple(b.value for b in TERMINAL_RECIPES[item].buildings)
    if preferred:
        if preferred not in buildings:
            raise ValueError("Building cannot make the selected product")
        return (preferred,)
    return buildings


def group_by_building[T](
    rows: Iterable[T],
    *,
    item: Callable[[T], int],
    preferred: Callable[[T], str],
    available: Collection[str] | None = None,
) -> list[tuple[str, list[T]]]:
    """Choose one primary station type per row without consuming a uniquely required one."""
    candidates = []
    exclusive = Counter()
    for row in rows:
        choices = compatible_buildings(item(row), preferred(row))
        usable = choices if available is None else tuple(b for b in choices if b in available)
        if len(usable) == 1:
            exclusive[usable[0]] += 1
        candidates.append((row, usable or choices))

    groups: dict[str, list[T]] = {}
    for row, choices in candidates:
        # min preserves recipe order on ties. A missing building still needs a result.
        building = min(choices, key=lambda b: exclusive[b])
        groups.setdefault(building, []).append(row)
    return list(groups.items())
