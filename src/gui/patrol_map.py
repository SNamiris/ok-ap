"""Interactive atlas. Screen transforms always pass through the original map projection."""

import math

from PIL.ImageQt import ImageQt
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from src.data.map_images import request_map
from src.patrol.progress import CURRENT, DONE, INK, PENDING, PLAYER, SHINY, SIGHTING, discovery_markers, terrain
from src.patrol.store import departures


class PatrolMap(QWidget):
    add_point = Signal(float, float)
    select_point = Signal(int)
    select_start = Signal(int)
    select_subroute = Signal(int)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(230, 340)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.area = self.plan = self.progress = None
        self.subroute = 0
        self.selected = -1
        self.editable = False
        self.zoom = 1.0
        self.center = QPointF()
        self._press = None
        self._drag = False
        self._color_map = self._loading = None
        self._poll = QTimer(self)
        self._poll.setInterval(150)
        self._poll.timeout.connect(self._check_map)
        self.setMouseTracking(True)

    def _active_subroute(self):
        if self.plan and 0 <= self.subroute < len(self.plan.subroutes):
            return self.plan.subroutes[self.subroute]
        return None

    def _area_subroutes(self):
        if not self.plan or not self.area:
            return []
        result = []
        offset = 0
        for sub_index, sub in enumerate(self.plan.subroutes):
            if sub.area_id == self.area.id:
                result.append((sub_index, offset, sub))
            offset += len(sub.points)
        return result

    def set_area(self, area):
        if self.area == area:
            return
        self.area = area
        self._poll.stop()
        self._color_map = self._loading = None
        self.base = QPixmap.fromImage(ImageQt(terrain(area)))
        self.fit(False)
        if self.isVisible():
            self.request_color()

    def showEvent(self, event):
        super().showEvent(event)
        self.request_color()

    def request_color(self):
        if self.area and self._color_map is None and self._loading is None:
            self._loading = request_map(self.area)
            self._poll.start()

    def _check_map(self):
        if self._loading is None or not self._loading.done():
            return
        self._poll.stop()
        self._color_map = self._loading.result()
        self._loading = None
        if self._color_map is not None:
            self.base = QPixmap.fromImage(ImageQt(self._color_map))
            self.update()

    def scale(self):
        assert self.area is not None
        p = self.area.projection
        return self.zoom * min(self.width() / p.width, self.height() / p.height)

    def to_screen(self, xz):
        assert self.area is not None
        pixel = QPointF(*self.area.projection.world_to_pixel(*xz))
        return QPointF(self.width() / 2, self.height() / 2) + (pixel - self.center) * self.scale()

    def native(self, pos):
        return self.center + (pos - QPointF(self.width() / 2, self.height() / 2)) / self.scale()

    def fit(self, route=True):
        if not self.area:
            return
        p = self.area.projection
        self.zoom = 1.0
        self.center = QPointF(p.width / 2, p.height / 2)
        if route and self.plan:
            points = []
            area_subs = self._area_subroutes()
            if self.progress:
                for _, _, sub in area_subs:
                    points.extend(sub.path)
                points.extend(d.xz for d in self.progress.discoveries if d.area_id in (None, self.area.id))
                active = self._active_subroute()
                if self.progress.position and active and active.area_id == self.area.id:
                    points.append(self.progress.position)
            else:
                active = self._active_subroute()
                if active and active.area_id == self.area.id:
                    points.extend(active.path)
                else:
                    for _, _, sub in area_subs:
                        points.extend(sub.path)
            if points:
                xs, ys = zip(*(p.world_to_pixel(*pt) for pt in points), strict=True)
                self.center = QPointF((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
                self.zoom = min(
                    120.0,
                    (self.width() - 60) / max(max(xs) - min(xs), p.scale * 90) / self.scale(),
                    (self.height() - 60) / max(max(ys) - min(ys), p.scale * 90) / self.scale(),
                )
        self.update()

    def zoom_by(self, factor, anchor=None):
        if not self.area:
            return
        anchor = anchor if anchor is not None else QPointF(self.width() / 2, self.height() / 2)
        before = self.native(anchor)
        self.zoom = max(0.6, min(160.0, self.zoom * factor))
        self.center += before - self.native(anchor)
        self.update()

    def wheelEvent(self, event):
        self.zoom_by(1.22 ** (event.angleDelta().y() / 120), event.position())
        event.accept()

    def mousePressEvent(self, event):
        if self.area and event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            self._press = event.position()
            self._original = self.center
            self._drag = False

    def mouseMoveEvent(self, event):
        if not self.area:
            return
        if self._press is not None:
            delta = event.position() - self._press
            self._drag |= delta.manhattanLength() >= QApplication.startDragDistance()
            if self._drag:
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                self.center = self._original - delta / self.scale()
                self.update()
            return
        px = self.native(event.position())
        x, z = self.area.projection.pixel_to_world(px.x(), px.y())
        self.setToolTip(f"X {x:.1f}   Z {z:.1f}")

    def mouseReleaseEvent(self, event):
        if self._press is None:
            return
        self._press = None
        self.unsetCursor()
        if self._drag or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        active = self._active_subroute()
        if self.plan and self.area and active and active.area_id == self.area.id:
            for i in reversed(range(len(active.points))):
                if (self.to_screen(active.points[i].xz) - pos).manhattanLength() <= 14:
                    self.select_point.emit(i)
                    return
        if not self.editable:
            return
        if not self.plan:
            for point in departures(self.area):
                if (self.to_screen(point.spawn_xz) - pos).manhattanLength() <= 14:
                    self.select_start.emit(point.id)
                    return
            return
        if len(self.plan.subroutes) > 1:
            for sub_index, _, sub in self._area_subroutes():
                if sub_index == self.subroute:
                    continue
                if any((self.to_screen(pt) - pos).manhattanLength() <= 14 for pt in sub.path):
                    self.select_subroute.emit(sub_index)
                    return
        px = self.native(pos)
        assert self.area is not None
        p = self.area.projection
        if 0 <= px.x() < p.width and 0 <= px.y() < p.height:
            self.add_point.emit(*p.pixel_to_world(px.x(), px.y()))

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(INK))
            if self.area:
                self._paint(painter)
        finally:
            painter.end()

    def _paint(self, painter):
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        assert self.area is not None
        projection = self.area.projection
        scale = self.scale()
        top = QPointF(self.width() / 2, self.height() / 2) - self.center * scale
        painter.drawPixmap(
            QRectF(top.x(), top.y(), projection.width * scale, projection.height * scale),
            self.base,
            QRectF(self.base.rect()),
        )

        def dot(pos, color, radius, text=""):
            painter.setPen(QPen(QColor(INK), 2))
            painter.setBrush(QColor(color))
            painter.drawEllipse(pos, radius, radius)
            if text:
                painter.drawText(QRectF(pos.x() - 22, pos.y() - 12, 44, 24), Qt.AlignmentFlag.AlignCenter, text)

        def arrow(a, b, color, *, dashed=False, width=3, outline=6):
            painter.setPen(QPen(QColor(INK), outline))
            painter.drawLine(a, b)
            pen = QPen(QColor(color), width)
            if dashed:
                pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(a, b)
            length = math.hypot((b - a).x(), (b - a).y())
            if length > 45:
                axis = (b - a) / length
                side = QPointF(-axis.y(), axis.x()) * 4
                tip = (a + b) / 2 + axis * 5
                painter.drawPolyline(QPolygonF([tip - axis * 9 + side, tip, tip - axis * 9 - side]))

        if not self.plan:
            for point in departures(self.area):
                dot(self.to_screen(point.spawn_xz), DONE, 6)
            return
        progress = self.progress
        multi = len(self.plan.subroutes) > 1
        area_subs = self._area_subroutes()
        if progress:
            active_seg = progress.segment
            legs = []
            for _sub_index, offset, sub in area_subs:
                coords = list(map(self.to_screen, sub.path))
                for local_i in range(len(coords) - 1):
                    global_i = offset + local_i
                    legs.append((global_i == active_seg, global_i, coords[local_i], coords[local_i + 1]))
            # Draw the active leg last so overlapping return trips still show their direction.
            for is_active, global_i, a, b in sorted(legs, key=lambda item: item[0]):
                done = global_i in progress.completed
                color = CURRENT if is_active else DONE if done else PENDING
                arrow(a, b, color, dashed=not done and not is_active)
            for sub_index, offset, sub in area_subs:
                coords = list(map(self.to_screen, sub.path))
                dot(coords[0], DONE, 13, f"S{sub_index + 1}" if multi else "S")
                for local_i, pos in enumerate(coords[1:]):
                    global_i = offset + local_i
                    color = CURRENT if global_i == active_seg else DONE if global_i in progress.completed else "white"
                    dot(pos, color, 12, str(global_i + 1))
            for (xz, source), numbers in discovery_markers(progress.discoveries, self.area.id).items():
                pos = self.to_screen(xz)
                color = SHINY if source == "minimap" else SIGHTING
                painter.setPen(QPen(QColor(INK), 1.5))
                painter.setBrush(QColor(color))
                star = QPolygonF()
                for j in range(10):
                    radius = 15 if j % 2 == 0 else 7
                    star.append(pos + QPointF(math.sin(j * math.pi / 5), -math.cos(j * math.pi / 5)) * radius)
                painter.drawPolygon(star)
                for slot, number in enumerate(numbers):
                    dot(pos + QPointF(16 + 22 * slot, -14), color, 10, str(number))
            active_sub = self._active_subroute()
            if progress.position and active_sub and active_sub.area_id == self.area.id:
                # A field-only sighting starts exactly under the player. Keep the
                # blue centre visible inside the star until the player moves away.
                pos = self.to_screen(progress.position)
                dot(pos, "white", 8)
                dot(pos, PLAYER, 6)
            return

        # Edit mode: show other subroutes on the same map dimly, then draw the active one on top.
        muted_line = QColor(180, 205, 232, 130)
        muted_start = QColor(64, 227, 156, 150)
        muted_dot = QColor(235, 242, 250, 160)
        for sub_index, _, sub in area_subs:
            if sub_index == self.subroute:
                continue
            coords = list(map(self.to_screen, sub.path))
            for i in range(len(coords) - 1):
                arrow(coords[i], coords[i + 1], muted_line, dashed=True, width=2, outline=4)
            dot(coords[0], muted_start, 10, f"S{sub_index + 1}")
            for pos in coords[1:]:
                dot(pos, muted_dot, 7)

        active = self._active_subroute()
        if active and active.area_id == self.area.id:
            coords = list(map(self.to_screen, active.path))
            for i in range(len(coords) - 1):
                arrow(coords[i], coords[i + 1], PENDING)
            dot(coords[0], DONE, 13, f"S{self.subroute + 1}" if multi else "S")
            for i, pos in enumerate(coords[1:]):
                if i == self.selected:
                    dot(pos, PLAYER, 16)
                dot(pos, "white", 12, str(i + 1))
