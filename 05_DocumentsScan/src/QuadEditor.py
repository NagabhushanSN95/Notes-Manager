"""
Interactive QGraphicsView widget for reviewing and adjusting a detected
document quadrilateral on a scanned image.

Two selection modes (toggled via the "Rect" overlay button):
  Free Quad  — 4 independent corners, full homography.
  Rectangle  — constrained rotated rectangle; corners resize (opposite corner
               anchored), edge midpoints resize one axis, gold handle rotates.
"""

import argparse
import datetime
import math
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
    QGraphicsLineItem, QPushButton,
)

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

_CORNER_RADIUS = 7
_MIDPOINT_RADIUS = 5
_ACTIVE_COLOR = QColor(255, 80, 80)
_MIDPOINT_COLOR = QColor(80, 150, 255)
_GHOST_COLOR = QColor(160, 160, 160, 100)
_ROT_COLOR = QColor(255, 210, 50)


class _HandleItem(QGraphicsEllipseItem):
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
            self._editor._on_handle_moved(self._handle_id, value)
        return super().itemChange(change, value)


class QuadEditor(QGraphicsView):
    """
    Signals
    -------
    quad_changed : np.ndarray  shape (4,2) float32, image-pixel coordinates
    """

    quad_changed = pyqtSignal(np.ndarray)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setBackgroundBrush(QBrush(QColor(30, 30, 30)))

        self._bg_item: QGraphicsPixmapItem | None = None
        self._main_poly: QGraphicsPolygonItem | None = None
        self._corner_handles: list[_HandleItem] = []
        self._mid_handles: list[_HandleItem] = []
        self._corners: list[QPointF] = []
        self._updating = False
        self._quad_dragging = False
        self._quad_drag_start: QPointF | None = None
        self._custom_zoom: bool = False

        # Rect mode params
        self._rect_mode: bool = True
        self._rx: float = 0.0
        self._ry: float = 0.0
        self._rhw: float = 100.0  # half-width along uw axis
        self._rhh: float = 100.0  # half-height along uh axis
        self._rangle: float = 0.0  # CW rotation from +x, radians
        self._rot_handle: _HandleItem | None = None
        self._rot_line: QGraphicsLineItem | None = None

        self._build_zoom_buttons()

    # ------------------------------------------------------------------
    # Overlay buttons
    # ------------------------------------------------------------------

    _BTN_STYLE = (
        'QPushButton { background: rgba(50,50,50,200); color: white; '
        'border: 1px solid #666; border-radius: 3px; font-size: 14px; }'
        'QPushButton:hover { background: rgba(80,80,80,220); }'
    )

    def _build_zoom_buttons(self):
        self._zoom_in_btn = QPushButton('+', self)
        self._zoom_out_btn = QPushButton('−', self)
        self._zoom_fit_btn = QPushButton('⤢', self)
        for btn in (self._zoom_in_btn, self._zoom_out_btn, self._zoom_fit_btn):
            btn.setStyleSheet(self._BTN_STYLE)
            btn.setFixedSize(28, 28)
            btn.raise_()
        self._zoom_in_btn.setToolTip('Zoom in  (Ctrl+scroll)')
        self._zoom_out_btn.setToolTip('Zoom out  (Ctrl+scroll)')
        self._zoom_fit_btn.setToolTip('Fit to view')
        self._zoom_in_btn.clicked.connect(self.zoom_in)
        self._zoom_out_btn.clicked.connect(self.zoom_out)
        self._zoom_fit_btn.clicked.connect(self.zoom_fit)

    def _position_overlay_buttons(self):
        bw, bh, gap, margin = 28, 28, 3, 8
        y = self.height() - bh - margin
        x_right = self.width() - margin
        self._zoom_fit_btn.move(x_right - bw, y)
        self._zoom_out_btn.move(x_right - 2 * bw - gap, y)
        self._zoom_in_btn.move(x_right - 3 * bw - 2 * gap, y)

    def zoom_in(self):
        self._custom_zoom = True
        self.scale(1.25, 1.25)

    def zoom_out(self):
        self._custom_zoom = True
        self.scale(0.8, 0.8)

    def zoom_fit(self):
        self._custom_zoom = False
        if self._scene.sceneRect().isValid():
            self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
            self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
            self._custom_zoom = True
            self.scale(factor, factor)
            self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
            event.accept()
        else:
            super().wheelEvent(event)

    # ------------------------------------------------------------------
    # Mode toggle
    # ------------------------------------------------------------------

    def set_rect_mode(self, rect_on: bool):
        """Switch between rectangle (True) and free-quad (False) mode."""
        if rect_on != self._rect_mode:
            self._on_mode_toggled(rect_on)

    def _on_mode_toggled(self, rect_on: bool):
        self._rect_mode = rect_on
        if not self._corners:
            return
        self._clear_active_handles()
        if rect_on:
            pts = np.array([[p.x(), p.y()] for p in self._corners], dtype=np.float32)
            self._init_rect_from_points(pts)
            self._rebuild_as_rect()
        else:
            self._clear_rect_extras()
            self._rebuild_as_free(list(self._corners))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load_scan(self, image: np.ndarray, active_quad: np.ndarray,
                  ghost_quads: list | None = None):
        self._scene.clear()
        self._bg_item = None
        self._main_poly = None
        self._corner_handles = []
        self._mid_handles = []
        self._rot_handle = None
        self._rot_line = None

        pixmap = self._ndarray_to_pixmap(image)
        self._bg_item = QGraphicsPixmapItem(pixmap)
        self._bg_item.setZValue(0)
        self._scene.addItem(self._bg_item)
        self._scene.setSceneRect(self._bg_item.boundingRect())

        for ghost_quad in (ghost_quads or []):
            self._scene.addItem(self._make_polygon(ghost_quad, _GHOST_COLOR, fill_alpha=30))

        pts = active_quad.astype(np.float32)
        if self._rect_mode:
            self._init_rect_from_points(pts)
            self._rebuild_as_rect()
        else:
            corners = [QPointF(float(x), float(y)) for x, y in pts]
            self._rebuild_as_free(corners)

        self._custom_zoom = False
        self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    # ------------------------------------------------------------------
    # Scene builders
    # ------------------------------------------------------------------

    def _rebuild_as_free(self, corners: list):
        self._corners = list(corners)
        pts = np.array([[p.x(), p.y()] for p in corners], dtype=np.float32)
        self._main_poly = self._make_polygon(pts, _ACTIVE_COLOR, fill_alpha=30)
        self._scene.addItem(self._main_poly)

        self._corner_handles = []
        for i, pt in enumerate(self._corners):
            h = _HandleItem(_CORNER_RADIUS, _ACTIVE_COLOR, self, i)
            h.setPos(pt)
            self._scene.addItem(h)
            self._corner_handles.append(h)

        self._mid_handles = []
        for i in range(4):
            mid = self._midpoint(self._corners[i], self._corners[(i + 1) % 4])
            h = _HandleItem(_MIDPOINT_RADIUS, _MIDPOINT_COLOR, self, 4 + i)
            h.setPos(mid)
            self._scene.addItem(h)
            self._mid_handles.append(h)

    def _rebuild_as_rect(self):
        corners = self._rect_corners_qpoints()
        mids = self._edge_midpoints(corners)
        rot_pos = self._rot_handle_qpoint()
        self._corners = corners

        pts = np.array([[p.x(), p.y()] for p in corners], dtype=np.float32)
        self._main_poly = self._make_polygon(pts, _ACTIVE_COLOR, fill_alpha=30)
        self._scene.addItem(self._main_poly)

        self._corner_handles = []
        for i, pos in enumerate(corners):
            h = _HandleItem(_CORNER_RADIUS, _ACTIVE_COLOR, self, i)
            h.setPos(pos)
            self._scene.addItem(h)
            self._corner_handles.append(h)

        self._mid_handles = []
        for i, pos in enumerate(mids):
            h = _HandleItem(_MIDPOINT_RADIUS, _MIDPOINT_COLOR, self, 4 + i)
            h.setPos(pos)
            self._scene.addItem(h)
            self._mid_handles.append(h)

        self._rot_handle = _HandleItem(_MIDPOINT_RADIUS + 2, _ROT_COLOR, self, 8)
        self._rot_handle.setPos(rot_pos)
        self._scene.addItem(self._rot_handle)

        pen = QPen(_ROT_COLOR, 1, Qt.PenStyle.DashLine)
        self._rot_line = self._scene.addLine(
            mids[0].x(), mids[0].y(), rot_pos.x(), rot_pos.y(), pen)
        self._rot_line.setZValue(4)

    def _clear_active_handles(self):
        for h in self._corner_handles + self._mid_handles:
            if h.scene():
                self._scene.removeItem(h)
        self._corner_handles = []
        self._mid_handles = []
        if self._main_poly and self._main_poly.scene():
            self._scene.removeItem(self._main_poly)
        self._main_poly = None

    def _clear_rect_extras(self):
        if self._rot_handle and self._rot_handle.scene():
            self._scene.removeItem(self._rot_handle)
        if self._rot_line and self._rot_line.scene():
            self._scene.removeItem(self._rot_line)
        self._rot_handle = None
        self._rot_line = None

    # ------------------------------------------------------------------
    # Rect geometry helpers
    # ------------------------------------------------------------------

    def _init_rect_from_points(self, pts: np.ndarray):
        (cx, cy), (rw, rh), angle_deg = cv2.minAreaRect(pts)
        self._rx, self._ry = float(cx), float(cy)
        self._rhw = max(5.0, float(rw) / 2)
        self._rhh = max(5.0, float(rh) / 2)
        self._rangle = math.radians(float(angle_deg))

    def _uw(self) -> tuple:
        return (math.cos(self._rangle), math.sin(self._rangle))

    def _uh(self) -> tuple:
        return (-math.sin(self._rangle), math.cos(self._rangle))

    def _rect_corners_qpoints(self) -> list:
        cx, cy = self._rx, self._ry
        uw, uh = self._uw(), self._uh()
        hw, hh = self._rhw, self._rhh
        return [
            QPointF(cx + dw * uw[0] + dh * uh[0], cy + dw * uw[1] + dh * uh[1])
            for dw, dh in [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
        ]

    @staticmethod
    def _edge_midpoints(corners: list) -> list:
        n = len(corners)
        return [
            QPointF((corners[i].x() + corners[(i + 1) % n].x()) / 2,
                    (corners[i].y() + corners[(i + 1) % n].y()) / 2)
            for i in range(n)
        ]

    def _rot_handle_qpoint(self) -> QPointF:
        uh = self._uh()
        dist = self._rhh + 30
        return QPointF(self._rx - dist * uh[0], self._ry - dist * uh[1])

    def _update_rect_handles(self):
        corners = self._rect_corners_qpoints()
        mids = self._edge_midpoints(corners)
        rot_pos = self._rot_handle_qpoint()
        self._corners = corners

        self._updating = True
        for h, pos in zip(self._corner_handles, corners):
            h.setPos(pos)
        for h, pos in zip(self._mid_handles, mids):
            h.setPos(pos)
        if self._rot_handle:
            self._rot_handle.setPos(rot_pos)
        self._updating = False

        self._main_poly.setPolygon(QPolygonF(corners))
        if self._rot_line and mids:
            self._rot_line.setLine(mids[0].x(), mids[0].y(), rot_pos.x(), rot_pos.y())
        self.quad_changed.emit(self._get_quad_array())

    # ------------------------------------------------------------------
    # Handle movement
    # ------------------------------------------------------------------

    def _on_handle_moved(self, handle_id: int, new_pos: QPointF):
        if self._updating:
            return
        if self._rect_mode:
            self._on_handle_moved_rect(handle_id, new_pos)
            return

        # Free mode
        self._updating = True
        if handle_id < 4:
            self._corners[handle_id] = new_pos
            for edge in range(4):
                a, b = edge, (edge + 1) % 4
                if a == handle_id or b == handle_id:
                    self._mid_handles[edge].setPos(
                        self._midpoint(self._corners[a], self._corners[b]))
        else:
            edge = handle_id - 4
            a, b = edge, (edge + 1) % 4
            old_mid = self._midpoint(self._corners[a], self._corners[b])
            delta = new_pos - old_mid
            self._corners[a] = self._corners[a] + delta
            self._corners[b] = self._corners[b] + delta
            self._corner_handles[a].setPos(self._corners[a])
            self._corner_handles[b].setPos(self._corners[b])
            for i in range(4):
                self._mid_handles[i].setPos(
                    self._midpoint(self._corners[i], self._corners[(i + 1) % 4]))
        self._main_poly.setPolygon(QPolygonF(self._corners))
        self.quad_changed.emit(self._get_quad_array())
        self._updating = False

    def _on_handle_moved_rect(self, handle_id: int, new_pos: QPointF):
        uw, uh = self._uw(), self._uh()

        if handle_id < 4:
            # Opposite corner stays fixed; center moves to midpoint
            opp = self._corner_handles[(handle_id + 2) % 4].pos()
            self._rx = (new_pos.x() + opp.x()) / 2
            self._ry = (new_pos.y() + opp.y()) / 2
            d = QPointF(new_pos.x() - self._rx, new_pos.y() - self._ry)
            self._rhw = max(5.0, abs(d.x() * uw[0] + d.y() * uw[1]))
            self._rhh = max(5.0, abs(d.x() * uh[0] + d.y() * uh[1]))

        elif handle_id < 8:
            # Edge midpoint: opposite edge stays fixed, dragged edge moves freely.
            # axis: direction perpendicular to the edge (uh for top/bottom, uw for left/right)
            # anchor_sign: which side of center the fixed (opposite) edge sits on
            edge = handle_id - 4  # 0=top, 1=right, 2=bottom, 3=left
            axis_vecs = [uh, uw, uh, uw]
            anchor_signs = [+1, -1, -1, +1]
            use_hh = [True, False, True, False]

            axis = axis_vecs[edge]
            anch_sign = anchor_signs[edge]
            is_hh = use_hh[edge]
            half_ext = self._rhh if is_hh else self._rhw
            perp = uw if is_hh else uh  # perpendicular axis (stays unchanged)

            # Fixed opposite-edge midpoint
            anch_x = self._rx + anch_sign * half_ext * axis[0]
            anch_y = self._ry + anch_sign * half_ext * axis[1]

            new_proj = new_pos.x() * axis[0] + new_pos.y() * axis[1]
            anch_proj = anch_x * axis[0] + anch_y * axis[1]
            ctr_perp = self._rx * perp[0] + self._ry * perp[1]  # unchanged

            new_half = max(5.0, abs(new_proj - anch_proj) / 2)
            new_ctr = (new_proj + anch_proj) / 2

            if is_hh:
                self._rhh = new_half
            else:
                self._rhw = new_half
            self._rx = ctr_perp * perp[0] + new_ctr * axis[0]
            self._ry = ctr_perp * perp[1] + new_ctr * axis[1]

        elif handle_id == 8:
            # Rotation handle: angle from center to handle is (rangle - π/2)
            self._rangle = math.atan2(
                new_pos.y() - self._ry, new_pos.x() - self._rx) + math.pi / 2

        self._update_rect_handles()

    def _get_quad_array(self) -> np.ndarray:
        return np.array([[pt.x(), pt.y()] for pt in self._corners], dtype=np.float32)

    # ------------------------------------------------------------------
    # Whole-quad drag (body drag = translate)
    # ------------------------------------------------------------------

    def _is_on_polygon_body(self, view_pos) -> bool:
        if isinstance(self.itemAt(view_pos), _HandleItem):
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
        if self._main_poly is not None and not self._quad_dragging:
            cursor = (Qt.CursorShape.SizeAllCursor if self._is_on_polygon_body(event.pos())
                      else Qt.CursorShape.ArrowCursor)
            self.setCursor(cursor)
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
        if self._rect_mode:
            self._rx += delta.x()
            self._ry += delta.y()
            self._update_rect_handles()
            return
        if self._updating:
            return
        self._updating = True
        for i in range(4):
            self._corners[i] = self._corners[i] + delta
            self._corner_handles[i].setPos(self._corners[i])
        for i in range(4):
            self._mid_handles[i].setPos(
                self._midpoint(self._corners[i], self._corners[(i + 1) % 4]))
        self._main_poly.setPolygon(QPolygonF(self._corners))
        self.quad_changed.emit(self._get_quad_array())
        self._updating = False

    # ------------------------------------------------------------------
    # Qt overrides
    # ------------------------------------------------------------------

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_overlay_buttons()
        if not self._custom_zoom and self._scene.sceneRect().isValid():
            self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    # ------------------------------------------------------------------
    # Static helpers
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
        item.setPen(QPen(color, 2))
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
