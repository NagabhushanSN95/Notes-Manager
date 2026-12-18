"""
Shared dataclasses for the DocumentsScan GUI pipeline.
"""

import argparse
import datetime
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
    """Ordered sequence of rotation/flip operations applied to an image.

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


@dataclass
class ProcessingConfig:
    input_pdf_path: Path
    output_dir_path: Path
    dpi: int = 300
    jpeg_quality: int = 85


@dataclass
class InProgressDoc:
    """A multi-page document being accumulated across scan pages."""
    name: str
    pages: list = field(default_factory=list)  # list of BGR np.ndarray (rectified + rotated)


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
