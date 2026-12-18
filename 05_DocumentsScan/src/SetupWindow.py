"""
Window 1 — Setup/Config window for the DocumentsScan GUI.

Lets the user pick an input scan PDF and output directory, preview the first
scan page, and configure DPI and JPEG quality before opening the main
processing window.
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
    QLabel, QLineEdit, QPushButton, QSlider, QSpinBox,
    QGroupBox, QFileDialog, QMessageBox, QSizePolicy,
)

from DataStructures import ProcessingConfig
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
        self.setWindowTitle('DocumentsScan — Setup')
        self.setMinimumSize(680, 540)

        self._preview_raw: np.ndarray | None = None
        self._scan_window = None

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
        left_layout.addWidget(self._build_input_group())
        left_layout.addWidget(self._build_output_group())
        left_layout.addWidget(self._build_settings_group())
        left_layout.addStretch()
        left_layout.addWidget(self._build_open_row())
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

    def _build_input_group(self) -> QGroupBox:
        group = QGroupBox('Input Scan PDF')
        layout = QHBoxLayout(group)
        self._input_edit = QLineEdit()
        self._input_edit.setPlaceholderText('Path to scanned PDF…')
        self._input_edit.textChanged.connect(self._on_input_text_changed)
        browse_btn = QPushButton('Browse…')
        browse_btn.clicked.connect(self._browse_input)
        layout.addWidget(self._input_edit)
        layout.addWidget(browse_btn)
        return group

    def _build_output_group(self) -> QGroupBox:
        group = QGroupBox('Output Directory')
        layout = QHBoxLayout(group)
        self._output_edit = QLineEdit()
        self._output_edit.setPlaceholderText('Directory for output files…')
        browse_btn = QPushButton('Browse…')
        browse_btn.clicked.connect(self._browse_output)
        layout.addWidget(self._output_edit)
        layout.addWidget(browse_btn)
        return group

    def _build_settings_group(self) -> QGroupBox:
        group = QGroupBox('Settings')
        layout = QGridLayout(group)
        layout.setSpacing(6)

        layout.addWidget(QLabel('DPI:'), 0, 0)
        self._dpi_slider = QSlider(Qt.Orientation.Horizontal)
        self._dpi_slider.setRange(100, 600)
        self._dpi_slider.setValue(300)
        self._dpi_spin = QSpinBox()
        self._dpi_spin.setRange(100, 600)
        self._dpi_spin.setValue(300)
        self._dpi_slider.valueChanged.connect(lambda v: self._sync_spin(self._dpi_spin, v))
        self._dpi_spin.valueChanged.connect(lambda v: self._sync_slider(self._dpi_slider, v))
        layout.addWidget(self._dpi_slider, 0, 1, 1, 2)
        layout.addWidget(self._dpi_spin, 0, 3)

        layout.addWidget(QLabel('JPEG quality:'), 1, 0)
        self._quality_slider = QSlider(Qt.Orientation.Horizontal)
        self._quality_slider.setRange(50, 100)
        self._quality_slider.setValue(85)
        self._quality_spin = QSpinBox()
        self._quality_spin.setRange(50, 100)
        self._quality_spin.setValue(85)
        self._quality_slider.valueChanged.connect(lambda v: self._sync_spin(self._quality_spin, v))
        self._quality_spin.valueChanged.connect(lambda v: self._sync_slider(self._quality_slider, v))
        layout.addWidget(self._quality_slider, 1, 1, 1, 2)
        layout.addWidget(self._quality_spin, 1, 3)

        return group

    def _build_open_row(self) -> QWidget:
        widget = QWidget()
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self._status_label = QLabel('')
        self._open_btn = QPushButton('Open')
        self._open_btn.setEnabled(False)
        self._open_btn.setFixedHeight(36)
        self._open_btn.clicked.connect(self._on_open_clicked)
        layout.addWidget(self._status_label, stretch=1)
        layout.addWidget(self._open_btn)
        return widget

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _browse_input(self):
        current = self._input_edit.text().strip()
        start_dir = Path(current).parent.as_posix() if current else _DEFAULT_SCANS_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(self, 'Select scan PDF', start_dir, 'PDF Files (*.pdf)')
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
        self._open_btn.setEnabled(valid)
        if valid:
            self._load_preview(path)
        else:
            self._preview_label.setPixmap(QPixmap())
            self._preview_label.setText('Select an input PDF to preview')
            self._preview_raw = None

    def _load_preview(self, path: Path):
        try:
            images = load_pdf_pages_as_images(path, dpi=_PREVIEW_DPI)
            if images:
                self._preview_raw = images[0]
                self._refresh_preview()
        except Exception as e:
            self._preview_label.setText(f'Preview error:\n{e}')
            self._preview_raw = None

    def _refresh_preview(self):
        if self._preview_raw is None:
            return
        rgb = cv2.cvtColor(self._preview_raw, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        pixmap = QPixmap.fromImage(qimg).scaled(
            self._preview_label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._preview_label.setPixmap(pixmap)
        self._preview_label.setText('')

    def _on_open_clicked(self):
        input_path = Path(self._input_edit.text().strip())
        output_dir = Path(self._output_edit.text().strip()) if self._output_edit.text().strip() \
            else _DEFAULT_OUTPUT_DIR

        config = ProcessingConfig(
            input_pdf_path=input_path,
            output_dir_path=output_dir,
            dpi=self._dpi_spin.value(),
            jpeg_quality=self._quality_spin.value(),
        )

        self._open_btn.setEnabled(False)
        self._status_label.setText('Loading PDF…')

        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            raw_scans = load_pdf_pages_as_images(input_path, dpi=config.dpi)
        except Exception as e:
            self._open_btn.setEnabled(True)
            self._status_label.setText('Error loading PDF.')
            QMessageBox.critical(self, 'Load error', str(e))
            return

        from ScanWindow import ScanWindow
        self._scan_window = ScanWindow(config, raw_scans)
        self._scan_window.show()
        self._status_label.setText(f'Loaded {len(raw_scans)} scan page(s).')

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
