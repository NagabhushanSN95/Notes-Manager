"""
Core image-processing utilities for the DocumentsScan pipeline.

Handles PDF loading, page-quad detection, perspective rectification,
and file saving. Shared across all GUI modules.
"""

import argparse
import datetime
import time
import traceback
from pathlib import Path

import cv2
import fitz  # PyMuPDF
import numpy as np

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


def load_pdf_pages_as_images(pdf_path: Path, dpi: int, verbose: bool = False) -> list:
    """Render every page of a PDF at the given DPI and return a list of BGR numpy arrays."""
    doc = fitz.open(pdf_path.as_posix())
    matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
    images = []
    for page_num in range(len(doc)):
        if verbose:
            print(f'  Loading page {page_num + 1}/{len(doc)}...')
        pixmap = doc[page_num].get_pixmap(matrix=matrix)
        img = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, pixmap.n)
        img_bgr = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR if pixmap.n == 4 else cv2.COLOR_RGB2BGR)
        images.append(img_bgr)
    doc.close()
    return images


def order_points(pts: np.ndarray) -> np.ndarray:
    """Return 4 points ordered as: top-left, top-right, bottom-right, bottom-left."""
    rect = np.zeros((4, 2), dtype=np.float32)
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]
    rect[2] = pts[np.argmax(s)]
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]
    rect[3] = pts[np.argmax(diff)]
    return rect


def apply_perspective_transform(image: np.ndarray, pts: np.ndarray) -> np.ndarray:
    """Warp the region defined by pts into an upright rectangle."""
    rect = order_points(pts.astype(np.float32))
    tl, tr, br, bl = rect

    max_width = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    max_height = int(max(np.linalg.norm(br - tr), np.linalg.norm(bl - tl)))

    dst = np.array(
        [[0, 0], [max_width - 1, 0], [max_width - 1, max_height - 1], [0, max_height - 1]],
        dtype=np.float32,
    )
    M = cv2.getPerspectiveTransform(rect, dst)
    return cv2.warpPerspective(image, M, (max_width, max_height))


def find_page_quads(image: np.ndarray, verbose: bool = False,
                    kernel_multiplier: float = 1.0,
                    max_quads: int | None = None) -> list:
    """
    Detect quadrilateral document regions in a scan image.

    Tries two strategies automatically:
      1. Bright-documents-on-dark-background (e.g. scanner lid): standard
         Otsu threshold → close/open → find external contours.
      2. Dark-content-on-light-background (e.g. cards on white paper): inverted
         Otsu threshold → heavy dilation to fill each document → find external
         contours.  Strategy 2 is used when strategy 1 finds no valid quads
         (because the light background collapses to a single full-page blob).

    Returns a list of (4, 2) float32 arrays sorted left-to-right (portrait)
    or top-to-bottom (landscape).
    max_quads: stop after finding this many quads (None = no limit).
    kernel_multiplier: scales the strategy-1 morphological kernel.
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (7, 7), 0)
    image_area = image.shape[0] * image.shape[1]

    # ── Strategy 1: bright documents on dark background ────────────────
    _, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    k1 = max(10, int((image.shape[0] // 100) * kernel_multiplier))
    kernel1 = np.ones((k1, k1), np.uint8)
    cleaned = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel1)
    cleaned = cv2.morphologyEx(cleaned, cv2.MORPH_OPEN, kernel1)
    contours, _ = cv2.findContours(cleaned, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    quads = _extract_quads(contours, image_area, min_frac=0.05, max_quads=max_quads,
                           verbose=verbose)

    if quads:
        return _sort_quads(quads, image.shape)

    # ── Strategy 2: dark content on light background ───────────────────
    # Invert so document content (text, colour) becomes the foreground.
    # Dilate aggressively to fill within-document gaps, forming solid blobs.
    if verbose:
        print('  Strategy 1 found no quads — trying light-background strategy.')
    _, inv = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    k2 = max(10, min(image.shape[:2]) // 60)
    kernel2 = np.ones((k2, k2), np.uint8)
    dilated = cv2.morphologyEx(inv, cv2.MORPH_DILATE, kernel2, iterations=3)
    dilated = cv2.morphologyEx(dilated, cv2.MORPH_CLOSE, kernel2)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    quads = _extract_quads(contours, image_area, min_frac=0.01, max_quads=max_quads,
                           verbose=verbose)
    return _sort_quads(quads, image.shape)


def _extract_quads(contours, image_area: float, min_frac: float,
                   max_quads: int | None, verbose: bool) -> list:
    """Pull quad-shaped contours out of a contour list, skipping near-full-page blobs."""
    quads = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = cv2.contourArea(contour)
        if area < min_frac * image_area:
            break
        if area > 0.90 * image_area:  # skip full-page / background blob
            continue
        peri = cv2.arcLength(contour, True)
        approx = None
        for eps in [0.02, 0.03, 0.04, 0.05, 0.06]:
            approx = cv2.approxPolyDP(contour, eps * peri, True)
            if len(approx) == 4:
                break
        if verbose:
            n = len(approx) if approx is not None else 0
            print(f'    area={area:.0f} ({100 * area / image_area:.1f}%), vertices={n}')
        if approx is not None and len(approx) == 4:
            quads.append(approx.reshape(4, 2).astype(np.float32))
        if max_quads is not None and len(quads) == max_quads:
            break
    return quads


def _sort_quads(quads: list, shape: tuple) -> list:
    # Always sort top-to-bottom (by Y centroid) for natural reading order.
    quads.sort(key=lambda q: q[:, 1].mean())
    return quads


def save_pages_as_pdf(pages: list, output_path: Path, dpi: int, jpeg_quality: int = 85,
                      verbose: bool = False):
    """Encode each BGR page image and embed it into a properly-sized PDF page."""
    doc = fitz.open()
    pts_per_pixel = 72.0 / dpi
    for i, page_img in enumerate(pages):
        if verbose:
            print(f'  Adding page {i + 1}/{len(pages)} to output PDF...')
        h, w = page_img.shape[:2]
        page_w_pts = w * pts_per_pixel
        page_h_pts = h * pts_per_pixel
        pdf_page = doc.new_page(width=page_w_pts, height=page_h_pts)
        _, encoded = cv2.imencode('.jpg', page_img, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
        pdf_page.insert_image(fitz.Rect(0, 0, page_w_pts, page_h_pts), stream=encoded.tobytes())
    doc.save(output_path.as_posix())
    doc.close()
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
