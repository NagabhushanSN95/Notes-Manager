"""
Background QThreads for the BookScan2PDF GUI.

PageProcessor renders and processes the scans of one source PDF, emitting
results as each scan completes so the review UI can open immediately.
SessionLoader re-renders the scans of every source of a saved session and
rebuilds its pages.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from DataStructures import ProcessingConfig, PageInfo, reconstruct_pages
from Processing import iter_pdf_pages_as_images, find_page_quads, split_spread_quad, full_image_quad

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


class PageProcessor(QThread):
    """Processes the scans of one source PDF in the background, one scan at a time.

    Emits scan_processed after each scan so the UI can display results
    without waiting for the whole PDF to be processed.
    """

    scan_processed = pyqtSignal(int, list)  # (scan_index, list[PageInfo])
    progress_updated = pyqtSignal(int, int)  # (current_scan, total_scans)
    all_done = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, config: ProcessingConfig, source_index: int = 0):
        super().__init__()
        self._config = config
        self._source_index = source_index

    def config(self) -> ProcessingConfig:
        return self._config

    def run(self):
        try:
            self._process()
        except Exception as e:
            if self._config.verbose:
                traceback.print_exc()
            self.error_occurred.emit(str(e))
        return

    def _process(self):
        config = self._config
        source = config.sources[self._source_index]
        kernel_multiplier = source.detection_sensitivity / 5.0
        total = 0

        for i, total, raw_scan in iter_pdf_pages_as_images(source.pdf_path, dpi=config.dpi, verbose=config.verbose):
            if self.isInterruptionRequested():
                return
            self.progress_updated.emit(i, total)
            oriented = source.orientation.apply(raw_scan)
            if source.pre_cropped:
                quads = []  # the scan is already the page: no detection, the full image is used
            else:
                quads = find_page_quads(oriented, verbose=config.verbose, kernel_multiplier=kernel_multiplier)
            page_quads = self._resolve_quads(oriented, quads, source.pages_per_scan)
            pages = self._build_page_infos(i, oriented, page_quads)
            self.scan_processed.emit(i, pages)

        self.progress_updated.emit(total, total)
        self.all_done.emit()
        return

    def _resolve_quads(self, oriented: np.ndarray, quads: list, pages_per_scan: int) -> list:
        """Return the list of quads to use for this scan based on detection results."""
        if pages_per_scan == 1:
            if len(quads) >= 1:
                return [quads[0]]
            return [full_image_quad(oriented.shape)]

        # pages_per_scan == 2 — pass image_shape so split direction matches orientation
        if len(quads) == 0:
            return list(split_spread_quad(full_image_quad(oriented.shape), oriented.shape))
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
                source_index=self._source_index,
            ))
        return pages


class SessionLoader(QThread):
    """Re-renders the scans of every source of a saved session and rebuilds its PageInfo objects."""

    progress_updated = pyqtSignal(str)  # human-readable status text
    loaded = pyqtSignal(list)  # list[PageInfo], in saved order
    error_occurred = pyqtSignal(str)

    def __init__(self, config: ProcessingConfig, page_dicts: list):
        super().__init__()
        self._config = config
        self._page_dicts = page_dicts

    def config(self) -> ProcessingConfig:
        return self._config

    def run(self):
        try:
            self._load()
        except Exception as e:
            if self._config.verbose:
                traceback.print_exc()
            self.error_occurred.emit(str(e))
        return

    def _load(self):
        config = self._config
        oriented_scans_by_source = []
        for source_index, source in enumerate(config.sources):
            oriented_scans = []
            for i, total, raw_scan in iter_pdf_pages_as_images(source.pdf_path, dpi=config.dpi, verbose=config.verbose):
                if self.isInterruptionRequested():
                    return
                self.progress_updated.emit(f'Loading source {source_index + 1} of {len(config.sources)}: '
                                           f'scan {i + 1} of {total}…')
                oriented_scans.append(source.orientation.apply(raw_scan))
            oriented_scans_by_source.append(oriented_scans)
        pages = reconstruct_pages(self._page_dicts, oriented_scans_by_source)
        self.loaded.emit(pages)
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
