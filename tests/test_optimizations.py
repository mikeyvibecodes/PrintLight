"""Unit tests for optimized fast paths, edge cases, and split-job pipeline."""
import base64
import io
import pathlib
import sys
import zlib

import numpy as np
import pikepdf
import pytest
from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site" / "engine"))
sys.path.insert(0, str(ROOT / "tests"))

import fixtures as fx  # noqa: E402
import print_friendly as pf  # noqa: E402
from test_engine import images_of  # noqa: E402


def _make_custom_pdf(raw_data, width, height, color_space, filters, decode_parms=None, decode=None):
    pdf = pikepdf.new()
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
    stream = pikepdf.Stream(pdf, raw_data)
    stream.Type = pikepdf.Name.XObject
    stream.Subtype = pikepdf.Name.Image
    stream.Width = width
    stream.Height = height
    stream.ColorSpace = color_space
    stream.BitsPerComponent = 8
    if filters is not None:
        stream.Filter = filters
    if decode_parms is not None:
        stream.DecodeParms = decode_parms
    if decode is not None:
        stream.Decode = decode
    xobj = pdf.make_indirect(stream)
    ops = f"BT /F1 14 Tf 50 800 Td (Test page) Tj ET\nq 400 0 0 300 50 400 cm /Im0 Do Q"
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page,
        MediaBox=[0, 0, 595, 842],
        Resources=pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=font),
            XObject=pikepdf.Dictionary({"/Im0": xobj}),
        ),
        Contents=pdf.make_stream(ops.encode()),
    )
    pdf.pages.append(pikepdf.Page(page))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _dimmed_screen_img(h=500, w=500):
    img = np.full((h, w, 3), 20, np.uint8)
    img[40:460, 60:440] = 100       # dimmed scrim (~58% area)
    img[160:320, 140:360] = 248     # bright dialog on top
    return img


def _edge_screen_img(corner):
    img = np.full((400, 500, 3), 22, np.uint8)
    if corner == "tl":
        img[0:280, 0:360] = 248
    elif corner == "br":
        img[120:400, 140:500] = 248
    elif corner == "full_width":
        img[50:300, 0:500] = 248
    return img


@pytest.mark.parametrize("img", [
    fx.dark_code(),
    fx.dark_with_screen(),
    fx.dark_with_blue_tab(),
    fx.light_image(),
    _dimmed_screen_img(),
    _edge_screen_img("tl"),
    _edge_screen_img("br"),
    _edge_screen_img("full_width"),
])
def test_recolour_matches_original_exactly(img):
    sys.path.insert(0, str(ROOT / "engine_ref"))
    orig = pytest.importorskip("print_friendly_original")
    got_img, got_kind = pf.recolour(img)
    want_img, want_kind = orig.recolour(img)
    assert got_kind == want_kind
    assert np.array_equal(got_img, want_img)


@pytest.mark.parametrize("rgb", [
    fx.dark_code(),
    fx.dark_with_screen(),
    fx.light_image(),
    _dimmed_screen_img(),
    _edge_screen_img("tl"),
    _edge_screen_img("br"),
])
def test_grayscale_fast_path_matches_rgb_and_original(rgb):
    gray = rgb[:, :, 0].copy()
    rgb_from_gray = np.stack([gray, gray, gray], axis=2)
    h, w = gray.shape
    pdf = _make_custom_pdf(
        zlib.compress(gray.tobytes()),
        w, h,
        pikepdf.Name.DeviceGray,
        pikepdf.Name.FlateDecode,
    )
    out, report = pf.convert_pdf_bytes(pdf)
    want_img, want_kind = pf.recolour(rgb_from_gray)
    assert report[0]["kind"] == want_kind
    (got_img,) = images_of(out)
    assert np.array_equal(got_img, want_img)

    # Also test idempotent re-conversion of PNG-Up DeviceGray output!
    out2, report2 = pf.convert_pdf_bytes(out)
    assert report2[0]["kind"] == "skipped-light"
    assert np.array_equal(images_of(out2)[0], want_img)


