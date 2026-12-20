"""Small synthetic test files, generated in code (no personal documents).

    python tests/fixtures.py OUT_DIR    # writes every fixture as a file
"""
import io
import pathlib
import sys
import zlib

import numpy as np
import pikepdf
from PIL import Image, ImageDraw

A4 = (595, 842)


# ---- Images ------------------------------------------------------------------
def dark_code(width=800, height=400):
    """Dark editor screenshot: near-black background with light 'text' bars."""
    img = np.full((height, width, 3), 30, np.uint8)
    for row in range(40, height - 40, 40):
        img[row:row + 12, 40:width - 200] = 220            # light text lines
    return img


def dark_with_screen(width=900, height=900):
    """Dark IDE around a large white app screen with grey detail inside."""
    img = np.full((height, width, 3), 25, np.uint8)
    img[150:750, 200:700] = 255                            # the app screen (37%)
    img[300:320, 300:600] = 120                            # grey text on the screen
    img[400:430, 300:500] = (200, 200, 200)                # light grey button
    return img


def dark_with_blue_tab(width=800, height=400):
    img = np.full((height, width, 3), 28, np.uint8)
    img[20:60, 40:300] = (40, 90, 220)                     # blue tab
    return img


def light_image(width=600, height=400):
    img = np.full((height, width, 3), 245, np.uint8)
    img[100:120, 50:500] = 40                              # dark text on light
    return img


def png_bytes(rgb, alpha=None):
    image = Image.fromarray(rgb, "RGB")
    if alpha is not None:
        image.putalpha(Image.fromarray(alpha, "L"))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def jpeg_bytes(rgb):
    out = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


# ---- PDFs ----------------------------------------------------------------------
def make_pdf(images, text="Hello print friendly world", pages=1, jpeg=False,
             encrypt=None, text_colour=None):
    """A PDF with real text and the given images on every page.

    images: list of RGB arrays, drawn stacked on the page.
    text_colour: e.g. (0, 0, 0) to set an explicit rg colour before the text.
    """
    pdf = pikepdf.new()
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
    xobjects = []
    for rgb in images:
        h, w = rgb.shape[:2]
        if jpeg:
            data, filt = jpeg_bytes(rgb), pikepdf.Name.DCTDecode
        else:
            data, filt = zlib.compress(np.ascontiguousarray(rgb).tobytes()), pikepdf.Name.FlateDecode
        stream = pikepdf.Stream(pdf, data)
        stream.Type = pikepdf.Name.XObject
        stream.Subtype = pikepdf.Name.Image
        stream.Width, stream.Height = w, h
        stream.ColorSpace = pikepdf.Name.DeviceRGB
        stream.BitsPerComponent = 8
        stream.Filter = filt
        xobjects.append(pdf.make_indirect(stream))
    for number in range(pages):
        ops = []
        colour = "" if text_colour is None else "{} {} {} rg ".format(*text_colour)
        ops.append(f"BT {colour}/F1 14 Tf 50 800 Td ({text} page {number + 1}) Tj ET")
        y = 780
        for index, rgb in enumerate(images):
            h, w = rgb.shape[:2]
            dw = 495
            dh = dw * h / w
            y -= dh + 10
            ops.append(f"q {dw} 0 0 {dh:.2f} 50 {y:.2f} cm /Im{index} Do Q")
        resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary({f"/Im{i}": x for i, x in enumerate(xobjects)}))
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page, MediaBox=[0, 0, *A4], Resources=resources,
            Contents=pdf.make_stream("\n".join(ops).encode()))
        pdf.pages.append(pikepdf.Page(page))
    out = io.BytesIO()
    if encrypt:
        pdf.save(out, encryption=pikepdf.Encryption(user=encrypt, owner=encrypt + "-owner"))
    else:
        pdf.save(out)
    return out.getvalue()


def big_dark_pdf():
    """Slow enough to trip a short timeout."""
    return make_pdf([dark_with_screen(3000, 3000)] * 30)   # 30 separate 9 MP images


def all_fixtures():
    return {
        "dark-flat.pdf": make_pdf([dark_code()]),
        "dark-screen.pdf": make_pdf([dark_with_screen(), dark_with_blue_tab()], pages=2),
        "light.pdf": make_pdf([light_image()]),
        "password.pdf": make_pdf([dark_code()], encrypt="secret"),
        "big-dark.pdf": big_dark_pdf(),
        "dark.png": png_bytes(dark_code()),
        "dark.jpg": jpeg_bytes(dark_with_screen()),
        "not-a-pdf.pdf": b"Hello, I am plain text pretending to be a PDF.\n" * 10,
        "empty.pdf": b"",
    }


if __name__ == "__main__":
    target = pathlib.Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    for name, data in all_fixtures().items():
        (target / name).write_bytes(data)
    print(f"wrote {len(all_fixtures())} fixtures to {target}")


def dark_card_on_light_page(width=900, height=600, margin=60):
    """A dark slide shown on a light web page, as in a screenshot of a site."""
    rgb = np.full((height, width, 3), (245, 244, 240), np.uint8)
    rgb[margin:height - margin, margin:width - margin] = (12, 12, 16)
    draw = Image.fromarray(rgb)
    pen = ImageDraw.Draw(draw)
    pen.text((margin + 60, margin + 60), "tau = I alpha", fill=(250, 210, 80))
    pen.text((10, 5), "Page title", fill=(20, 20, 20))     # dark text on the page
    return np.asarray(draw).copy()
