#!/usr/bin/env python3
"""Make PDFs with dark-theme screenshots cheap and readable to print.

Only images embedded in the PDF are recoloured. Real PDF text, page layout,
image position and image resolution stay the same.

This is the print_friendly.py engine. PDF reading and writing use pypdf,
which is pure Python and also runs in the browser (Pyodide), so files never
have to leave the user's device.

Command line:
    pip install pypdf opencv-python-headless numpy pillow
    python print_friendly.py input.pdf output.pdf
    python print_friendly.py input.pdf output.pdf --ink-saver 0.3   # black -> grey
    python print_friendly.py screenshot.png output.png              # images too

From Python (native or Pyodide):
    from print_friendly import convert_pdf_bytes
    new_pdf, report = convert_pdf_bytes(old_pdf)
"""
import base64
import binascii
import io
import os
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np

MAX_PAGES = 100          # refuse longer documents (keeps the browser responsive)

# ---- Settings -------------------------------------------------------------
DARK_LEVEL = 80          # a pixel darker than this (0-255) counts as dark
MIN_DARK_FRACTION = 0.25 # images with less dark area than this are left alone
MIN_SIDE = 100           # ignore icons and tiny images (pixels)
MAX_PIXELS = 40_000_000  # refuse larger images, protects memory
SCREEN_LEVEL = 225       # a pixel brighter than this can be an app screen
MIN_SCREEN = 0.30        # an app screen fills at least this much of the image
OUTLINE = (130, 130, 130)

_HAS_C_A85 = hasattr(binascii, "a2b_ascii85")
_A85_WS = b" \t\n\r\x0c\x0b\x00"


class ConversionError(Exception):
    """The PDF cannot be converted. The message is safe to show to users."""


# ---- Colour helpers -------------------------------------------------------
def _curve(white_point, gamma):
    """Lookup table: push near-white to white and darken faint text."""
    x = np.arange(256) / 255.0
    return (np.clip(x / white_point, 0, 1) ** gamma * 255).round().astype(np.uint8)


FLAT_CURVE = _curve(0.865, 1.5)    # code, logs, tables: background goes white
PHONE_CURVE = _curve(0.945, 1.25)  # around a phone: panels stay light grey
_FLAT_GRAY_LUT = FLAT_CURVE[255 - np.arange(256, dtype=np.uint8)]
_PHONE_GRAY_LUT = PHONE_CURVE[255 - np.arange(256, dtype=np.uint8)]


def _flip_channels(r, g, b, darkest, brightest, curve, inplace=False):
    """Swap light and dark on split uint8 channels while keeping exact hue.

    For every pixel with m = min(r,g,b) and M = max(r,g,b):
      255 - (M + m) + c == (255 - M) + (c - m)
    Because m <= c <= M, neither (c - m) nor (255 - M) + (c - m) can
    underflow or overflow uint8, so OpenCV's saturating uint8 ops are exact.
    """
    inv_m = cv2.bitwise_not(brightest)
    if inplace:
        r2, g2, b2 = r, g, b
        cv2.subtract(r2, darkest, dst=r2)
        cv2.subtract(g2, darkest, dst=g2)
        cv2.subtract(b2, darkest, dst=b2)
    else:
        r2 = cv2.subtract(r, darkest)
        g2 = cv2.subtract(g, darkest)
        b2 = cv2.subtract(b, darkest)
    cv2.add(r2, inv_m, dst=r2)
    cv2.add(g2, inv_m, dst=g2)
    cv2.add(b2, inv_m, dst=b2)
    cv2.LUT(r2, curve, dst=r2)
    cv2.LUT(g2, curve, dst=g2)
    cv2.LUT(b2, curve, dst=b2)
    return cv2.merge((r2, g2, b2))


def _flip_lightness(rgb, curve):
    """Swap light and dark but keep the hue, so blue stays blue."""
    r, g, b = cv2.split(rgb)
    brightest = cv2.max(cv2.max(r, g), b)
    darkest = cv2.min(cv2.min(r, g), b)
    return _flip_channels(r, g, b, darkest, brightest, curve, inplace=True)


# ---- Finding the app screen -----------------------------------------------
def _largest_cc_stats(mask_u8):
    """Return (labels, idx, area, left, top, w, h) for largest 4-CC, or None."""
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask_u8, connectivity=4)
    if count < 2:
        return None
    idx = 1 + int(stats[1:, cv2.CC_STAT_AREA].argmax())
    return (
        labels,
        idx,
        int(stats[idx, cv2.CC_STAT_AREA]),
        int(stats[idx, cv2.CC_STAT_LEFT]),
        int(stats[idx, cv2.CC_STAT_TOP]),
        int(stats[idx, cv2.CC_STAT_WIDTH]),
        int(stats[idx, cv2.CC_STAT_HEIGHT]),
    )


MARGIN_GROW = 160       # light surround: grows from near-white into soft shadows
MIN_MARGIN = 0.03       # a light surround covers at least this much of the image
MAX_HOLE = 0.01         # smaller shapes inside it (text, icons) are kept as well


def _light_margin(darkest, need_edge=True):
    """Mask (0/1) of light areas that touch the image edge, or None.

    A screenshot of a dark card on a light web page has a light surround.
    Flipping it would turn the paper margin black, so it is kept as it is.
    Seeds are near-white edge pixels; they grow into lighter grey shadows.
    """
    h, w = darkest.shape
    edge = np.concatenate((darkest[0], darkest[-1], darkest[:, 0], darkest[:, -1]))
    if need_edge and not (edge > SCREEN_LEVEL).any():
        return None
    grow = cv2.compare(darkest, MARGIN_GROW, cv2.CMP_GT)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(grow, connectivity=4)
    if count < 2:
        return None
    if need_edge:
        border = np.unique(np.concatenate((labels[0], labels[-1], labels[:, 0], labels[:, -1])))
    else:
        border = np.arange(count)
    seeds = np.bincount(labels[darkest > SCREEN_LEVEL], minlength=count)
    area = stats[:, cv2.CC_STAT_AREA]
    min_area = MIN_MARGIN * h * w
    keep = [int(i) for i in border
            if i and area[i] >= min_area and seeds[i] >= 0.5 * area[i]]
    if not keep:
        return None
    lut = np.zeros(count, np.uint8)
    lut[keep] = 1
    mask = lut[labels]
    # Text and icons drawn on the light page are holes in the mask: keep them too.
    count, labels, stats, _ = cv2.connectedComponentsWithStats(1 - mask, connectivity=8)
    small = stats[:, cv2.CC_STAT_AREA] < MAX_HOLE * h * w
    small[0] = False
    if small.any():
        mask[small[labels]] = 1
    return mask


