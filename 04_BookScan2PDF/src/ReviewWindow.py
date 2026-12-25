"""
Window 2 — Page review window for the BookScan2PDF GUI.

Navigates through each extracted logical page (individual quads). Shows the
original oriented scan with the active quad overlaid and editable, and a
thumbnail scroller of all pages on the left. User can skip pages, hide content
under cover boxes, add chapter titles, reorder pages (buttons or drag-and-drop
in the thumbnail scroller), and save the output PDF and/or a session metadata
file at any time once processing has finished.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QItemSelectionModel, QSize, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QLabel,
    QPushButton, QCheckBox, QLineEdit, QGroupBox, QScrollArea, QComboBox,
    QFileDialog, QMessageBox, QProgressBar, QSizePolicy,
    QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QAbstractItemView,
)

from DataStructures import ProcessingConfig, PageInfo, save_session
from Processing import render_page, rectified_size, compute_page_sizes_pts, save_pages_as_pdf
from QuadEditor import QuadEditor, MODE_QUAD, MODE_COVER
from ThumbnailPanel import ThumbnailList, ROW_HEIGHT, PANEL_WIDTH, make_scan_preview, make_thumbnail, \
    make_thumbnail_icon

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

_SESSION_SUFFIX = '.bookscan.json'
_PAGE_SIZE_CHOICES = [
    ("Keep each page's own size", 'none'),
    ('Same width for all pages', 'width'),
    ('Same height for all pages', 'height'),
]
_THUMBNAILS_PER_TICK = 3  # thumbnails rendered per event-loop pass, so the UI stays responsive
_THUMBNAIL_REFRESH_DELAY = 250  # ms after the last edit before the thumbnail of an edited page is re-rendered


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
    closed = pyqtSignal()  # the window was closed by the user

    def __init__(self, config: ProcessingConfig, session_path: Path | None = None):
        super().__init__()
        self._config = config
        self._session_path = session_path  # where "Save Session" writes; None until the first save
        self._pages: list[PageInfo] = []
        self._uids: list[int] = []  # unique id of every page, parallel to _pages and to the thumbnail rows
        self._page_by_uid: dict[int, PageInfo] = {}
        self._next_uid = 0
        self._current_index: int = 0
        self._shown_uid: int = -1  # uid of the page loaded in the editor
        self._all_done: bool = False
        self._waiting_for_next: bool = False  # Next was clicked but page not yet ready
        self._jump_to_next_added: bool = False  # show the first page of the next batch that arrives
        self._dirty: bool = False  # there are changes that are not in the saved session
        self._saving: bool = False
        self._syncing_list: bool = False  # guard: the thumbnail list is being changed by code, not by the user
        self._scan_previews: dict = {}  # (source_index, scan_index) -> (downscaled scan, scale)
        self._thumbnail_queue: list[int] = []  # uids of the pages whose thumbnail must be (re)rendered
        self._stale_uids: set[int] = set()  # uids of edited pages waiting for the refresh delay

        self._thumbnail_timer = QTimer(self)
        self._thumbnail_timer.setInterval(0)
        self._thumbnail_timer.timeout.connect(self._render_queued_thumbnails)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(_THUMBNAIL_REFRESH_DELAY)
        self._refresh_timer.timeout.connect(self._queue_stale_thumbnails)

        self.setWindowTitle('BookScan2PDF — Review Pages')
        self.setMinimumSize(1250, 750)
        self._build_ui()
        self._update_action_buttons()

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

        # Body: thumbnails + editor + right panel
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setSpacing(8)
        body_layout.setContentsMargins(0, 0, 0, 0)

        self._thumbnails = ThumbnailList()
        self._thumbnails.currentRowChanged.connect(self._on_thumbnail_row_changed)
        self._thumbnails.itemSelectionChanged.connect(self._update_move_buttons)
        self._thumbnails.order_changed.connect(self._on_thumbnails_reordered)
        body_layout.addWidget(self._thumbnails)

        self._quad_editor = QuadEditor()
        self._quad_editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._quad_editor.quad_changed.connect(self._on_quad_changed)
        self._quad_editor.covers_changed.connect(self._on_covers_changed)
        self._quad_editor.cover_selection_changed.connect(self._on_cover_selection_changed)
        body_layout.addWidget(self._quad_editor, stretch=1)
        body_layout.addWidget(self._build_right_panel())
        main_layout.addWidget(body, stretch=1)

        # Bottom bar
        main_layout.addWidget(self._build_bottom_bar())

        save_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Save), self)
        save_shortcut.activated.connect(self._on_save_session)

    def _build_right_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedWidth(320)

        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setSpacing(12)
        layout.setContentsMargins(8, 8, 8, 8)

        # Page counter
        self._page_counter_label = QLabel('Page — of —')
        self._page_counter_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_counter_label.setStyleSheet('font-weight: bold; font-size: 13px;')
        layout.addWidget(self._page_counter_label)

        # Scan info
        self._scan_info_label = QLabel('')
        self._scan_info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scan_info_label.setWordWrap(True)
        self._scan_info_label.setStyleSheet('color: #666; font-size: 11px;')
        layout.addWidget(self._scan_info_label)

        # Skip
        skip_group = QGroupBox('Page options')
        skip_layout = QVBoxLayout(skip_group)
        self._skip_check = QCheckBox('Skip this page (exclude from output)')
        self._skip_check.stateChanged.connect(self._on_skip_changed)
        skip_layout.addWidget(self._skip_check)
        layout.addWidget(skip_group)

        layout.addWidget(self._build_cover_group())

        # Reorder
        order_group = QGroupBox('Page order')
        order_layout = QVBoxLayout(order_group)
        order_buttons = QHBoxLayout()
        self._move_up_btn = QPushButton('↑ Move Up')
        self._move_up_btn.clicked.connect(self._on_move_up)
        self._move_down_btn = QPushButton('↓ Move Down')
        self._move_down_btn.clicked.connect(self._on_move_down)
        order_buttons.addWidget(self._move_up_btn)
        order_buttons.addWidget(self._move_down_btn)
        order_layout.addLayout(order_buttons)
        order_layout.addWidget(self._make_hint_label(
            'Moves the pages selected in the thumbnail list (⌘/⇧-click selects several). '
            'You can also drag thumbnails to a new position.'))
        layout.addWidget(order_group)

        # Chapter title
        chapter_group = QGroupBox('Chapter bookmark (optional)')
        chapter_layout = QVBoxLayout(chapter_group)
        chapter_layout.addWidget(QLabel('If set, adds a PDF bookmark at this page:'))
        self._chapter_edit = QLineEdit()
        self._chapter_edit.setPlaceholderText('Chapter title…')
        self._chapter_edit.textEdited.connect(self._on_chapter_edited)
        chapter_layout.addWidget(self._chapter_edit)
        layout.addWidget(chapter_group)

        # Output page size
        output_group = QGroupBox('Output page size')
        output_layout = QVBoxLayout(output_group)
        self._page_size_combo = QComboBox()
        for label, mode in _PAGE_SIZE_CHOICES:
            self._page_size_combo.addItem(label, mode)
        self._page_size_combo.setCurrentIndex(self._page_size_combo.findData(self._config.page_size_mode))
        self._page_size_combo.currentIndexChanged.connect(self._on_page_size_mode_changed)
        output_layout.addWidget(self._page_size_combo)
        output_layout.addWidget(self._make_hint_label(
            'Same width/height scales every page to the median of the first source\'s pages. '
            'Use it when merging scans made with different devices.'))
        layout.addWidget(output_group)

        layout.addStretch()
        scroll.setWidget(inner)
        return scroll

    def _build_cover_group(self) -> QGroupBox:
        group = QGroupBox('Cover boxes (hide content)')
        layout = QVBoxLayout(group)

        self._cover_mode_btn = QPushButton('Draw cover boxes')
        self._cover_mode_btn.setCheckable(True)
        self._cover_mode_btn.toggled.connect(self._on_cover_mode_toggled)
        layout.addWidget(self._cover_mode_btn)

        self._cover_rect_check = QCheckBox('Rectangle (uncheck for free-form corners)')
        self._cover_rect_check.setChecked(True)
        self._cover_rect_check.toggled.connect(self._on_cover_rect_toggled)
        layout.addWidget(self._cover_rect_check)

        self._cover_paper_check = QCheckBox('Match paper colour (instead of white)')
        self._cover_paper_check.toggled.connect(self._on_cover_paper_toggled)
        layout.addWidget(self._cover_paper_check)

        buttons = QHBoxLayout()
        self._cover_delete_btn = QPushButton('Delete selected')
        self._cover_delete_btn.clicked.connect(self._quad_editor.delete_selected_cover)
        self._cover_clear_btn = QPushButton('Clear all on page')
        self._cover_clear_btn.clicked.connect(self._quad_editor.clear_covers)
        buttons.addWidget(self._cover_delete_btn)
        buttons.addWidget(self._cover_clear_btn)
        layout.addLayout(buttons)

        self._cover_hint_label = self._make_hint_label('')
        layout.addWidget(self._cover_hint_label)
        self._update_cover_controls()
        return group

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

        self._save_session_btn = QPushButton('Save Session')
        self._save_session_btn.setToolTip('Save the review state (.bookscan.json) so it can be reopened later (⌘S)')
        self._save_session_btn.clicked.connect(self._on_save_session)
        self._save_session_btn.setFixedHeight(32)

        self._save_pdf_btn = QPushButton('Save PDF…')
        self._save_pdf_btn.setToolTip('Write the output PDF, and the session file next to it')
        self._save_pdf_btn.clicked.connect(self._on_save_pdf)
        self._save_pdf_btn.setFixedHeight(32)

        self._next_btn = QPushButton('Next →')
        self._next_btn.setEnabled(False)
        self._next_btn.clicked.connect(self._on_next)
        self._next_btn.setFixedHeight(32)

        layout.addWidget(self._prev_btn)
        layout.addWidget(self._status_label, stretch=1)
        layout.addWidget(self._save_session_btn)
        layout.addWidget(self._save_pdf_btn)
        layout.addWidget(self._next_btn)
        return bar

    @staticmethod
    def _make_hint_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet('color: #777; font-size: 11px;')
        return label

    # ------------------------------------------------------------------
    # Public API called from SetupWindow
    # ------------------------------------------------------------------

    def add_pages(self, pages: list, mark_dirty: bool = True):
        """Append newly processed pages; unblock Next if it was waiting.

        mark_dirty=False is for pages restored from a saved session, which are not unsaved changes.
        """
        if not pages:
            return
        first_new_index = len(self._pages)
        self._syncing_list = True
        for page in pages:
            uid = self._next_uid
            self._next_uid += 1
            self._page_by_uid[uid] = page
            self._pages.append(page)
            self._uids.append(uid)
            self._thumbnails.addItem(self._make_thumbnail_item(uid))
            self._thumbnail_queue.append(uid)
        self._syncing_list = False
        self._relabel_thumbnails(first_new_index)
        self._thumbnail_timer.start()
        if mark_dirty:
            self._dirty = True

        if first_new_index == 0:
            # First batch — show first page
            self._jump_to_next_added = False
            self._show_page(0)
        elif self._jump_to_next_added:
            # First page of a newly appended source
            self._jump_to_next_added = False
            self._waiting_for_next = False
            self._status_label.setText('')
            self._show_page(first_new_index)
        elif self._waiting_for_next:
            # The page we were waiting for has arrived
            self._waiting_for_next = False
            self._status_label.setText('')
            self._show_page(self._current_index + 1)
        else:
            self._update_page_labels()
        self._update_action_buttons()
        return

    def jump_to_next_added_pages(self):
        """Show the first page of the next batch passed to add_pages (used when appending a new source)."""
        self._jump_to_next_added = True
        return

    def mark_processing(self):
        """Called when a PageProcessor starts adding pages; saving is disabled until mark_all_done."""
        self._all_done = False
        self._progress_bar.setValue(0)
        self._update_page_labels()
        self._update_action_buttons()
        return

    def mark_all_done(self):
        """Called when PageProcessor finishes all scans."""
        self._all_done = True
        self._jump_to_next_added = False
        if self._waiting_for_next:
            self._waiting_for_next = False
            self._status_label.setText('')
        self._progress_bar.setValue(100)
        self._update_page_labels()
        self._update_action_buttons()
        return

    def set_progress(self, current: int, total: int):
        """Show how many scans of the source being processed are done."""
        if not self._all_done and total > 0:
            self._progress_bar.setValue(min(99, int(100 * current / total)))
        return

    def is_dirty(self) -> bool:
        return self._dirty

    def has_pages_from_source(self, source_index: int) -> bool:
        return any(page.source_index == source_index for page in self._pages)

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _show_page(self, index: int, sync_list: bool = True):
        """Load page index into the editor and the side panel.

        sync_list=False is used when the thumbnail list itself triggered the change, to keep its selection.
        """
        self._current_index = index
        self._shown_uid = self._uids[index]
        page = self._pages[index]

        self._quad_editor.load_page(page)

        # Restore sidebar state without triggering saves
        self._skip_check.blockSignals(True)
        self._skip_check.setChecked(page.skip)
        self._skip_check.blockSignals(False)
        self._chapter_edit.setText(page.chapter_title)  # setText does not emit textEdited

        if sync_list:
            self._syncing_list = True
            self._thumbnails.setCurrentRow(index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            self._syncing_list = False
        self._thumbnails.scrollToItem(self._thumbnails.item(index), QAbstractItemView.ScrollHint.EnsureVisible)

        self._update_page_labels()
        self._update_cover_controls()
        self._update_action_buttons()
        return

    def _update_page_labels(self):
        if not self._pages:
            return
        page = self._pages[self._current_index]
        h, w = page.oriented_scan.shape[:2]
        source = self._config.sources[page.source_index]
        if source.pages_per_scan == 1:
            side_str = 'Single page'
        elif h > w:
            side_str = ['Left page', 'Right page'][min(page.page_within_scan, 1)]
        else:
            side_str = ['Top page', 'Bottom page'][min(page.page_within_scan, 1)]
        self._page_counter_label.setText(f'Page {self._current_index + 1} of {len(self._pages)}'
                                         + ('' if self._all_done else '+'))
        self._scan_info_label.setText(f'{source.pdf_path.name}\nScan {page.scan_index + 1}  ·  {side_str}')
        return

    def _on_prev(self):
        if self._current_index > 0:
            self._show_page(self._current_index - 1)
        return

    def _on_next(self):
        next_idx = self._current_index + 1
        if next_idx < len(self._pages):
            self._show_page(next_idx)
            self._status_label.setText('')
        elif not self._all_done:
            # Not yet available — enter waiting state
            self._waiting_for_next = True
            self._next_btn.setEnabled(False)
            self._status_label.setText('Processing next scan, please wait…')
        return

    def _on_thumbnail_row_changed(self, row: int):
        if self._syncing_list or self._thumbnails.drop_in_progress:
            return
        if row < 0 or row >= len(self._pages) or row == self._current_index:
            return
        self._show_page(row, sync_list=False)
        return

    # ------------------------------------------------------------------
    # Page edits
    # ------------------------------------------------------------------

    def _current_page(self) -> PageInfo | None:
        if not self._pages:
            return None
        return self._pages[self._current_index]

    def _mark_current_page_edited(self):
        """Remember that the session changed and that the current page's thumbnail is out of date."""
        self._dirty = True
        self._stale_uids.add(self._uids[self._current_index])
        self._refresh_timer.start()
        return

    def _on_skip_changed(self, state: int):
        page = self._current_page()
        if page is None:
            return
        page.skip = (state == Qt.CheckState.Checked.value)
        self._relabel_thumbnails(self._current_index, self._current_index + 1)
        self._mark_current_page_edited()
        return

    def _on_chapter_edited(self, text: str):
        page = self._current_page()
        if page is None:
            return
        page.chapter_title = text.strip()
        self._relabel_thumbnails(self._current_index, self._current_index + 1)
        self._dirty = True
        return

    def _on_quad_changed(self, quad):
        page = self._current_page()
        if page is None:
            return
        page.quad = quad
        self._mark_current_page_edited()
        return

    def _on_page_size_mode_changed(self, _index: int):
        self._config.page_size_mode = self._page_size_combo.currentData()
        self._dirty = True
        return

    # ------------------------------------------------------------------
    # Cover boxes
    # ------------------------------------------------------------------

    def _on_cover_mode_toggled(self, checked: bool):
        self._quad_editor.set_mode(MODE_COVER if checked else MODE_QUAD)
        self._update_cover_controls()
        return

    def _on_cover_rect_toggled(self, checked: bool):
        self._quad_editor.set_cover_rect(checked)
        return

    def _on_cover_paper_toggled(self, checked: bool):
        self._quad_editor.set_cover_fill('paper' if checked else 'white')
        return

    def _on_covers_changed(self):
        if self._current_page() is None:
            return
        self._mark_current_page_edited()
        self._update_cover_controls()
        return

    def _on_cover_selection_changed(self):
        # Show the settings of the selected box in the checkboxes, without writing them back to it
        cover = self._quad_editor.selected_cover()
        if cover is not None:
            for check, value in ((self._cover_rect_check, cover.is_rect),
                                 (self._cover_paper_check, cover.fill == 'paper')):
                check.blockSignals(True)
                check.setChecked(value)
                check.blockSignals(False)
            # New boxes are drawn with the settings that the checkboxes now show
            self._quad_editor.set_cover_rect(cover.is_rect)
            self._quad_editor.set_cover_fill(cover.fill)
        self._update_cover_controls()
        return

    def _update_cover_controls(self):
        cover_mode = self._cover_mode_btn.isChecked()
        page = self._current_page()
        self._cover_mode_btn.setText('Done — back to page outline' if cover_mode else 'Draw cover boxes')
        self._cover_delete_btn.setEnabled(cover_mode and self._quad_editor.selected_cover() is not None)
        self._cover_clear_btn.setEnabled(page is not None and len(page.covers) > 0)
        if cover_mode:
            self._cover_hint_label.setText(
                'Drag on the page to draw a box; what is under it is hidden in the output. Click a box to select it, '
                'drag it to move it, drag its corners to reshape it. Delete removes the selected box.')
        else:
            count = len(page.covers) if page is not None else 0
            self._cover_hint_label.setText(f'{count} cover box(es) on this page.' if count else
                                           'Hide irrelevant content of a page under white boxes.')
        return

    # ------------------------------------------------------------------
    # Thumbnails
    # ------------------------------------------------------------------

    @staticmethod
    def _make_thumbnail_item(uid: int) -> QListWidgetItem:
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, uid)
        item.setSizeHint(QSize(PANEL_WIDTH - 24, ROW_HEIGHT))
        # Rows can be dropped between other rows only; a drop onto a row would overwrite that row
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsDropEnabled)
        return item

    def _rebuild_thumbnail_rows(self):
        """Recreate all thumbnail rows from the page list (which is the source of truth)."""
        self._syncing_list = True
        self._thumbnails.clear()
        for uid in self._uids:
            self._thumbnails.addItem(self._make_thumbnail_item(uid))
        self._thumbnails.setCurrentRow(self._current_index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        self._syncing_list = False
        self._relabel_thumbnails()
        self._stale_uids.clear()
        self._thumbnail_queue = list(self._uids)
        self._thumbnail_timer.start()
        self._update_action_buttons()
        return

    def _relabel_thumbnails(self, start: int = 0, stop: int | None = None):
        """Update the text of thumbnail rows start..stop-1 (page number, chapter title, skip state)."""
        stop = len(self._pages) if stop is None else stop
        for row in range(start, stop):
            page = self._pages[row]
            lines = [str(row + 1)]
            if page.chapter_title:
                lines.append(page.chapter_title)
            if page.skip:
                lines.append('(skipped)')
            item = self._thumbnails.item(row)
            item.setText('\n'.join(lines))
            source = self._config.sources[page.source_index]
            item.setToolTip(f'{source.pdf_path.name} — scan {page.scan_index + 1}')
        return

    def _queue_stale_thumbnails(self):
        self._thumbnail_queue = [uid for uid in self._stale_uids if
                                 uid not in self._thumbnail_queue] + self._thumbnail_queue
        self._stale_uids.clear()
        self._thumbnail_timer.start()
        return

    def _render_queued_thumbnails(self):
        for _ in range(_THUMBNAILS_PER_TICK):
            if not self._thumbnail_queue:
                break
            uid = self._thumbnail_queue.pop(0)
            row = self._uids.index(uid)
            page = self._pages[row]
            key = (page.source_index, page.scan_index)
            if key not in self._scan_previews:
                self._scan_previews[key] = make_scan_preview(page.oriented_scan)
            preview, preview_scale = self._scan_previews[key]
            pixmap = make_thumbnail(page, preview, preview_scale, device_pixel_ratio=max(self.devicePixelRatioF(), 1.0))
            self._thumbnails.item(row).setIcon(make_thumbnail_icon(pixmap))
        if not self._thumbnail_queue:
            self._thumbnail_timer.stop()
        return

    # ------------------------------------------------------------------
    # Page reorder
    # ------------------------------------------------------------------

    def _selected_rows(self) -> list:
        """Rows selected in the thumbnail list, ascending; the current page if nothing is selected."""
        rows = sorted(self._thumbnails.row(item) for item in self._thumbnails.selectedItems())
        if not rows and self._pages:
            rows = [self._current_index]
        return rows

    def _on_move_up(self):
        rows = self._selected_rows()
        if not rows or rows[0] == 0:
            return
        order = list(self._uids)
        for row in rows:
            order[row - 1], order[row] = order[row], order[row - 1]
        self._apply_page_order(order, selected_uids=[self._uids[row] for row in rows])
        return

    def _on_move_down(self):
        rows = self._selected_rows()
        if not rows or rows[-1] >= len(self._pages) - 1:
            return
        order = list(self._uids)
        for row in reversed(rows):
            order[row + 1], order[row] = order[row], order[row + 1]
        self._apply_page_order(order, selected_uids=[self._uids[row] for row in rows])
        return

    def _apply_page_order(self, order: list, selected_uids: list | None = None):
        """Reorder pages and thumbnail rows to the given list of uids, keeping the current page shown."""
        if order == self._uids:
            return
        current_uid = self._uids[self._current_index]
        self._syncing_list = True
        items = {}
        while self._thumbnails.count():
            item = self._thumbnails.takeItem(0)
            items[item.data(Qt.ItemDataRole.UserRole)] = item
        for uid in order:
            self._thumbnails.addItem(items[uid])
        self._set_page_order(order, current_uid)
        for uid in selected_uids or [current_uid]:
            self._thumbnails.item(self._uids.index(uid)).setSelected(True)
        self._syncing_list = False
        self._thumbnails.scrollToItem(self._thumbnails.item(self._current_index),
                                      QAbstractItemView.ScrollHint.EnsureVisible)
        self._update_action_buttons()
        return

    def _on_thumbnails_reordered(self):
        """The user dragged thumbnail rows to a new position: make the page list follow the row order."""
        order = [self._thumbnails.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self._thumbnails.count())]
        if sorted(order) != sorted(self._uids):
            # Should never happen; restore the rows from the page list rather than lose or duplicate a page
            self._rebuild_thumbnail_rows()
            return
        if order == self._uids:
            return
        # The row that the list highlights stays the current page; normally that is the page already shown
        current_row = self._thumbnails.currentRow()
        current_uid = order[current_row] if 0 <= current_row < len(order) else self._shown_uid
        self._syncing_list = True
        self._set_page_order(order, current_uid)
        self._syncing_list = False
        if current_uid != self._shown_uid:
            self._show_page(self._current_index, sync_list=False)
        self._update_action_buttons()
        return

    def _set_page_order(self, order: list, current_uid: int):
        """Adopt a new uid order that the thumbnail rows already have. Caller holds the _syncing_list guard."""
        self._uids = list(order)
        self._pages = [self._page_by_uid[uid] for uid in order]
        self._current_index = self._uids.index(current_uid)
        self._thumbnails.setCurrentRow(self._current_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        self._relabel_thumbnails()
        self._update_page_labels()
        self._dirty = True
        return

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------

    def _on_save_session(self):
        """Save the session file; asks for a location the first time."""
        if not self._all_done or not self._pages or self._saving:
            return
        if self._session_path is None:
            default_name = self._config.input_pdf_path.stem + _SESSION_SUFFIX
            default_path = (self._config.output_dir_path / default_name).as_posix()
            path, _ = QFileDialog.getSaveFileName(
                self, 'Save session', default_path, f'BookScan Session (*{_SESSION_SUFFIX})'
            )
            if not path:
                return
            if not path.endswith(_SESSION_SUFFIX):
                path = (path[:-len('.json')] if path.endswith('.json') else path) + _SESSION_SUFFIX
            session_path = Path(path)
        else:
            session_path = self._session_path
        if self._write_session(session_path, self._pages):
            self._status_label.setText(f'Session saved to {session_path.name}')
        return

    def _on_save_pdf(self):
        """Save the output PDF and, next to it, the session file."""
        if not self._all_done or not self._pages or self._saving:
            return

        # Group pages at chapter boundaries; offer reorder if >1 group
        groups = self._get_chapter_groups(self._pages)
        if len(groups) > 1:
            dialog = ChapterReorderDialog(groups, parent=self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                ordered_pages = [p for g in dialog.get_groups() for p in g]
                uid_of_page = {id(page): uid for uid, page in self._page_by_uid.items()}
                self._apply_page_order([uid_of_page[id(page)] for page in ordered_pages])

        if self._session_path is not None:
            # Default to the PDF that belongs to the session file: X.bookscan.json -> X.pdf
            name = self._session_path.name
            stem = name[:-len(_SESSION_SUFFIX)] if name.endswith(_SESSION_SUFFIX) else self._session_path.stem
            default_path = (self._session_path.parent / (stem + '.pdf')).as_posix()
        else:
            default_name = self._config.input_pdf_path.stem + '_processed.pdf'
            default_path = (self._config.output_dir_path / default_name).as_posix()
        path, _ = QFileDialog.getSaveFileName(
            self, 'Save output PDF', default_path, 'PDF Files (*.pdf)'
        )
        if not path:
            return
        output_path = Path(path)
        if not self._save_pdf(output_path, self._pages):
            return
        session_path = output_path.with_suffix(_SESSION_SUFFIX)
        session_saved = self._write_session(session_path, self._pages)
        self._status_label.setText(f'Saved {output_path.name}')
        QMessageBox.information(self, 'Saved', f'PDF saved to:\n{output_path.as_posix()}'
                                + (f'\n\nSession saved to:\n{session_path.as_posix()}' if session_saved else ''))
        return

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

    def _save_pdf(self, output_path: Path, pages: list) -> bool:
        """Render the non-skipped pages one at a time and write them to output_path. Returns True on success."""
        output_pages = [page for page in pages if not page.skip]
        if not output_pages:
            QMessageBox.warning(self, 'Nothing to save', 'Every page is marked as skipped.')
            return False
        toc = [[1, page.chapter_title, number] for number, page in enumerate(output_pages, start=1) if
               page.chapter_title]
        sizes_px = [rectified_size(page.quad) for page in output_pages]
        reference_indices = [i for i, page in enumerate(output_pages) if page.source_index == 0]
        page_sizes_pts = compute_page_sizes_pts(sizes_px, self._config.dpi, self._config.page_size_mode,
                                                reference_indices)
        rendered_pages = (render_page(page.oriented_scan, page.quad, page.covers) for page in output_pages)

        def show_progress(num_written: int):
            self._progress_bar.setValue(int(100 * num_written / len(output_pages)))
            self._status_label.setText(f'Saving page {num_written} of {len(output_pages)}…')
            QApplication.processEvents()
            return

        self._saving = True
        self.centralWidget().setEnabled(False)
        try:
            save_pages_as_pdf(
                rendered_pages, output_path,
                dpi=self._config.dpi,
                jpeg_quality=self._config.jpeg_quality,
                verbose=self._config.verbose,
                toc=toc or None,
                page_sizes_pts=page_sizes_pts,
                progress_callback=show_progress,
            )
            saved = True
        except Exception as e:
            saved = False
            self._status_label.setText('Save failed.')
            QMessageBox.critical(self, 'Save error', str(e))
        finally:
            self._saving = False
            self.centralWidget().setEnabled(True)
            self._progress_bar.setValue(100 if self._all_done else 0)
        return saved

    def _write_session(self, session_path: Path, pages: list) -> bool:
        """Write the session file and remember it as this window's session. Returns True on success."""
        try:
            save_session(pages, self._config, session_path)
        except Exception as e:
            QMessageBox.warning(self, 'Session save warning', f'Session metadata could not be written:\n{e}')
            return False
        self._session_path = session_path
        self._dirty = False
        return True

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _update_action_buttons(self):
        """Enable/disable navigation, reorder and save buttons for the current state."""
        has_pages = bool(self._pages)
        is_last = self._current_index >= len(self._pages) - 1
        self._prev_btn.setEnabled(has_pages and self._current_index > 0)
        # On the last page Next waits for the scan that is still being processed, if any
        self._next_btn.setEnabled(has_pages and not self._waiting_for_next and (not is_last or not self._all_done))
        can_save = has_pages and self._all_done
        self._save_session_btn.setEnabled(can_save)
        self._save_pdf_btn.setEnabled(can_save)
        self._update_move_buttons()
        return

    def _update_move_buttons(self):
        rows = self._selected_rows()
        self._move_up_btn.setEnabled(bool(rows) and rows[0] > 0)
        self._move_down_btn.setEnabled(bool(rows) and rows[-1] < len(self._pages) - 1)
        return

    def closeEvent(self, event):
        if self._saving:
            event.ignore()
            return
        if self._dirty and self._pages:
            if self._all_done:
                answer = QMessageBox.question(
                    self, 'Unsaved changes', 'Save the session before closing?',
                    QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Save,
                )
                if answer == QMessageBox.StandardButton.Save:
                    self._on_save_session()
                    if self._dirty:  # the save was cancelled or failed
                        event.ignore()
                        return
                elif answer == QMessageBox.StandardButton.Cancel:
                    event.ignore()
                    return
            else:
                answer = QMessageBox.question(
                    self, 'Still processing',
                    'Scans are still being processed and nothing has been saved.\nClose anyway?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
        self._thumbnail_timer.stop()
        self._refresh_timer.stop()
        self.closed.emit()
        super().closeEvent(event)
        return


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
