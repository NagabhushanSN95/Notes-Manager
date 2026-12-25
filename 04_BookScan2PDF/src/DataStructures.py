"""
Shared dataclasses for the BookScan2PDF GUI pipeline.

A session is made of one or more sources (scan PDFs). Each source carries its
own scan settings (pages per scan, orientation, detection), so that scans made
with different devices can be merged into a single book.
"""

import argparse
import datetime
import json
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent

PAGE_SIZE_MODES = ['none', 'width', 'height']  # how output page sizes are unified when saving the PDF
COVER_FILLS = ['white', 'paper']  # how a cover box is painted


@dataclass
class OrientationOps:
    """Ordered sequence of rotation/flip operations applied to each scan image.

    Each entry is one of: 'ccw90', 'cw90', 'flip_h', 'flip_v'.
    Operations are applied left-to-right.
    """
    ops: list = field(default_factory=list)

    def apply(self, image: np.ndarray) -> np.ndarray:
        result = image
        for op in self.ops:
            if op == 'ccw90':
                result = cv2.rotate(result, cv2.ROTATE_90_COUNTERCLOCKWISE)
            elif op == 'cw90':
                result = cv2.rotate(result, cv2.ROTATE_90_CLOCKWISE)
            elif op == 'flip_h':
                result = cv2.flip(result, 1)
            elif op == 'flip_v':
                result = cv2.flip(result, 0)
        return result

    def copy(self) -> 'OrientationOps':
        return OrientationOps(ops=list(self.ops))

    def to_dict(self) -> dict:
        return {'ops': list(self.ops)}

    @classmethod
    def from_dict(cls, d: dict) -> 'OrientationOps':
        return cls(ops=list(d.get('ops', [])))


@dataclass
class SourceConfig:
    """Scan settings of one source PDF."""
    pdf_path: Path
    pages_per_scan: int  # 1 or 2
    orientation: OrientationOps
    detection_sensitivity: int = 5  # 1–10, default 5
    pre_cropped: bool = False  # scans are already cropped to the page: skip detection, use the full image

    def copy(self) -> 'SourceConfig':
        return SourceConfig(self.pdf_path, self.pages_per_scan, self.orientation.copy(), self.detection_sensitivity,
                            self.pre_cropped)

    def to_dict(self) -> dict:
        return {
            'pdf_path': self.pdf_path.as_posix(),
            'pages_per_scan': self.pages_per_scan,
            'orientation': self.orientation.to_dict(),
            'detection_sensitivity': self.detection_sensitivity,
            'pre_cropped': self.pre_cropped,
        }

    @classmethod
    def from_dict(cls, d: dict) -> 'SourceConfig':
        return cls(
            pdf_path=Path(d['pdf_path']),
            pages_per_scan=int(d['pages_per_scan']),
            orientation=OrientationOps.from_dict(d['orientation']),
            detection_sensitivity=int(d.get('detection_sensitivity', 5)),
            pre_cropped=bool(d.get('pre_cropped', False)),
        )


@dataclass
class ProcessingConfig:
    """Session-level settings: the sources and how the output PDF is written."""
    sources: list  # list[SourceConfig]; PageInfo.source_index points into this list
    output_dir_path: Path
    dpi: int  # 100–600, default 300. All sources are rendered at this DPI.
    jpeg_quality: int  # 50–100, default 85
    page_size_mode: str = 'none'  # one of PAGE_SIZE_MODES
    verbose: bool = False

    @property
    def input_pdf_path(self) -> Path:
        """Path of the first source; used for default output names."""
        return self.sources[0].pdf_path

    def to_dict(self) -> dict:
        return {
            'output_dir_path': self.output_dir_path.as_posix(),
            'dpi': self.dpi,
            'jpeg_quality': self.jpeg_quality,
            'page_size_mode': self.page_size_mode,
            'sources': [s.to_dict() for s in self.sources],
        }

    @classmethod
    def from_dict(cls, d: dict) -> 'ProcessingConfig':
        if 'sources' in d:
            sources = [SourceConfig.from_dict(s) for s in d['sources']]
        else:
            # Version 1 sessions had exactly one source, stored flat in the config
            sources = [SourceConfig(
                pdf_path=Path(d['input_pdf_path']),
                pages_per_scan=int(d['pages_per_scan']),
                orientation=OrientationOps.from_dict(d['orientation']),
                detection_sensitivity=int(d.get('detection_sensitivity', 5)),
            )]
        page_size_mode = d.get('page_size_mode', 'none')
        if page_size_mode not in PAGE_SIZE_MODES:
            page_size_mode = 'none'
        return cls(
            sources=sources,
            output_dir_path=Path(d['output_dir_path']),
            dpi=int(d['dpi']),
            jpeg_quality=int(d['jpeg_quality']),
            page_size_mode=page_size_mode,
        )