def test_ascii85_flate_with_z_shorthand_and_tail():
    # Include lots of zero runs so 'z' shorthand appears in a85encode!
    raw_samples = [
        b"\x00" * 100 + b"hello world" + b"\x00" * 40 + b"1",
        b"\x00" * 16 + b"ab",
        b"abc",
        b"abcd",
        b"abcde",
        bytes(range(256)) * 10,
    ]
    for sample in raw_samples:
        enc = base64.a85encode(sample, adobe=True, wrapcol=72)
        # Test both C and numpy paths explicitly
        prev = pf._HAS_C_A85
        try:
            pf._HAS_C_A85 = False
            assert pf._fast_a85decode(enc) == sample
            pf._HAS_C_A85 = True
            assert pf._fast_a85decode(enc) == sample
        finally:
            pf._HAS_C_A85 = prev

    # End-to-end PDF with ['/ASCII85Decode', '/FlateDecode']
    img = fx.dark_with_screen(400, 400)
    comp = zlib.compress(img.tobytes())
    a85 = base64.a85encode(comp, adobe=True, wrapcol=76)
    pdf = _make_custom_pdf(
        a85, 400, 400,
        pikepdf.Name.DeviceRGB,
        pikepdf.Array([pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode]),
    )
    out, report = pf.convert_pdf_bytes(pdf)
    want, want_kind = pf.recolour(img)
    assert report[0]["kind"] == want_kind
    assert np.array_equal(images_of(out)[0], want)


def test_png_predictor_none_and_paeth_fallback():
    img = fx.dark_code(300, 200)
    h, w = img.shape[:2]
    # Predictor 15 with row filter 0 (None)
    rows_none = np.zeros((h, w * 3 + 1), np.uint8)
    rows_none[:, 1:] = img.reshape(h, w * 3)
    pdf_none = _make_custom_pdf(
        zlib.compress(rows_none.tobytes()), w, h,
        pikepdf.Name.DeviceRGB, pikepdf.Name.FlateDecode,
        decode_parms=pikepdf.Dictionary(Predictor=15, Colors=3, BitsPerComponent=8, Columns=w),
    )
    out_none, rep_none = pf.convert_pdf_bytes(pdf_none)
    want, _ = pf.recolour(img)
    assert rep_none[0]["kind"] == "flat"
    assert np.array_equal(images_of(out_none)[0], want)

    # Predictor 15 with row filter 1 (Sub) -> exercises fallback cleanly!
    flat = img.reshape(h, w * 3)
    rows_sub = np.empty((h, w * 3 + 1), np.uint8)
    rows_sub[:, 0] = 1
    rows_sub[:, 1:4] = flat[:, :3]
    rows_sub[:, 4:] = flat[:, 3:] - flat[:, :-3]
    pdf_sub = _make_custom_pdf(
        zlib.compress(rows_sub.tobytes()), w, h,
        pikepdf.Name.DeviceRGB, pikepdf.Name.FlateDecode,
        decode_parms=pikepdf.Dictionary(Predictor=15, Colors=3, BitsPerComponent=8, Columns=w),
    )
    out_sub, rep_sub = pf.convert_pdf_bytes(pdf_sub)
    assert rep_sub[0]["kind"] == "flat"
    assert np.array_equal(images_of(out_sub)[0], want)


def test_exotic_decode_array_falls_back_cleanly():
    # Inverted DeviceGray via /Decode [1 0]: 230 looks dark (25) after /Decode!
    raw = np.full((200, 300), 230, np.uint8)
    raw[40:60, 40:200] = 30
    pdf = _make_custom_pdf(
        zlib.compress(raw.tobytes()), 300, 200,
        pikepdf.Name.DeviceGray, pikepdf.Name.FlateDecode,
        decode=pikepdf.Array([1, 0]),
    )
    sys.path.insert(0, str(ROOT / "engine_ref"))
    orig = pytest.importorskip("print_friendly_original")
    ours, rep_ours = pf.convert_pdf_bytes(pdf)
    theirs, rep_theirs = orig.convert_pdf_bytes(pdf)
    assert rep_ours[0]["kind"] == rep_theirs[0]["kind"]
    assert np.array_equal(images_of(ours)[0], images_of(theirs)[0])


def test_split_job_pipeline_matches_convert_pdf_bytes():
    pdf = fx.make_pdf([fx.dark_code(), fx.dark_with_screen(), fx.light_image()], pages=2)
    out_direct, rep_direct = pf.convert_pdf_bytes(pdf, ink_saver=0.35, flip=True)
    job, tasks = pf.extract_pdf_job(pdf, ink_saver=0.35, flip=True)
    results = [pf.process_image_task(raw, meta, ink_saver=0.35, flip=True) for raw, meta in tasks]
    out_split, rep_split = pf.assemble_pdf_job(job, results)
    assert rep_direct == rep_split
    for a, b in zip(images_of(out_direct), images_of(out_split)):
        assert np.array_equal(a, b)
