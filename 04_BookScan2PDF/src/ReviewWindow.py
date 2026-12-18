"""
Window 2 — Page review window for the BookScan2PDF GUI.

Navigates through each extracted logical page (individual quads). Shows the
original oriented scan with the active quad overlaid and editable. User can
skip pages, add chapter titles, delete pages, reorder pages, and submit when
done to save the output PDF and a companion session metadata file.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QLabel,
    QPushButton, QCheckBox, QLineEdit, QGroupBox, QScrollArea,
    QFileDialog, QMessageBox, QProgressBar, QSizePolicy,
    QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QAbstractItemView,
)

from DataStructures import ProcessingConfig, PageInfo, save_session
from Processing import apply_perspective_transform, save_pages_as_pdf
from QuadEditor import QuadEditor

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


class ChapterReorderDialog(QDialog):
    """Dialog that lets the user reorder chapter groups before saving."""

    def __init__(self, groups: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Reorder Chapters')
        self.setMinimumSize(480, 360)
        self._groups = groups  # list[list[PageInfo]], source of truth for order
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Use Up / Down to reorder chapter groups before saving:'))

        body = QHBoxLayout()

        self._list = QListWidget()
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._populate_list()
        body.addWidget(self._list, stretch=1)

        btn_col = QVBoxLayout()
        up_btn = QPushButton('↑  Up')
        up_btn.clicked.connect(self._move_up)
        down_btn = QPushButton('↓  Down')
        down_btn.clicked.connect(self._move_down)
        btn_col.addWidget(up_btn)
        btn_col.addWidget(down_btn)
        btn_col.addStretch()
        body.addLayout(btn_col)
        layout.addLayout(body)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _populate_list(self):
        self._list.clear()
        for i, group in enumerate(self._groups):
            title = next((p.chapter_title for p in group if p.chapter_title), '(untitled)')
            count = sum(1 for p in group if not p.skip)
            item = QListWidgetItem(f'{title}  —  {count} page(s)')
            item.setData(Qt.ItemDataRole.UserRole, i)  # stores original group index
            self._list.addItem(item)

    def _move_up(self):
        row = self._list.currentRow()
        if row > 0:
            item = self._list.takeItem(row)
            self._list.insertItem(row - 1, item)
            self._list.setCurrentRow(row - 1)

    def _move_down(self):
        row = self._list.currentRow()
        if row >= 0 and row < self._list.count() - 1:
            item = self._list.takeItem(row)
            self._list.insertItem(row + 1, item)
            self._list.setCurrentRow(row + 1)

    def get_groups(self) -> list:
        """Return groups in the order currently shown in the list widget."""
        result = []
        for i in range(self._list.count()):
            original_idx = self._list.item(i).data(Qt.ItemDataRole.UserRole)
            result.append(self._groups[original_idx])
        return result


class ReviewWindow(QMainWindow):
    def __init__(self, config: ProcessingConfig):
        super().__init__()
        self._config = config
        self._pages: list[PageInfo] = []
        self._current_index: int = 0
        self._all_done: bool = False
        self._waiting_for_next: bool = False  # Next was clicked but page not yet ready

        self.setWindowTitle('BookScan2PDF — Review Pages')
        self.setMinimumSize(1100, 750)
        self._build_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(8, 8, 8, 8)
        main_layout.setSpacing(6)

        # Progress bar
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setFixedHeight(14)
        main_layout.addWidget(self._progress_bar)

        # Body: editor + right panel
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setSpacing(8)
        body_layout.setContentsMargins(0, 0, 0, 0)

        self._quad_editor = QuadEditor()
        self._quad_editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._quad_editor.quad_changed.connect(self._on_quad_changed)
        body_layout.addWidget(self._quad_editor, stretch=7)
        body_layout.addWidget(self._build_right_panel(), stretch=3)
        main_layout.addWidget(body, stretch=1)

        # Bottom bar
        main_layout.addWidget(self._build_bottom_bar())

    def _build_right_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setSpacing(14)
        layout.setContentsMargins(8, 8, 8, 8)

        # Page counter
        self._page_counter_label = QLabel('Page — of —')
        self._page_counter_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_counter_label.setStyleSheet('font-weight: bold; font-size: 13px;')
        layout.addWidget(self._page_counter_label)

        # Scan info
        self._scan_info_label = QLabel('')
        self._scan_info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scan_info_label.setStyleSheet('color: #666; font-size: 11px;')
        layout.addWidget(self._scan_info_label)

        # Skip
        skip_group = QGroupBox('Page options')
        skip_layout = QVBoxLayout(skip_group)
        self._skip_check = QCheckBox('Skip this page (exclude from output)')
        self._skip_check.stateChanged.connect(self._on_skip_changed)
        skip_layout.addWidget(self._skip_check)
        layout.addWidget(skip_group)

        # Reorder
        edit_group = QGroupBox('Page order')
        edit_layout = QHBoxLayout(edit_group)
        self._move_up_btn = QPushButton('↑ Move Up')
        self._move_up_btn.clicked.connect(self._on_move_up)
        self._move_down_btn = QPushButton('↓ Move Down')
        self._move_down_btn.clicked.connect(self._on_move_down)
        edit_layout.addWidget(self._move_up_btn)
        edit_layout.addWidget(self._move_down_btn)
        layout.addWidget(edit_group)

        # Chapter title
        chapter_group = QGroupBox('Chapter bookmark (optional)')
        chapter_layout = QVBoxLayout(chapter_group)
        chapter_layout.addWidget(QLabel('If set, adds a PDF bookmark at this page:'))
        self._chapter_edit = QLineEdit()
        self._chapter_edit.setPlaceholderText('Chapter title…')
        chapter_layout.addWidget(self._chapter_edit)
        layout.addWidget(chapter_group)

        layout.addStretch()
        scroll.setWidget(inner)
        return scroll

    def _build_bottom_bar(self) -> QWidget:
        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)

        self._prev_btn = QPushButton('← Previous')
        self._prev_btn.setEnabled(False)
        self._prev_btn.clicked.connect(self._on_prev)
        self._prev_btn.setFixedHeight(32)

        self._status_label = QLabel('')
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._next_btn = QPushButton('Next →')
        self._next_btn.setEnabled(False)
        self._next_btn.clicked.connect(self._on_next)
        self._next_btn.setFixedHeight(32)

        layout.addWidget(self._prev_btn)
        layout.addWidget(self._status_label, stretch=1)
        layout.addWidget(self._next_btn)
        return bar

    # ------------------------------------------------------------------
    # Public API called from SetupWindow
    # ------------------------------------------------------------------

    def add_pages(self, pages: list):
        """Append newly processed pages; unblock Next if it was waiting."""
        self._pages.extend(pages)
        if len(self._pages) == len(pages):
            # First batch — show first page
            self._show_page(0)
            self._next_btn.setEnabled(len(self._pages) > 1 or self._all_done)
        elif self._waiting_for_next:
            # The page we were waiting for has arrived
            self._waiting_for_next = False
            self._status_label.setText('')
            self._advance_to(self._current_index + 1)
        self._update_progress()
        self._update_next_button()

    def mark_all_done(self):
        """Called when PageProcessor finishes all scans."""
        self._all_done = True
        self._update_progress()
        self._update_next_button()

    def set_total_scans(self, total: int):
        self._total_scans = total

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _show_page(self, index: int):
        self._current_index = index
        page = self._pages[index]

        self._quad_editor.load_page(page)

        # Restore sidebar state without triggering saves
        self._skip_check.blockSignals(True)
        self._skip_check.setChecked(page.skip)
        self._skip_check.blockSignals(False)

        self._chapter_edit.blockSignals(True)
        self._chapter_edit.setText(page.chapter_title)
        self._chapter_edit.blockSignals(False)

        h, w = page.oriented_scan.shape[:2]
        if h > w:
            side_labels = ['Left page', 'Right page']
        else:
            side_labels = ['Top page', 'Bottom page']
        side_str = side_labels[min(page.page_within_scan, 1)] if page.page_within_scan < 2 else 'Single page'
        self._page_counter_label.setText(f'Page {index + 1} of {len(self._pages)}'
                                         + ('' if self._all_done else '+'))
        self._scan_info_label.setText(f'Scan {page.scan_index + 1}  ·  {side_str}')

        self._prev_btn.setEnabled(index > 0)
        self._move_up_btn.setEnabled(index > 0)
        self._move_down_btn.setEnabled(index < len(self._pages) - 1)
        self._update_next_button()

    def _save_current_state(self):
        if not self._pages:
            return
        page = self._pages[self._current_index]
        page.skip = self._skip_check.isChecked()
        page.chapter_title = self._chapter_edit.text().strip()

    def _on_prev(self):
        self._save_current_state()
        self._show_page(self._current_index - 1)

    def _on_next(self):
        self._save_current_state()
        next_idx = self._current_index + 1
        if next_idx < len(self._pages):
            self._advance_to(next_idx)
        elif self._all_done:
            self._on_submit()
        else:
            # Not yet available — enter waiting state
            self._waiting_for_next = True
            self._next_btn.setEnabled(False)
            self._status_label.setText('Processing next scan, please wait…')

    def _advance_to(self, index: int):
        self._show_page(index)
        self._status_label.setText('')

    def _on_skip_changed(self, state: int):
        # Immediately persist so navigating away doesn't lose it
        self._pages[self._current_index].skip = (state == Qt.CheckState.Checked.value)

    def _on_quad_changed(self, quad):
        if self._pages:
            self._pages[self._current_index].quad = quad

    # ------------------------------------------------------------------
    # Page reorder / delete
    # ------------------------------------------------------------------

    def _on_move_up(self):
        self._save_current_state()
        idx = self._current_index
        if idx > 0:
            self._pages[idx], self._pages[idx - 1] = self._pages[idx - 1], self._pages[idx]
            self._show_page(idx - 1)

    def _on_move_down(self):
        self._save_current_state()
        idx = self._current_index
        if idx < len(self._pages) - 1:
            self._pages[idx], self._pages[idx + 1] = self._pages[idx + 1], self._pages[idx]
            self._show_page(idx + 1)

    # ------------------------------------------------------------------
    # Submit / Save
    # ------------------------------------------------------------------

    def _on_submit(self):
        self._save_current_state()

        # Group pages at chapter boundaries; offer reorder if >1 group
        groups = self._get_chapter_groups(self._pages)
        if len(groups) > 1:
            dialog = ChapterReorderDialog(groups, parent=self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                groups = dialog.get_groups()

        ordered_pages = [p for g in groups for p in g]

        default_name = self._config.input_pdf_path.stem + '_processed.pdf'
        default_path = (self._config.output_dir_path / default_name).as_posix()
        path, _ = QFileDialog.getSaveFileName(
            self, 'Save output PDF', default_path, 'PDF Files (*.pdf)'
        )
        if not path:
            return
        output_path = Path(path)
        self._save_pdf(output_path, ordered_pages)
        self._save_session_metadata(output_path, ordered_pages)

    def _get_chapter_groups(self, pages: list) -> list:
        """Split pages into groups, starting a new group at each chapter title boundary."""
        groups, current = [], []
        for page in pages:
            if page.chapter_title and current:
                groups.append(current)
                current = [page]
            else:
                current.append(page)
        if current:
            groups.append(current)
        return groups

    def _save_pdf(self, output_path: Path, pages: list):
        try:
            toc = []
            output_pages = []
            page_num = 1
            for page in pages:
                if page.skip:
                    continue
                if page.chapter_title:
                    toc.append([1, page.chapter_title, page_num])
                rectified = apply_perspective_transform(page.oriented_scan, page.quad)
                output_pages.append(rectified)
                page_num += 1

            output_path.parent.mkdir(parents=True, exist_ok=True)
            save_pages_as_pdf(
                output_pages, output_path,
                dpi=self._config.dpi,
                jpeg_quality=self._config.jpeg_quality,
                toc=toc or None,
            )
            QMessageBox.information(self, 'Saved', f'PDF saved to:\n{output_path.as_posix()}')
        except Exception as e:
            QMessageBox.critical(self, 'Save error', str(e))

    def _save_session_metadata(self, output_path: Path, ordered_pages: list):
        """Save a companion .bookscan.json alongside the output PDF."""
        try:
            session_path = output_path.with_suffix('.bookscan.json')
            save_session(ordered_pages, self._config, session_path)
        except Exception as e:
            QMessageBox.warning(self, 'Session save warning',
                                f'PDF was saved but session metadata could not be written:\n{e}')

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _update_next_button(self):
        if not self._pages:
            self._next_btn.setEnabled(False)
            return
        is_last = self._current_index >= len(self._pages) - 1
        if is_last and self._all_done:
            self._next_btn.setText('Submit')
            self._next_btn.setEnabled(True)
        elif is_last and not self._all_done:
            self._next_btn.setText('Next →')
            self._next_btn.setEnabled(False)  # will enable when more pages arrive
        else:
            self._next_btn.setText('Next →')
            self._next_btn.setEnabled(True)

    def _update_progress(self):
        if self._all_done and self._pages:
            self._progress_bar.setValue(100)
        elif self._pages:
            # Rough estimate: show fraction of pages seen so far
            self._progress_bar.setValue(min(99, len(self._pages)))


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
