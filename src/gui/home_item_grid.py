"""Search and display backpack stacks and forgeable equipment using bundled transparent item art."""

import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property, lru_cache

from ok import og
from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QFont, QIcon, QIconEngine, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QListView, QStyle, QStyledItemDelegate

from src.data.home_buildings import ITEM_DIR
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID, forging_recipe_label
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, PARTICLE_IDS, TERMINAL_RECIPES, output_ids
from src.data.lang import get_lang_accessor

KEY = Qt.ItemDataRole.UserRole
_ROOT = QModelIndex()
_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="home-grid")
_ICON_SIZE = 54
_DANGER_EQUIP_STATUSES = frozenset({"原材料不足", "该套装或难度尚未解锁", "未找到配方", "未找到建筑"})
_WARNING_EQUIP_STATUSES = frozenset({"批次待核对", "队列被占用", "无法读取锻造铺界面"})


@lru_cache(maxsize=4096)
def _normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split()).replace("ü", "v")


@lru_cache(maxsize=4096)
def _syllables(char):
    if char.isascii():
        return (char,)
    from pypinyin import Style, pinyin

    return tuple(dict.fromkeys((char, *pinyin(char, style=Style.NORMAL, heteronym=True, strict=False)[0])))


def _warm_pinyin(names):
    for char in set("".join(names)):
        _syllables(char)


@lru_cache(maxsize=128)
def _has_letters(text):
    return any("a" <= c <= "z" for c in text)


def matches_item(name, query, *, chinese):
    """Allow any syllable prefix, including initials and literal Chinese, in one search."""
    query, name = _normalize(query), _normalize(name)
    if query in name:
        return True
    if not chinese or not _has_letters(query):
        return False
    positions = set()
    for char in name:
        options = _syllables(char)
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


def _matches_stack(key, name, text, chinese, short_names):
    short = short_names.get(key)
    return (
        not text
        or matches_item(name, text, chinese=chinese)
        or (short is not None and short not in name and matches_item(short, text, chinese=chinese))
        or (
            chinese
            and key in BACKPACK_ITEMS
            and name != BACKPACK_ITEMS[key].name
            and matches_item(BACKPACK_ITEMS[key].name, text, chinese=True)
        )
    )


def backpack_item_names(widget, keys=BACKPACK_ITEMS):
    """Keep localized names and searchable short names free of rendered stars."""
    # CustomTab.tr uses the app locale even before the tab has an executor.
    chinese = get_lang_accessor(og.app or widget).locale.startswith("zh")
    names, short_names = {}, {}
    for key in keys:
        item = BACKPACK_ITEMS[key]
        raw = item.name
        name = widget.tr(raw)
        if item.grade and raw.startswith(("普通", "优质", "卓越", "完美", "臻品")):
            base = widget.tr(raw[2:])
            # A valid traditional Chinese translation can equal its source.
            if not chinese and name == raw and base != raw[2:]:
                name = base
            if base != name and (chinese or base != raw[2:]):
                short_names[key] = base
        names[key] = name
    return names, short_names


def graded_name(key: int, name: str) -> str:
    item = BACKPACK_ITEMS.get(key)
    return f"{name}  {item.grade}★" if item and item.grade else name


def priority_names(widget):
    high = widget.tr("优先高品质食材")
    low = widget.tr("优先低品质食材")
    return {
        key: widget.tr(TERMINAL_RECIPES[key].name) + " · " + (high if priority == "high" else low)
        for key, priority in FOOD_PRIORITIES.items()
    }


@lru_cache(maxsize=1024)
def _icon_path(key):
    if key in EQUIPMENT_TARGETS_BY_ID:
        icon_name = EQUIPMENT_TARGETS_BY_ID[key].item.icon
        assert icon_name is not None
        return str(ITEM_DIR / icon_name)
    return str(BACKPACK_ITEMS[output_ids(key)[0]].icon)


class _ItemIcon(QIconEngine):
    """Combo and table size hints visit every row. Decode only when a row is drawn."""

    def __init__(self, path):
        super().__init__()
        self.path = path

    def actualSize(self, size, mode, state):
        return size

    @cached_property
    def icon(self):
        return QIcon(self.path)

    def paint(self, painter, rect, mode, state):
        self.icon.paint(painter, rect, Qt.AlignmentFlag.AlignCenter, mode, state)

    def pixmap(self, size, mode, state):
        return self.icon.pixmap(size, mode, state)

    def scaledPixmap(self, size, mode, state, scale):
        return self.icon.pixmap(size, scale, mode, state)

    def clone(self):
        return _ItemIcon(self.path)


