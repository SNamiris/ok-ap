"""Search and display backpack stacks and forgeable equipment using bundled transparent item art."""

import unicodedata
from functools import lru_cache

from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QFont, QIcon, QPainter, QPen
from PySide6.QtWidgets import QListView, QListWidget, QListWidgetItem, QStyle, QStyledItemDelegate

from src.data.home_buildings import ITEM_DIR
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID, forging_recipe_label
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids

KEY = Qt.ItemDataRole.UserRole
_DANGER_EQUIP_STATUSES = frozenset({"原材料不足", "该套装或难度尚未解锁", "未找到配方", "未找到建筑"})
_WARNING_EQUIP_STATUSES = frozenset({"批次待核对", "队列被占用", "无法读取锻造铺界面"})


def _normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split()).replace("ü", "v")


@lru_cache(maxsize=2048)
def _syllables(name):
    from pypinyin import Style, pinyin

    return tuple({char, *pinyin(char, style=Style.NORMAL, heteronym=True, strict=False)[0]} for char in name)


def matches_item(name, query, *, chinese):
    """Allow any syllable prefix, including initials and literal Chinese, in one search."""
    query, name = _normalize(query), _normalize(name)
    if query in name:
        return True
    if not chinese or not any("a" <= c <= "z" for c in query):
        return False
    positions = set()
    for options in _syllables(name):
        positions.add(0)
        next_positions = set()
        for start in positions:
            for syllable in options:
                for end, letter in enumerate(syllable, start + 1):
                    if query[end - 1] != letter:
                        break
                    if end == len(query):
                        return True
                    next_positions.add(end)
        positions = next_positions
    return False


def priority_names(widget):
    high = widget.tr("优先高品质食材")
    low = widget.tr("优先低品质食材")
    return {
        key: widget.tr(TERMINAL_RECIPES[key].name) + " · " + (high if priority == "high" else low)
        for key, priority in FOOD_PRIORITIES.items()
    }


@lru_cache(maxsize=1024)
def item_icon(key):
    if key in EQUIPMENT_TARGETS_BY_ID:
        icon_name = EQUIPMENT_TARGETS_BY_ID[key].item.icon
        assert icon_name is not None
        return QIcon(str(ITEM_DIR / icon_name))
    return QIcon(str(BACKPACK_ITEMS[output_ids(key)[0]].icon))


def _paint_card_frame(painter, option, key):
    selected = option.state & QStyle.StateFlag.State_Selected
    hover = option.state & QStyle.StateFlag.State_MouseOver
    box = option.rect.adjusted(4, 4, -4, -4)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.setBrush(theme.color("control_hover" if hover else "surface"))
    painter.setPen(QPen(theme.color("accent" if selected or hover else "border"), 1.5 if selected else 1))
    painter.drawRoundedRect(box, 10, 10)
    x, y = box.center().x(), box.y()
    item_icon(key).paint(painter, QRect(x - 27, y + 7, 54, 54))
    return box, y


def _draw_card_label(painter, base_font, rect, text, role, size, strong=False, align=Qt.AlignmentFlag.AlignCenter):
    font = QFont(base_font)
    font.setPixelSize(size)
    font.setBold(strong)
    painter.setFont(font)
    painter.setPen(theme.color(role))
    painter.drawText(rect, align, painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, rect.width()))


