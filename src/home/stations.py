"""Local addresses used only to group and open buildings during one production pass."""

from dataclasses import dataclass

from src.data.home_buildings import HomeBuilding


@dataclass(frozen=True, slots=True)
class Station:
    building: HomeBuilding
    instance: str
