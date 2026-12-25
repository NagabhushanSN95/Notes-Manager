"""
Core image-processing utilities for the BookScan2PDF pipeline.

Handles PDF loading, page-quad detection, perspective rectification,
cover-box painting, page-size unification and PDF saving. These functions
are shared across the GUI modules.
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


# ──────────────────────────────────────────────────────────────────────
# PDF loading
# ──────────────────────────────────────────────────────────────────────

def _render_pdf_page(doc, page_num: int, dpi: int) -> np.ndarray:
    matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
    pixmap = doc[page_num].get_pixmap(matrix=matrix, colorspace=fitz.csRGB, alpha=False)
    img = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, pixmap.n)
    img_bgr = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
    return img_bgr


def iter_pdf_pages_as_images(pdf_path: Path, dpi: int, verbose: bool = False):
    """Render the pages of a PDF one at a time. Yields (page_num, num_pages, BGR numpy array)."""
    doc = fitz.open(pdf_path.as_posix())
    try:
        num_pages = len(doc)
        for page_num in range(num_pages):
            if verbose:
                print(f'  Loading page {page_num + 1}/{num_pages}...')
            yield page_num, num_pages, _render_pdf_page(doc, page_num, dpi)
    finally:
        doc.close()
    return


def load_pdf_pages_as_images(pdf_path: Path, dpi: int, verbose: bool = False) -> list:
    """Render every page of a PDF at the given DPI and return a list of BGR numpy arrays."""
    images = [image for _, _, image in iter_pdf_pages_as_images(pdf_path, dpi, verbose)]
    return images


def load_pdf_page_as_image(pdf_path: Path, page_num: int, dpi: int) -> np.ndarray:
    """Render a single page of a PDF at the given DPI and return it as a BGR numpy array."""
    doc = fitz.open(pdf_path.as_posix())
    try:
        image = _render_pdf_page(doc, page_num, dpi)
    finally:
        doc.close()
    return image


# ──────────────────────────────────────────────────────────────────────
# Quads and rectification
# ──────────────────────────────────────────────────────────────────────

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


def rectified_size(pts: np.ndarray) -> tuple:
    """Return (width, height) in pixels of the upright page that the quad pts is rectified to."""
    tl, tr, br, bl = order_points(pts.astype(np.float32))
    width = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    height = int(max(np.linalg.norm(br - tr), np.linalg.norm(bl - tl)))
    return max(width, 1), max(height, 1)


def full_image_quad(image_shape: tuple) -> np.ndarray:
    """Return the quad that covers the whole image."""
    h, w = image_shape[:2]
    return np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)


def apply_perspective_transform(image: np.ndarray, pts: np.ndarray) -> np.ndarray:
    """Warp the region defined by pts into an upright rectangle."""
    result = render_page(image, pts, covers=None)
    return result


def render_page(image: np.ndarray, quad: np.ndarray, covers: list | None = None, image_scale: float = 1.0,
                out_scale: float = 1.0) -> np.ndarray:
    """Rectify the page given by quad and paint its cover boxes on top.

    quad and the cover boxes are in full-resolution scan coordinates. image may be a downscaled copy of the scan
    (image_scale = its size / full size), and the result can be produced at out_scale times the full page size.
    Both are used to make thumbnails cheaply; the defaults give the full-resolution output page.
    """
    rect = order_points(quad.astype(np.float32))
    full_width, full_height = rectified_size(rect)
    out_width = max(int(round(full_width * out_scale)), 1)
    out_height = max(int(round(full_height * out_scale)), 1)

    dst = np.array(
        [[0, 0], [out_width - 1, 0], [out_width - 1, out_height - 1], [0, out_height - 1]],
        dtype=np.float32,
    )
    M = cv2.getPerspectiveTransform(rect * image_scale, dst)
    result = cv2.warpPerspective(image, M, (out_width, out_height))

    for cover in covers or []:
        scan_pts = (cover.points.astype(np.float32) * image_scale).reshape(-1, 1, 2)
        page_pts = cv2.perspectiveTransform(scan_pts, M).reshape(-1, 2)
        paint_cover(result, page_pts, cover.fill)
    return result


# ──────────────────────────────────────────────────────────────────────
# Cover boxes
# ──────────────────────────────────────────────────────────────────────

def paint_cover(image: np.ndarray, polygon: np.ndarray, fill: str = 'white') -> None:
    """Paint polygon ((N,2) pixel coords) over image in place.

    fill='white' paints pure white. fill='paper' paints a smooth gradient fitted to the paper colour found
    just outside the polygon, so the patch blends into tinted or unevenly lit paper.
    """
    h, w = image.shape[:2]
    pts = np.round(polygon).astype(np.int32)
    if fill != 'paper':
        cv2.fillPoly(image, [pts], (255, 255, 255))
        return

    ring_width = max(3, int(0.012 * max(h, w)))
    x0 = max(int(pts[:, 0].min()) - ring_width, 0)
    y0 = max(int(pts[:, 1].min()) - ring_width, 0)
    x1 = min(int(pts[:, 0].max()) + ring_width + 1, w)
    y1 = min(int(pts[:, 1].max()) + ring_width + 1, h)
    if x1 <= x0 or y1 <= y0:
        return  # polygon lies completely outside the page

    crop = image[y0:y1, x0:x1]
    inside = np.zeros(crop.shape[:2], dtype=np.uint8)
    cv2.fillPoly(inside, [pts - np.array([x0, y0], dtype=np.int32)], 255)
    kernel = np.ones((2 * ring_width + 1, 2 * ring_width + 1), np.uint8)
    ring = (cv2.dilate(inside, kernel) > 0) & (inside == 0)

    ring_y, ring_x = np.nonzero(ring)
    if ring_y.size < 30:
        crop[inside > 0] = (255, 255, 255)  # nothing around the box to sample (e.g. it covers the whole page)
        return
    ring_colors = crop[ring_y, ring_x].astype(np.float32)
    # Paper is brighter than ink: keep the brighter half of the surrounding pixels
    luminance = ring_colors.mean(axis=1)
    keep = luminance >= np.median(luminance)
    ring_y, ring_x, ring_colors = ring_y[keep], ring_x[keep], ring_colors[keep]

    # Least-squares plane per colour channel: colour = a*x + b*y + c
    design = np.stack([ring_x, ring_y, np.ones_like(ring_x)], axis=1).astype(np.float32)
    coefficients, _, _, _ = np.linalg.lstsq(design, ring_colors, rcond=None)
    in_y, in_x = np.nonzero(inside)
    fill_colors = np.stack([in_x, in_y, np.ones_like(in_x)], axis=1).astype(np.float32) @ coefficients
    # Never extrapolate beyond the colours actually seen around the box
    low, high = np.percentile(ring_colors, [5, 95], axis=0)
    fill_colors = np.clip(fill_colors, low, high)
    crop[in_y, in_x] = np.round(fill_colors).astype(np.uint8)
    return


# ──────────────────────────────────────────────────────────────────────
# Page detection
# ──────────────────────────────────────────────────────────────────────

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


# ──────────────────────────────────────────────────────────────────────
# PDF saving
# ──────────────────────────────────────────────────────────────────────

def compute_page_sizes_pts(sizes_px: list, dpi: int, mode: str = 'none', reference_indices: list | None = None) -> list:
    """Return the PDF page size (width_pts, height_pts) of every output page.

    sizes_px: (width, height) in pixels of every output page image.
    mode 'none': every page keeps its own size at the given DPI.
    mode 'width' / 'height': every page is scaled (aspect preserved) to a common width / height, which is the
    median over the pages listed in reference_indices (all pages if None or empty). Only the page rectangle
    changes; the image pixels are untouched.
    """
    pts_per_pixel = 72.0 / dpi
    natural = [(w * pts_per_pixel, h * pts_per_pixel) for w, h in sizes_px]
    if mode not in ('width', 'height') or not natural:
        return natural

    axis = 0 if mode == 'width' else 1
    reference = [natural[i] for i in (reference_indices or []) if 0 <= i < len(natural)] or natural
    target = float(np.median([size[axis] for size in reference]))
    sizes_pts = []
    for size in natural:
        factor = target / size[axis]
        sizes_pts.append((size[0] * factor, size[1] * factor))
    return sizes_pts


def save_pages_as_pdf(pages, output_path: Path, dpi: int, jpeg_quality: int = 85, verbose: bool = False,
                      toc: list | None = None, page_sizes_pts: list | None = None, progress_callback=None):
    """Encode each BGR page image and embed it into a properly-sized PDF page.

    pages: any iterable of BGR images (a generator keeps only one page in memory at a time).
    toc: optional fitz TOC list [[level, title, 1-based-page-num], ...] for chapter bookmarks.
    page_sizes_pts: optional (width_pts, height_pts) per page; by default each page is sized from its pixels and dpi.
    progress_callback: optional function called with the number of pages written so far.
    """
    doc = fitz.open()
    pts_per_pixel = 72.0 / dpi
    for i, page_img in enumerate(pages):
        if verbose:
            print(f'  Adding page {i + 1} to output PDF...')
        h, w = page_img.shape[:2]
        if page_sizes_pts is not None:
            page_w_pts, page_h_pts = page_sizes_pts[i]
        else:
            page_w_pts = w * pts_per_pixel
            page_h_pts = h * pts_per_pixel
        pdf_page = doc.new_page(width=page_w_pts, height=page_h_pts)
        _, encoded = cv2.imencode('.jpg', page_img, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
        pdf_page.insert_image(fitz.Rect(0, 0, page_w_pts, page_h_pts), stream=encoded.tobytes())
        if progress_callback is not None:
            progress_callback(i + 1)
    if toc:
        doc.set_toc(toc)
    output_path.parent.mkdir(parents=True, exist_ok=True)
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
