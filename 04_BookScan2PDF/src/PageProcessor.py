"""
Background QThread that loads and processes scanned PDF pages, emitting
results as each scan completes so the review UI can open immediately.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from DataStructures import ProcessingConfig, PageInfo
from Processing import load_pdf_pages_as_images, find_page_quads, split_spread_quad

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


class PageProcessor(QThread):
    """Processes scanned PDF pages in the background, one scan at a time.

    Emits scan_processed after each scan so the UI can display results
    without waiting for the whole PDF to be processed.
    """

    scan_processed = pyqtSignal(int, list)  # (scan_index, list[PageInfo])
    progress_updated = pyqtSignal(int, int)  # (current_scan, total_scans)
    all_done = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, config: ProcessingConfig):
        super().__init__()
        self._config = config

    def run(self):
        try:
            self._process()
        except Exception as e:
            self.error_occurred.emit(str(e))
        return

    def _process(self):
        config = self._config
        raw_scans = load_pdf_pages_as_images(config.input_pdf_path, dpi=config.dpi, verbose=config.verbose)
        total = len(raw_scans)
        kernel_multiplier = config.detection_sensitivity / 5.0

        for i, raw_scan in enumerate(raw_scans):
            self.progress_updated.emit(i, total)
            oriented = config.orientation.apply(raw_scan)
            quads = find_page_quads(oriented, verbose=config.verbose, kernel_multiplier=kernel_multiplier)
            page_quads = self._resolve_quads(oriented, quads, config.pages_per_scan)
            pages = self._build_page_infos(i, oriented, page_quads)
            self.scan_processed.emit(i, pages)

        self.progress_updated.emit(total, total)
        self.all_done.emit()
        return

    def _resolve_quads(self, oriented: np.ndarray, quads: list, pages_per_scan: int) -> list:
        """Return the list of quads to use for this scan based on detection results."""
        h, w = oriented.shape[:2]
        if pages_per_scan == 1:
            if len(quads) >= 1:
                return [quads[0]]
            full = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)
            return [full]

        # pages_per_scan == 2 — pass image_shape so split direction matches orientation
        if len(quads) == 0:
            full = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)
            return list(split_spread_quad(full, oriented.shape))
        if len(quads) == 1:
            return list(split_spread_quad(quads[0], oriented.shape))
        return quads[:2]

    def _build_page_infos(self, scan_index: int, oriented: np.ndarray, page_quads: list) -> list:
        pages = []
        for side, quad in enumerate(page_quads):
            sibling = page_quads[1 - side] if len(page_quads) == 2 else None
            pages.append(PageInfo(
                scan_index=scan_index,
                page_within_scan=side,
                oriented_scan=oriented,
                quad=quad.copy(),
                sibling_quad=sibling.copy() if sibling is not None else None,
            ))
        return pages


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
