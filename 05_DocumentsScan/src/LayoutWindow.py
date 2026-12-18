"""
Layout window — compose multiple rectified document images onto A4 sheet(s).

Opened when the user chooses "Layout on page(s)…" from the save dialog.
The sidebar lists all images from the queue entry; clicking "Add" places a
copy on the current A4 canvas.  Placed items are draggable and resizable
(corner handles, no aspect-ratio lock).  Multiple A4 pages can be added.
Output is saved as PDF or PNG at the configured DPI.
Resize handles lock aspect ratio by default; a checkbox toggles free-form mode.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import Qt, QPointF, QRectF
from PyQt6.QtGui import QColor, QPen, QBrush, QImage, QPixmap, QPainter
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QScrollArea, QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsRectItem, QGraphicsEllipseItem, QGraphicsItem,
    QDialog, QDialogButtonBox, QLineEdit, QRadioButton, QButtonGroup,
    QCheckBox, QMessageBox, QSizePolicy, )

from DataStructures import ProcessingConfig
from Processing import save_pages_as_pdf

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

# A4 canvas dimensions in display pixels (96 dpi equivalent)
_A4_W = 794
_A4_H = 1123
_HANDLE_RADIUS = 6
_HANDLE_COLOR = QColor(0, 140, 255)
_SELECT_COLOR = QColor(0, 140, 255)


# ---------------------------------------------------------------------------
# Corner resize handle
# ---------------------------------------------------------------------------

class _LayoutHandle(QGraphicsEllipseItem):
    def __init__(self, canvas: 'LayoutCanvas', corner: int):
        r = _HANDLE_RADIUS
        super().__init__(-r, -r, r * 2, r * 2)
        self._canvas = canvas
        self._corner = corner
        self.setBrush(QBrush(_HANDLE_COLOR))
        self.setPen(QPen(Qt.PenStyle.NoPen))
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable |
            QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges |
            QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations
        )
        self.setCursor(Qt.CursorShape.SizeFDiagCursor if corner in (0, 2)
                       else Qt.CursorShape.SizeBDiagCursor)
        self.setZValue(20)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.scene():
            if not self._canvas._updating:
                self._canvas._on_handle_moved(self._corner, value)
        return super().itemChange(change, value)


# ---------------------------------------------------------------------------
# Placed document item
# ---------------------------------------------------------------------------

class _PlacedDoc(QGraphicsPixmapItem):
    def __init__(self, canvas: 'LayoutCanvas', image: np.ndarray,
                 x: float, y: float, w: float, h: float):
        super().__init__()
        self._canvas = canvas
        self._orig_image = image
        self._canvas_w = max(20.0, w)
        self._canvas_h = max(20.0, h)
        self._refresh_pixmap()
        self.setPos(x, y)
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable |
            QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setZValue(1)

    def _refresh_pixmap(self):
        w, h = int(self._canvas_w), int(self._canvas_h)
        resized = cv2.resize(self._orig_image, (w, h), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        qimg = QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888)
        self.setPixmap(QPixmap.fromImage(qimg))

    def resize_to(self, w: float, h: float):
        self._canvas_w = max(20.0, w)
        self._canvas_h = max(20.0, h)
        self._refresh_pixmap()

    def render_full(self, target_w: int, target_h: int) -> np.ndarray:
        return cv2.resize(self._orig_image, (target_w, target_h), interpolation=cv2.INTER_AREA)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self._canvas._on_doc_moved()
        return super().itemChange(change, value)

    def mousePressEvent(self, event):
        self._canvas._set_active(self)
        super().mousePressEvent(event)


# ---------------------------------------------------------------------------
# Layout canvas (QGraphicsView)
# ---------------------------------------------------------------------------

class LayoutCanvas(QGraphicsView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setBackgroundBrush(QBrush(QColor(60, 60, 60)))
        self.setDragMode(QGraphicsView.DragMode.NoDrag)

        self._placed_docs: list[list[_PlacedDoc]] = [[]]
        self._current_page: int = 0
        self._active_doc: _PlacedDoc | None = None
        self._updating: bool = False
        self._lock_aspect: bool = True

        # Persistent overlay items (re-added on each scene rebuild)
        self._bg_item: QGraphicsRectItem | None = None
        self._sel_rect: QGraphicsRectItem | None = None
        self._corner_handles: list[_LayoutHandle] = []

        self._rebuild_scene()

    # ── Page management ────────────────────────────────────────────────

    def add_page(self):
        self._placed_docs.append([])
        self._navigate_to(len(self._placed_docs) - 1)

    def navigate_prev(self):
        if self._current_page > 0:
            self._navigate_to(self._current_page - 1)

    def navigate_next(self):
        if self._current_page < len(self._placed_docs) - 1:
            self._navigate_to(self._current_page + 1)

    def page_count(self) -> int:
        return len(self._placed_docs)

    def current_page(self) -> int:
        return self._current_page

    def _navigate_to(self, idx: int):
        self._current_page = idx
        self._active_doc = None
        self._rebuild_scene()

    # ── Add a document image to current page ───────────────────────────

    def add_doc(self, image: np.ndarray):
        h, w = image.shape[:2]
        canvas_w = _A4_W * 0.38
        canvas_h = canvas_w * h / w
        offset = len(self._placed_docs[self._current_page]) * 18
        doc = _PlacedDoc(self, image, 20 + offset, 20 + offset, canvas_w, canvas_h)
        self._placed_docs[self._current_page].append(doc)
        self._scene.addItem(doc)
        self._set_active(doc)

    # ── Selection / handles ────────────────────────────────────────────

    def _set_active(self, doc: '_PlacedDoc | None'):
        self._active_doc = doc
        self._reposition_handles()

    def _reposition_handles(self):
        visible = self._active_doc is not None
        if self._sel_rect:
            self._sel_rect.setVisible(visible)
        for h in self._corner_handles:
            h.setVisible(visible)
        if not visible:
            return
        doc = self._active_doc
        x, y, w, h = doc.x(), doc.y(), doc._canvas_w, doc._canvas_h
        positions = [
            QPointF(x, y),
            QPointF(x + w, y),
            QPointF(x + w, y + h),
            QPointF(x, y + h),
        ]
        self._updating = True
        for handle, pos in zip(self._corner_handles, positions):
            handle.setPos(pos)
        self._updating = False
        if self._sel_rect:
            self._sel_rect.setRect(x, y, w, h)

    def _on_doc_moved(self):
        self._reposition_handles()

    def set_lock_aspect(self, locked: bool):
        self._lock_aspect = locked

    def _on_handle_moved(self, corner: int, new_pos: QPointF):
        doc = self._active_doc
        if doc is None:
            return
        x, y, w, h = doc.x(), doc.y(), doc._canvas_w, doc._canvas_h

        if self._lock_aspect:
            orig_h, orig_w = doc._orig_image.shape[:2]
            ratio = orig_h / orig_w  # height per unit width

            if corner == 0:  # TL — BR fixed
                new_w = max(20.0, (x + w) - new_pos.x())
                new_h = new_w * ratio
                doc.setPos(QPointF((x + w) - new_w, (y + h) - new_h))
                doc.resize_to(new_w, new_h)
            elif corner == 1:  # TR — BL fixed
                new_w = max(20.0, new_pos.x() - x)
                new_h = new_w * ratio
                doc.setPos(QPointF(x, (y + h) - new_h))
                doc.resize_to(new_w, new_h)
            elif corner == 2:  # BR — TL fixed
                new_w = max(20.0, new_pos.x() - x)
                doc.resize_to(new_w, new_w * ratio)
            elif corner == 3:  # BL — TR fixed
                new_w = max(20.0, (x + w) - new_pos.x())
                new_h = new_w * ratio
                doc.setPos(QPointF((x + w) - new_w, y))
                doc.resize_to(new_w, new_h)
        else:
            if corner == 0:  # TL — BR fixed
                new_w = max(20.0, (x + w) - new_pos.x())
                new_h = max(20.0, (y + h) - new_pos.y())
                doc.setPos(QPointF((x + w) - new_w, (y + h) - new_h))
                doc.resize_to(new_w, new_h)
            elif corner == 1:  # TR — BL fixed
                new_w = max(20.0, new_pos.x() - x)
                new_h = max(20.0, (y + h) - new_pos.y())
                doc.setPos(QPointF(x, (y + h) - new_h))
                doc.resize_to(new_w, new_h)
            elif corner == 2:  # BR — TL fixed
                doc.resize_to(max(20.0, new_pos.x() - x), max(20.0, new_pos.y() - y))
            elif corner == 3:  # BL — TR fixed
                new_w = max(20.0, (x + w) - new_pos.x())
                new_h = max(20.0, new_pos.y() - y)
                doc.setPos(QPointF((x + w) - new_w, y))
                doc.resize_to(new_w, new_h)

        self._reposition_handles()

    # ── Click on empty space → deselect ───────────────────────────────

    def mousePressEvent(self, event):
        item = self.itemAt(event.pos())
        if not isinstance(item, (_PlacedDoc, _LayoutHandle)):
            self._set_active(None)
        super().mousePressEvent(event)

    # ── Scene rebuild ──────────────────────────────────────────────────

    def _rebuild_scene(self):
        # Remove overlay items without deleting _PlacedDoc objects
        for h in self._corner_handles:
            if h.scene():
                self._scene.removeItem(h)
        if self._sel_rect and self._sel_rect.scene():
            self._scene.removeItem(self._sel_rect)
        if self._bg_item and self._bg_item.scene():
            self._scene.removeItem(self._bg_item)
        for page_docs in self._placed_docs:
            for doc in page_docs:
                if doc.scene():
                    self._scene.removeItem(doc)
        self._corner_handles = []
        self._sel_rect = None
        self._bg_item = None

        # White A4 background
        self._bg_item = self._scene.addRect(
            0, 0, _A4_W, _A4_H,
            QPen(QColor(180, 180, 180), 1),
            QBrush(Qt.GlobalColor.white),
        )
        self._bg_item.setZValue(0)

        # Current page documents
        for doc in self._placed_docs[self._current_page]:
            self._scene.addItem(doc)

        # Selection rect (hidden by default)
        self._sel_rect = QGraphicsRectItem(0, 0, 0, 0)
        pen = QPen(_SELECT_COLOR, 1, Qt.PenStyle.DashLine)
        self._sel_rect.setPen(pen)
        self._sel_rect.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        self._sel_rect.setZValue(15)
        self._sel_rect.setVisible(False)
        self._scene.addItem(self._sel_rect)

        # Corner handles (hidden by default)
        cursors = [Qt.CursorShape.SizeFDiagCursor, Qt.CursorShape.SizeBDiagCursor,
                   Qt.CursorShape.SizeFDiagCursor, Qt.CursorShape.SizeBDiagCursor]
        for i in range(4):
            h = _LayoutHandle(self, i)
            h.setCursor(cursors[i])
            h.setVisible(False)
            self._scene.addItem(h)
            self._corner_handles.append(h)

        self.setSceneRect(QRectF(-20, -20, _A4_W + 40, _A4_H + 40))
        self.fitInView(QRectF(0, 0, _A4_W, _A4_H), Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fitInView(QRectF(0, 0, _A4_W, _A4_H), Qt.AspectRatioMode.KeepAspectRatio)

    # ── Rendering ──────────────────────────────────────────────────────

    def render_pages(self, dpi: int) -> list[np.ndarray]:
        full_w = int(210 / 25.4 * dpi)
        full_h = int(297 / 25.4 * dpi)
        sx = full_w / _A4_W
        sy = full_h / _A4_H
        sheets = []
        for page_docs in self._placed_docs:
            sheet = np.full((full_h, full_w, 3), 255, dtype=np.uint8)
            for doc in page_docs:
                px = int(doc.x() * sx)
                py = int(doc.y() * sy)
                pw = max(1, int(doc._canvas_w * sx))
                ph = max(1, int(doc._canvas_h * sy))
                rendered = doc.render_full(pw, ph)
                # Clip to sheet bounds
                x0 = max(0, px);
                y0 = max(0, py)
                x1 = min(full_w, px + pw);
                y1 = min(full_h, py + ph)
                if x0 >= x1 or y0 >= y1:
                    continue
                src = rendered[y0 - py: y0 - py + (y1 - y0),
                x0 - px: x0 - px + (x1 - x0)]
                sheet[y0:y1, x0:x1] = src
            sheets.append(sheet)
        return sheets


# ---------------------------------------------------------------------------
# Save dialog
# ---------------------------------------------------------------------------

class _SaveLayoutDialog(QDialog):
    def __init__(self, parent=None, default_name: str = 'document'):
        super().__init__(parent)
        self.setWindowTitle('Save Layout')
        self.setMinimumWidth(320)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Filename (without extension):'))
        self._name_edit = QLineEdit(default_name)
        layout.addWidget(self._name_edit)
        layout.addWidget(QLabel('Format:'))
        self._grp = QButtonGroup(self)
        self._radio_pdf = QRadioButton('PDF (all pages in one file)')
        self._radio_png = QRadioButton('PNG (one file per page)')
        self._radio_pdf.setChecked(True)
        self._grp.addButton(self._radio_pdf, 0)
        self._grp.addButton(self._radio_png, 1)
        layout.addWidget(self._radio_pdf)
        layout.addWidget(self._radio_png)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def get_values(self) -> tuple:
        fmt = 'pdf' if self._radio_pdf.isChecked() else 'png'
        return self._name_edit.text().strip() or 'document', fmt


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class LayoutWindow(QMainWindow):
    def __init__(self, images: list, config: ProcessingConfig,
                 default_name: str = 'document'):
        super().__init__()
        self._images = images  # list of BGR np.ndarray
        self._config = config
        self._default_name = default_name
        self.setWindowTitle(f'Layout — {default_name}')
        self.setMinimumSize(1000, 700)
        self._build_ui()

    # ── UI ─────────────────────────────────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        root.addWidget(self._build_sidebar(), stretch=0)
        root.addWidget(self._build_canvas_area(), stretch=1)
        root.addWidget(self._build_right_panel(), stretch=0)

    def _build_sidebar(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(160)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        inner = QWidget()
        self._sidebar_layout = QVBoxLayout(inner)
        self._sidebar_layout.setSpacing(8)
        self._sidebar_layout.setContentsMargins(4, 4, 4, 4)

        for i, img in enumerate(self._images):
            self._sidebar_layout.addWidget(self._make_thumb_widget(i, img))

        self._sidebar_layout.addStretch()
        scroll.setWidget(inner)
        return scroll

    def _make_thumb_widget(self, idx: int, img: np.ndarray) -> QWidget:
        w = QWidget()
        vbox = QVBoxLayout(w)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(3)

        thumb = QLabel()
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        thumb.setFixedHeight(110)
        thumb.setStyleSheet('background: #333;')
        h, bw = img.shape[:2]
        th = 110
        tw = int(bw * th / h)
        small = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
        qimg = QImage(rgb.data, tw, th, 3 * tw, QImage.Format.Format_RGB888)
        thumb.setPixmap(QPixmap.fromImage(qimg))
        vbox.addWidget(thumb)

        lbl = QLabel(f'Page {idx + 1}')
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet('font-size: 10px; color: #aaa;')
        vbox.addWidget(lbl)

        btn = QPushButton('Add to Canvas')
        btn.setFixedHeight(24)
        btn.clicked.connect(lambda _, i=idx: self._canvas.add_doc(self._images[i]))
        vbox.addWidget(btn)

        return w

    def _build_canvas_area(self) -> QWidget:
        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(4)

        self._canvas = LayoutCanvas()
        self._canvas.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        vbox.addWidget(self._canvas, stretch=1)

        # Page navigation bar below canvas
        nav = QWidget()
        nav_row = QHBoxLayout(nav)
        nav_row.setContentsMargins(0, 0, 0, 0)
        self._prev_page_btn = QPushButton('◀')
        self._prev_page_btn.setFixedWidth(32)
        self._prev_page_btn.clicked.connect(self._on_prev_page)
        self._page_label = QLabel('Page 1 of 1')
        self._page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._next_page_btn = QPushButton('▶')
        self._next_page_btn.setFixedWidth(32)
        self._next_page_btn.clicked.connect(self._on_next_page)
        nav_row.addWidget(self._prev_page_btn)
        nav_row.addWidget(self._page_label, stretch=1)
        nav_row.addWidget(self._next_page_btn)
        vbox.addWidget(nav)
        self._update_page_label()

        return container

    def _build_right_panel(self) -> QWidget:
        panel = QWidget()
        panel.setFixedWidth(160)
        vbox = QVBoxLayout(panel)
        vbox.setSpacing(10)
        vbox.setContentsMargins(0, 0, 0, 0)

        add_page_btn = QPushButton('+ Add Page')
        add_page_btn.clicked.connect(self._on_add_page)
        vbox.addWidget(add_page_btn)

        self._lock_aspect_cb = QCheckBox('Lock aspect ratio')
        self._lock_aspect_cb.setChecked(True)
        self._lock_aspect_cb.toggled.connect(self._canvas.set_lock_aspect)
        vbox.addWidget(self._lock_aspect_cb)

        vbox.addStretch()

        save_btn = QPushButton('Save…')
        save_btn.setFixedHeight(36)
        save_btn.clicked.connect(self._on_save)
        vbox.addWidget(save_btn)

        return panel

    # ── Navigation ──────────────────────────────────────────────────────

    def _on_prev_page(self):
        self._canvas.navigate_prev()
        self._update_page_label()

    def _on_next_page(self):
        self._canvas.navigate_next()
        self._update_page_label()

    def _on_add_page(self):
        self._canvas.add_page()
        self._update_page_label()

    def _update_page_label(self):
        cur = self._canvas.current_page() + 1
        total = self._canvas.page_count()
        self._page_label.setText(f'Page {cur} of {total}')
        self._prev_page_btn.setEnabled(cur > 1)
        self._next_page_btn.setEnabled(cur < total)

    # ── Save ────────────────────────────────────────────────────────────

    def _on_save(self):
        dialog = _SaveLayoutDialog(self, default_name=self._default_name)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        filename, fmt = dialog.get_values()

        pages = self._canvas.render_pages(self._config.dpi)
        out_dir = self._config.output_dir_path
        try:
            if fmt == 'pdf':
                out_path = out_dir / f'{filename}.pdf'
                save_pages_as_pdf(pages, out_path, self._config.dpi, self._config.jpeg_quality)
                QMessageBox.information(self, 'Saved', f'PDF saved to:\n{out_path}')
            else:
                if len(pages) == 1:
                    out_path = out_dir / f'{filename}.png'
                    cv2.imwrite(str(out_path), pages[0])
                    QMessageBox.information(self, 'Saved', f'PNG saved to:\n{out_path}')
                else:
                    for i, page in enumerate(pages):
                        cv2.imwrite(str(out_dir / f'{filename}_{i + 1:02d}.png'), page)
                    QMessageBox.information(self, 'Saved',
                                            f'{len(pages)} PNG(s) saved to:\n{out_dir}')
        except Exception as e:
            QMessageBox.critical(self, 'Save error', str(e))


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
