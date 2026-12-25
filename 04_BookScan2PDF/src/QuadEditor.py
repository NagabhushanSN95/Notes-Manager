"""
Interactive QGraphicsView widget for reviewing and adjusting a detected
page quadrilateral on a scanned image, and for drawing cover boxes on it.

Displays the oriented scan image as background. The editor has two modes:

'quad' mode: the active page quad is drawn with draggable corner handles
(red circles) and edge-midpoint handles (blue circles). A sibling quad is
drawn dimmed for context.

'cover' mode: click-drag on the image draws a cover box that hides the
content under it in the output page. The selected box has 4 corner handles;
it is kept rectangular or edited as a free-form quadrilateral depending on
the box's is_rect flag. Boxes are stored in the page's covers list, in scan
coordinates.

Only cursors that macOS provides natively are used. Qt-drawn cursors such
as SizeAllCursor crash Qt 6.11.0/6.11.1 on macOS (use-after-free of the
cursor image's colour space in QImage::toCGImage).
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import Qt, QPointF, QRectF, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap, QColor, QPen, QBrush, QPolygonF, QPainter
from PyQt6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsEllipseItem, QGraphicsPolygonItem, QGraphicsRectItem, QGraphicsItem,
)

from DataStructures import PageInfo, CoverBox

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

MODE_QUAD = 'quad'
MODE_COVER = 'cover'

_CORNER_RADIUS = 7  # px radius for corner handles
_MIDPOINT_RADIUS = 5  # px radius for edge-midpoint handles
_COVER_HANDLE_RADIUS = 6  # px radius for cover-box corner handles
_ACTIVE_COLOR = QColor(255, 80, 80)  # red — active quad border + corners
_MIDPOINT_COLOR = QColor(80, 150, 255)  # blue — midpoint handles
_GHOST_COLOR = QColor(160, 160, 160, 100)  # translucent gray — sibling quad
_COVER_COLOR = QColor(0, 120, 255)  # blue — cover box border
_COVER_SELECTED_COLOR = QColor(255, 150, 0)  # orange — selected cover box border + handles
_COVER_FILL_ALPHA = 185  # cover boxes are drawn translucent so that the hidden content stays visible while editing
_MIN_COVER_SIZE = 5.0  # scene px; smaller drags are treated as a click


class _HandleItem(QGraphicsEllipseItem):
    """A draggable circular handle that calls on_moved(handle_id, new_scene_pos) when it is moved."""

    def __init__(self, radius: float, color: QColor, on_moved, handle_id: int, z_value: float = 10):
        super().__init__(-radius, -radius, radius * 2, radius * 2)
        self._on_moved = on_moved
        self._handle_id = handle_id
        self.setBrush(QBrush(color))
        self.setPen(QPen(Qt.PenStyle.NoPen))
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable |
            QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges |
            QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setZValue(z_value)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.scene():
            # value is the proposed new scene position
            self._on_moved(self._handle_id, value)
        return super().itemChange(change, value)


class QuadEditor(QGraphicsView):
    """QGraphicsView that shows a scan image with an interactive quad overlay and cover boxes.

    The quad has 4 corner handles and 4 edge-midpoint handles. Dragging any
    handle updates the quad and emits quad_changed with the new (4,2) array
    in oriented-scan pixel coordinates.
    """

    quad_changed = pyqtSignal(np.ndarray)  # (4,2) float32, image-pixel coords
    covers_changed = pyqtSignal()  # a cover box of the loaded page was added, edited or removed
    cover_selection_changed = pyqtSignal()  # another (or no) cover box got selected

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QBrush(QColor(30, 30, 30)))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)

        self._page: PageInfo | None = None
        self._mode = MODE_QUAD
        self._bg_item: QGraphicsPixmapItem | None = None
        self._ghost_poly: QGraphicsPolygonItem | None = None
        self._main_poly: QGraphicsPolygonItem | None = None
        self._corner_handles: list[_HandleItem] = []
        self._mid_handles: list[_HandleItem] = []
        self._corners: list[QPointF] = []  # 4 scene-coord points (image px = scene px)
        self._updating = False  # guard against recursive itemChange
        self._quad_dragging = False  # True while dragging the whole quad body
        self._quad_drag_start: QPointF | None = None

        self._cover_polys: list[QGraphicsPolygonItem] = []  # one per entry of page.covers, same order
        self._cover_handles: list[_HandleItem] = []  # 4 corner handles of the selected cover box
        self._selected_cover = -1
        self._new_cover_is_rect = True
        self._new_cover_fill = 'white'
        self._cover_dragging = False  # True while dragging a whole cover box
        self._cover_drag_start: QPointF | None = None
        self._drawing = False  # True while rubber-banding a new cover box
        self._draw_start: QPointF | None = None
        self._draw_item: QGraphicsRectItem | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load_page(self, page: PageInfo):
        """Populate the editor with the scan image, quads and cover boxes from page."""
        self._scene.clear()
        self._page = page
        self._bg_item = None
        self._ghost_poly = None
        self._main_poly = None
        self._corner_handles = []
        self._mid_handles = []
        self._cover_polys = []
        self._cover_handles = []
        self._quad_dragging = False
        self._cover_dragging = False
        self._drawing = False
        self._draw_item = None
        had_selection = self._selected_cover >= 0
        self._selected_cover = -1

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
            h = _HandleItem(_CORNER_RADIUS, _ACTIVE_COLOR, self._on_handle_moved, i)
            h.setPos(pt)
            self._scene.addItem(h)
            self._corner_handles.append(h)

        # Edge-midpoint handles (ids 4–7)
        for i in range(4):
            mid = self._midpoint(self._corners[i], self._corners[(i + 1) % 4])
            h = _HandleItem(_MIDPOINT_RADIUS, _MIDPOINT_COLOR, self._on_handle_moved, 4 + i)
            h.setPos(mid)
            self._scene.addItem(h)
            self._mid_handles.append(h)

        # Cover boxes
        for cover in page.covers:
            self._add_cover_item(cover)

        self._apply_mode()
        self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        if had_selection:
            self.cover_selection_changed.emit()
        return

    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str):
        """Switch between MODE_QUAD (edit the page outline) and MODE_COVER (draw cover boxes)."""
        if mode == self._mode:
            return
        self._mode = mode
        self._cancel_drawing()
        if mode != MODE_COVER:
            self._select_cover(-1)
        self._apply_mode()
        return

    def selected_cover(self) -> CoverBox | None:
        """Return the selected cover box of the loaded page, or None."""
        if self._page is None or not (0 <= self._selected_cover < len(self._page.covers)):
            return None
        return self._page.covers[self._selected_cover]

    def set_cover_rect(self, is_rect: bool):
        """Set whether new cover boxes (and the selected one) are rectangles or free-form quadrilaterals."""
        self._new_cover_is_rect = is_rect
        cover = self.selected_cover()
        if cover is None or cover.is_rect == is_rect:
            return
        cover.is_rect = is_rect
        if is_rect:
            # Snap the free-form quadrilateral to its bounding rectangle
            x0, y0 = cover.points.min(axis=0)
            x1, y1 = cover.points.max(axis=0)
            cover.points = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)
            self._refresh_cover_item(self._selected_cover)
        self.covers_changed.emit()
        return

    def set_cover_fill(self, fill: str):
        """Set how new cover boxes (and the selected one) are painted: 'white' or 'paper'."""
        self._new_cover_fill = fill
        cover = self.selected_cover()
        if cover is None or cover.fill == fill:
            return
        cover.fill = fill
        self.covers_changed.emit()
        return

    def delete_selected_cover(self):
        if self.selected_cover() is None:
            return
        index = self._selected_cover
        self._select_cover(-1)
        del self._page.covers[index]
        self._scene.removeItem(self._cover_polys.pop(index))
        self.covers_changed.emit()
        return

    def clear_covers(self):
        """Remove all cover boxes of the loaded page."""
        if self._page is None or not self._page.covers:
            return
        self._select_cover(-1)
        self._page.covers.clear()
        for item in self._cover_polys:
            self._scene.removeItem(item)
        self._cover_polys = []
        self.covers_changed.emit()
        return

    # ------------------------------------------------------------------
    # Mode handling
    # ------------------------------------------------------------------

    def _apply_mode(self):
        """Show the handles that belong to the current mode."""
        quad_mode = self._mode == MODE_QUAD
        for h in self._corner_handles + self._mid_handles:
            h.setVisible(quad_mode)
        for h in self._cover_handles:
            h.setVisible(not quad_mode)
        self._set_view_cursor(Qt.CursorShape.ArrowCursor if quad_mode else Qt.CursorShape.CrossCursor)
        return

    # ------------------------------------------------------------------
    # Quad handle movement logic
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

    def _is_on_polygon_body(self, view_pos) -> bool:
        """True if view_pos is inside the main poly but not on top of a handle."""
        item = self.itemAt(view_pos)
        if isinstance(item, _HandleItem):
            return False
        if self._main_poly is None:
            return False
        scene_pos = self.mapToScene(view_pos)
        return self._main_poly.contains(self._main_poly.mapFromScene(scene_pos))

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
    # Cover boxes
    # ------------------------------------------------------------------

    def _add_cover_item(self, cover: CoverBox) -> QGraphicsPolygonItem:
        item = QGraphicsPolygonItem(self._points_to_polygon(cover.points))
        item.setBrush(QBrush(QColor(255, 255, 255, _COVER_FILL_ALPHA)))
        item.setPen(self._cover_pen(selected=False))
        item.setZValue(6)
        self._scene.addItem(item)
        self._cover_polys.append(item)
        return item

    def _refresh_cover_item(self, index: int):
        """Redraw the polygon (and handles, if selected) of cover box index from its points."""
        cover = self._page.covers[index]
        self._cover_polys[index].setPolygon(self._points_to_polygon(cover.points))
        if index == self._selected_cover:
            self._updating = True
            for handle, (x, y) in zip(self._cover_handles, cover.points):
                handle.setPos(QPointF(float(x), float(y)))
            self._updating = False
        return

    def _cover_index_at(self, scene_pos: QPointF) -> int:
        """Return the index of the topmost cover box that contains scene_pos, or -1."""
        for index in range(len(self._cover_polys) - 1, -1, -1):
            if self._cover_polys[index].contains(scene_pos):
                return index
        return -1

    def _select_cover(self, index: int):
        if index == self._selected_cover:
            return
        for handle in self._cover_handles:
            self._scene.removeItem(handle)
        self._cover_handles = []
        if 0 <= self._selected_cover < len(self._cover_polys):
            self._cover_polys[self._selected_cover].setPen(self._cover_pen(selected=False))

        self._selected_cover = index
        if index >= 0:
            self._cover_polys[index].setPen(self._cover_pen(selected=True))
            for i, (x, y) in enumerate(self._page.covers[index].points):
                handle = _HandleItem(_COVER_HANDLE_RADIUS, _COVER_SELECTED_COLOR, self._on_cover_handle_moved, i,
                                     z_value=11)
                handle.setPos(QPointF(float(x), float(y)))
                self._scene.addItem(handle)
                self._cover_handles.append(handle)
        self.cover_selection_changed.emit()
        return

    def _on_cover_handle_moved(self, handle_id: int, new_pos: QPointF):
        if self._updating or self.selected_cover() is None:
            return
        self._updating = True
        cover = self.selected_cover()
        pts = cover.points
        px, py = new_pos.x(), new_pos.y()
        if cover.is_rect:
            # Keep the box rectangular: the opposite corner stays, the two neighbours follow.
            # Corners 0-1 and 2-3 share a y coordinate; corners 1-2 and 3-0 share an x coordinate.
            opposite = pts[(handle_id + 2) % 4].copy()
            nxt, prv = (handle_id + 1) % 4, (handle_id + 3) % 4
            if handle_id % 2 == 0:
                pts[nxt] = (opposite[0], py)
                pts[prv] = (px, opposite[1])
            else:
                pts[nxt] = (px, opposite[1])
                pts[prv] = (opposite[0], py)
            for i in (nxt, prv):
                self._cover_handles[i].setPos(QPointF(float(pts[i][0]), float(pts[i][1])))
        pts[handle_id] = (px, py)
        self._cover_polys[self._selected_cover].setPolygon(self._points_to_polygon(pts))
        self.covers_changed.emit()
        self._updating = False
        return

    def _move_selected_cover(self, delta: QPointF):
        cover = self.selected_cover()
        if cover is None:
            return
        cover.points += np.array([delta.x(), delta.y()], dtype=np.float32)
        self._refresh_cover_item(self._selected_cover)
        self.covers_changed.emit()
        return

    def _clamp_to_scene(self, scene_pos: QPointF) -> QPointF:
        rect = self._scene.sceneRect()
        return QPointF(min(max(scene_pos.x(), rect.left()), rect.right()),
                       min(max(scene_pos.y(), rect.top()), rect.bottom()))

    def _start_drawing(self, scene_pos: QPointF):
        self._drawing = True
        self._draw_start = self._clamp_to_scene(scene_pos)
        self._draw_item = QGraphicsRectItem(QRectF(self._draw_start, self._draw_start))
        self._draw_item.setBrush(QBrush(QColor(255, 255, 255, _COVER_FILL_ALPHA)))
        self._draw_item.setPen(self._cover_pen(selected=True))
        self._draw_item.setZValue(7)
        self._scene.addItem(self._draw_item)
        return

    def _cancel_drawing(self):
        if self._draw_item is not None:
            self._scene.removeItem(self._draw_item)
        self._draw_item = None
        self._drawing = False
        self._draw_start = None
        return

    def _finish_drawing(self, scene_pos: QPointF):
        rect = QRectF(self._draw_start, self._clamp_to_scene(scene_pos)).normalized()
        self._cancel_drawing()
        if rect.width() < _MIN_COVER_SIZE or rect.height() < _MIN_COVER_SIZE:
            return  # just a click on empty space
        points = np.array([[rect.left(), rect.top()], [rect.right(), rect.top()],
                           [rect.right(), rect.bottom()], [rect.left(), rect.bottom()]], dtype=np.float32)
        cover = CoverBox(points=points, is_rect=self._new_cover_is_rect, fill=self._new_cover_fill)
        self._page.covers.append(cover)
        self._add_cover_item(cover)
        self._select_cover(len(self._page.covers) - 1)
        self.covers_changed.emit()
        return

    # ------------------------------------------------------------------
    # Mouse / keyboard handling
    # ------------------------------------------------------------------

    def mousePressEvent(self, event):
        self.setFocus()
        on_handle = isinstance(self.itemAt(event.pos()), _HandleItem)
        if event.button() != Qt.MouseButton.LeftButton or on_handle or self._page is None:
            super().mousePressEvent(event)
            return

        scene_pos = self.mapToScene(event.pos())
        if self._mode == MODE_QUAD:
            # Click on the polygon body (not a handle) to move the entire quad
            if self._is_on_polygon_body(event.pos()):
                self._quad_dragging = True
                self._quad_drag_start = scene_pos
                self._set_view_cursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        else:
            index = self._cover_index_at(scene_pos)
            self._select_cover(index)
            if index >= 0:
                self._cover_dragging = True
                self._cover_drag_start = scene_pos
                self._set_view_cursor(Qt.CursorShape.ClosedHandCursor)
            else:
                self._start_drawing(scene_pos)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        scene_pos = self.mapToScene(event.pos())
        if self._quad_dragging and self._quad_drag_start is not None:
            delta = scene_pos - self._quad_drag_start
            self._quad_drag_start = scene_pos
            self._move_quad(delta)
            event.accept()
            return
        if self._cover_dragging and self._cover_drag_start is not None:
            delta = scene_pos - self._cover_drag_start
            self._cover_drag_start = scene_pos
            self._move_selected_cover(delta)
            event.accept()
            return
        if self._drawing and self._draw_item is not None:
            self._draw_item.setRect(QRectF(self._draw_start, self._clamp_to_scene(scene_pos)).normalized())
            event.accept()
            return
        super().mouseMoveEvent(event)
        if event.buttons() == Qt.MouseButton.NoButton:
            self._update_hover_cursor(event.pos())

    def mouseReleaseEvent(self, event):
        if self._quad_dragging:
            self._quad_dragging = False
            self._quad_drag_start = None
            self._update_hover_cursor(event.pos())
            event.accept()
            return
        if self._cover_dragging:
            self._cover_dragging = False
            self._cover_drag_start = None
            self._update_hover_cursor(event.pos())
            event.accept()
            return
        if self._drawing:
            self._finish_drawing(self.mapToScene(event.pos()))
            self._update_hover_cursor(event.pos())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if self._mode == MODE_COVER:
            if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.selected_cover() is not None:
                self.delete_selected_cover()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Escape:
                self._cancel_drawing()
                self._select_cover(-1)
                event.accept()
                return
        super().keyPressEvent(event)

    def _update_hover_cursor(self, view_pos):
        """Show what a click at view_pos would do. Handles show their own cursor through the view."""
        if self._page is None or isinstance(self.itemAt(view_pos), _HandleItem):
            return
        if self._mode == MODE_COVER:
            over_cover = self._cover_index_at(self.mapToScene(view_pos)) >= 0
            shape = Qt.CursorShape.OpenHandCursor if over_cover else Qt.CursorShape.CrossCursor
        else:
            shape = Qt.CursorShape.OpenHandCursor if self._is_on_polygon_body(view_pos) else Qt.CursorShape.ArrowCursor
        self._set_view_cursor(shape)
        return

    def _set_view_cursor(self, shape: Qt.CursorShape):
        """Change the cursor only when it actually differs (native macOS cursors only — see module docstring)."""
        if self.viewport().cursor().shape() != shape:
            self.viewport().setCursor(shape)
        return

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
    def _points_to_polygon(pts: np.ndarray) -> QPolygonF:
        return QPolygonF([QPointF(float(x), float(y)) for x, y in pts])

    @staticmethod
    def _cover_pen(selected: bool) -> QPen:
        pen = QPen(_COVER_SELECTED_COLOR if selected else _COVER_COLOR, 2)
        pen.setCosmetic(True)  # constant on-screen width, whatever the zoom
        pen.setStyle(Qt.PenStyle.SolidLine if selected else Qt.PenStyle.DashLine)
        return pen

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
