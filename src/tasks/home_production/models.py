"""Validated production rows. A null quantity fills available slots using game MAX."""

from dataclasses import dataclass
from enum import Enum, auto

from src.data.home_products import BUILDINGS, HOME_PRODUCTS, MAX_REQUESTED_QUANTITY
from src.home.reading import HomeReadError


class BatchResult(Enum):
    STARTED = auto()
    FULL = auto()
    SHORTAGE = auto()


@dataclass
class ProductionEntry:
    building: str
    product: str
    quantity: int | None
    scheduled: int = 0
    quality: str = "high"
    reason: str = ""
    uncertain: bool = False
    out_of_materials: bool = False
    count_incomplete: bool = False
    conflict: str = ""

    @property
    def selection(self):
        quality = self.quality if HOME_PRODUCTS[self.product].selectable_quality else "high"
        return self.building, self.product, self.quantity, quality

    @property
    def needs_batch(self):
        return not (self.conflict or self.uncertain or self.out_of_materials) and (
            self.quantity is None or self.scheduled < self.quantity
        )


def production_entries(rows, tr=str):
    if not isinstance(rows, list) or not rows:
        raise HomeReadError(tr("请先添加家园产品和数量。"))
    entries = []
    for position, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise HomeReadError(tr("生产队列含有无效的产品或数量。"))
        building = row.get("building")
        if not isinstance(building, str) or building not in BUILDINGS:
            raise HomeReadError(tr("请为队列第 {number} 项选择建筑。").format(number=position))
        product = row.get("product")
        if (
            not isinstance(product, str)
            or product not in HOME_PRODUCTS
            or building not in HOME_PRODUCTS[product].buildings
        ):
            raise HomeReadError(tr("请为队列第 {number} 项选择产品。").format(number=position))
        quantity = row.get("quantity")
        quality = row.get("quality", "high")
        if quality not in ("high", "low") or (
            quantity is not None and (type(quantity) is not int or not 1 <= quantity <= MAX_REQUESTED_QUANTITY)
        ):
            raise HomeReadError(tr("生产队列含有无效的产品或数量。"))
        entries.append(ProductionEntry(building, product, quantity, quality=quality))
    return entries
