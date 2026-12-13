"""Product-specific recipe selection and material controls for one verified station."""

from src.data.home_products import COOKING_POT, COOKING_SHOP, HOME_PRODUCTS, MILL, WORKBENCH, WORKSHOP


class BaseProductionHandler:
    def __init__(self, ui):
        self.ui = ui

    def select(self, station, product, frame):
        return self.ui._open_product(station, product, frame=frame)

    def prepare(self, station, entry, frame):
        return frame

    def verify(self, station, entry, frame):
        return self.ui._on_product(frame, station, entry.product)


class CookingHandler(BaseProductionHandler):
    def prepare(self, station, entry, frame):
        # Always restore the requested preference. A second row can choose the opposite quality.
        return self.ui._refresh_quality(station, entry.product, entry.quality)

    def verify(self, station, entry, frame):
        if not super().verify(station, entry, frame):
            return False
        control = self.ui._quality_control(frame)
        return control is not None and control[0] == entry.quality


class WorkshopHandler(BaseProductionHandler):
    def verify(self, station, entry, frame):
        if not super().verify(station, entry, frame):
            return False
        if station.building != WORKSHOP or HOME_PRODUCTS[entry.product].preferred_tab != "merchandise":
            return True
        from src.data.feature_list import FeatureList
        from src.tasks.home_orders.interface import crop

        icon = crop(frame, 0.466, 0.148, 0.488, 0.188)
        active = (icon[:, :, 2].astype(float) - icon[:, :, 0] > 80).mean() > 0.10
        return active and self.ui.find_one(FeatureList.home_workshop_goods_tab, frame=frame) is not None


def handler_for(ui, building):
    if building == MILL:
        from src.tasks.home_production.mill import MillHandler

        return MillHandler(ui)
    if building in (COOKING_POT, COOKING_SHOP):
        return CookingHandler(ui)
    if building in (WORKBENCH, WORKSHOP):
        return WorkshopHandler(ui)
    return BaseProductionHandler(ui)