class _StackDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        grid = self.parent()
        assert isinstance(grid, QListView)
        return grid.gridSize()

    def paint(self, painter, option, index):
        key = index.data(KEY)
        name = index.data()
        count, change, craft = index.data(KEY + 1)
        painter.save()
        box, y = _paint_card_frame(painter, option, key)
        if key in TERMINAL_RECIPES:
            _draw_card_label(painter, option.font, QRect(box.right() - 21, y + 3, 18, 18), "+", "accent", 16, True)
        if key in FOOD_PRIORITIES:
            name, _, craft = name.rpartition(" · ")
        elif grade := BACKPACK_ITEMS[key].grade:
            # Keep grades visible even when a localized item name has to be elided.
            name = name.removesuffix(f"  {grade}★")
            _draw_card_label(
                painter, option.font, QRect(box.right() - 24, y + 25, 24, 18), f"{grade}★", "warning", 11, True
            )
        if change:
            _draw_card_label(
                painter,
                option.font,
                QRect(box.x() + 6, y + 5, box.width() // 2, 16),
                f"{change:+}",
                "success" if change > 0 else "warning",
                11,
                True,
                Qt.AlignmentFlag.AlignLeft,
            )
        _draw_card_label(painter, option.font, box.adjusted(5, 59, -5, -27), name, "text", 13)
        if count or key not in TERMINAL_RECIPES:
            _draw_card_label(
                painter,
                option.font,
                box.adjusted(3, 80, -3, -5),
                f"{count:,}" if count is not None else "—",
                "text_secondary",
                13,
                True,
            )
        else:
            _draw_card_label(painter, option.font, box.adjusted(3, 80, -3, -5), craft, "accent", 12, True)
        painter.restore()


class _EquipDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        grid = self.parent()
        assert isinstance(grid, QListView)
        return grid.gridSize()

    def paint(self, painter, option, index):
        key = index.data(KEY)
        name = index.data()
        _, _, top_left, top_role, bottom_text, bottom_role, bottom_size = index.data(KEY + 1)
        painter.save()
        box, y = _paint_card_frame(painter, option, key)
        _draw_card_label(painter, option.font, QRect(box.right() - 21, y + 3, 18, 18), "+", "accent", 16, True)
        if top_left:
            _draw_card_label(
                painter,
                option.font,
                QRect(box.x() + 6, y + 5, box.width() - 30, 16),
                top_left,
                top_role,
                11,
                top_role != "text_secondary",
                Qt.AlignmentFlag.AlignLeft,
            )
        _draw_card_label(painter, option.font, box.adjusted(5, 59, -5, -27), name, "text", 13)
        _draw_card_label(painter, option.font, box.adjusted(3, 80, -3, -5), bottom_text, bottom_role, bottom_size, True)
        painter.restore()


class _CardGrid(QListWidget):
    def __init__(self):
        super().__init__()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setSpacing(0)
        self.setGridSize(QSize(112, 116))
        self.setStyleSheet("QListWidget {background: transparent; border: none;}")
        self.setMinimumHeight(150)

    def keyPressEvent(self, event):
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and self.currentItem()
            and not self.currentItem().isHidden()
        ):
            self.itemClicked.emit(self.currentItem())
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = max(1, self.viewport().width() - 1)
        size = QSize(width // max(1, width // 112), 116)
        if self.gridSize() != size:
            self.setGridSize(size)


class ItemGrid(_CardGrid):
    def __init__(self):
        super().__init__()
        self.setItemDelegate(_StackDelegate(self))

    def populate(self, names, state, craft, inventory):
        self.clear()
        for key in sorted(names, key=lambda k: (-state.stock[k], k not in TERMINAL_RECIPES)):
            count = state.stock[key] if state.updated else None
            item = QListWidgetItem(names[key])
            item.setData(KEY, key)
            item.setData(KEY + 1, (count, state.delta[key], craft))
            tip = [names[key]]
            if key not in FOOD_PRIORITIES:
                tip.append(inventory + "  " + (str(count) if count is not None else "—"))
            if key in TERMINAL_RECIPES:
                tip.append(craft)
            item.setToolTip("  ·  ".join(tip))
            self.addItem(item)

    def filter_items(self, text, chinese, mode=0):
        total = 0
        for row in range(self.count()):
            item = self.item(row)
            key = item.data(KEY)
            visible = (
                (mode != 1 or key in TERMINAL_RECIPES)
                and (mode != 2 or bool(item.data(KEY + 1)[0]))
                and (
                    matches_item(item.text(), text, chinese=chinese)
                    or (
                        chinese and key in BACKPACK_ITEMS and matches_item(BACKPACK_ITEMS[key].name, text, chinese=True)
                    )
                )
            )
            item.setHidden(not visible)
            total += int(visible)
        return total


class EquipmentGrid(_CardGrid):
    def __init__(self):
        super().__init__()
        self.setItemDelegate(_EquipDelegate(self))

    def populate(self, names, state, tr):
        self.clear()
        req_by_id = {req.item: req for req in state.equip_requests}
        order_index = {key: idx for idx, key in enumerate(EQUIPMENT_TARGETS_BY_ID)}
        craft = tr("可制作")
        counted_label = tr("上次盘点")
        primary_label = tr("首选配方")
        qty_label = tr("制作数量")
        ordered_keys = sorted(
            EQUIPMENT_TARGETS_BY_ID,
            key=lambda k: (k not in req_by_id, -state.equip_stock.get(k, 0), order_index[k]),
        )
        for key in ordered_keys:
            target = EQUIPMENT_TARGETS_BY_ID[key]
            req = req_by_id.get(key)
            known = req.current if (req is not None and req.checked) else state.equip_stock.get(key)
            slot_label = tr(target.slot_name)
            group_label = tr(target.group_name)
            recipe_label = tr(forging_recipe_label(target.candidates[0].recipe))
            if req is not None:
                if req.status in _DANGER_EQUIP_STATUSES:
                    req_role = "danger"
                elif req.status in _WARNING_EQUIP_STATUSES:
                    req_role = "warning"
                else:
                    req_role = "accent"
                top_left = f"+{req.remaining}"
                top_role = req_role
                bottom_text = f"{req.done} / {req.quantity}"
                bottom_role = req_role
                bottom_size = 12
            else:
                top_left = slot_label
                top_role = "text_secondary"
                if known is not None:
                    bottom_text = f"{known:,}"
                    bottom_role = "text_secondary"
                    bottom_size = 13
                else:
                    bottom_text = craft
                    bottom_role = "accent"
                    bottom_size = 12
            item = QListWidgetItem(names[key])
            item.setData(KEY, key)
            item.setData(
                KEY + 1,
                (
                    known,
                    req.quantity if req is not None else None,
                    top_left,
                    top_role,
                    bottom_text,
                    bottom_role,
                    bottom_size,
                ),
            )
            item.setData(KEY + 2, (target.slot, target.group_name, group_label))
            tip = [
                names[key],
                slot_label,
                group_label,
                f"{counted_label}  {known if known is not None else '—'}",
                f"{primary_label}  {recipe_label}",
            ]
            if req is not None:
                tip.append(f"{qty_label}  {req.done} / {req.quantity}")
            item.setToolTip("  ·  ".join(tip))
            self.addItem(item)

    def filter_items(self, text, chinese, slot_filter=0, group_filter=""):
        total = 0
        for row in range(self.count()):
            item = self.item(row)
            key = item.data(KEY)
            slot_id, raw_group, localized_group = item.data(KEY + 2)
            target = EQUIPMENT_TARGETS_BY_ID[key]
            visible = (
                (not slot_filter or slot_id == slot_filter)
                and (not group_filter or raw_group == group_filter)
                and (
                    matches_item(item.text(), text, chinese=chinese)
                    or matches_item(target.item.name, text, chinese=chinese)
                    or matches_item(localized_group, text, chinese=chinese)
                    or matches_item(raw_group, text, chinese=chinese)
                )
            )
            item.setHidden(not visible)
            total += int(visible)
        return total
