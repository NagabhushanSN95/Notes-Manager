"""
Window 1 — Setup/Config window for the BookScan2PDF GUI.

Lets the user pick an input PDF and output directory, preview the first
scan page, apply orientation transforms, configure DPI/quality/sensitivity,
and launch background processing.

Also supports "Modify Session" mode: load a previously saved .bookscan.json
session file to resume editing, reorder/delete pages, or append new scans.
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
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QLineEdit, QPushButton, QRadioButton, QButtonGroup,
    QSlider, QSpinBox, QGroupBox, QFileDialog, QMessageBox, QSizePolicy,
    QStackedWidget,
)

from DataStructures import OrientationOps, ProcessingConfig, load_session, reconstruct_pages
from PageProcessor import PageProcessor
from Processing import load_pdf_pages_as_images

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

_DEFAULT_SCANS_DIR = root_dirpath / 'data' / 'scans'
_DEFAULT_OUTPUT_DIR = root_dirpath / 'data' / 'outputs'
_PREVIEW_DPI = 72


class SetupWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('BookScan2PDF — Setup')
        self.setMinimumSize(700, 650)

        self._orientation = OrientationOps()
        self._preview_raw: np.ndarray | None = None
        self._processor: PageProcessor | None = None
        self._review_window = None  # imported lazily to avoid circular deps

        self._build_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(12, 12, 12, 12)
        root_layout.setSpacing(12)

        # Left column: controls
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setSpacing(10)

        # Mode selector
        mode_group = QGroupBox('Mode')
        mode_layout = QHBoxLayout(mode_group)
        self._mode_group = QButtonGroup(self)
        self._radio_new = QRadioButton('New Session')
        self._radio_modify = QRadioButton('Modify Existing Session')
        self._radio_new.setChecked(True)
        self._mode_group.addButton(self._radio_new, 0)
        self._mode_group.addButton(self._radio_modify, 1)
        mode_layout.addWidget(self._radio_new)
        mode_layout.addWidget(self._radio_modify)
        mode_layout.addStretch()
        left_layout.addWidget(mode_group)

        # Stacked widget — page 0: new session, page 1: modify session
        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_new_session_panel())
        self._stack.addWidget(self._build_modify_session_panel())
        left_layout.addWidget(self._stack)

        left_layout.addStretch()
        left_layout.addWidget(self._build_action_row())
        root_layout.addWidget(left, stretch=1)

        # Right column: preview
        right = QGroupBox('Preview (first scan page)')
        right_layout = QVBoxLayout(right)
        self._preview_label = QLabel('Select an input PDF to preview')
        self._preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_label.setMinimumSize(280, 380)
        self._preview_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._preview_label.setStyleSheet('background: #1e1e1e; color: #888;')
        right_layout.addWidget(self._preview_label)
        root_layout.addWidget(right, stretch=1)

        # Wire mode toggle
        self._mode_group.idToggled.connect(self._on_mode_changed)

    # ── New Session panel ──────────────────────────────────────────────

    def _build_new_session_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._build_input_group())
        layout.addWidget(self._build_output_group())
        layout.addWidget(self._build_orientation_group())
        layout.addWidget(self._build_settings_group())
        layout.addStretch()
        return panel

    def _build_input_group(self) -> QGroupBox:
        group = QGroupBox('Input Scan PDF')
        layout = QHBoxLayout(group)
        self._input_edit = QLineEdit()
        self._input_edit.setPlaceholderText('Path to scanned PDF…')
        self._input_edit.textChanged.connect(self._on_input_text_changed)
        self._input_browse_btn = QPushButton('Browse…')
        self._input_browse_btn.clicked.connect(self._browse_input)
        layout.addWidget(self._input_edit)
        layout.addWidget(self._input_browse_btn)
        return group

    def _build_output_group(self) -> QGroupBox:
        group = QGroupBox('Output Directory')
        layout = QHBoxLayout(group)
        self._output_edit = QLineEdit()
        self._output_edit.setPlaceholderText('Directory for output PDF…')
        self._output_browse_btn = QPushButton('Browse…')
        self._output_browse_btn.clicked.connect(self._browse_output)
        layout.addWidget(self._output_edit)
        layout.addWidget(self._output_browse_btn)
        return group

    def _build_orientation_group(self) -> QGroupBox:
        group = QGroupBox('Orientation')
        layout = QGridLayout(group)
        layout.setSpacing(6)
        buttons = [
            ('↺  Rotate CCW 90°', 'ccw90'),
            ('↻  Rotate CW 90°', 'cw90'),
            ('↔  Flip Horizontal', 'flip_h'),
            ('↕  Flip Vertical', 'flip_v'),
        ]
        for col, (label, op) in enumerate(buttons):
            btn = QPushButton(label)
            btn.clicked.connect(lambda checked, o=op: self._apply_orientation(o))
            layout.addWidget(btn, 0, col)
        reset_btn = QPushButton('Reset orientation')
        reset_btn.clicked.connect(self._reset_orientation)
        layout.addWidget(reset_btn, 1, 0, 1, 4)
        return group

    def _build_settings_group(self) -> QGroupBox:
        group = QGroupBox('Settings')
        layout = QGridLayout(group)
        layout.setSpacing(6)

        # Pages per scan
        layout.addWidget(QLabel('Pages per scan:'), 0, 0)
        self._pages_group = QButtonGroup(self)
        pages_row = QHBoxLayout()
        self._radio_1page = QRadioButton('1 page')
        self._radio_2pages = QRadioButton('2 pages')
        self._radio_2pages.setChecked(True)
        self._pages_group.addButton(self._radio_1page, 1)
        self._pages_group.addButton(self._radio_2pages, 2)
        pages_row.addWidget(self._radio_1page)
        pages_row.addWidget(self._radio_2pages)
        pages_row.addStretch()
        layout.addLayout(pages_row, 0, 1, 1, 3)

        # DPI
        layout.addWidget(QLabel('DPI:'), 1, 0)
        self._dpi_slider = QSlider(Qt.Orientation.Horizontal)
        self._dpi_slider.setRange(100, 600)
        self._dpi_slider.setValue(300)
        self._dpi_spin = QSpinBox()
        self._dpi_spin.setRange(100, 600)
        self._dpi_spin.setValue(300)
        self._dpi_slider.valueChanged.connect(lambda v: self._sync_spin(self._dpi_spin, v))
        self._dpi_spin.valueChanged.connect(lambda v: self._sync_slider(self._dpi_slider, v))
        layout.addWidget(self._dpi_slider, 1, 1, 1, 2)
        layout.addWidget(self._dpi_spin, 1, 3)

        # JPEG Quality
        layout.addWidget(QLabel('JPEG quality:'), 2, 0)
        self._quality_slider = QSlider(Qt.Orientation.Horizontal)
        self._quality_slider.setRange(50, 100)
        self._quality_slider.setValue(85)
        self._quality_spin = QSpinBox()
        self._quality_spin.setRange(50, 100)
        self._quality_spin.setValue(85)
        self._quality_slider.valueChanged.connect(lambda v: self._sync_spin(self._quality_spin, v))
        self._quality_spin.valueChanged.connect(lambda v: self._sync_slider(self._quality_slider, v))
        layout.addWidget(self._quality_slider, 2, 1, 1, 2)
        layout.addWidget(self._quality_spin, 2, 3)

        # Detection sensitivity
        layout.addWidget(QLabel('Detection sensitivity:'), 3, 0)
        self._sensitivity_slider = QSlider(Qt.Orientation.Horizontal)
        self._sensitivity_slider.setRange(1, 10)
        self._sensitivity_slider.setValue(5)
        self._sensitivity_label = QLabel('5')
        self._sensitivity_slider.valueChanged.connect(
            lambda v: self._sensitivity_label.setText(str(v))
        )
        layout.addWidget(self._sensitivity_slider, 3, 1, 1, 2)
        layout.addWidget(self._sensitivity_label, 3, 3)

        return group

    # ── Modify Session panel ───────────────────────────────────────────

    def _build_modify_session_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Session file
        session_group = QGroupBox('Session File (.bookscan.json)')
        session_layout = QHBoxLayout(session_group)
        self._session_edit = QLineEdit()
        self._session_edit.setPlaceholderText('Path to .bookscan.json file…')
        self._session_edit.textChanged.connect(self._on_session_text_changed)
        session_browse = QPushButton('Browse…')
        session_browse.clicked.connect(self._browse_session)
        session_layout.addWidget(self._session_edit)
        session_layout.addWidget(session_browse)
        layout.addWidget(session_group)

        # Source PDF override
        src_group = QGroupBox('Source Scan PDF (auto-filled from session; can override)')
        src_layout = QHBoxLayout(src_group)
        self._src_override_edit = QLineEdit()
        self._src_override_edit.setPlaceholderText('Override source PDF path (optional)…')
        src_browse = QPushButton('Browse…')
        src_browse.clicked.connect(self._browse_src_override)
        src_layout.addWidget(self._src_override_edit)
        src_layout.addWidget(src_browse)
        layout.addWidget(src_group)

        # Additional scans
        extra_group = QGroupBox('Append Additional Scans (optional)')
        extra_layout = QHBoxLayout(extra_group)
        self._extra_edit = QLineEdit()
        self._extra_edit.setPlaceholderText('Path to additional scan PDF to append…')
        extra_browse = QPushButton('Browse…')
        extra_browse.clicked.connect(self._browse_extra)
        extra_layout.addWidget(self._extra_edit)
        extra_layout.addWidget(extra_browse)
        layout.addWidget(extra_group)

        # Session info label
        self._session_info_label = QLabel('')
        self._session_info_label.setWordWrap(True)
        self._session_info_label.setStyleSheet('color: #888; font-size: 11px;')
        layout.addWidget(self._session_info_label)

        layout.addStretch()
        return panel

    def _build_action_row(self) -> QWidget:
        widget = QWidget()
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self._status_label = QLabel('')
        self._process_btn = QPushButton('Process')
        self._process_btn.setEnabled(False)
        self._process_btn.setFixedHeight(36)
        self._process_btn.clicked.connect(self._on_action_clicked)
        layout.addWidget(self._status_label, stretch=1)
        layout.addWidget(self._process_btn)
        return widget

    # ------------------------------------------------------------------
    # Mode toggle
    # ------------------------------------------------------------------

    def _on_mode_changed(self, btn_id: int, checked: bool):
        if not checked:
            return
        if btn_id == 0:
            self._stack.setCurrentIndex(0)
            self._process_btn.setText('Process')
            self._update_process_btn_new()
        else:
            self._stack.setCurrentIndex(1)
            self._process_btn.setText('Load Session')
            self._update_load_btn()

    def _update_process_btn_new(self):
        text = self._input_edit.text().strip()
        path = Path(text)
        self._process_btn.setEnabled(path.is_file() and path.suffix.lower() == '.pdf')

    def _update_load_btn(self):
        text = self._session_edit.text().strip()
        path = Path(text)
        self._process_btn.setEnabled(path.is_file() and path.suffix.lower() == '.json')

    # ------------------------------------------------------------------
    # New session event handlers
    # ------------------------------------------------------------------

    def _browse_input(self):
        current = self._input_edit.text().strip()
        if current:
            start_dir = Path(current).parent.as_posix()
        else:
            start_dir = _DEFAULT_SCANS_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(self, 'Select input PDF', start_dir, 'PDF Files (*.pdf)')
        if path:
            self._input_edit.setText(path)

    def _browse_output(self):
        current = self._output_edit.text().strip()
        start_dir = current if current else _DEFAULT_OUTPUT_DIR.as_posix()
        path = QFileDialog.getExistingDirectory(self, 'Select output directory', start_dir)
        if path:
            self._output_edit.setText(path)

    def _on_input_text_changed(self, text: str):
        path = Path(text.strip())
        valid = path.is_file() and path.suffix.lower() == '.pdf'
        if self._radio_new.isChecked():
            self._process_btn.setEnabled(valid)
        if valid:
            self._load_preview(path)
        else:
            self._preview_label.setPixmap(QPixmap())
            self._preview_label.setText('Select an input PDF to preview')
            self._preview_raw = None

    def _load_preview(self, path: Path):
        try:
            images = load_pdf_pages_as_images(path, dpi=_PREVIEW_DPI, verbose=False)
            if images:
                self._preview_raw = images[0]
                self._refresh_preview()
        except Exception as e:
            self._preview_label.setText(f'Preview error:\n{e}')
            self._preview_raw = None

    def _refresh_preview(self):
        if self._preview_raw is None:
            return
        img = self._orientation.apply(self._preview_raw)
        rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        pixmap = QPixmap.fromImage(qimg).scaled(
            self._preview_label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._preview_label.setPixmap(pixmap)
        self._preview_label.setText('')

    def _apply_orientation(self, op: str):
        self._orientation.ops.append(op)
        self._refresh_preview()

    def _reset_orientation(self):
        self._orientation.ops.clear()
        self._refresh_preview()

    @staticmethod
    def _sync_spin(spin: QSpinBox, value: int):
        spin.blockSignals(True)
        spin.setValue(value)
        spin.blockSignals(False)

    @staticmethod
    def _sync_slider(slider: QSlider, value: int):
        slider.blockSignals(True)
        slider.setValue(value)
        slider.blockSignals(False)

    def _build_config(self) -> ProcessingConfig:
        return ProcessingConfig(
            input_pdf_path=Path(self._input_edit.text().strip()),
            output_dir_path=Path(self._output_edit.text().strip()) if self._output_edit.text().strip()
            else _DEFAULT_OUTPUT_DIR,
            pages_per_scan=self._pages_group.checkedId(),
            dpi=self._dpi_spin.value(),
            jpeg_quality=self._quality_spin.value(),
            detection_sensitivity=self._sensitivity_slider.value(),
            orientation=self._orientation.copy(),
        )

    # ------------------------------------------------------------------
    # Modify session event handlers
    # ------------------------------------------------------------------

    def _browse_session(self):
        current = self._session_edit.text().strip()
        start_dir = Path(current).parent.as_posix() if current else _DEFAULT_OUTPUT_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select session file', start_dir, 'BookScan Session (*.bookscan.json);;All files (*)'
        )
        if path:
            self._session_edit.setText(path)

    def _browse_src_override(self):
        start_dir = _DEFAULT_SCANS_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(self, 'Select source scan PDF', start_dir, 'PDF Files (*.pdf)')
        if path:
            self._src_override_edit.setText(path)

    def _browse_extra(self):
        start_dir = _DEFAULT_SCANS_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select additional scan PDF', start_dir, 'PDF Files (*.pdf)'
        )
        if path:
            self._extra_edit.setText(path)

    def _on_session_text_changed(self, text: str):
        path = Path(text.strip())
        if path.is_file() and path.suffix.lower() == '.json':
            self._update_load_btn()
            try:
                config, page_dicts = load_session(path)
                n = len(page_dicts)
                src = config.input_pdf_path
                ops = config.orientation.ops
                self._session_info_label.setText(
                    f'{n} page(s)  ·  {src.name}  ·  DPI {config.dpi}  ·  ops: {ops or "none"}'
                )
                # Auto-fill source override if not yet set
                if not self._src_override_edit.text().strip():
                    self._src_override_edit.setText(config.input_pdf_path.as_posix())
                # Load preview using the session's source PDF and orientation
                if config.input_pdf_path.is_file():
                    self._orientation = config.orientation.copy()
                    self._load_preview(config.input_pdf_path)
            except Exception as e:
                self._session_info_label.setText(f'Error reading session: {e}')
        else:
            self._update_load_btn()
            self._session_info_label.setText('')

    # ------------------------------------------------------------------
    # Action button (Process or Load Session)
    # ------------------------------------------------------------------

    def _on_action_clicked(self):
        if self._radio_new.isChecked():
            self._on_process_clicked()
        else:
            self._on_load_session_clicked()

    def _on_process_clicked(self):
        config = self._build_config()
        self._process_btn.setEnabled(False)
        self._status_label.setText('Loading PDF…')

        self._processor = PageProcessor(config)
        self._processor.scan_processed.connect(self._on_scan_processed)
        self._processor.all_done.connect(self._on_all_done)
        self._processor.error_occurred.connect(self._on_error)
        self._processor.progress_updated.connect(self._on_progress)
        self._processor.start()

    def _on_load_session_clicked(self):
        session_path = Path(self._session_edit.text().strip())
        try:
            config, page_dicts = load_session(session_path)
        except Exception as e:
            QMessageBox.critical(self, 'Session load error', str(e))
            return

        # Allow source PDF override
        src_override = self._src_override_edit.text().strip()
        if src_override:
            config.input_pdf_path = Path(src_override)

        if not config.input_pdf_path.is_file():
            QMessageBox.critical(self, 'Source PDF not found',
                                 f'Cannot find source PDF:\n{config.input_pdf_path}')
            return

        self._process_btn.setEnabled(False)
        self._status_label.setText('Loading session…')

        try:
            raw_scans = load_pdf_pages_as_images(config.input_pdf_path, dpi=config.dpi)
            oriented_scans = [config.orientation.apply(r) for r in raw_scans]
            pages = reconstruct_pages(page_dicts, oriented_scans)
        except Exception as e:
            self._process_btn.setEnabled(True)
            self._status_label.setText('Error.')
            QMessageBox.critical(self, 'Load error', str(e))
            return

        from ReviewWindow import ReviewWindow
        self._review_window = ReviewWindow(config)
        self._review_window.show()
        self._review_window.add_pages(pages)
        self._review_window.mark_all_done()
        self._status_label.setText(f'Session loaded: {len(pages)} page(s).')

        # Optionally append extra scans via a new PageProcessor
        extra_path_str = self._extra_edit.text().strip()
        if extra_path_str:
            extra_path = Path(extra_path_str)
            if extra_path.is_file():
                extra_config = ProcessingConfig(
                    input_pdf_path=extra_path,
                    output_dir_path=config.output_dir_path,
                    pages_per_scan=config.pages_per_scan,
                    dpi=config.dpi,
                    jpeg_quality=config.jpeg_quality,
                    detection_sensitivity=config.detection_sensitivity,
                    orientation=config.orientation.copy(),
                )
                self._processor = PageProcessor(extra_config)
                self._processor.scan_processed.connect(self._on_scan_processed)
                self._processor.all_done.connect(self._on_extra_all_done)
                self._processor.error_occurred.connect(self._on_error)
                self._processor.progress_updated.connect(self._on_progress)
                # Mark review window NOT all_done yet while extra scans load
                self._review_window._all_done = False
                self._review_window._update_next_button()
                self._processor.start()

    # ------------------------------------------------------------------
    # Processor signal handlers (run on GUI thread via auto-connection)
    # ------------------------------------------------------------------

    def _on_scan_processed(self, scan_index: int, pages: list):
        if self._review_window is None:
            from ReviewWindow import ReviewWindow
            self._review_window = ReviewWindow(self._processor._config)
            self._review_window.show()
        self._review_window.add_pages(pages)

    def _on_all_done(self):
        self._status_label.setText('Processing complete.')
        if self._review_window is not None:
            self._review_window.mark_all_done()

    def _on_extra_all_done(self):
        self._status_label.setText('Extra scans appended.')
        if self._review_window is not None:
            self._review_window.mark_all_done()

    def _on_progress(self, current: int, total: int):
        self._status_label.setText(f'Processing scan {current + 1} of {total}…' if current < total
                                   else 'Done.')

    def _on_error(self, msg: str):
        self._process_btn.setEnabled(True)
        self._status_label.setText('Error — see dialog.')
        QMessageBox.critical(self, 'Processing error', msg)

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
