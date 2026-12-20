#!/usr/bin/env python3
"""Make PDFs with dark-theme screenshots cheap and readable to print.

Only images embedded in the PDF are recoloured. Real PDF text, page layout,
image position and image resolution stay the same.

Command line:
    pip install pikepdf opencv-python-headless numpy pillow
    python print_friendly.py input.pdf output.pdf

From Python (for example a web backend):
    from print_friendly import convert_pdf_bytes
    new_pdf, report = convert_pdf_bytes(old_pdf)
"""
import io
import sys
import zlib

import cv2
import numpy as np
import pikepdf
from pikepdf import Name, PdfImage

# ---- Settings -------------------------------------------------------------
DARK_LEVEL = 80          # a pixel darker than this (0-255) counts as dark
MIN_DARK_FRACTION = 0.25 # images with less dark area than this are left alone
MIN_SIDE = 100           # ignore icons and tiny images (pixels)
MAX_PIXELS = 40_000_000  # refuse larger images, protects server memory
SCREEN_LEVEL = 225       # a pixel brighter than this can be an app screen
MIN_SCREEN = 0.30        # an app screen fills at least this much of the image
OUTLINE = (130, 130, 130)


class ConversionError(Exception):
    """The PDF cannot be converted. The message is safe to show to users."""


# ---- Colour helpers -------------------------------------------------------
def _curve(white_point, gamma):
    """Lookup table: push near-white to white and darken faint text."""
    x = np.arange(256) / 255.0
    return (np.clip(x / white_point, 0, 1) ** gamma * 255).round().astype(np.uint8)


FLAT_CURVE = _curve(0.865, 1.5)    # code, logs, tables: background goes white
PHONE_CURVE = _curve(0.945, 1.25)  # around a phone: panels stay light grey


def _flip_lightness(rgb, curve):
    """Swap light and dark but keep the hue, so blue stays blue."""
    total = rgb.max(axis=2).astype(np.int16) + rgb.min(axis=2)
    flipped = np.clip(255 - total[..., None] + rgb, 0, 255).astype(np.uint8)
    return curve[flipped]


# ---- Finding the app screen -----------------------------------------------
def _largest_region(mask):
    """Largest connected region with holes filled: (mask, share of image)."""
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        mask.astype(np.uint8), connectivity=4)
    if count < 2:
        return np.zeros(mask.shape, bool), 0.0
    index = 1 + int(stats[1:, cv2.CC_STAT_AREA].argmax())
    region = (labels == index).astype(np.uint8)
    contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    filled = np.zeros_like(region)
    cv2.drawContours(filled, contours, -1, 1, -1)
    return filled > 0, stats[index, cv2.CC_STAT_AREA] / mask.size