@lru_cache(maxsize=1024)
def _path_icon(path):
    return QIcon(_ItemIcon(path))


def item_icon(key):
    return _path_icon(_icon_path(key))


def _load_image(path, pixels):
    image = QImage(path)
    if image.isNull():
        return image
    return image.scaled(pixels, pixels, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)


def _paint_card_frame(painter, option, icon):
    selected = option.state & QStyle.StateFlag.State_Selected
    hover = option.state & QStyle.StateFlag.State_MouseOver
    box = option.rect.adjusted(4, 4, -4, -4)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.setBrush(theme.color("control_hover" if hover else "surface"))
    painter.setPen(QPen(theme.color("accent" if selected or hover else "border"), 1.5 if selected else 1))
    painter.drawRoundedRect(box, 10, 10)
    x, y = box.center().x(), box.y()
    if icon is not None:
        icon.paint(painter, QRect(x - _ICON_SIZE // 2, y + 7, _ICON_SIZE, _ICON_SIZE))
    return box, y


def _draw_card_label(
    painter, base_font, rect, text, role, size, strong=False, align=Qt.AlignmentFlag.AlignCenter, *, short_text=None
):
    font = QFont(base_font)
    font.setPixelSize(size)
    font.setBold(strong)
    painter.setFont(font)
    painter.setPen(theme.color(role))
    metrics = painter.fontMetrics()
    label = metrics.elidedText(text, Qt.TextElideMode.ElideRight, rect.width())
    if short_text and label != text:
        label = metrics.elidedText(short_text, Qt.TextElideMode.ElideRight, rect.width())
    painter.drawText(rect, align, label)


class _CardDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        grid = self.parent()
        assert isinstance(grid, _CardGrid)
        return grid.gridSize()

    def frame(self, painter, option, key):
        grid = self.parent()
        assert isinstance(grid, _CardGrid)
        return _paint_card_frame(painter, option, grid.card_icon(key))


class _StackDelegate(_CardDelegate):
    def __init__(self, grid, short_names):
        super().__init__(grid)
        self.short_names = short_names

    def paint(self, painter, option, index):
        key = index.data(KEY)
        name = index.data()
        count, change, craft = index.data(KEY + 1)
        painter.save()
        box, y = self.frame(painter, option, key)
        if key in TERMINAL_RECIPES:
            _draw_card_label(painter, option.font, QRect(box.right() - 21, y + 3, 18, 18), "+", "accent", 16, True)
        if key in FOOD_PRIORITIES:
            name, _, craft = name.rpartition(" · ")
        elif grade := BACKPACK_ITEMS[key].grade:
            # Keep grades visible even when a localized item name has to be elided.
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
        _draw_card_label(
            painter, option.font, box.adjusted(5, 59, -5, -27), name, "text", 13, short_text=self.short_names.get(key)
        )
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


class _EquipDelegate(_CardDelegate):
    def paint(self, painter, option, index):
        key = index.data(KEY)
        name = index.data()
        top_left, top_role, bottom_text, bottom_role = index.data(KEY + 1)
        painter.save()
        box, y = self.frame(painter, option, key)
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
        _draw_card_label(painter, option.font, box.adjusted(3, 80, -3, -5), bottom_text, bottom_role, 12, True)
        painter.restore()


class _KeyModel(QAbstractListModel):
    """Only matching keys participate in Qt layout. Resolve labels and artwork on demand."""

    def __init__(self, parent):
        super().__init__(parent)
        self.names = {}
        self.keys = []
        self.filters = None

    def apply_filter(self, filters, keys):
        if self.filters != filters:
            self.set_keys(list(keys), changed=self.filters is None)
            self.filters = filters
        return len(self.keys)

    def set_keys(self, keys, *, changed=False):
        if self.keys == keys:
            if changed and keys:
                self.dataChanged.emit(self.index(0), self.index(len(keys) - 1))
            return
        self.beginResetModel()
        self.keys = keys
        self.endResetModel()

    def rowCount(self, parent=_ROOT):
        return 0 if parent.isValid() else len(self.keys)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.keys):
            return None
        key = self.keys[index.row()]
        if role == KEY:
            return key
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self.display_name(key)
        return self.detail(key, role)

    def display_name(self, key):
        return self.names[key]

    def detail(self, key, role):
        raise NotImplementedError


class RecipeModel(_KeyModel):
    def __init__(self, parent, names, short_names):
        super().__init__(parent)
        self.names = names
        self.short_names = short_names

    def display_name(self, key):
        return graded_name(key, self.names[key])

    def filter_items(self, text, chinese):
        keys = (
            key for key in TERMINAL_RECIPES if _matches_stack(key, self.names[key], text, chinese, self.short_names)
        )
        self.apply_filter((text, chinese), keys)

    def detail(self, key, role):
        if role == Qt.ItemDataRole.DecorationRole:
            return item_icon(key)
        return None


class _CardGrid(QListView):
    def __init__(self):
        super().__init__()
        self._selection = None
        self._icons = {}
        self._loading = {}
        self._flush = QTimer(self)
        self._flush.setInterval(16)
        self._flush.timeout.connect(self._finish_icons)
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
        self.setStyleSheet("QListView {background: transparent; border: none;}")
        self.setMinimumHeight(150)

    def card_icon(self, key):
        # The delegate asks only for painted cells. Workers never access Qt widgets or pixmaps.
        token = _icon_path(key), round(_ICON_SIZE * self.devicePixelRatioF())
        if token in self._icons:
            return self._icons[token]
        if token not in self._loading:
            self._loading[token] = _WORKERS.submit(_load_image, *token)
            if not self._flush.isActive():
                self._flush.start()
        return None

    def hideEvent(self, event):
        self._flush.stop()
        for future in self._loading.values():
            future.cancel()
        self._loading.clear()
        super().hideEvent(event)

    def _finish_icons(self):
        ready = [token for token, future in self._loading.items() if future.done()]
        for token in ready:
            image = self._loading.pop(token).result()
            image.setDevicePixelRatio(token[1] / _ICON_SIZE)
            self._icons[token] = QIcon(QPixmap.fromImage(image))
        if not self._loading:
            self._flush.stop()
        if ready:
            self.viewport().update()

    def _filter(self, filters, keys):
        cards = self.model()
        assert isinstance(cards, _KeyModel)
        if cards.filters == filters:
            return cards.rowCount()
        # A reset invalidates Qt's index. Keep the selected key through a temporary zero-match search.
        if self.currentIndex().isValid() or cards.filters is None:
            self._selection = self.currentIndex().data(KEY)
        count = cards.apply_filter(filters, keys)
        if not self.currentIndex().isValid() and self._selection is not None and self._selection in cards.keys:
            self.setCurrentIndex(cards.index(cards.keys.index(self._selection)))
        return count

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentIndex().isValid():
            self.clicked.emit(self.currentIndex())
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = max(1, self.viewport().width() - 1)
        size = QSize(width // max(1, width // 112), 116)
        if self.gridSize() != size:
            self.setGridSize(size)


class _StackModel(_KeyModel):
    def set_source(self, names, state, craft, inventory):
        self.names = names
        self.state = state
        self.craft = craft
        self.inventory = inventory
        self.filters = None

    def detail(self, key, role):
        if role == Qt.ItemDataRole.AccessibleTextRole:
            return graded_name(key, self.names[key])
        if role not in (KEY + 1, Qt.ItemDataRole.ToolTipRole):
            return None
        count = self.state.stock[key] if self.state.updated else None
        if key in PARTICLE_IDS and self.state.particle_total is None:
            count = None
        if role == KEY + 1:
            return count, self.state.delta[key] if count is not None else 0, self.craft
        tip = [graded_name(key, self.names[key])]
        if key not in FOOD_PRIORITIES:
            tip.append(self.inventory + "  " + (str(count) if count is not None else "—"))
        if key in TERMINAL_RECIPES:
            tip.append(self.craft)
        return "  ·  ".join(tip)


class ItemGrid(_CardGrid):
    def __init__(self, short_names):
        super().__init__()
        self.short_names = short_names
        self.cards = _StackModel(self)
        self.setModel(self.cards)
        self.setItemDelegate(_StackDelegate(self, short_names))

    def populate(self, names, state, craft, inventory, text="", chinese=False, mode=0):
        if self.cards.filters is None and chinese:
            _WORKERS.submit(_warm_pinyin, tuple(names.values()))
        self.cards.set_source(names, state, craft, inventory)
        self._all = sorted(names, key=lambda k: (-state.stock[k], k not in TERMINAL_RECIPES))
        return self.filter_items(text, chinese, mode)

    def filter_items(self, text, chinese, mode=0):
        state = self.cards.state
        keys = (
            key
            for key in self._all
            if (mode != 1 or key in TERMINAL_RECIPES)
            and (
                mode != 2
                or (
                    state.updated and state.stock[key] and (key not in PARTICLE_IDS or state.particle_total is not None)
                )
            )
            and _matches_stack(key, self.cards.names[key], text, chinese, self.short_names)
        )
        return self._filter((text, chinese, mode), keys)


def equipment_progress(req, tr):
    if req.legacy:
        return tr("请重新填写锻造次数")
    if req.cancelled:
        return f"{tr('已开工')} {req.started} / {req.quantity} · {tr('已取消。')}"
    return tr("已开工 {started} / {quantity} 次，剩余 {remaining} 次").format(
        started=req.started, quantity=req.quantity, remaining=req.remaining
    )


class _EquipModel(_KeyModel):
    def set_source(self, names, state, tr):
        self.names = names
        self.translate = tr
        self.groups = {name: tr(name) for name in {target.group_name for target in EQUIPMENT_TARGETS_BY_ID.values()}}
        self.requests = {req.item: req for req in state.equip_requests}
        self.filters = None

    def detail(self, key, role):
        if role not in (KEY + 1, KEY + 2, Qt.ItemDataRole.ToolTipRole):
            return None
        target = EQUIPMENT_TARGETS_BY_ID[key]
        group_label = self.groups[target.group_name]
        if role == KEY + 2:
            return target.slot, target.group_name, group_label
        req = self.requests.get(key)
        slot_label = self.translate(target.slot_name)
        if role == Qt.ItemDataRole.ToolTipRole:
            recipe_label = self.translate(forging_recipe_label(target.candidates[0].recipe))
            tip = [self.names[key], slot_label, group_label, f"{self.translate('首选配方')}  {recipe_label}"]
            if req is not None:
                tip.append(equipment_progress(req, self.translate))
            return "  ·  ".join(tip)
        if req is None:
            return slot_label, "text_secondary", self.translate("登记锻造次数"), "accent"
        if req.needs_review:
            return slot_label, "text_secondary", self.translate("批次待核对"), "warning"
        if req.legacy:
            return slot_label, "text_secondary", self.translate("请重新填写锻造次数"), "warning"
        color = "accent"
        if req.status in _WARNING_EQUIP_STATUSES:
            color = "warning"
        elif req.status in _DANGER_EQUIP_STATUSES:
            color = "danger"
        return self.translate("已开工"), color, f"{req.started} / {req.quantity}", color


class EquipmentGrid(_CardGrid):
    def __init__(self):
        super().__init__()
        self.cards = _EquipModel(self)
        self.setModel(self.cards)
        self.setItemDelegate(_EquipDelegate(self))

    def populate(self, names, state, tr, text="", chinese=False, slot_filter=0, group_filter=""):
        self.cards.set_source(names, state, tr)
        self._all = sorted(EQUIPMENT_TARGETS_BY_ID, key=lambda k: k not in self.cards.requests)
        return self.filter_items(text, chinese, slot_filter, group_filter)

    def filter_items(self, text, chinese, slot_filter=0, group_filter=""):
        def matches(key):
            target = EQUIPMENT_TARGETS_BY_ID[key]
            if (slot_filter and target.slot != slot_filter) or (group_filter and target.group_name != group_filter):
                return False
            if not text:
                return True
            terms = (
                self.cards.names[key],
                target.item.name,
                self.cards.groups[target.group_name],
                target.group_name,
            )
            return any(matches_item(term, text, chinese=chinese) for term in dict.fromkeys(terms))

        return self._filter((text, chinese, slot_filter, group_filter), filter(matches, self._all))
