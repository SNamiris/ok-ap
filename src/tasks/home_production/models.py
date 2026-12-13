"""Validated production rows. A null quantity fills available slots using game MAX."""

from dataclasses import dataclass

from src.data.home_products import BUILDINGS, HOME_PRODUCTS, MAX_REQUESTED_QUANTITY
from src.image.stability import hamming_distance
from src.tasks.home_orders.interface import OrderReadError, QueueSlot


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

    @property
    def selection(self):
        return self.building, self.product, self.quantity, self.quality

    @property
    def needs_batch(self):
        return not (self.uncertain or self.out_of_materials) and (
            self.quantity is None or self.scheduled < self.quantity
        )


@dataclass
class TrackedSlot:
    slot: QueueSlot
    icon: int
    owned: bool = False

    def matches(self, observed, *, shifted=False):
        slot, icon = observed
        return (
            self.slot.total == slot.total
            and self.slot.done <= slot.done
            and (shifted or hamming_distance(self.icon, icon) <= 12)
        )


def production_entries(rows, tr=str):
    if not isinstance(rows, list) or not rows:
        raise OrderReadError(tr("请先添加家园产品和数量。"))
    entries = []
    for position, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise OrderReadError(tr("生产队列含有无效的产品或数量。"))
        building = row.get("building")
        if not isinstance(building, str) or building not in BUILDINGS:
            raise OrderReadError(tr("请为队列第 {number} 项选择建筑。").format(number=position))
        product = row.get("product")
        if (
            not isinstance(product, str)
            or product not in HOME_PRODUCTS
            or building not in HOME_PRODUCTS[product].buildings
        ):
            raise OrderReadError(tr("请为队列第 {number} 项选择产品。").format(number=position))
        quantity = row.get("quantity")
        quality = row.get("quality", "high")
        if quality not in ("high", "low") or (
            quantity is not None and (type(quantity) is not int or not 1 <= quantity <= MAX_REQUESTED_QUANTITY)
        ):
            raise OrderReadError(tr("生产队列含有无效的产品或数量。"))
        entries.append(ProductionEntry(building, product, quantity, quality=quality))
    return entries
