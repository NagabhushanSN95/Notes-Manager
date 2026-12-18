"""
Interactive QGraphicsView widget for reviewing and adjusting a detected
page quadrilateral on a scanned image.

Displays the oriented scan image as background. The active page quad is
drawn with draggable corner handles (red circles) and edge-midpoint handles
(blue squares). A sibling quad is drawn dimmed for context.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import Qt, QPointF, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap, QColor, QPen, QBrush, QPolygonF, QPainter
from PyQt6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsEllipseItem, QGraphicsPolygonItem, QGraphicsItem,
)

from DataStructures import PageInfo

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

_CORNER_RADIUS = 7  # px radius for corner handles
_MIDPOINT_RADIUS = 5  # px radius for edge-midpoint handles
_ACTIVE_COLOR = QColor(255, 80, 80)  # red — active quad border + corners
_MIDPOINT_COLOR = QColor(80, 150, 255)  # blue — midpoint handles
_GHOST_COLOR = QColor(160, 160, 160, 100)  # translucent gray — sibling quad


class _HandleItem(QGraphicsEllipseItem):
    """A draggable circular handle that notifies its parent QuadEditor on move."""

    def __init__(self, radius: float, color: QColor, editor: 'QuadEditor', handle_id: int):
        super().__init__(-radius, -radius, radius * 2, radius * 2)
        self._editor = editor
        self._handle_id = handle_id
        self.setBrush(QBrush(color))
        self.setPen(QPen(Qt.PenStyle.NoPen))
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable |
            QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges |
            QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setZValue(10)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.scene():
            # value is the proposed new scene position
            self._editor._on_handle_moved(self._handle_id, value)
        return super().itemChange(change, value)


class QuadEditor(QGraphicsView):
    """QGraphicsView that shows a scan image with an interactive quad overlay.

    The quad has 4 corner handles and 4 edge-midpoint handles. Dragging any
    handle updates the quad and emits quad_changed with the new (4,2) array
    in oriented-scan pixel coordinates.
    """

    quad_changed = pyqtSignal(np.ndarray)  # (4,2) float32, image-pixel coords

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QBrush(QColor(30, 30, 30)))

        self._bg_item: QGraphicsPixmapItem | None = None
        self._ghost_poly: QGraphicsPolygonItem | None = None
        self._main_poly: QGraphicsPolygonItem | None = None
        self._corner_handles: list[_HandleItem] = []
        self._mid_handles: list[_HandleItem] = []
        self._corners: list[QPointF] = []  # 4 scene-coord points (image px = scene px)
        self._updating = False  # guard against recursive itemChange
        self._quad_dragging = False  # True while dragging the whole quad body
        self._quad_drag_start: QPointF | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load_page(self, page: PageInfo):
        """Populate the editor with the scan image and quads from page."""
        self._scene.clear()
        self._bg_item = None
        self._ghost_poly = None
        self._main_poly = None
        self._corner_handles = []
        self._mid_handles = []

        # Background image
        pixmap = self._ndarray_to_pixmap(page.oriented_scan)
        self._bg_item = QGraphicsPixmapItem(pixmap)
        self._bg_item.setZValue(0)
        self._scene.addItem(self._bg_item)
        self._scene.setSceneRect(self._bg_item.boundingRect())

        # Ghost sibling quad
        if page.sibling_quad is not None:
            self._ghost_poly = self._make_polygon(page.sibling_quad, _GHOST_COLOR, fill_alpha=40)
            self._scene.addItem(self._ghost_poly)

        # Active quad
        quad_pts = page.quad.astype(np.float32)
        self._corners = [QPointF(float(x), float(y)) for x, y in quad_pts]
        self._main_poly = self._make_polygon(quad_pts, _ACTIVE_COLOR, fill_alpha=30)
        self._scene.addItem(self._main_poly)

        # Corner handles (ids 0–3)
        for i, pt in enumerate(self._corners):
            h = _HandleItem(_CORNER_RADIUS, _ACTIVE_COLOR, self, i)
            h.setPos(pt)
            self._scene.addItem(h)
            self._corner_handles.append(h)

        # Edge-midpoint handles (ids 4–7)
        for i in range(4):
            mid = self._midpoint(self._corners[i], self._corners[(i + 1) % 4])
            h = _HandleItem(_MIDPOINT_RADIUS, _MIDPOINT_COLOR, self, 4 + i)
            h.setPos(mid)
            self._scene.addItem(h)
            self._mid_handles.append(h)

        self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    # ------------------------------------------------------------------
    # Handle movement logic
    # ------------------------------------------------------------------

    def _on_handle_moved(self, handle_id: int, new_pos: QPointF):
        if self._updating:
            return
        self._updating = True

        if handle_id < 4:
            # Corner handle moved
            self._corners[handle_id] = new_pos
            # Reposition corresponding midpoint handles
            for edge in range(4):
                a, b = edge, (edge + 1) % 4
                if a == handle_id or b == handle_id:
                    mid = self._midpoint(self._corners[a], self._corners[b])
                    self._mid_handles[edge].setPos(mid)
        else:
            # Edge-midpoint handle moved — shift both adjacent corners by the delta
            edge = handle_id - 4
            a, b = edge, (edge + 1) % 4
            old_mid = self._midpoint(self._corners[a], self._corners[b])
            delta = new_pos - old_mid
            self._corners[a] = self._corners[a] + delta
            self._corners[b] = self._corners[b] + delta
            # Reposition corner handles
            self._corner_handles[a].setPos(self._corners[a])
            self._corner_handles[b].setPos(self._corners[b])
            # Reposition all midpoint handles
            for i in range(4):
                mid = self._midpoint(self._corners[i], self._corners[(i + 1) % 4])
                self._mid_handles[i].setPos(mid)

        self._redraw_main_poly()
        self.quad_changed.emit(self._get_quad_array())
        self._updating = False

    def _redraw_main_poly(self):
        poly = QPolygonF(self._corners)
        self._main_poly.setPolygon(poly)

    def _get_quad_array(self) -> np.ndarray:
        return np.array([[pt.x(), pt.y()] for pt in self._corners], dtype=np.float32)

    # ------------------------------------------------------------------
    # Whole-quad drag (click polygon body, not a handle, to move entire quad)
    # ------------------------------------------------------------------

    def _is_on_polygon_body(self, view_pos) -> bool:
        """True if view_pos is inside the main poly but not on top of a handle."""
        item = self.itemAt(view_pos)
        if isinstance(item, _HandleItem):
            return False
        if self._main_poly is None:
            return False
        scene_pos = self.mapToScene(view_pos)
        return self._main_poly.contains(self._main_poly.mapFromScene(scene_pos))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._is_on_polygon_body(event.pos()):
            self._quad_dragging = True
            self._quad_drag_start = self.mapToScene(event.pos())
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._quad_dragging and self._quad_drag_start is not None:
            scene_pos = self.mapToScene(event.pos())
            delta = scene_pos - self._quad_drag_start
            self._quad_drag_start = scene_pos
            self._move_quad(delta)
            event.accept()
            return
        # Update cursor hint when hovering
        if self._main_poly is not None and not self._quad_dragging:
            if self._is_on_polygon_body(event.pos()):
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._quad_dragging:
            self._quad_dragging = False
            self._quad_drag_start = None
            self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _move_quad(self, delta: QPointF):
        """Translate all quad corners by delta (scene coordinates)."""
        if self._updating:
            return
        self._updating = True
        for i in range(4):
            self._corners[i] = self._corners[i] + delta
            self._corner_handles[i].setPos(self._corners[i])
        for i in range(4):
            mid = self._midpoint(self._corners[i], self._corners[(i + 1) % 4])
            self._mid_handles[i].setPos(mid)
        self._redraw_main_poly()
        self.quad_changed.emit(self._get_quad_array())
        self._updating = False

    # ------------------------------------------------------------------
    # Qt overrides
    # ------------------------------------------------------------------

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._scene.sceneRect().isValid():
            self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _ndarray_to_pixmap(bgr: np.ndarray) -> QPixmap:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        return QPixmap.fromImage(qimg)

    @staticmethod
    def _midpoint(a: QPointF, b: QPointF) -> QPointF:
        return QPointF((a.x() + b.x()) / 2, (a.y() + b.y()) / 2)

    @staticmethod
    def _make_polygon(pts: np.ndarray, color: QColor, fill_alpha: int = 40) -> QGraphicsPolygonItem:
        poly = QPolygonF([QPointF(float(x), float(y)) for x, y in pts])
        item = QGraphicsPolygonItem(poly)
        fill = QColor(color)
        fill.setAlpha(fill_alpha)
        item.setBrush(QBrush(fill))
        pen = QPen(color, 2)
        item.setPen(pen)
        item.setZValue(5)
        return item


def main():
    args = parse_args()
    verbose = args.verbose
    return


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    return args


if __name__ == '__main__':
    print('Program started at ' + datetime.datetime.now().strftime('%d/%m/%Y %I:%M:%S %p'))
    start_time = time.time()
    try:
        main()
        run_result = 'Program completed successfully!'
    except Exception as e:
        print(e)
        traceback.print_exc()
        run_result = 'Error: ' + str(e)
    end_time = time.time()
    print('Program ended at ' + datetime.datetime.now().strftime('%d/%m/%Y %I:%M:%S %p'))
    print('Execution time: ' + str(datetime.timedelta(seconds=end_time - start_time)))
