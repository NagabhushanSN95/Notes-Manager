"""
Thumbnail scroller for the BookScan2PDF review window.

ThumbnailList is a vertical list with one row per output page, showing a
small rendering of the final page (rectified, cover boxes applied). Rows can
be multi-selected and dragged to reorder the pages. The helper functions
render the thumbnails cheaply from downscaled copies of the scans.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import Qt, QSize, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap, QIcon
from PyQt6.QtWidgets import QListWidget, QListView, QAbstractItemView

from DataStructures import PageInfo
from Processing import render_page, rectified_size

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

THUMBNAIL_WIDTH = 90  # logical px: thumbnails are fitted into this box
THUMBNAIL_HEIGHT = 128
ROW_HEIGHT = THUMBNAIL_HEIGHT + 10
PANEL_WIDTH = 215
PREVIEW_MAX_SIDE = 640  # px: longer side of the downscaled scan copies that thumbnails are rendered from

# Border colour (BGR) of the thumbnails of each source. The first source has no border.
_SOURCE_COLORS_BGR = [None, (0, 140, 255), (160, 160, 0), (200, 60, 200), (60, 180, 60)]


class ThumbnailList(QListWidget):
    """Vertical page list with thumbnails, multi-selection and drag-and-drop reordering."""

    order_changed = pyqtSignal()  # the user dropped rows at a new position

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QListView.ViewMode.ListMode)
        self.setIconSize(QSize(THUMBNAIL_WIDTH, THUMBNAIL_HEIGHT))
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrap(True)
        self.setSpacing(1)
        self.setFixedWidth(PANEL_WIDTH)
        self.drop_in_progress = False  # True while Qt is moving the dropped rows

    def dropEvent(self, event):
        self.drop_in_progress = True
        try:
            super().dropEvent(event)
        finally:
            self.drop_in_progress = False
        self.order_changed.emit()
        return


def make_scan_preview(scan: np.ndarray, max_side: int = PREVIEW_MAX_SIDE) -> tuple:
    """Return (downscaled copy of scan, scale) with the longer side at most max_side pixels."""
    h, w = scan.shape[:2]
    scale = min(1.0, max_side / max(h, w))
    if scale >= 1.0:
        return scan, 1.0
    preview = cv2.resize(scan, (max(int(round(w * scale)), 1), max(int(round(h * scale)), 1)),
                         interpolation=cv2.INTER_AREA)
    return preview, scale


def source_color_bgr(source_index: int):
    """Return the thumbnail border colour (BGR) of a source, or None for the first source."""
    if source_index <= 0:
        return None
    return _SOURCE_COLORS_BGR[1 + (source_index - 1) % (len(_SOURCE_COLORS_BGR) - 1)]


def make_thumbnail(page: PageInfo, preview: np.ndarray, preview_scale: float,
                   device_pixel_ratio: float = 2.0) -> QPixmap:
    """Render the thumbnail of a page: the final page look, a source-coloured border, dimmed if skipped.

    preview is a downscaled copy of page.oriented_scan and preview_scale its size relative to the full scan.
    """
    full_width, full_height = rectified_size(page.quad)
    box_width = THUMBNAIL_WIDTH * device_pixel_ratio
    box_height = THUMBNAIL_HEIGHT * device_pixel_ratio
    out_scale = min(box_width / full_width, box_height / full_height)
    image = render_page(preview, page.quad, page.covers, image_scale=preview_scale, out_scale=out_scale)
    h, w = image.shape[:2]

    if page.skip:
        image = (image.astype(np.float32) * 0.3 + 205.0 * 0.7).astype(np.uint8)
        thickness = max(int(round(1.5 * device_pixel_ratio)), 1)
        cv2.line(image, (0, 0), (w - 1, h - 1), (60, 60, 220), thickness, cv2.LINE_AA)
        cv2.line(image, (0, h - 1), (w - 1, 0), (60, 60, 220), thickness, cv2.LINE_AA)

    color = source_color_bgr(page.source_index)
    border = max(int(round(2.5 * device_pixel_ratio)), 1)
    if color is not None:
        cv2.rectangle(image, (0, 0), (w - 1, h - 1), color, border * 2)  # half of the stroke falls outside
    else:
        cv2.rectangle(image, (0, 0), (w - 1, h - 1), (170, 170, 170), 1)

    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    qimage = QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()  # copy: rgb is freed on return
    pixmap = QPixmap.fromImage(qimage)
    pixmap.setDevicePixelRatio(device_pixel_ratio)
    return pixmap


def make_thumbnail_icon(pixmap: QPixmap) -> QIcon:
    """Wrap a thumbnail in a QIcon that looks the same whether or not its row is selected."""
    icon = QIcon()
    icon.addPixmap(pixmap, QIcon.Mode.Normal)
    icon.addPixmap(pixmap, QIcon.Mode.Selected)
    return icon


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
