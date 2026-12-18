"""
Shared dataclasses for the BookScan2PDF GUI pipeline.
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
class ProcessingConfig:
    input_pdf_path: Path
    output_dir_path: Path
    pages_per_scan: int  # 1 or 2
    dpi: int  # 100–600, default 300
    jpeg_quality: int  # 50–100, default 85
    detection_sensitivity: int  # 1–10, default 5
    orientation: OrientationOps
    verbose: bool = False

    def to_dict(self) -> dict:
        return {
            'input_pdf_path': self.input_pdf_path.as_posix(),
            'output_dir_path': self.output_dir_path.as_posix(),
            'pages_per_scan': self.pages_per_scan,
            'dpi': self.dpi,
            'jpeg_quality': self.jpeg_quality,
            'detection_sensitivity': self.detection_sensitivity,
            'orientation': self.orientation.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> 'ProcessingConfig':
        return cls(
            input_pdf_path=Path(d['input_pdf_path']),
            output_dir_path=Path(d['output_dir_path']),
            pages_per_scan=int(d['pages_per_scan']),
            dpi=int(d['dpi']),
            jpeg_quality=int(d['jpeg_quality']),
            detection_sensitivity=int(d['detection_sensitivity']),
            orientation=OrientationOps.from_dict(d['orientation']),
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

    def to_dict(self) -> dict:
        """Serialise to a JSON-safe dict (oriented_scan is NOT stored — rederived at load time)."""
        return {
            'scan_index': self.scan_index,
            'page_within_scan': self.page_within_scan,
            'quad': self.quad.tolist(),
            'sibling_quad': self.sibling_quad.tolist() if self.sibling_quad is not None else None,
            'skip': self.skip,
            'chapter_title': self.chapter_title,
        }


# ──────────────────────────────────────────────────────────────────────
# Session save / load helpers
# ──────────────────────────────────────────────────────────────────────

SESSION_VERSION = 1


def save_session(pages: list, config: ProcessingConfig, session_path: Path) -> None:
    """Serialise the current review session to a JSON file.

    oriented_scan arrays are omitted — they are rederived from the source PDF
    and orientation ops when the session is loaded again.
    """
    data = {
        'version': SESSION_VERSION,
        'created_at': datetime.datetime.now().isoformat(timespec='seconds'),
        'config': config.to_dict(),
        'pages': [p.to_dict() for p in pages],
    }
    session_path.write_text(json.dumps(data, indent=2))


def load_session(session_path: Path) -> tuple:
    """Load a session JSON and return (config, page_dicts).

    Caller must supply the loaded oriented scan images (from load_pdf_pages_as_images
    + orientation.apply) and call reconstruct_pages() to get full PageInfo objects.
    """
    data = json.loads(session_path.read_text())
    config = ProcessingConfig.from_dict(data['config'])
    return config, data['pages']


def reconstruct_pages(page_dicts: list, oriented_scans: list) -> list:
    """Build PageInfo objects from serialised page_dicts and pre-loaded oriented scans.

    oriented_scans[scan_index] must be the BGR numpy array for that scan.
    """
    pages = []
    for d in page_dicts:
        scan_idx = d['scan_index']
        oriented = oriented_scans[scan_idx]
        quad = np.array(d['quad'], dtype=np.float32)
        sib = np.array(d['sibling_quad'], dtype=np.float32) if d['sibling_quad'] is not None else None
        pages.append(PageInfo(
            scan_index=scan_idx,
            page_within_scan=d['page_within_scan'],
            oriented_scan=oriented,
            quad=quad,
            sibling_quad=sib,
            skip=d['skip'],
            chapter_title=d['chapter_title'],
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
