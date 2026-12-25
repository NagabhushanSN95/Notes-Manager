"""
Window 1 — Setup/Config window for the BookScan2PDF GUI.

Lets the user pick an input PDF and output directory, preview the first
scan page, apply orientation transforms, configure DPI/quality/sensitivity,
and launch background processing.

Also supports "Modify Session" mode: load a previously saved .bookscan.json
session file to resume editing, reorder/delete pages, or append new scans.
Appended scans are a new source with their own scan settings (pages per scan,
orientation, cropping), so scans made with a different device can be merged
into the same book.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap, QColor
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QLineEdit, QPushButton, QRadioButton, QButtonGroup, QCheckBox,
    QSlider, QSpinBox, QGroupBox, QFileDialog, QMessageBox, QSizePolicy,
    QStackedWidget, QListWidget, QListWidgetItem,
)

from DataStructures import OrientationOps, SourceConfig, ProcessingConfig, load_session
from PageProcessor import PageProcessor, SessionLoader
from Processing import load_pdf_page_as_image

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

_DEFAULT_SCANS_DIR = root_dirpath / 'data' / 'scans'
_DEFAULT_OUTPUT_DIR = root_dirpath / 'data' / 'outputs'
_PREVIEW_DPI = 72


def _is_pdf(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() == '.pdf'


class SourceSettingsWidget(QWidget):
    """Scan settings of one source PDF: orientation, pages per scan, cropping and detection sensitivity."""

    orientation_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._orientation = OrientationOps()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._build_orientation_group())
        layout.addWidget(self._build_scan_group())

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

    def _build_scan_group(self) -> QGroupBox:
        group = QGroupBox('Scan settings')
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

        # Already cropped
        self._pre_cropped_check = QCheckBox('Already cropped to the page (skip page detection)')
        self._pre_cropped_check.setToolTip(
            'For scans from phone scanner apps that already cut out and flatten the page.')
        self._pre_cropped_check.toggled.connect(self._on_pre_cropped_toggled)
        layout.addWidget(self._pre_cropped_check, 1, 0, 1, 4)

        # Detection sensitivity
        self._sensitivity_caption = QLabel('Detection sensitivity:')
        layout.addWidget(self._sensitivity_caption, 2, 0)
        self._sensitivity_slider = QSlider(Qt.Orientation.Horizontal)
        self._sensitivity_slider.setRange(1, 10)
        self._sensitivity_slider.setValue(5)
        self._sensitivity_label = QLabel('5')
        self._sensitivity_slider.valueChanged.connect(
            lambda v: self._sensitivity_label.setText(str(v))
        )
        layout.addWidget(self._sensitivity_slider, 2, 1, 1, 2)
        layout.addWidget(self._sensitivity_label, 2, 3)
        return group

    def _apply_orientation(self, op: str):
        self._orientation.ops.append(op)
        self.orientation_changed.emit()
        return

    def _reset_orientation(self):
        self._orientation.ops.clear()
        self.orientation_changed.emit()
        return

    def _on_pre_cropped_toggled(self, checked: bool):
        for widget in (self._sensitivity_caption, self._sensitivity_slider, self._sensitivity_label):
            widget.setEnabled(not checked)
        return

    def orientation(self) -> OrientationOps:
        return self._orientation

    def set_from_source(self, source: SourceConfig):
        """Show the settings of an existing source."""
        self._orientation = source.orientation.copy()
        (self._radio_1page if source.pages_per_scan == 1 else self._radio_2pages).setChecked(True)
        self._pre_cropped_check.setChecked(source.pre_cropped)
        self._sensitivity_slider.setValue(source.detection_sensitivity)
        self.orientation_changed.emit()
        return

    def build_source(self, pdf_path: Path) -> SourceConfig:
        """Return a SourceConfig for pdf_path with the settings currently shown."""
        source = SourceConfig(
            pdf_path=pdf_path,
            pages_per_scan=self._pages_group.checkedId(),
            orientation=self._orientation.copy(),
            detection_sensitivity=self._sensitivity_slider.value(),
            pre_cropped=self._pre_cropped_check.isChecked(),
        )
        return source


class SetupWindow(QMainWindow):
    def __init__(self, verbose: bool = False):
        super().__init__()
        self.setWindowTitle('BookScan2PDF — Setup')
        self.setMinimumSize(760, 760)

        self._verbose = verbose
        self._preview_raw: np.ndarray | None = None
        self._preview_path: Path | None = None  # PDF whose first page is in _preview_raw
        self._preview_orientation = OrientationOps()
        self._session_config: ProcessingConfig | None = None  # session picked in "Modify" mode
        self._session_page_dicts: list = []
        self._loaded_session_path: Path | None = None
        self._pending_append: SourceConfig | None = None  # source to process once the session is loaded
        self._append_source_index: int | None = None  # index of the source being appended, while it runs
        self._processor: PageProcessor | None = None
        self._loader: SessionLoader | None = None
        self._retired_threads: list = []  # threads of a closed review window that are still finishing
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
        self._preview_group = QGroupBox('Preview (first scan page)')
        right_layout = QVBoxLayout(self._preview_group)
        self._preview_label = QLabel('Select an input PDF to preview')
        self._preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_label.setMinimumSize(280, 380)
        self._preview_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._preview_label.setStyleSheet('background: #1e1e1e; color: #888;')
        right_layout.addWidget(self._preview_label)
        root_layout.addWidget(self._preview_group, stretch=1)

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
        self._new_settings = SourceSettingsWidget()
        self._new_settings.orientation_changed.connect(self._update_preview)
        layout.addWidget(self._new_settings)
        layout.addWidget(self._build_output_settings_group())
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

    def _build_output_settings_group(self) -> QGroupBox:
        group = QGroupBox('Output settings')
        layout = QGridLayout(group)
        layout.setSpacing(6)

        # DPI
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

        # JPEG Quality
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

        # Sources of the session
        sources_group = QGroupBox('Source Scan PDFs of the session')
        sources_layout = QHBoxLayout(sources_group)
        self._sources_list = QListWidget()
        self._sources_list.setMaximumHeight(76)
        self._relocate_btn = QPushButton('Relocate…')
        self._relocate_btn.setToolTip('Point the selected source to the PDF\'s new location if it was moved or renamed')
        self._relocate_btn.setEnabled(False)
        self._relocate_btn.clicked.connect(self._relocate_source)
        sources_layout.addWidget(self._sources_list)
        sources_layout.addWidget(self._relocate_btn, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addWidget(sources_group)

        # Additional scans, with their own scan settings
        extra_group = QGroupBox('Append Additional Scans (optional)')
        extra_layout = QVBoxLayout(extra_group)
        extra_row = QHBoxLayout()
        self._extra_edit = QLineEdit()
        self._extra_edit.setPlaceholderText('Path to additional scan PDF to append…')
        self._extra_edit.textChanged.connect(self._on_extra_text_changed)
        extra_browse = QPushButton('Browse…')
        extra_browse.clicked.connect(self._browse_extra)
        extra_row.addWidget(self._extra_edit)
        extra_row.addWidget(extra_browse)
        extra_layout.addLayout(extra_row)
        self._append_settings = SourceSettingsWidget()
        self._append_settings.orientation_changed.connect(self._update_preview)
        self._append_settings.setEnabled(False)
        extra_layout.addWidget(self._append_settings)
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
        self._status_label.setWordWrap(True)
        self._process_btn = QPushButton('Process')
        self._process_btn.setEnabled(False)
        self._process_btn.setFixedHeight(36)
        self._process_btn.clicked.connect(self._on_action_clicked)
        layout.addWidget(self._status_label, stretch=1)
        layout.addWidget(self._process_btn)
        return widget

    # ------------------------------------------------------------------
    # Mode toggle / action button state
    # ------------------------------------------------------------------

    def _on_mode_changed(self, btn_id: int, checked: bool):
        if not checked:
            return
        self._stack.setCurrentIndex(btn_id)
        self._process_btn.setText('Process' if btn_id == 0 else 'Load Session')
        self._update_action_button()
        self._update_preview()
        return

    def _is_busy(self) -> bool:
        """True while a session is being loaded or a review window is open (one session at a time)."""
        return self._review_window is not None or self._loader is not None or self._processor is not None

    def _update_action_button(self):
        if self._is_busy():
            self._process_btn.setEnabled(False)
        elif self._radio_new.isChecked():
            self._process_btn.setEnabled(_is_pdf(Path(self._input_edit.text().strip())))
        else:
            self._process_btn.setEnabled(self._session_config is not None)
        return

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    def _preview_target(self) -> tuple:
        """Return (pdf_path or None, orientation, title) of what the preview should show in the current mode."""
        if self._radio_new.isChecked():
            path = Path(self._input_edit.text().strip())
            return (path if _is_pdf(path) else None), self._new_settings.orientation(), 'Preview (first scan page)'
        extra_path = Path(self._extra_edit.text().strip())
        if _is_pdf(extra_path):
            return extra_path, self._append_settings.orientation(), 'Preview (first page of the scans to append)'
        if self._session_config is not None and _is_pdf(self._session_config.sources[0].pdf_path):
            source = self._session_config.sources[0]
            return source.pdf_path, source.orientation, 'Preview (first scan page of the session)'
        return None, OrientationOps(), 'Preview (first scan page)'

    def _update_preview(self):
        path, orientation, title = self._preview_target()
        self._preview_group.setTitle(title)
        self._preview_orientation = orientation
        if path is None:
            self._preview_raw = None
            self._preview_path = None
            self._preview_label.setPixmap(QPixmap())
            self._preview_label.setText('Select an input PDF to preview')
            return
        if path != self._preview_path:
            try:
                self._preview_raw = load_pdf_page_as_image(path, 0, dpi=_PREVIEW_DPI)
                self._preview_path = path
            except Exception as e:
                self._preview_raw = None
                self._preview_path = None
                self._preview_label.setPixmap(QPixmap())
                self._preview_label.setText(f'Preview error:\n{e}')
                return
        self._refresh_preview()
        return

    def _refresh_preview(self):
        if self._preview_raw is None:
            return
        img = self._preview_orientation.apply(self._preview_raw)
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

    def _on_input_text_changed(self, _text: str):
        self._update_action_button()
        self._update_preview()
        return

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
        source = self._new_settings.build_source(Path(self._input_edit.text().strip()))
        output_dir_text = self._output_edit.text().strip()
        return ProcessingConfig(
            sources=[source],
            output_dir_path=Path(output_dir_text) if output_dir_text else _DEFAULT_OUTPUT_DIR,
            dpi=self._dpi_spin.value(),
            jpeg_quality=self._quality_spin.value(),
            verbose=self._verbose,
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

    def _browse_extra(self):
        current = self._extra_edit.text().strip()
        start_dir = Path(current).parent.as_posix() if current else _DEFAULT_SCANS_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select additional scan PDF', start_dir, 'PDF Files (*.pdf)'
        )
        if path:
            self._extra_edit.setText(path)

    def _on_session_text_changed(self, text: str):
        path = Path(text.strip())
        self._session_config = None
        self._session_page_dicts = []
        self._loaded_session_path = None
        self._session_info_label.setText('')
        if path.is_file() and path.suffix.lower() == '.json':
            try:
                config, page_dicts = load_session(path)
                config.verbose = self._verbose
                self._session_config = config
                self._session_page_dicts = page_dicts
                self._loaded_session_path = path
                self._session_info_label.setText(
                    f'{len(page_dicts)} page(s)  ·  {len(config.sources)} source(s)  ·  DPI {config.dpi}  ·  '
                    f'JPEG quality {config.jpeg_quality}'
                )
                # New scans most often come from the same device: start from the last source's settings
                self._append_settings.set_from_source(config.sources[-1])
            except Exception as e:
                self._session_info_label.setText(f'Error reading session: {e}')
        self._refresh_sources_list()
        self._update_action_button()
        self._update_preview()
        return

    def _refresh_sources_list(self):
        self._sources_list.clear()
        sources = self._session_config.sources if self._session_config is not None else []
        for i, source in enumerate(sources):
            missing = not _is_pdf(source.pdf_path)
            details = f'{source.pages_per_scan} page(s)/scan, ops: {", ".join(source.orientation.ops) or "none"}'
            item = QListWidgetItem(
                f'{i + 1}. {source.pdf_path.name}  —  {details}' + ('  —  NOT FOUND' if missing else ''))
            item.setToolTip(source.pdf_path.as_posix())
            if missing:
                item.setForeground(QColor(220, 60, 60))
            self._sources_list.addItem(item)
        self._relocate_btn.setEnabled(bool(sources))
        return

    def _relocate_source(self):
        if self._session_config is None:
            return
        sources = self._session_config.sources
        row = self._sources_list.currentRow()
        if row < 0:
            # Nothing selected: take the first missing source, else the first source
            row = next((i for i, source in enumerate(sources) if not _is_pdf(source.pdf_path)), 0)
        old_path = sources[row].pdf_path
        start_dir = old_path.parent.as_posix() if old_path.parent.is_dir() else _DEFAULT_SCANS_DIR.as_posix()
        path, _ = QFileDialog.getOpenFileName(self, f'Locate {old_path.name}', start_dir, 'PDF Files (*.pdf)')
        if path:
            sources[row].pdf_path = Path(path)
            self._refresh_sources_list()
            self._update_preview()
        return

    def _on_extra_text_changed(self, text: str):
        self._append_settings.setEnabled(_is_pdf(Path(text.strip())))
        self._update_preview()
        return

    # ------------------------------------------------------------------
    # Action button (Process or Load Session)
    # ------------------------------------------------------------------

    def _on_action_clicked(self):
        if self._is_busy():
            return
        if self._radio_new.isChecked():
            self._on_process_clicked()
        else:
            self._on_load_session_clicked()

    def _on_process_clicked(self):
        config = self._build_config()
        self._status_label.setText('Loading PDF…')
        self._append_source_index = None
        self._start_processor(config, source_index=0)
        self._update_action_button()
        return

    def _on_load_session_clicked(self):
        if self._session_config is None:
            return
        # Work on a copy, so that a failed or closed session leaves the picked session untouched
        config = ProcessingConfig.from_dict(self._session_config.to_dict())
        config.verbose = self._verbose

        missing = [source.pdf_path for source in config.sources if not _is_pdf(source.pdf_path)]
        if missing:
            QMessageBox.critical(self, 'Source PDF not found',
                                 'Cannot find source PDF(s):\n' + '\n'.join(p.as_posix() for p in missing)
                                 + '\n\nSelect it in the sources list and use "Relocate…".')
            return

        self._pending_append = None
        extra_path_str = self._extra_edit.text().strip()
        if extra_path_str:
            extra_path = Path(extra_path_str)
            if not _is_pdf(extra_path):
                QMessageBox.critical(self, 'Additional scans not found',
                                     f'Cannot find the PDF to append:\n{extra_path}')
                return
            self._pending_append = self._append_settings.build_source(extra_path)

        self._status_label.setText('Loading session…')
        self._loader = SessionLoader(config, self._session_page_dicts)
        self._loader.progress_updated.connect(self._status_label.setText)
        self._loader.loaded.connect(self._on_session_loaded)
        self._loader.error_occurred.connect(self._on_load_error)
        self._loader.start()
        self._update_action_button()
        return

    def _on_session_loaded(self, pages: list):
        loader = self._loader
        self._loader = None
        self._retire_thread(loader)
        config = loader.config()
        append_source = self._pending_append
        self._pending_append = None

        if append_source is not None:
            config.sources.append(append_source)
            if config.page_size_mode == 'none':
                # Scans from another device rarely have the same page size: unify by default when merging
                config.page_size_mode = 'width'

        self._open_review_window(config, self._loaded_session_path)
        self._review_window.add_pages(pages, mark_dirty=False)
        if append_source is None:
            self._append_source_index = None
            self._review_window.mark_all_done()
            self._status_label.setText(f'Session loaded: {len(pages)} page(s).')
        else:
            # Append the extra scans as a new source, and show its first page as soon as it arrives
            self._append_source_index = len(config.sources) - 1
            self._review_window.jump_to_next_added_pages()
            self._review_window.mark_processing()
            self._status_label.setText(f'Session loaded: {len(pages)} page(s). Processing additional scans…')
            self._start_processor(config, source_index=self._append_source_index)
        self._update_action_button()
        return

    def _on_load_error(self, msg: str):
        self._retire_thread(self._loader)
        self._loader = None
        self._pending_append = None
        self._status_label.setText('Error.')
        self._update_action_button()
        QMessageBox.critical(self, 'Load error', msg)
        return

    # ------------------------------------------------------------------
    # Review window / processor management
    # ------------------------------------------------------------------

    def _open_review_window(self, config: ProcessingConfig, session_path: Path | None):
        from ReviewWindow import ReviewWindow
        self._review_window = ReviewWindow(config, session_path=session_path)
        self._review_window.closed.connect(self._on_review_closed)
        self._review_window.show()
        return

    def _start_processor(self, config: ProcessingConfig, source_index: int):
        self._processor = PageProcessor(config, source_index=source_index)
        self._processor.scan_processed.connect(self._on_scan_processed)
        self._processor.all_done.connect(self._on_all_done)
        self._processor.error_occurred.connect(self._on_error)
        self._processor.progress_updated.connect(self._on_progress)
        self._processor.start()
        return

    def _retire_thread(self, thread):
        """Keep a reference to a thread we no longer use until it has really stopped (Qt aborts otherwise)."""
        if thread is None or not thread.isRunning():
            return
        self._retired_threads.append(thread)
        thread.finished.connect(
            lambda t=thread: self._retired_threads.remove(t) if t in self._retired_threads else None)
        return

    def _on_review_closed(self):
        """The review window was closed: stop feeding it and allow a new session to be started."""
        self._review_window = None
        if self._processor is not None:
            processor = self._processor
            self._processor = None
            processor.scan_processed.disconnect(self._on_scan_processed)
            processor.all_done.disconnect(self._on_all_done)
            processor.error_occurred.disconnect(self._on_error)
            processor.progress_updated.disconnect(self._on_progress)
            processor.requestInterruption()
            self._retire_thread(processor)
        self._append_source_index = None
        self._status_label.setText('')
        self._update_action_button()
        return

    # ------------------------------------------------------------------
    # Processor signal handlers (run on GUI thread via auto-connection)
    # ------------------------------------------------------------------

    def _on_scan_processed(self, scan_index: int, pages: list):
        if self._processor is None:
            return
        if self._review_window is None:
            self._open_review_window(self._processor.config(), None)
        self._review_window.add_pages(pages)

    def _on_all_done(self):
        appended = self._append_source_index is not None
        self._retire_thread(self._processor)
        self._processor = None
        self._append_source_index = None
        if self._review_window is not None:
            self._review_window.mark_all_done()
            self._status_label.setText('Extra scans appended.' if appended else 'Processing complete.')
        else:
            self._status_label.setText('The PDF has no pages.')
        self._update_action_button()

    def _on_progress(self, current: int, total: int):
        self._status_label.setText(f'Processing scan {current + 1} of {total}…' if current < total
                                   else 'Done.')
        if self._review_window is not None:
            self._review_window.set_progress(current, total)

    def _on_error(self, msg: str):
        processor = self._processor
        self._retire_thread(processor)
        self._processor = None
        if self._review_window is not None:
            index = self._append_source_index
            if index is not None and processor is not None and not self._review_window.has_pages_from_source(index):
                # The appended PDF gave no pages at all: forget it, so the session stays loadable
                del processor.config().sources[index]
            # Let the user keep working with the pages that were processed before the error
            self._review_window.mark_all_done()
        self._append_source_index = None
        self._status_label.setText('Error — see dialog.')
        self._update_action_button()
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