@dataclass
class CoverBox:
    """A quadrilateral painted over part of a page to hide irrelevant content."""
    points: np.ndarray  # (4,2) float32 in oriented_scan pixel coords, so it stays on the content if the quad moves
    is_rect: bool = True  # True: kept as an axis-aligned rectangle while editing; False: free-form quadrilateral
    fill: str = 'white'  # one of COVER_FILLS

    def to_dict(self) -> dict:
        return {'points': self.points.tolist(), 'is_rect': self.is_rect, 'fill': self.fill}

    @classmethod
    def from_dict(cls, d: dict) -> 'CoverBox':
        fill = d.get('fill', 'white')
        return cls(
            points=np.array(d['points'], dtype=np.float32).reshape(4, 2),
            is_rect=bool(d.get('is_rect', True)),
            fill=fill if fill in COVER_FILLS else 'white',
        )


@dataclass
class PageInfo:
    """One extracted logical page (one quad from one scan)."""
    scan_index: int
    page_within_scan: int  # 0 = top/left, 1 = bottom/right
    oriented_scan: np.ndarray  # full scan after orientation ops (BGR)
    quad: np.ndarray  # (4,2) float32 in oriented_scan pixel coords — user-adjustable
    sibling_quad: np.ndarray  # other page's quad in same scan (for ghost overlay); may be None
    skip: bool = False
    chapter_title: str = ''
    source_index: int = 0  # index into ProcessingConfig.sources
    covers: list = field(default_factory=list)  # list[CoverBox]

    def to_dict(self) -> dict:
        """Serialise to a JSON-safe dict (oriented_scan is NOT stored — rederived at load time)."""
        return {
            'source_index': self.source_index,
            'scan_index': self.scan_index,
            'page_within_scan': self.page_within_scan,
            'quad': self.quad.tolist(),
            'sibling_quad': self.sibling_quad.tolist() if self.sibling_quad is not None else None,
            'skip': self.skip,
            'chapter_title': self.chapter_title,
            'covers': [c.to_dict() for c in self.covers],
        }


# ──────────────────────────────────────────────────────────────────────
# Session save / load helpers
# ──────────────────────────────────────────────────────────────────────

SESSION_VERSION = 2  # 2: multiple sources per session, cover boxes, page size mode


def save_session(pages: list, config: ProcessingConfig, session_path: Path) -> None:
    """Serialise the current review session to a JSON file.

    oriented_scan arrays are omitted — they are rederived from the source PDFs
    and orientation ops when the session is loaded again.
    """
    data = {
        'version': SESSION_VERSION,
        'created_at': datetime.datetime.now().isoformat(timespec='seconds'),
        'config': config.to_dict(),
        'pages': [p.to_dict() for p in pages],
    }
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text(json.dumps(data, indent=2))
    return


def load_session(session_path: Path) -> tuple:
    """Load a session JSON (version 1 or 2) and return (config, page_dicts).

    Caller must supply the loaded oriented scan images of every source and call
    reconstruct_pages() to get full PageInfo objects.
    """
    data = json.loads(session_path.read_text())
    version = int(data.get('version', 1))
    if version > SESSION_VERSION:
        raise ValueError(f'Session file version {version} is newer than this program supports ({SESSION_VERSION}).')
    config = ProcessingConfig.from_dict(data['config'])
    return config, data['pages']


def reconstruct_pages(page_dicts: list, oriented_scans_by_source: list) -> list:
    """Build PageInfo objects from serialised page_dicts and pre-loaded oriented scans.

    oriented_scans_by_source[source_index][scan_index] must be the BGR numpy array for that scan.
    """
    pages = []
    for d in page_dicts:
        source_idx = int(d.get('source_index', 0))
        scan_idx = d['scan_index']
        if source_idx >= len(oriented_scans_by_source):
            raise ValueError(f'Session refers to source {source_idx + 1}, but only '
                             f'{len(oriented_scans_by_source)} source(s) are listed.')
        scans = oriented_scans_by_source[source_idx]
        if scan_idx >= len(scans):
            raise ValueError(f'Session refers to scan {scan_idx + 1} of source {source_idx + 1}, '
                             f'but that PDF has only {len(scans)} page(s). Is it the right file?')
        quad = np.array(d['quad'], dtype=np.float32)
        sib = np.array(d['sibling_quad'], dtype=np.float32) if d['sibling_quad'] is not None else None
        pages.append(PageInfo(
            scan_index=scan_idx,
            page_within_scan=d['page_within_scan'],
            oriented_scan=scans[scan_idx],
            quad=quad,
            sibling_quad=sib,
            skip=d['skip'],
            chapter_title=d['chapter_title'],
            source_index=source_idx,
            covers=[CoverBox.from_dict(c) for c in d.get('covers', [])],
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
