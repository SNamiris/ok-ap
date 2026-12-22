"""Ordered terminal rules. Only the owner of the ledger can commit a move."""

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.table import Table
from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHBoxLayout,
    QHeaderView,
    QMenu,
    QTableWidgetItem,
    QWidget,
)

from src.data.home_orders import TERMINAL_RECIPES, stock_count
from src.gui.home_item_grid import KEY, item_icon


def fit_recipe_column(table, column):
    """Let the recipe use the spare width, but never shrink it down to just its icon."""
    header = table.horizontalHeader()
    header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)

    def fit():
        others = sum(header.sectionSize(i) for i in range(header.count()) if i != column)
        width = table.viewport().width()
        header.resizeSection(column, max(108 if width < 760 else 140, width - others))

    header.geometriesChanged.connect(fit)
    header.sectionResized.connect(
        lambda index, old, new: fit() if index != column else None, Qt.ConnectionType.QueuedConnection
    )
    fit()


class RuleTable(Table):
    """Keep row widgets in place until the drag finishes, including during edge scrolling."""

    moveRequested = Signal(str, int)  # stable ID, final zero-based position
    editRequested = Signal(str)
    dragCancelled = Signal()

    def __init__(self, translate):
        super().__init__(0, 8)
        self._translate = translate
        self.setHorizontalHeaderLabels(
            [
                self.tr("顺序"),
                self.tr("配方"),
                self.tr("建筑"),
                self.tr("上次盘点"),
                self.tr("目标库存"),
                self.tr("最小下单数量"),
                self.tr("状态"),
                "",
            ]
        )
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(48)
        self.setIconSize(QSize(30, 30))
        self.setWordWrap(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.horizontalHeader()
        for i in (0, 3, 4, 5):
            title = self.horizontalHeaderItem(i)
            assert title is not None
            title.setToolTip(title.text())
        header.setMinimumSectionSize(48)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.Fixed)
        fit_recipe_column(self, 1)
        self.cellDoubleClicked.connect(self._edit)
        self._compact = False
        self._fold = False
        self._compact_at = 900
        self._press = None
        self._line = QWidget(self.viewport())
        self._line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._line.hide()
        self._scroll = QTimer(self)
        self._scroll.setInterval(35)
        self._scroll.timeout.connect(self._scroll_step)

    def tr(self, sourceText, /, disambiguation=None, n=-1):
        return self._translate(sourceText)

    def _edit(self, row, column):
        if cell := self.item(row, 0):
            self.editRequested.emit(cell.data(KEY))

    def populate(self, state, item_name, status_for):
        previous = self.currentItem()
        selected = previous.data(KEY) if previous else None
        top = self.verticalScrollBar().value()
        left = self.horizontalScrollBar().value()
        self.setRowCount(0)
        self.setRowCount(len(state.rules))
        metrics = self.fontMetrics()
        widths = {}
        for i in (0, 2, 3, 4, 5, 6):
            title = self.horizontalHeaderItem(i)
            assert title is not None
            widths[i] = metrics.horizontalAdvance(title.toolTip() or title.text())
        for index, rule in enumerate(state.rules):
            recipe = TERMINAL_RECIPES[rule.item]
            name = item_name(rule.item)
            building = " / ".join(
                self.tr(b.display_name) for b in recipe.buildings if not rule.building or b == rule.building
            )
            if not rule.building:
                building = self.tr("自动") + " · " + building
            count = stock_count(state.stock, rule.item) if state.updated else "—"
            status, role = status_for(rule)
            values = (
                f"⠿  {index + 1}",
                name,
                building,
                count,
                rule.target_stock or "MAX",
                rule.min_order_quantity,
                status,
                "",
            )
            for column, value in enumerate(values):
                if column in widths:
                    widths[column] = max(widths[column], metrics.horizontalAdvance(str(value)))
                cell = QTableWidgetItem(str(value))
                cell.setData(KEY, rule.rule_id)
                cell.setToolTip(str(value) if column else self.tr("拖动排序"))
                if column == 1:
                    cell.setIcon(item_icon(rule.item))
                else:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if not rule.enabled or column == 0:
                    cell.setForeground(theme.color("text_secondary"))
                elif column == 6:
                    cell.setForeground(theme.color(role))
                self.setItem(index, column, cell)
            self._actions(index, rule.rule_id, name)
            if rule.rule_id == selected:
                self.setCurrentCell(index, 0)
        # Translated headings and status messages can outgrow a fixed breakpoint.
        self._compact_at = max(900, 140 + 124 + sum(max(48, width + 38) for width in widths.values()))
        self._layout_actions()
        self.verticalScrollBar().setValue(top)
        self.horizontalScrollBar().setValue(left)

    def select_rule(self, rule_id):
        for row in range(self.rowCount()):
            cell = self.item(row, 0)
            if cell is not None and cell.data(KEY) == rule_id:
                left = self.horizontalScrollBar().value()
                self.setCurrentCell(row, 0)
                self.scrollToItem(cell)
                self.horizontalScrollBar().setValue(left)
                return

    def _actions(self, row, rule_id, name):
        panel = QWidget()
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSpacing(2)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        buttons = []
        for glyph, label, enabled in (
            ("chevron-up", self.tr("上移"), row > 0),
            ("chevron-down", self.tr("下移"), row + 1 < self.rowCount()),
            ("pen", self.tr("编辑"), True),
        ):
            button = Button(icon=glyph, variant="subtle", size="small")
            button.setToolTip(label)
            button.setAccessibleName(f"{label} · {name}")
            button.setEnabled(enabled)
            button.unsetCursor()
            layout.addWidget(button)
            buttons.append(button)

        def invoke(offset):
            # An old overflow menu can outlive a refresh.
            if self.cellWidget(row, 7) is not panel or self.dragging:
                return
            if offset:
                self.moveRequested.emit(rule_id, row + offset)
            else:
                self.editRequested.emit(rule_id)

        buttons[0].clicked.connect(lambda: invoke(-1))
        buttons[1].clicked.connect(lambda: invoke(1))
        buttons[2].clicked.connect(lambda: invoke(0))
        more = Button("⋯", variant="subtle", size="small")
        more.unsetCursor()
        layout.addWidget(more)

        def show_menu():
            menu = QMenu(more)
            for button in buttons:
                menu.addAction(button.toolTip(), button.click).setEnabled(button.isEnabled())
            menu.aboutToHide.connect(menu.deleteLater)
            menu.popup(more.mapToGlobal(more.rect().bottomLeft()))

        more.clicked.connect(show_menu)
        self.setCellWidget(row, 7, panel)

    def _two_lines(self, text):
        for separator in ("，", " (", "（", " · "):
            if separator in text:
                left, right = text.split(separator, 1)
                if separator == "，":
                    left += separator
                elif separator != " · ":
                    right = separator.strip() + right
                return left + "\n" + right
        measure = self.fontMetrics().horizontalAdvance
        spaces = [i for i, char in enumerate(text) if char == " "]
        if spaces:
            middle = min(spaces, key=lambda i: max(measure(text[:i]), measure(text[i + 1 :])))
            return text[:middle] + "\n" + text[middle + 1 :]
        if len(text) >= 4 and not text.isascii():
            middle = 2 if len(text) <= 6 else max(5, len(text) // 2)
            return text[:middle] + "\n" + text[middle:]
        return text

    def _layout_actions(self):
        self._compact = self.viewport().width() < 900
        self._fold = self.viewport().width() < self._compact_at
        self.setColumnWidth(7, 54 if self._compact else 124)
        for i in (0, 3, 4, 5):
            title = self.horizontalHeaderItem(i)
            assert title is not None
            label = title.toolTip()
            if self._fold:
                label = "#" if i == 0 else self._two_lines(label)
            title.setText(label)
        for row in range(self.rowCount()):
            # Keep automatic destinations readable without crowding out the recipe.
            for column in (1, 2, 6):
                cell = self.item(row, column)
                if cell is not None:
                    text = cell.toolTip()
                    if self._fold:
                        if (
                            self._compact
                            and column == 2
                            and " · " in text
                            and self.fontMetrics().horizontalAdvance(text) > 135
                        ):
                            text = self.tr("自动")
                        elif column == 6 and self.fontMetrics().horizontalAdvance(text) > 90:
                            text = self._two_lines(text)
                        else:
                            text = text.replace(" · ", "\n")
                    cell.setText(text)
            panel = self.cellWidget(row, 7)
            if panel is not None:
                for button in panel.findChildren(Button):
                    button.setVisible(self._compact == (button.text() == "⋯"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.viewport().width()
        if self._compact != (width < 900) or self._fold != (width < self._compact_at):
            self._layout_actions()

    @property
    def dragging(self):
        return self._press is not None

    def mousePressEvent(self, event):
        pos = event.position().toPoint()
        row = self.rowAt(pos.y())
        if event.button() == Qt.MouseButton.LeftButton and self.columnAt(pos.x()) == 0 and row >= 0:
            self.setFocus()
            self.setCurrentCell(row, 0)
            self._press = pos
            self._source = row
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint()
        if not self.dragging:
            if self.columnAt(pos.x()) == 0 and self.rowAt(pos.y()) >= 0:
                self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self.viewport().unsetCursor()
            return super().mouseMoveEvent(event)
        if not event.buttons() & Qt.MouseButton.LeftButton:
            self.cancel_drag()
            return
        if not self._scroll.isActive():
            if (pos - self._press).manhattanLength() < QApplication.startDragDistance():
                return
            self._line.setStyleSheet(f"background: {theme.accent().name()};")
            self._scroll.start()
        self._pointer = pos
        self._mark()

    def _scroll_step(self):
        y = self._pointer.y()
        height = self.viewport().height()
        delta = min(y - 32, 0) + max(y - height + 32, 0)
        if delta:
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() + max(-32, min(32, delta)))
        self._mark()

    def _insertion(self, y):
        row = self.rowAt(y)
        if row < 0:
            return 0 if y < 0 else self.rowCount()
        return row + int(y >= self.rowViewportPosition(row) + self.rowHeight(row) / 2)

    def _mark(self):
        if not self.viewport().rect().contains(self._pointer):
            self._line.hide()
            return
        dest = self._insertion(self._pointer.y())
        last = self.rowCount() - 1
        y = self.rowViewportPosition(dest) if dest <= last else self.rowViewportPosition(last) + self.rowHeight(last)
        self._line.setGeometry(0, max(0, min(y - 1, self.viewport().height() - 3)), self.viewport().width(), 3)
        self._line.raise_()
        self._line.show()

    def mouseReleaseEvent(self, event):
        if not self.dragging or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        pos = event.position().toPoint()
        source = self._source
        dest = self._insertion(pos.y())
        dest -= int(dest > source)
        if not self._scroll.isActive() or not self.viewport().rect().contains(pos) or source == dest:
            self.cancel_drag()
            return
        cell = self.item(source, 0)
        self._end_drag()
        if cell is not None:
            self.moveRequested.emit(cell.data(KEY), dest)

    def _end_drag(self):
        self._press = None
        self._scroll.stop()
        self._line.hide()
        self.viewport().unsetCursor()

    def cancel_drag(self):
        if self.dragging:
            self._end_drag()
            self.dragCancelled.emit()

    def keyPressEvent(self, event):
        if self.dragging and event.key() == Qt.Key.Key_Escape:
            self.cancel_drag()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event):
        self.cancel_drag()
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self.cancel_drag()
        super().hideEvent(event)