def _is_surround(cc, w, h):
    """True if a light component touches all four edges.

    That is a light page around dark content, not a phone's app screen.
    """
    _, _, _, left, top, cw, ch = cc
    return left == 0 and top == 0 and left + cw == w and top + ch == h


BADGE_SAT = 60          # colour fills at least this saturated (max - min) ...
BADGE_LEVEL = 110       # ... and at least this bright are buttons or badges
BADGE_TINT = 0.3        # they print as a light tint of their colour
BADGE_MIN_AREA = 0.001  # smallest button, as a share of the image


def _tint_badges(rgb, out, brightest, darkest):
    """Print coloured buttons and badges as a light tint, with dark text.

    Flipping keeps hue and swaps lightness, so a mid-blue button with white
    text would become dark blue with black text. A solid colour area that
    has text or an icon inside it is tinted light instead. Thin coloured
    text and lines, and solid shapes with nothing inside, still flip.
    """
    h, w = darkest.shape
    sat = cv2.subtract(brightest, darkest)
    colour = cv2.bitwise_and(cv2.compare(sat, BADGE_SAT, cv2.CMP_GE),
                             cv2.compare(brightest, BADGE_LEVEL, cv2.CMP_GE))
    if cv2.countNonZero(colour) < 0.002 * h * w:
        return
    k = max(5, round(min(h, w) * 0.005)) | 1
    solid = cv2.morphologyEx(colour, cv2.MORPH_OPEN,
                             cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(solid, connectivity=8)
    if count < 2:
        return
    for i in range(1, count):
        left, top, cw, ch, area = stats[i]
        if area < max(4 * k * k, BADGE_MIN_AREA * h * w):
            continue  # coloured letters and small marks
        part = (labels[top:top + ch, left:left + cw] == i).astype(np.uint8)
        contours, _ = cv2.findContours(part, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        filled = np.zeros_like(part)
        cv2.drawContours(filled, contours, -1, 1, cv2.FILLED)
        inside = cv2.subtract(filled, part).view(bool)
        if inside.sum() < 0.02 * area:
            continue  # nothing drawn on it: a plain shape, which flips as usual
        roi = rgb[top:top + ch, left:left + cw].astype(np.float32)
        back = np.median(roi[part.view(bool)], axis=0)
        # the text colour: the inside pixel furthest from the background
        dist = np.linalg.norm(roi - back, axis=2)
        ink = roi[inside][dist[inside].argmax()]
        span = float(np.linalg.norm(ink - back))
        if span < 60:
            continue
        paper = 255 - (255 - back) * BADGE_TINT
        # light text (white on blue) prints dark; dark text stays as it is
        text = (255 - ink.max() - ink.min() + ink) * 0.2 if ink.mean() > back.mean() else ink
        t = np.clip(dist / span, 0, 1)[..., None]
        blend = (paper * (1 - t) + text * t + 0.5).astype(np.uint8)
        cv2.copyTo(blend, filled, out[top:top + ch, left:left + cw])


ENCLOSED_DARK = 0.10    # a light "screen" with this much dark inside is a web page


def _encloses_dark(keep, level, size):
    """True if a light area has a large dark area inside it.

    Then it is a light web page showing a dark slide, not a phone's app
    screen, and the dark slide inside is what needs flipping.
    """
    dark = cv2.compare(level, DARK_LEVEL, cv2.CMP_LT)
    return cv2.countNonZero(cv2.bitwise_and(dark, keep)) >= ENCLOSED_DARK * size


def _fill_cc(labels, idx, left, top, cw, ch):
    """Return a uint8 (0/1) mask of the hole-filled component using its ROI."""
    roi_region = np.empty((ch, cw), np.uint8)
    np.equal(labels[top:top + ch, left:left + cw], idx, out=roi_region.view(bool))
    contours, _ = cv2.findContours(roi_region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    filled = np.zeros(labels.shape, np.uint8)
    cv2.drawContours(filled[top:top + ch, left:left + cw], contours, -1, 1, -1)
    return filled


def _largest_region(mask):
    """Largest connected region with holes filled: (mask, share of image)."""
    cc = _largest_cc_stats(mask.astype(np.uint8, copy=False))
    if cc is None:
        return np.zeros(mask.shape, bool), 0.0
    labels, idx, area, left, top, cw, ch = cc
    filled = _fill_cc(labels, idx, left, top, cw, ch)
    return filled.astype(bool), area / mask.size


def _draw_outline(image, mask):
    contours, _ = cv2.findContours(
        mask.astype(np.uint8, copy=False), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cv2.drawContours(image, contours, -1, OUTLINE, max(1, round(image.shape[1] / 360)))


def _draw_outline_roi(image, mask_u8, x0, y0, x1, y1, color=OUTLINE):
    contours, _ = cv2.findContours(
        mask_u8[y0:y1 + 1, x0:x1 + 1],
        cv2.RETR_EXTERNAL,
        cv2.CHAIN_APPROX_NONE,
        offset=(x0, y0),
    )
    cv2.drawContours(image, contours, -1, color, max(1, round(image.shape[1] / 360)))


def _median_from_hist(hist, lo, hi):
    """Exact int(np.median(arr[(arr >= lo) & (arr <= hi)])) from 256-bin hist."""
    counts = hist[lo:hi + 1]
    total = int(counts.sum())
    if total == 0:
        return None
    k1 = (total - 1) // 2
    k2 = total // 2
    acc = 0
    v1 = v2 = None
    for i, c in enumerate(counts):
        if c:
            acc += int(c)
            if v1 is None and acc > k1:
                v1 = lo + i
            if acc > k2:
                v2 = lo + i
                break
    return (v1 + v2) // 2


def recolour(rgb):
    """Recolour one RGB uint8 image. Returns (image, kind).

    kind: skipped-light  already light, unchanged
          light-screen   phone with a light app screen, which is protected
          dimmed-screen  app screen dimmed behind a light dialog
          flat           everything else: code, logs, tables
    """
    h, w = rgb.shape[:2]
    size = h * w
    r, g, b = cv2.split(rgb)
    brightest = cv2.max(cv2.max(r, g), b)
    darkest = cv2.min(cv2.min(r, g), b)

    if cv2.countNonZero(cv2.compare(brightest, DARK_LEVEL, cv2.CMP_LT)) / size < MIN_DARK_FRACTION:
        return rgb, "skipped-light"

    bright_mask = cv2.compare(darkest, SCREEN_LEVEL, cv2.CMP_GT)
    bright_total = cv2.countNonZero(bright_mask)
    bright_cc = None

    if bright_total / size >= MIN_SCREEN:
        bright_cc = _largest_cc_stats(bright_mask)
        if (bright_cc is not None and bright_cc[2] / size >= MIN_SCREEN
                and not _is_surround(bright_cc, w, h)):
            labels, idx, _, left, top, cw, ch = bright_cc
            keep = _fill_cc(labels, idx, left, top, cw, ch)
            if _encloses_dark(keep, brightest, size):
                out = _flip_channels(r, g, b, darkest, brightest, FLAT_CURVE, inplace=True)
                _tint_badges(rgb, out, brightest, darkest)
                page = _light_margin(darkest, need_edge=False)
                if page is not None:
                    cv2.copyTo(rgb, page, out)
                return out, "flat"
            out = _flip_channels(r, g, b, darkest, brightest, PHONE_CURVE, inplace=True)
            # Also protect the full rectangle of the screen. Without this, grey
            # shadows of pop-up menus are flipped and turn black.
            right = left + cw - 1
            inset = max(1, round(w * 0.017))
            rows = np.flatnonzero(keep[:, min(left + inset, right)])
            y0, y1 = top, top + ch - 1
            if rows.size:
                r0, r1 = int(rows[0]), int(rows[-1])
                keep[r0:r1 + 1, left:right + 1] = 1
                if r0 < y0:
                    y0 = r0
                if r1 > y1:
                    y1 = r1
            cv2.copyTo(rgb, keep, out)
            _draw_outline_roi(out, keep, left, y0, right, y1)
            return out, "light-screen"

    hist = cv2.calcHist([darkest], [0], None, [256], [0, 256]).ravel().astype(np.int64)
    grey = _median_from_hist(hist, 81, 129)
    if grey is not None:
        lo, hi = max(0, grey - 45), min(255, grey + 6)
        if int(hist[lo:hi + 1].sum()) / size >= MIN_SCREEN:
            scrim_u8 = cv2.inRange(darkest, lo, hi)
            scrim_cc = _largest_cc_stats(scrim_u8)
            if scrim_cc is not None and scrim_cc[2] / size >= MIN_SCREEN:
                if bright_total > 0 and bright_cc is None:
                    bright_cc = _largest_cc_stats(bright_mask)
                if bright_cc is not None:
                    bright_filled = _fill_cc(
                        bright_cc[0], bright_cc[1],
                        bright_cc[3], bright_cc[4], bright_cc[5], bright_cc[6],
                    )
                    union_u8 = cv2.bitwise_or(scrim_u8, bright_filled)
                else:
                    bright_filled = None
                    union_u8 = scrim_u8
                screen_cc = _largest_cc_stats(union_u8)
                s_left, s_top, s_w, s_h = screen_cc[3], screen_cc[4], screen_cc[5], screen_cc[6]
                screen_filled = _fill_cc(screen_cc[0], screen_cc[1], s_left, s_top, s_w, s_h)
                out = _flip_channels(r, g, b, darkest, brightest, PHONE_CURVE, inplace=True)
                lighten = np.interp(
                    np.arange(256), [0, grey, 255], [150, 225, 255]).astype(np.uint8)
                cv2.copyTo(cv2.LUT(rgb, lighten), screen_filled, out)
                if bright_filled is not None:
                    cv2.copyTo(rgb, cv2.bitwise_and(bright_filled, screen_filled), out)
                _draw_outline_roi(
                    out, screen_filled, s_left, s_top, s_left + s_w - 1, s_top + s_h - 1)
                return out, "dimmed-screen"

    margin = _light_margin(darkest)
    out = _flip_channels(r, g, b, darkest, brightest, FLAT_CURVE, inplace=True)
    _tint_badges(rgb, out, brightest, darkest)
    if margin is not None:
        cv2.copyTo(rgb, margin, out)
    return out, "flat"


def _recolour_gray(gray):
    """Exact 1-channel equivalent of recolour() for /DeviceGray images."""
    h, w = gray.shape
    size = h * w
    if cv2.countNonZero(cv2.compare(gray, DARK_LEVEL, cv2.CMP_LT)) / size < MIN_DARK_FRACTION:
        return gray, "skipped-light"

    bright_mask = cv2.compare(gray, SCREEN_LEVEL, cv2.CMP_GT)
    bright_total = cv2.countNonZero(bright_mask)
    bright_cc = None

    if bright_total / size >= MIN_SCREEN:
        bright_cc = _largest_cc_stats(bright_mask)
        if (bright_cc is not None and bright_cc[2] / size >= MIN_SCREEN
                and not _is_surround(bright_cc, w, h)):
            labels, idx, _, left, top, cw, ch = bright_cc
            keep = _fill_cc(labels, idx, left, top, cw, ch)
            if _encloses_dark(keep, gray, size):
                out = cv2.LUT(gray, _FLAT_GRAY_LUT)
                page = _light_margin(gray, need_edge=False)
                if page is not None:
                    cv2.copyTo(gray, page, out)
                return out, "flat"
            out = cv2.LUT(gray, _PHONE_GRAY_LUT)
            right = left + cw - 1
            inset = max(1, round(w * 0.017))
            rows = np.flatnonzero(keep[:, min(left + inset, right)])
            y0, y1 = top, top + ch - 1
            if rows.size:
                r0, r1 = int(rows[0]), int(rows[-1])
                keep[r0:r1 + 1, left:right + 1] = 1
                if r0 < y0:
                    y0 = r0
                if r1 > y1:
                    y1 = r1
            cv2.copyTo(gray, keep, out)
            _draw_outline_roi(out, keep, left, y0, right, y1, OUTLINE[0])
            return out, "light-screen"

    hist = cv2.calcHist([gray], [0], None, [256], [0, 256]).ravel().astype(np.int64)
    grey = _median_from_hist(hist, 81, 129)
    if grey is not None:
        lo, hi = max(0, grey - 45), min(255, grey + 6)
        if int(hist[lo:hi + 1].sum()) / size >= MIN_SCREEN:
            scrim_u8 = cv2.inRange(gray, lo, hi)
            scrim_cc = _largest_cc_stats(scrim_u8)
            if scrim_cc is not None and scrim_cc[2] / size >= MIN_SCREEN:
                if bright_total > 0 and bright_cc is None:
                    bright_cc = _largest_cc_stats(bright_mask)
                if bright_cc is not None:
                    bright_filled = _fill_cc(
                        bright_cc[0], bright_cc[1],
                        bright_cc[3], bright_cc[4], bright_cc[5], bright_cc[6],
                    )
                    union_u8 = cv2.bitwise_or(scrim_u8, bright_filled)
                else:
                    bright_filled = None
                    union_u8 = scrim_u8
                screen_cc = _largest_cc_stats(union_u8)
                s_left, s_top, s_w, s_h = screen_cc[3], screen_cc[4], screen_cc[5], screen_cc[6]
                screen_filled = _fill_cc(screen_cc[0], screen_cc[1], s_left, s_top, s_w, s_h)
                out = cv2.LUT(gray, _PHONE_GRAY_LUT)
                lighten = np.interp(
                    np.arange(256), [0, grey, 255], [150, 225, 255]).astype(np.uint8)
                cv2.copyTo(cv2.LUT(gray, lighten), screen_filled, out)
                if bright_filled is not None:
                    cv2.copyTo(gray, cv2.bitwise_and(bright_filled, screen_filled), out)
                _draw_outline_roi(
                    out, screen_filled, s_left, s_top,
                    s_left + s_w - 1, s_top + s_h - 1, OUTLINE[0],
                )
                return out, "dimmed-screen"

    out = cv2.LUT(gray, _FLAT_GRAY_LUT)
    margin = _light_margin(gray)
    if margin is not None:
        cv2.copyTo(gray, margin, out)
    return out, "flat"


# ---- Fast stream codec helpers --------------------------------------------
def _fast_a85decode(data):
    """Fast Adobe ASCII85 decode (uses C binascii on 3.15+, numpy on 3.14/WASM)."""
    if _HAS_C_A85:
        if not isinstance(data, bytes):
            data = bytes(data)
        data = data.strip(_A85_WS)
        if len(data) > 2 and data.endswith(b">"):
            data = data[:-1].rstrip(_A85_WS) + data[-1:]
        try:
            return base64.a85decode(data, adobe=True, ignorechars=_A85_WS)
        except ValueError as err:
            if err.args and err.args[0] == "Ascii85 encoded byte sequences must end with b'~>'":
                return base64.a85decode(data, adobe=False, ignorechars=_A85_WS)
            raise

    arr = np.frombuffer(data, dtype=np.uint8)
    arr = arr[arr > 32]
    if arr.size >= 2 and arr[-2] == 126 and arr[-1] == 62:  # b"~>"
        arr = arr[:-2]
    if arr.size >= 2 and arr[0] == 60 and arr[1] == 126:    # b"<~"
        arr = arr[2:]
    if arr.size == 0:
        return b""
    z_mask = arr == 122  # b'z'
    if z_mask.any():
        reps = np.where(z_mask, 5, 1)
        arr = np.repeat(arr, reps)
        arr[arr == 122] = 33
    # Validate ASCII85 alphabet ('!'.. 'u', i.e. 33..117)
    if arr.min() < 33 or arr.max() > 117:
        raise ValueError("Invalid ASCII85 character")
    n = arr.size
    rem = n % 5
    if rem:
        if rem == 1:
            raise ValueError("Invalid ASCII85 length")
        pad = 5 - rem
        padded = np.empty(n + pad, dtype=np.uint8)
        padded[:n] = arr
        padded[n:] = 117  # 'u'
        arr = padded
    else:
        pad = 0
    d = arr.reshape(-1, 5).astype(np.uint32) - 33
    if (d[:, 0] >= 82).any():
        d64 = arr.reshape(-1, 5).astype(np.uint64) - 33
        vals64 = (((d64[:, 0] * 85 + d64[:, 1]) * 85 + d64[:, 2]) * 85 + d64[:, 3]) * 85 + d64[:, 4]
        if (vals64 > 0xFFFFFFFF).any():
            raise ValueError("ASCII85 overflow")
        out = vals64.astype(">u4").tobytes()
    else:
        vals = (((d[:, 0] * 85 + d[:, 1]) * 85 + d[:, 2]) * 85 + d[:, 3]) * 85 + d[:, 4]
        out = vals.astype(">u4").tobytes()
    return out[:-pad] if pad else out


def _flate_decompress(raw):
    try:
        return zlib.decompress(raw)
    except zlib.error:
        d = zlib.decompressobj()
        return d.decompress(raw) + d.flush()


def _unpredict_png(raw, width, height, channels):
    """Vectorized PNG Up / None un-predictor; returns None for other filters."""
    row_bytes = width * channels
    stride = row_bytes + 1
    expected = height * stride
    if len(raw) < expected:
        return None
    arr = np.frombuffer(raw, dtype=np.uint8, count=expected).reshape(height, stride)
    f = arr[:, 0]
    if f[0] in (0, 2) and (height == 1 or bool((f[1:] == 2).all())):
        return np.cumsum(arr[:, 1:], axis=0, dtype=np.uint8)
    if bool((f == 0).all()):
        return arr[:, 1:].copy()
    return None


def _encode_png_up_flate(arr, width, channels):
    """Encode a 2D (gray) or 3D (RGB) uint8 image with PNG Up + zlib Z_RLE."""
    height = arr.shape[0]
    row_bytes = width * channels
    flat = np.ascontiguousarray(arr).reshape(height, row_bytes)
    rows = np.empty((height, row_bytes + 1), np.uint8)
    rows[:, 0] = 2                      # PNG "Up" predictor, compresses well
    rows[0, 1:] = flat[0]
    if height > 1:
        np.subtract(flat[1:], flat[:-1], out=rows[1:, 1:])
    co = zlib.compressobj(1, zlib.DEFLATED, 15, 8, zlib.Z_RLE)
    return co.compress(rows) + co.flush()


# ---- PDF handling ---------------------------------------------------------
def _find_images(resources, seen):
    """Yield every image once, including those nested in form XObjects."""
    from pypdf.generic import StreamObject
    if resources is None:
        return
    resources = resources.get_object()
    xobjects = resources.get("/XObject")
    if xobjects is None:
        return
    for _, ref in xobjects.get_object().items():
        obj = ref.get_object()
        if not isinstance(obj, StreamObject):
            continue
        key = getattr(ref, "idnum", None)
        key = (key, getattr(ref, "generation", 0)) if key is not None else id(obj)
        if key in seen:
            continue
        seen.add(key)
        subtype = obj.get("/Subtype")
        if subtype == "/Image":
            yield obj
        elif subtype == "/Form":
            yield from _find_images(obj.get("/Resources"), seen)


def _apply_encoded_image(obj, compressed, width, channels):
    """Write pre-compressed PNG-Up FlateDecode bytes into a PDF image object."""
    from pypdf.generic import DictionaryObject, NameObject, NumberObject
    obj._data = compressed
    if hasattr(obj, "decoded_self"):
        obj.decoded_self = None
    obj[NameObject("/Filter")] = NameObject("/FlateDecode")
    obj[NameObject("/DecodeParms")] = DictionaryObject({
        NameObject("/Predictor"): NumberObject(15),
        NameObject("/Colors"): NumberObject(channels),
        NameObject("/BitsPerComponent"): NumberObject(8),
        NameObject("/Columns"): NumberObject(width),
    })
    obj[NameObject("/ColorSpace")] = NameObject("/DeviceGray" if channels == 1 else "/DeviceRGB")
    obj[NameObject("/BitsPerComponent")] = NumberObject(8)
    for key in ("/Decode", "/Length"):
        if key in obj:
            del obj[key]


def _write_image(obj, rgb):
    """Store RGB (or Gray) pixels losslessly in an existing PDF image object."""
    if rgb.ndim == 2:
        width, channels = rgb.shape[1], 1
    else:
        width, channels = rgb.shape[1], 3
    compressed = _encode_png_up_flate(rgb, width, channels)
    _apply_encoded_image(obj, compressed, width, channels)


def _extract_fast_spec(obj, width, height):
    """Return (raw_bytes, spec_dict) if obj can be decoded without pypdf's slow PNG roundtrip."""
    if "/Decode" in obj:
        return None
    bpc = obj.get("/BitsPerComponent", 8)
    if hasattr(bpc, "get_object"):
        bpc = bpc.get_object()
    if int(bpc) != 8:
        return None

    cs = obj.get("/ColorSpace")
    if cs is not None:
        cs = cs.get_object()
    if isinstance(cs, list) and len(cs) == 1:
        cs = cs[0].get_object()
    if cs == "/DeviceRGB":
        channels = 3
    elif cs == "/DeviceGray":
        channels = 1
    else:
        return None

    raw_filters = obj.get("/Filter")
    if raw_filters is not None:
        raw_filters = raw_filters.get_object()
    if raw_filters is None:
        filters = []
    elif isinstance(raw_filters, list):
        filters = [str(f.get_object() if hasattr(f, "get_object") else f) for f in raw_filters]
    else:
        filters = [str(raw_filters)]

    # Normalize standard filter abbreviations
    norm = []
    for f in filters:
        if f in ("/FlateDecode", "/Fl"):
            norm.append("FlateDecode")
        elif f in ("/ASCII85Decode", "/A85"):
            norm.append("ASCII85Decode")
        elif f in ("/DCTDecode", "/DCT"):
            norm.append("DCTDecode")
        else:
            return None

    if norm not in ([], ["FlateDecode"], ["ASCII85Decode", "FlateDecode"], ["DCTDecode"]):
        return None

    predictor = 1
    if "FlateDecode" in norm:
        dp = obj.get("/DecodeParms")
        if dp is not None:
            dp = dp.get_object()
            if isinstance(dp, list):
                idx = norm.index("FlateDecode")
                dp = dp[idx].get_object() if idx < len(dp) and dp[idx] is not None else None
            if isinstance(dp, dict):
                pred = dp.get("/Predictor", 1)
                if hasattr(pred, "get_object"):
                    pred = pred.get_object()
                predictor = int(pred)
                if predictor != 1 and not (10 <= predictor <= 15):
                    return None
                if predictor != 1:
                    dp_cols = dp.get("/Columns", width)
                    dp_colors = dp.get("/Colors", channels)
                    dp_bpc = dp.get("/BitsPerComponent", 8)
                    if hasattr(dp_cols, "get_object"):
                        dp_cols = dp_cols.get_object()
                    if hasattr(dp_colors, "get_object"):
                        dp_colors = dp_colors.get_object()
                    if hasattr(dp_bpc, "get_object"):
                        dp_bpc = dp_bpc.get_object()
                    if int(dp_cols) != width or int(dp_colors) != channels or int(dp_bpc) != 8:
                        return None

    raw_bytes = obj._data
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        return None

    return raw_bytes, {
        "width": width,
        "height": height,
        "channels": channels,
        "filters": norm,
        "predictor": predictor,
    }


def _decode_from_spec(raw_bytes, spec):
    """Decode raw PDF image stream bytes according to spec. Returns ndarray or None for fallback."""
    width = spec["width"]
    height = spec["height"]
    channels = spec["channels"]
    filters = spec["filters"]
    predictor = spec["predictor"]

    if filters == ["DCTDecode"]:
        from PIL import Image
        im = Image.open(io.BytesIO(raw_bytes))
        mode = "L" if channels == 1 else "RGB"
        arr = np.array(im.convert(mode))
        expected_shape = (height, width) if channels == 1 else (height, width, 3)
        if arr.shape != expected_shape:
            return None
        return arr

    buf = raw_bytes
    if "ASCII85Decode" in filters:
        buf = _fast_a85decode(buf)
    if "FlateDecode" in filters:
        buf = _flate_decompress(buf)

    if predictor != 1:
        pixels = _unpredict_png(buf, width, height, channels)
        if pixels is None:
            return None
        return pixels.reshape(height, width) if channels == 1 else pixels.reshape(height, width, 3)

    expected = height * width * channels
    n = len(buf)
    if n == expected + 1 and buf[-1] == 0x0A:
        buf = memoryview(buf)[:-1]
    elif n != expected:
        return None
    arr = np.frombuffer(buf, dtype=np.uint8)
    return arr.reshape(height, width) if channels == 1 else arr.reshape(height, width, 3)


def _open(data):
    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import DependencyError, FileNotDecryptedError
    head = bytes(data[:1024])
    if not head.lstrip(b"\x00\t\n\r ").startswith(b"%PDF-") and b"%PDF-" not in head:
        raise ConversionError("This file is not a PDF.")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except (DependencyError, NotImplementedError):
                ok = 0
            if not ok:
                raise ConversionError(
                    "This PDF is password protected. Remove the password first.")
        pages = len(reader.pages)
    except ConversionError:
        raise
    except (FileNotDecryptedError, DependencyError):
        raise ConversionError("This PDF is password protected. Remove the password first.")
    except Exception:
        raise ConversionError("This file is not a readable PDF.")
    if pages == 0:
        raise ConversionError("This PDF has no pages.")
    if pages > MAX_PAGES:
        raise ConversionError(f"This PDF has {pages} pages. The limit is {MAX_PAGES}.")
    try:
        return PdfWriter(clone_from=reader)
    except Exception:
        raise ConversionError("This file is not a readable PDF.")


# ---- Ink saver: black becomes grey ----------------------------------------
COLOUR_OPS = {b"g": 1, b"G": 1, b"rg": 3, b"RG": 3, b"k": 4, b"K": 4}
SPACE_OPS = {b"g": "/DeviceGray", b"G": "/DeviceGray", b"rg": "/DeviceRGB",
             b"RG": "/DeviceRGB", b"k": "/DeviceCMYK", b"K": "/DeviceCMYK"}


def _ink_lut(level):
    return np.round(level * 255 + np.arange(256) * (1 - level)).astype(np.uint8)


def _lighten_values(values, components, level):
    if components == 4:                       # CMYK: less of every ink
        return [v * (1 - level) for v in values]
    return [level + v * (1 - level) for v in values]   # gray or RGB


def _space_components(name, resources):
    """Number of colour components for a colour space name, or None."""
    if name in ("/DeviceGray", "/CalGray"):
        return 1
    if name in ("/DeviceRGB", "/CalRGB"):
        return 3
    if name == "/DeviceCMYK":
        return 4
    try:
        space = resources["/ColorSpace"][name].get_object()
    except Exception:
        return None
    if isinstance(space, list) and space:
        family = space[0]
        if family == "/ICCBased":
            n = int(space[1].get_object().get("/N", 0))
            return n if n in (1, 3, 4) else None
        return _space_components(family, {}) if family in (
            "/CalGray", "/CalRGB", "/DeviceGray", "/DeviceRGB", "/DeviceCMYK") else None
    return _space_components(space, {}) if isinstance(space, str) else None


def _lighten_operations(operations, resources, level):
    """Rewrite colour operators in a parsed content stream. Returns changes."""
    from pypdf.generic import FloatObject
    fill, stroke, stack, changed = "/DeviceGray", "/DeviceGray", [], 0

    def numbers(operands):
        try:
            return [float(o) for o in operands]
        except (TypeError, ValueError):
            return None

    for index, (operands, op) in enumerate(operations):
        if op == b"q":
            stack.append((fill, stroke))
        elif op == b"Q" and stack:
            fill, stroke = stack.pop()
        elif op in (b"cs", b"CS") and operands:
            if op == b"cs":
                fill = str(operands[0])
            else:
                stroke = str(operands[0])
        elif op in COLOUR_OPS:
            if op.islower():
                fill = SPACE_OPS[op]
            else:
                stroke = SPACE_OPS[op]
            values = numbers(operands)
            if values is not None and len(values) == COLOUR_OPS[op]:
                values = _lighten_values(values, COLOUR_OPS[op], level)
                operations[index] = ([FloatObject(round(v, 4)) for v in values], op)
                changed += 1
        elif op in (b"sc", b"scn", b"SC", b"SCN"):
            values = numbers(operands)       # a trailing pattern name gives None
            space = fill if op.islower() else stroke
            n = _space_components(space, resources or {})
            if values is not None and n and len(values) == n:
                values = _lighten_values(values, n, level)
                operations[index] = ([FloatObject(round(v, 4)) for v in values], op)
                changed += 1
    return changed


def _lighten_page(pdf, page, level, seen):
    """Lighten the vector colours of a page and of the forms it uses."""
    from pypdf.generic import ContentStream, FloatObject
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else {}
    contents = page.get_contents()
    if contents is not None:
        stream = ContentStream(contents, pdf)
        _lighten_operations(stream.operations, resources, level)
        # Text drawn without any colour set uses the default black.
        stream.operations[0:0] = [([FloatObject(level)], b"g"), ([FloatObject(level)], b"G")]
        page.replace_contents(stream)
    _lighten_forms(pdf, resources, level, seen)


def _lighten_forms(pdf, resources, level, seen):
    from pypdf.generic import ContentStream, NameObject, StreamObject
    xobjects = resources.get("/XObject") if resources else None
    if xobjects is None:
        return
    for _, ref in xobjects.get_object().items():
        obj = ref.get_object()
        key = getattr(ref, "idnum", id(obj))
        if key in seen or not isinstance(obj, StreamObject) or obj.get("/Subtype") != "/Form":
            continue
        seen.add(key)
        form_resources = obj.get("/Resources")
        form_resources = form_resources.get_object() if form_resources is not None else resources
        try:
            stream = ContentStream(obj, pdf)
            if _lighten_operations(stream.operations, form_resources, level):
                obj._data = zlib.compress(stream.get_data(), 1)
                if hasattr(obj, "decoded_self"):
                    obj.decoded_self = None
                obj[NameObject("/Filter")] = NameObject("/FlateDecode")
                if "/DecodeParms" in obj:
                    del obj["/DecodeParms"]
        except Exception:      # leave an unusual form as it is
            pass
        _lighten_forms(pdf, form_resources, level, seen)


def _darkness(arr):
    """Mean darkness 0..1, a rough measure of the ink an image needs."""
    m = cv2.mean(arr)
    if arr.ndim == 2:
        return float(1.0 - m[0] / 255.0)
    return float(1.0 - (m[0] + m[1] + m[2]) / (3.0 * 255.0))


# ---- Split / parallel image job pipeline (used natively & by browser pool) -
def process_image_task(raw_bytes, meta, ink_saver=0.0, flip=True):
    """Decode, recolour, and re-encode one extracted PDF image stream.

    Runs without pypdf so browser worker pool helpers need only numpy + cv2.
    Returns a dict with status, report fields, and optional compressed bytes.
    """
    level = float(ink_saver or 0)
    lut = _ink_lut(level) if level else None
    try:
        arr = _decode_from_spec(raw_bytes, meta)
    except Exception:
        return {"index": meta["index"], "fallback": True}
    if arr is None:
        return {"index": meta["index"], "fallback": True}

    small = meta["small"]
    channels = meta["channels"]
    if small:
        result, kind = arr, "skipped-small"
    elif flip:
        result, kind = _recolour_gray(arr) if channels == 1 else recolour(arr)
    else:
        result, kind = arr, "skipped-flip-off"

    if lut is not None:
        result = cv2.LUT(result, lut)

    ink_before = round(_darkness(arr), 4)
    ink_after = round(_darkness(result), 4)
    changed = (lut is not None) or not kind.startswith("skipped")
    out_bytes = _encode_png_up_flate(result, meta["width"], channels) if changed else None
    return {
        "index": meta["index"],
        "fallback": False,
        "kind": kind,
        "ink_before": ink_before,
        "ink_after": ink_after,
        "changed": changed,
        "channels": channels,
        "data": out_bytes,
    }


def _process_obj_fallback(obj, entry, lut, flip, small):
    """Handle images that could not use the fast direct stream decoder."""
    try:
        rgb = _decode(obj)
    except Exception:
        entry["kind"] = "skipped-unsupported"
        return
    if small:
        result, entry["kind"] = rgb, "skipped-small"
    elif flip:
        result, entry["kind"] = recolour(rgb)
    else:
        result, entry["kind"] = rgb, "skipped-flip-off"
    if lut is not None:
        result = cv2.LUT(result, lut)
    entry["ink_before"] = round(_darkness(rgb), 4)
    entry["ink_after"] = round(_darkness(result), 4)
    if lut is not None or not entry["kind"].startswith("skipped"):
        _write_image(obj, result)


def extract_pdf_job(data, ink_saver=0.0, flip=True):
    """Open a PDF and extract independent per-image tasks for parallel execution.

    Returns (job_state, tasks) where each task is (raw_bytes, meta_dict).
    """
    level = float(ink_saver or 0)
    if not 0 <= level <= 0.6:
        raise ConversionError("Ink saver must be between 0 and 0.6.")
    pdf = _open(data)
    report, seen = [], set()
    count = len(pdf.pages)
    lut = _ink_lut(level) if level else None
    tasks = []
    task_objs = []
    fallbacks = []

    for number, page in enumerate(pdf.pages, 1):
        for obj in _find_images(page.get("/Resources"), seen):
            width, height = int(obj.get("/Width", 0)), int(obj.get("/Height", 0))
            entry = {"page": number, "width": width, "height": height}
            entry_idx = len(report)
            report.append(entry)
            if obj.get("/ImageMask") or "/Mask" in obj:
                entry["kind"] = "skipped-mask"
                continue
            small = min(width, height) < MIN_SIDE
            if small and lut is None:
                entry["kind"] = "skipped-small"
                continue
            if width * height > MAX_PIXELS:
                raise ConversionError(f"An image on page {number} is too large.")

            spec = _extract_fast_spec(obj, width, height)
            if spec is None:
                fallbacks.append((obj, entry, small))
            else:
                raw_bytes, meta = spec
                task_idx = len(tasks)
                meta["index"] = task_idx
                meta["entry_index"] = entry_idx
                meta["page"] = number
                meta["small"] = small
                tasks.append((raw_bytes, meta))
                task_objs.append((obj, entry, small))

    job = {
        "pdf": pdf,
        "report": report,
        "page_count": count,
        "level": level,
        "lut": lut,
        "flip": flip,
        "task_objs": task_objs,
        "fallbacks": fallbacks,
    }
    return job, tasks


def assemble_pdf_job(job, results):
    """Apply processed image results to the open PDF job and serialize PDF bytes."""
    pdf = job["pdf"]
    report = job["report"]
    level = job["level"]
    lut = job["lut"]
    flip = job["flip"]
    task_objs = job["task_objs"]

    for res in results:
        obj, entry, small = task_objs[res["index"]]
        if res.get("fallback"):
            _process_obj_fallback(obj, entry, lut, flip, small)
            continue
        entry["kind"] = res["kind"]
        entry["ink_before"] = res["ink_before"]
        entry["ink_after"] = res["ink_after"]
        if res["changed"]:
            _apply_encoded_image(obj, res["data"], entry["width"], res["channels"])

    for obj, entry, small in job["fallbacks"]:
        _process_obj_fallback(obj, entry, lut, flip, small)

    if lut is not None:
        form_seen = set()
        for page in pdf.pages:
            try:
                _lighten_page(pdf, page, level, form_seen)
            except Exception:  # keep the page's text as it is if parsing fails
                pass

    out = io.BytesIO()
    pdf.write(out)
    return out.getvalue(), report


def convert_pdf_bytes(data, progress=None, ink_saver=0.0, flip=True):
    """Convert a PDF given as bytes. Returns (pdf_bytes, report).

    report is a list of {"page", "width", "height", "kind"}; images that were
    decoded also carry "ink_before" and "ink_after" (mean darkness 0..1).
    progress, if given, is called as progress(page_number, page_count).
    ink_saver: grey level (0 to 0.6) that replaces black everywhere; 0 is off.
    flip: recolour dark screenshots (the main feature). Off leaves them dark.
    """
    job, tasks = extract_pdf_job(data, ink_saver=ink_saver, flip=flip)
    count = job["page_count"]
    level = job["level"]

    # Track per-page task counts so progress(1..count, count) fires monotonically.
    remaining_per_page = [0] * (count + 1)
    for _, meta in tasks:
        remaining_per_page[meta["page"]] += 1
    next_page = 1

    def _emit_ready_pages():
        nonlocal next_page
        while next_page <= count and remaining_per_page[next_page] == 0:
            if progress:
                progress(next_page, count)
            next_page += 1

    results = []
    if len(tasks) >= 2 and sys.platform != "emscripten":
        max_workers = min(len(tasks), os.cpu_count() or 4, 8)
        prev_cv_threads = cv2.getNumThreads()
        cv2.setNumThreads(1)
        try:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [
                    (meta["page"], pool.submit(process_image_task, raw, meta, level, flip))
                    for raw, meta in tasks
                ]
                _emit_ready_pages()
                for page_num, fut in futures:
                    results.append(fut.result())
                    remaining_per_page[page_num] -= 1
                    _emit_ready_pages()
        finally:
            cv2.setNumThreads(prev_cv_threads)
    else:
        _emit_ready_pages()
        for raw, meta in tasks:
            results.append(process_image_task(raw, meta, level, flip))
            remaining_per_page[meta["page"]] -= 1
            _emit_ready_pages()

    return assemble_pdf_job(job, results)


IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")


def convert_image_bytes(data, ink_saver=0.0, flip=True):
    """Convert a screenshot file (PNG, JPEG, WebP, ...). Returns (png_bytes, report).

    The result is always a lossless PNG of the same size. Transparency is kept.
    """
    from PIL import Image, ImageOps
    level = float(ink_saver or 0)
    if not 0 <= level <= 0.6:
        raise ConversionError("Ink saver must be between 0 and 0.6.")
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        image = Image.open(io.BytesIO(data))
        if image.format not in IMAGE_FORMATS:
            raise ConversionError("This image type is not supported. Use PNG, JPEG or WebP.")
        if image.width * image.height > MAX_PIXELS:
            raise ConversionError("This image is too large.")
        image = ImageOps.exif_transpose(image)
        image.load()
    except ConversionError:
        raise
    except Image.DecompressionBombError:
        raise ConversionError("This image is too large.")
    except Exception:
        raise ConversionError("This file is not a readable image.")
    alpha = None
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        image = image.convert("RGBA")
        alpha = image.getchannel("A")
    rgb = np.array(image.convert("RGB"))
    entry = {"page": 1, "width": rgb.shape[1], "height": rgb.shape[0]}
    if flip and min(rgb.shape[:2]) >= MIN_SIDE:
        result, entry["kind"] = recolour(rgb)
    else:
        result, entry["kind"] = rgb, "skipped-small" if flip else "skipped-flip-off"
    if level:
        result = cv2.LUT(result, _ink_lut(level))
    entry["ink_before"] = round(_darkness(rgb), 4)
    entry["ink_after"] = round(_darkness(result), 4)
    out_image = Image.fromarray(np.ascontiguousarray(result), "RGB")
    if alpha is not None:
        out_image.putalpha(alpha)
    out = io.BytesIO()
    out_image.save(out, "PNG", optimize=False, compress_level=1)
    return out.getvalue(), [entry]


def convert_bytes(data, progress=None, ink_saver=0.0, flip=True):
    """Convert a PDF or an image, chosen by the file's first bytes.

    Returns (bytes, report, kind) where kind is "pdf" or "png".
    """
    head = bytes(data[:1024])
    if b"%PDF-" in head:
        out, report = convert_pdf_bytes(data, progress, ink_saver, flip)
        return out, report, "pdf"
    if not head:
        raise ConversionError("This file is empty.")
    out, report = convert_image_bytes(data, ink_saver, flip)
    return out, report, "png"


def _decode(obj):
    """Decode an image to RGB uint8, ignoring any soft mask (like pikepdf)."""
    from pypdf.generic import NameObject
    from pypdf.generic._image_xobject import _xobj_to_image
    width, height = int(obj["/Width"]), int(obj["/Height"])
    spec = _extract_fast_spec(obj, width, height)
    if spec is not None:
        try:
            arr = _decode_from_spec(spec[0], spec[1])
            if arr is not None:
                if arr.ndim == 2:
                    return cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
                return arr
        except Exception:
            pass
    smask = obj.get("/SMask")
    if smask is not None:
        del obj["/SMask"]
    try:
        _, _, image = _xobj_to_image(obj)
    finally:
        if smask is not None:
            obj[NameObject("/SMask")] = smask
    rgb = np.array(image.convert("RGB"))
    if rgb.shape[:2] != (height, width):
        raise ValueError("decoded size does not match")
    return rgb


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("input")
    parser.add_argument("output")
    parser.add_argument("--ink-saver", type=float, default=0.0, metavar="GREY",
                        help="replace black with this grey, 0 (off) to 0.6; 0.3 is a good start")
    parser.add_argument("--no-flip", action="store_true",
                        help="do not recolour dark screenshots")
    args = parser.parse_args()
    with open(args.input, "rb") as f:
        data = f.read()
    try:
        result, report, _ = convert_bytes(data, ink_saver=args.ink_saver, flip=not args.no_flip)
    except ConversionError as error:
        sys.exit(f"Error: {error}")
    with open(args.output, "wb") as f:
        f.write(result)
    for e in report:
        print(f"page {e['page']}: {e['width']}x{e['height']} {e['kind']}")
    if all(e["kind"].startswith("skipped") for e in report) and not args.ink_saver:
        print("Nothing was changed: no dark images found.")


if __name__ == "__main__":
    main()
