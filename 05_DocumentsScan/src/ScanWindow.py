"""
Window 2 — Main scan processing window for the DocumentsScan GUI.

Processes each scan page one at a time. For each page the user specifies how
many documents are present, auto-detects their quads, then navigates through
each document to adjust the quad, apply per-document orientation, and either
save immediately or accumulate pages into an in-progress multi-page document.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QSpinBox, QGroupBox, QScrollArea,
    QMessageBox, QSizePolicy, QDialog, QDialogButtonBox,
    QRadioButton, QButtonGroup, QLineEdit, QListWidget, QListWidgetItem,
    QAbstractItemView, QComboBox, QInputDialog, QMenu,
)

from DataStructures import OrientationOps, ProcessingConfig, InProgressDoc
from Processing import find_page_quads, apply_perspective_transform, save_pages_as_pdf
from QuadEditor import QuadEditor

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


class SaveDocumentDialog(QDialog):
    """Dialog for choosing filename and output format before saving a document."""

    def __init__(self, parent=None, default_name: str = 'document', n_pages: int = 1):
        super().__init__(parent)
        self.setWindowTitle('Save Document')
        self.setMinimumWidth(360)
        self._build_ui(default_name, n_pages)

    def _build_ui(self, default_name: str, n_pages: int):
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel('Filename (without extension):'))
        self._name_edit = QLineEdit(default_name)
        layout.addWidget(self._name_edit)

        layout.addWidget(QLabel('Format:'))
        self._fmt_group = QButtonGroup(self)
        self._radio_pdf = QRadioButton('PDF')
        self._radio_png = QRadioButton('PNG (separate file per page)')
        self._radio_pdf.setChecked(True)
        self._fmt_group.addButton(self._radio_pdf, 0)
        self._fmt_group.addButton(self._radio_png, 1)
        fmt_row = QHBoxLayout()
        fmt_row.addWidget(self._radio_pdf)
        fmt_row.addWidget(self._radio_png)
        fmt_row.addStretch()
        layout.addLayout(fmt_row)

        self._radio_layout = None
        if n_pages > 1:
            self._radio_layout = QRadioButton('Layout on page(s)…')
            self._fmt_group.addButton(self._radio_layout, 2)
            layout.addWidget(self._radio_layout)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_values(self) -> tuple:
        """Return (filename_stem, format) where format is 'pdf', 'png', or 'layout'."""
        if self._radio_layout and self._radio_layout.isChecked():
            fmt = 'layout'
        elif self._radio_png.isChecked():
            fmt = 'png'
        else:
            fmt = 'pdf'
        return self._name_edit.text().strip() or 'document', fmt


class ScanWindow(QMainWindow):
    def __init__(self, config: ProcessingConfig, raw_scans: list):
        super().__init__()
        self._config = config
        self._raw_scans = raw_scans  # list of BGR np.ndarray

        # Per-scan-page state
        self._scan_index: int = 0
        self._page_orientation: OrientationOps = OrientationOps()
        self._oriented_scan: np.ndarray = self._raw_scans[0]
        self._n_docs: int = 1
        self._quads: list = []  # list of (4,2) float32
        self._doc_index: int = 0
        self._doc_orientation: OrientationOps = OrientationOps()

        # Saved state for back-navigation
        self._saved_page_state: dict = {}  # scan_idx → (page_orientation_ops, n_docs, quads)

        # In-progress multi-page documents
        self._in_progress: list[InProgressDoc] = []
        self._doc_counter: int = 0  # for auto-naming
        self._layout_windows: list = []  # keep references to prevent GC

        # Original detected quads for the current page (set by _on_detect, used by Reset Corners)
        self._detected_quads: list = []

        self.setWindowTitle('DocumentsScan — Review')
        self.setMinimumSize(1200, 760)
        self._build_ui()
        self._load_scan_page(0)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_vbox = QVBoxLayout(central)
        root_vbox.setContentsMargins(8, 8, 8, 8)
        root_vbox.setSpacing(6)

        # Top bar: scan navigation + page orientation
        root_vbox.addWidget(self._build_top_bar())

        # Body: quad editor + right panel
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setSpacing(8)
        body_layout.setContentsMargins(0, 0, 0, 0)

        self._quad_editor = QuadEditor()
        self._quad_editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._quad_editor.quad_changed.connect(self._on_quad_changed)
        body_layout.addWidget(self._quad_editor, stretch=7)
        body_layout.addWidget(self._build_right_panel(), stretch=3)
        root_vbox.addWidget(body, stretch=1)

        # Bottom status bar
        self._status_label = QLabel('')
        self._status_label.setStyleSheet('color: #666; font-size: 11px;')
        root_vbox.addWidget(self._status_label)

    def _build_top_bar(self) -> QWidget:
        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)

        self._prev_scan_btn = QPushButton('◀ Prev Scan')
        self._prev_scan_btn.clicked.connect(self._on_prev_scan)
        self._prev_scan_btn.setEnabled(False)
        layout.addWidget(self._prev_scan_btn)

        self._scan_label = QLabel('Scan 1 of 1')
        self._scan_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scan_label.setStyleSheet('font-weight: bold; font-size: 13px;')
        layout.addWidget(self._scan_label, stretch=1)

        self._next_scan_btn = QPushButton('Next Scan ▶')
        self._next_scan_btn.clicked.connect(self._on_next_scan)
        layout.addWidget(self._next_scan_btn)

        layout.addSpacing(20)
        layout.addWidget(QLabel('Page orientation:'))
        for label, op in [('↺', 'ccw90'), ('↻', 'cw90'), ('↔', 'flip_h'), ('↕', 'flip_v')]:
            btn = QPushButton(label)
            btn.setFixedWidth(32)
            btn.clicked.connect(lambda _, o=op: self._apply_page_orientation(o))
            layout.addWidget(btn)
        reset_btn = QPushButton('Reset')
        reset_btn.clicked.connect(self._reset_page_orientation)
        layout.addWidget(reset_btn)

        return bar

    def _build_right_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(300)

        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setSpacing(12)
        layout.setContentsMargins(8, 8, 8, 8)

        # ── Documents on this page ──
        detect_group = QGroupBox('Documents on this page')
        detect_layout = QHBoxLayout(detect_group)
        self._n_docs_spin = QSpinBox()
        self._n_docs_spin.setRange(1, 20)
        self._n_docs_spin.setValue(1)
        detect_btn = QPushButton('Detect')
        detect_btn.clicked.connect(self._on_detect)
        detect_layout.addWidget(QLabel('Count:'))
        detect_layout.addWidget(self._n_docs_spin)
        detect_layout.addWidget(detect_btn)
        layout.addWidget(detect_group)

        # ── Document navigation ──
        nav_group = QGroupBox('Current document')
        nav_layout = QVBoxLayout(nav_group)
        self._doc_label = QLabel('Document 1 of 1')
        self._doc_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._doc_label.setStyleSheet('font-weight: bold;')
        nav_layout.addWidget(self._doc_label)
        nav_btns = QHBoxLayout()
        self._prev_doc_btn = QPushButton('◀ Prev Doc')
        self._prev_doc_btn.clicked.connect(self._on_prev_doc)
        self._next_doc_btn = QPushButton('Next Doc ▶')
        self._next_doc_btn.clicked.connect(self._on_next_doc)
        nav_btns.addWidget(self._prev_doc_btn)
        nav_btns.addWidget(self._next_doc_btn)
        nav_layout.addLayout(nav_btns)
        layout.addWidget(nav_group)

        # ── Doc orientation ──
        doc_orient_group = QGroupBox('Document orientation')
        doc_orient_layout = QVBoxLayout(doc_orient_group)
        orient_row = QHBoxLayout()
        for label, op in [('↺', 'ccw90'), ('↻', 'cw90'), ('↔', 'flip_h'), ('↕', 'flip_v')]:
            btn = QPushButton(label)
            btn.setFixedWidth(32)
            btn.clicked.connect(lambda _, o=op: self._apply_doc_orientation(o))
            orient_row.addWidget(btn)
        reset_doc_btn = QPushButton('Reset')
        reset_doc_btn.clicked.connect(self._reset_doc_orientation)
        orient_row.addWidget(reset_doc_btn)
        doc_orient_layout.addLayout(orient_row)
        layout.addWidget(doc_orient_group)

        # ── Crop type ──
        crop_group = QGroupBox('Crop type')
        crop_layout = QHBoxLayout(crop_group)
        self._radio_rect = QRadioButton('Rectangle')
        self._radio_free = QRadioButton('Free-form')
        self._radio_rect.setChecked(True)
        crop_btn_group = QButtonGroup(crop_group)
        crop_btn_group.addButton(self._radio_rect)
        crop_btn_group.addButton(self._radio_free)
        self._radio_rect.toggled.connect(
            lambda checked: self._quad_editor.set_rect_mode(checked))
        self._reset_corners_btn = QPushButton('Reset Corners')
        self._reset_corners_btn.clicked.connect(self._reset_crop_corners)
        self._reset_corners_btn.setEnabled(False)
        crop_layout.addWidget(self._radio_rect)
        crop_layout.addWidget(self._radio_free)
        crop_layout.addStretch()
        crop_layout.addWidget(self._reset_corners_btn)
        layout.addWidget(crop_group)

        # ── Rectified preview ──
        preview_group = QGroupBox('Rectified preview')
        preview_layout = QVBoxLayout(preview_group)
        self._preview_label = QLabel('')
        self._preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_label.setMinimumHeight(160)
        self._preview_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._preview_label.setStyleSheet('background: #1e1e1e;')
        preview_layout.addWidget(self._preview_label)
        layout.addWidget(preview_group)

        # ── Actions ──
        actions_group = QGroupBox('Actions')
        actions_layout = QVBoxLayout(actions_group)

        save_btn = QPushButton('Save This Document…')
        save_btn.clicked.connect(self._on_save_document)
        actions_layout.addWidget(save_btn)

        add_row = QHBoxLayout()
        add_row.addWidget(QLabel('Add to:'))
        self._queue_combo = QComboBox()
        self._queue_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        add_row.addWidget(self._queue_combo, stretch=1)
        add_btn = QPushButton('Add')
        add_btn.clicked.connect(self._on_add_to_queue)
        add_row.addWidget(add_btn)
        actions_layout.addLayout(add_row)

        new_queue_btn = QPushButton('Start New Queue Entry')
        new_queue_btn.clicked.connect(self._on_new_queue_entry)
        actions_layout.addWidget(new_queue_btn)

        layout.addWidget(actions_group)

        # ── In-progress queue ──
        queue_group = QGroupBox('In Progress')
        queue_layout = QVBoxLayout(queue_group)
        self._queue_list = QListWidget()
        self._queue_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._queue_list.setMaximumHeight(160)
        self._queue_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._queue_list.customContextMenuRequested.connect(self._on_queue_context_menu)
        queue_layout.addWidget(self._queue_list)

        queue_btns = QHBoxLayout()
        save_queue_btn = QPushButton('Save Selected…')
        save_queue_btn.clicked.connect(self._on_save_queue_entry)
        discard_queue_btn = QPushButton('Discard Selected')
        discard_queue_btn.clicked.connect(self._on_discard_queue_entry)
        queue_btns.addWidget(save_queue_btn)
        queue_btns.addWidget(discard_queue_btn)
        queue_layout.addLayout(queue_btns)
        layout.addWidget(queue_group)

        layout.addStretch()
        scroll.setWidget(inner)
        return scroll

    # ------------------------------------------------------------------
    # Page loading
    # ------------------------------------------------------------------

    def _load_scan_page(self, index: int):
        self._scan_index = index
        n = len(self._raw_scans)

        # Restore or reset page state
        if index in self._saved_page_state:
            ops, n_docs, quads, detected = self._saved_page_state[index]
            self._page_orientation = OrientationOps(ops=list(ops))
            self._n_docs = n_docs
            self._quads = [q.copy() for q in quads]
            self._detected_quads = [q.copy() for q in detected]
        else:
            self._page_orientation = OrientationOps()
            self._n_docs = 1
            self._quads = []
            self._detected_quads = []

        self._oriented_scan = self._page_orientation.apply(self._raw_scans[index])
        self._doc_index = 0
        self._doc_orientation = OrientationOps()

        self._scan_label.setText(f'Scan {index + 1} of {n}')
        self._prev_scan_btn.setEnabled(index > 0)
        self._next_scan_btn.setEnabled(index < n - 1)

        if not self._quads:
            self._auto_detect_quads()
        else:
            self._n_docs_spin.setValue(self._n_docs)
            self._reset_corners_btn.setEnabled(bool(self._detected_quads))

        self._show_doc(0)

    def _auto_detect_quads(self):
        """Run detection with no count limit and update all related state."""
        self._status_label.setText('Detecting documents…')
        detected = find_page_quads(self._oriented_scan)
        if detected:
            self._quads = detected
            self._detected_quads = [q.copy() for q in detected]
            self._n_docs = len(detected)
            self._reset_corners_btn.setEnabled(True)
            self._status_label.setText(
                f'Auto-detected {len(detected)} document(s).')
        else:
            h, w = self._oriented_scan.shape[:2]
            self._quads = [np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)]
            self._detected_quads = []
            self._n_docs = 1
            self._reset_corners_btn.setEnabled(False)
            self._status_label.setText(
                'No documents detected — showing full page. Adjust manually or re-run Detect.')
        self._n_docs_spin.setValue(self._n_docs)

    def _show_doc(self, doc_idx: int):
        self._doc_index = doc_idx
        n = len(self._quads)
        self._doc_label.setText(f'Document {doc_idx + 1} of {n}')
        self._prev_doc_btn.setEnabled(doc_idx > 0)
        self._next_doc_btn.setEnabled(doc_idx < n - 1)

        active_quad = self._quads[doc_idx]
        ghost_quads = [self._quads[i] for i in range(n) if i != doc_idx]
        self._quad_editor.load_scan(self._oriented_scan, active_quad, ghost_quads)
        self._refresh_preview()

    def _refresh_preview(self):
        if not self._quads:
            return
        try:
            rectified = apply_perspective_transform(self._oriented_scan, self._quads[self._doc_index])
            preview_img = self._doc_orientation.apply(rectified)
            rgb = cv2.cvtColor(preview_img, cv2.COLOR_BGR2RGB)
            h, w, ch = rgb.shape
            qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
            pixmap = QPixmap.fromImage(qimg).scaled(
                self._preview_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._preview_label.setPixmap(pixmap)
        except Exception:
            self._preview_label.clear()

    def _get_current_rectified(self) -> np.ndarray:
        """Return the rectified + doc-oriented image for the current document."""
        rectified = apply_perspective_transform(self._oriented_scan, self._quads[self._doc_index])
        return self._doc_orientation.apply(rectified)

    # ------------------------------------------------------------------
    # Scan navigation
    # ------------------------------------------------------------------

    def _on_prev_scan(self):
        self._save_page_state()
        self._load_scan_page(self._scan_index - 1)

    def _on_next_scan(self):
        self._save_page_state()
        self._load_scan_page(self._scan_index + 1)

    def _save_page_state(self):
        self._saved_page_state[self._scan_index] = (
            list(self._page_orientation.ops),
            self._n_docs,
            [q.copy() for q in self._quads],
            [q.copy() for q in self._detected_quads],
        )

    # ------------------------------------------------------------------
    # Page orientation
    # ------------------------------------------------------------------

    def _apply_page_orientation(self, op: str):
        self._page_orientation.ops.append(op)
        self._oriented_scan = self._page_orientation.apply(self._raw_scans[self._scan_index])
        self._doc_orientation = OrientationOps()
        self._auto_detect_quads()
        self._show_doc(0)

    def _reset_page_orientation(self):
        self._page_orientation.ops.clear()
        self._oriented_scan = self._raw_scans[self._scan_index]
        self._doc_orientation = OrientationOps()
        self._auto_detect_quads()
        self._show_doc(0)

    # ------------------------------------------------------------------
    # Document detection
    # ------------------------------------------------------------------

    def _on_detect(self):
        n = self._n_docs_spin.value()
        self._n_docs = n
        detected = find_page_quads(self._oriented_scan, max_quads=n)

        h, w = self._oriented_scan.shape[:2]
        if len(detected) >= n:
            self._quads = detected[:n]
        else:
            self._quads = list(detected)
            # Fill missing slots by evenly dividing remaining image area vertically
            missing = n - len(detected)
            slot_w = w // (missing + 1)
            for k in range(missing):
                x0 = slot_w * k
                x1 = slot_w * (k + 1)
                placeholder = np.array([[x0, 0], [x1, 0], [x1, h], [x0, h]], dtype=np.float32)
                self._quads.append(placeholder)

        self._detected_quads = [q.copy() for q in self._quads]
        self._reset_corners_btn.setEnabled(True)
        self._save_page_state()
        self._show_doc(0)
        self._status_label.setText(
            f'Detected {len(detected)} quad(s) for {n} requested. '
            f'{"Placeholders added for missing." if len(detected) < n else ""}'
        )

    # ------------------------------------------------------------------
    # Document navigation
    # ------------------------------------------------------------------

    def _on_prev_doc(self):
        if self._doc_index > 0:
            self._show_doc(self._doc_index - 1)
            self._doc_orientation = OrientationOps()

    def _on_next_doc(self):
        if self._doc_index < len(self._quads) - 1:
            self._show_doc(self._doc_index + 1)
            self._doc_orientation = OrientationOps()

    # ------------------------------------------------------------------
    # Document orientation
    # ------------------------------------------------------------------

    def _apply_doc_orientation(self, op: str):
        self._doc_orientation.ops.append(op)
        self._refresh_preview()

    def _reset_doc_orientation(self):
        self._doc_orientation.ops.clear()
        self._refresh_preview()

    def _reset_crop_corners(self):
        if not self._detected_quads or self._doc_index >= len(self._detected_quads):
            return
        self._quads[self._doc_index] = self._detected_quads[self._doc_index].copy()
        self._show_doc(self._doc_index)

    # ------------------------------------------------------------------
    # Quad editor callbacks
    # ------------------------------------------------------------------

    def _on_quad_changed(self, quad: np.ndarray):
        if self._quads:
            self._quads[self._doc_index] = quad
            self._refresh_preview()

    # ------------------------------------------------------------------
    # Save / queue actions
    # ------------------------------------------------------------------

    def _on_save_document(self):
        pages = [self._get_current_rectified()]
        if self._save_pages(pages):
            self._auto_advance_doc()

    def _on_add_to_queue(self):
        if not self._in_progress:
            QMessageBox.information(self, 'No queue entries',
                                    'No in-progress documents. Use "Start New Queue Entry" first.')
            return
        idx = self._queue_combo.currentIndex()
        if idx < 0:
            return
        self._in_progress[idx].pages.append(self._get_current_rectified())
        self._refresh_queue_list()
        self._status_label.setText(
            f'Added page to "{self._in_progress[idx].name}" '
            f'({len(self._in_progress[idx].pages)} page(s) total).'
        )
        self._auto_advance_doc()

    def _on_new_queue_entry(self):
        self._doc_counter += 1
        default = f'Doc {self._doc_counter}'
        name, ok = QInputDialog.getText(self, 'New Queue Entry', 'Name:', text=default)
        if not ok:
            return
        doc = InProgressDoc(
            name=name.strip() or default,
            pages=[self._get_current_rectified()],
        )
        self._in_progress.append(doc)
        self._refresh_queue_list()
        self._status_label.setText(f'Started "{doc.name}" with 1 page.')
        self._auto_advance_doc()

    def _auto_advance_doc(self):
        """Advance to the next document on this page, if there is one."""
        if self._quads and self._doc_index < len(self._quads) - 1:
            self._show_doc(self._doc_index + 1)
            self._doc_orientation = OrientationOps()

    def _on_queue_context_menu(self, pos):
        item = self._queue_list.itemAt(pos)
        if item is None:
            return
        row = self._queue_list.row(item)
        menu = QMenu(self)
        rename_action = menu.addAction('Rename')
        action = menu.exec(self._queue_list.mapToGlobal(pos))
        if action == rename_action:
            doc = self._in_progress[row]
            name, ok = QInputDialog.getText(self, 'Rename', 'New name:', text=doc.name)
            if ok and name.strip():
                doc.name = name.strip()
                self._refresh_queue_list()

    def _on_save_queue_entry(self):
        row = self._queue_list.currentRow()
        if row < 0 or row >= len(self._in_progress):
            QMessageBox.information(self, 'No selection', 'Select an in-progress document first.')
            return
        doc = self._in_progress[row]
        if self._save_pages(doc.pages, default_name=doc.name):
            self._in_progress.pop(row)
            self._refresh_queue_list()

    def _on_discard_queue_entry(self):
        row = self._queue_list.currentRow()
        if row < 0 or row >= len(self._in_progress):
            return
        doc = self._in_progress[row]
        reply = QMessageBox.question(
            self, 'Discard?',
            f'Discard "{doc.name}" ({len(doc.pages)} page(s))? This cannot be undone.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._in_progress.pop(row)
            self._refresh_queue_list()

    def _save_pages(self, pages: list, default_name: str = 'document') -> bool:
        """Show SaveDocumentDialog and write files. Returns True on success."""
        dialog = SaveDocumentDialog(self, default_name=default_name, n_pages=len(pages))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        filename, fmt = dialog.get_values()

        if fmt == 'layout':
            from LayoutWindow import LayoutWindow
            win = LayoutWindow(pages, self._config, default_name=filename)
            win.show()
            self._layout_windows.append(win)
            return True

        output_dir = self._config.output_dir_path
        try:
            if fmt == 'pdf':
                out_path = output_dir / f'{filename}.pdf'
                save_pages_as_pdf(pages, out_path, self._config.dpi, self._config.jpeg_quality)
                self._status_label.setText(f'Saved: {out_path.name}')
                QMessageBox.information(self, 'Saved', f'PDF saved to:\n{out_path}')
            else:
                if len(pages) == 1:
                    out_path = output_dir / f'{filename}.png'
                    cv2.imwrite(str(out_path), pages[0])
                    self._status_label.setText(f'Saved: {out_path.name}')
                    QMessageBox.information(self, 'Saved', f'PNG saved to:\n{out_path}')
                else:
                    paths = []
                    for i, page in enumerate(pages):
                        out_path = output_dir / f'{filename}_{i + 1:02d}.png'
                        cv2.imwrite(str(out_path), page)
                        paths.append(out_path.name)
                    self._status_label.setText(f'Saved {len(pages)} PNG(s): {", ".join(paths)}')
                    QMessageBox.information(self, 'Saved',
                                            f'{len(pages)} PNG(s) saved to:\n{output_dir}')
        except Exception as e:
            QMessageBox.critical(self, 'Save error', str(e))
            return False
        return True

    def _refresh_queue_list(self):
        self._queue_list.clear()
        self._queue_combo.clear()
        for doc in self._in_progress:
            label = f'{doc.name}  ({len(doc.pages)} page(s))'
            self._queue_list.addItem(QListWidgetItem(label))
            self._queue_combo.addItem(label)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_preview()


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
