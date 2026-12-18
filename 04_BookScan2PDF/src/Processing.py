"""
Core image-processing utilities for the BookScan2PDF pipeline.

Handles PDF loading, page-quad detection, perspective rectification,
and PDF saving. These functions are shared across the GUI modules.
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
    rect[0] = pts[np.argmin(s)]  # top-left:     smallest x+y
    rect[2] = pts[np.argmax(s)]  # bottom-right:  largest x+y
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]  # top-right:    smallest y-x
    rect[3] = pts[np.argmax(diff)]  # bottom-left:   largest y-x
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
    result = cv2.warpPerspective(image, M, (max_width, max_height))
    return result


def find_page_quads(image: np.ndarray, verbose: bool = False, kernel_multiplier: float = 1.0) -> list:
    """
    Detect up to 2 quadrilateral page regions in a book-spread scan.

    Returns a list of (4, 2) float32 arrays.
    Portrait images (H > W): sorted left-to-right by X centroid.
    Landscape images (W >= H): sorted top-to-bottom by Y centroid.
    kernel_multiplier scales the morphological cleanup kernel (1.0 = default).
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (7, 7), 0)
    _, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    kernel_size = max(10, int((image.shape[0] // 100) * kernel_multiplier))
    kernel = np.ones((kernel_size, kernel_size), np.uint8)
    thresh = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)
    thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)

    contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    image_area = image.shape[0] * image.shape[1]

    quads = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = cv2.contourArea(contour)
        if area < 0.05 * image_area:
            break
        peri = cv2.arcLength(contour, True)
        approx = None
        for eps in [0.02, 0.03, 0.04, 0.05, 0.06]:
            approx = cv2.approxPolyDP(contour, eps * peri, True)
            if len(approx) == 4:
                break
        if verbose:
            n_verts = len(approx) if approx is not None else 0
            print(f'    Contour area={area:.0f} ({100 * area / image_area:.1f}%), vertices={n_verts}')
        if approx is not None and len(approx) == 4:
            quads.append(approx.reshape(4, 2).astype(np.float32))
        if len(quads) == 2:
            break

    h, w = image.shape[:2]
    if h > w:
        quads.sort(key=lambda q: q[:, 0].mean())
    else:
        quads.sort(key=lambda q: q[:, 1].mean())
    return quads


def split_spread_quad(quad: np.ndarray, image_shape: tuple | None = None) -> tuple:
    """Split a full two-page spread quad at the spine.

    Portrait images (h > w): split vertically → (left_quad, right_quad).
    Landscape images / default: split horizontally → (top_quad, bottom_quad).
    Pass image_shape=(h, w, ...) to enable auto-detection.
    """
    tl, tr, br, bl = order_points(quad)
    if image_shape is not None and image_shape[0] > image_shape[1]:
        tc = (tl + tr) / 2.0
        bc = (bl + br) / 2.0
        return (np.array([tl, tc, bc, bl], dtype=np.float32),
                np.array([tc, tr, br, bc], dtype=np.float32))
    else:
        ml = (tl + bl) / 2.0
        mr = (tr + br) / 2.0
        return (np.array([tl, tr, mr, ml], dtype=np.float32),
                np.array([ml, mr, br, bl], dtype=np.float32))


def save_pages_as_pdf(pages: list, output_path: Path, dpi: int, jpeg_quality: int = 85,
                      verbose: bool = False, toc: list | None = None):
    """Encode each BGR page image and embed it into a properly-sized PDF page.

    toc: optional fitz TOC list [[level, title, 1-based-page-num], ...] for chapter bookmarks.
    """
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
    if toc:
        doc.set_toc(toc)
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