def _draw_outline(image, mask):
    contours, _ = cv2.findContours(
        mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cv2.drawContours(image, contours, -1, OUTLINE, max(1, round(image.shape[1] / 360)))


def recolour(rgb):
    """Recolour one RGB uint8 image. Returns (image, kind).

    kind: skipped-light  already light, unchanged
          light-screen   phone with a light app screen, which is protected
          dimmed-screen  app screen dimmed behind a light dialog
          flat           everything else: code, logs, tables
    """
    darkest = rgb.min(axis=2)
    if (rgb.max(axis=2) < DARK_LEVEL).mean() < MIN_DARK_FRACTION:
        return rgb, "skipped-light"

    bright, share = _largest_region(darkest > SCREEN_LEVEL)

    if share >= MIN_SCREEN:
        out = _flip_lightness(rgb, PHONE_CURVE)
        # Also protect the full rectangle of the screen. Without this, grey
        # shadows of pop-up menus are flipped and turn black.
        columns = np.where(bright.any(axis=0))[0]
        left, right = columns[0], columns[-1]
        inset = max(1, round(rgb.shape[1] * 0.017))
        rows = np.where(bright[:, min(left + inset, right)])[0]
        keep = bright.copy()
        if rows.size:
            keep[rows[0]:rows[-1] + 1, left:right + 1] = True
        out[keep] = rgb[keep]
        _draw_outline(out, keep)
        return out, "light-screen"

    middle = darkest[(darkest > 80) & (darkest < 130)]
    if middle.size:
        grey = int(np.median(middle))
        scrim = (darkest >= grey - 45) & (darkest <= grey + 6)
        _, scrim_share = _largest_region(scrim)
        if scrim_share >= MIN_SCREEN:
            screen, _ = _largest_region(scrim | bright)
            out = _flip_lightness(rgb, PHONE_CURVE)
            lighten = np.interp(
                np.arange(256), [0, grey, 255], [150, 225, 255]).astype(np.uint8)
            out[screen] = lighten[rgb][screen]
            dialog = bright & screen
            out[dialog] = rgb[dialog]
            _draw_outline(out, screen)
            return out, "dimmed-screen"

    return _flip_lightness(rgb, FLAT_CURVE), "flat"


# ---- PDF handling ---------------------------------------------------------
def _find_images(resources, seen):
    """Yield every image once, including those nested in form XObjects."""
    if resources is None:
        return
    for _, obj in (resources.get("/XObject") or {}).items():
        if obj.objgen in seen:
            continue
        seen.add(obj.objgen)
        if obj.get("/Subtype") == Name.Image:
            yield obj
        elif obj.get("/Subtype") == Name.Form:
            yield from _find_images(obj.get("/Resources"), seen)


def _write_image(obj, rgb):
    """Store RGB pixels losslessly in an existing PDF image object."""
    height, width = rgb.shape[:2]
    flat = np.ascontiguousarray(rgb).reshape(height, -1)
    rows = np.empty((height, width * 3 + 1), np.uint8)
    rows[:, 0] = 2                      # PNG "Up" predictor, compresses well
    rows[0, 1:] = flat[0]
    rows[1:, 1:] = flat[1:] - flat[:-1]
    obj.write(
        zlib.compress(rows.tobytes(), 9), filter=Name.FlateDecode,
        decode_parms=pikepdf.Dictionary(
            Predictor=15, Colors=3, BitsPerComponent=8, Columns=width))
    obj.ColorSpace = Name.DeviceRGB
    obj.BitsPerComponent = 8
    if "/Decode" in obj:
        del obj["/Decode"]


def convert_pdf_bytes(data):
    """Convert a PDF given as bytes. Returns (pdf_bytes, report).

    report is a list of {"page", "width", "height", "kind"}.
    """
    try:
        pdf = pikepdf.open(io.BytesIO(data))
    except pikepdf.PasswordError:
        raise ConversionError("This PDF is password protected. Remove the password first.")
    except pikepdf.PdfError:
        raise ConversionError("This file is not a readable PDF.")

    report, seen = [], set()
    with pdf:
        for number, page in enumerate(pdf.pages, 1):
            for obj in _find_images(page.resources, seen):
                width, height = int(obj.Width), int(obj.Height)
                entry = {"page": number, "width": width, "height": height}
                report.append(entry)
                if min(width, height) < MIN_SIDE:
                    entry["kind"] = "skipped-small"
                    continue
                if obj.get("/ImageMask") or "/Mask" in obj:
                    entry["kind"] = "skipped-mask"
                    continue
                if width * height > MAX_PIXELS:
                    raise ConversionError(f"An image on page {number} is too large.")
                try:
                    rgb = np.array(PdfImage(obj).as_pil_image().convert("RGB"))
                except Exception:  # unusual encodings: keep the original image
                    entry["kind"] = "skipped-unsupported"
                    continue
                result, entry["kind"] = recolour(rgb)
                if not entry["kind"].startswith("skipped"):
                    _write_image(obj, result)
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue(), report


def main():
    if len(sys.argv) != 3:
        sys.exit("Usage: python print_friendly.py input.pdf output.pdf")
    source, target = sys.argv[1:]
    with open(source, "rb") as f:
        data = f.read()
    try:
        result, report = convert_pdf_bytes(data)
    except ConversionError as error:
        sys.exit(f"Error: {error}")
    with open(target, "wb") as f:
        f.write(result)
    for e in report:
        print(f"page {e['page']}: {e['width']}x{e['height']} {e['kind']}")
    if all(e["kind"].startswith("skipped") for e in report):
        print("Nothing was changed: no dark images found.")


if __name__ == "__main__":
    main()
