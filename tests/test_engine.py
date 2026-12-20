"""Engine tests. Run with:  pytest -q"""
import io
import pathlib
import sys

import numpy as np
import pikepdf
import pytest
from PIL import Image
from pypdf import PdfReader

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site" / "engine"))
sys.path.insert(0, str(ROOT / "tests"))

import fixtures as fx  # noqa: E402
import print_friendly as pf  # noqa: E402
from print_friendly import ConversionError, convert_bytes, convert_pdf_bytes  # noqa: E402


def images_of(pdf_bytes):
    """Decoded RGB arrays of every image, in page order (decoded with pikepdf)."""
    out = []
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for _, obj in page.images.items():
                out.append(np.array(pikepdf.PdfImage(obj).as_pil_image().convert("RGB")))
    return out


def lightness(rgb):
    return rgb.mean(axis=2)


# ---- Recolouring ---------------------------------------------------------------
def test_dark_flat_image_becomes_light_and_text_dark():
    src = fx.dark_code()
    out, report = convert_pdf_bytes(fx.make_pdf([src]))
    assert [e["kind"] for e in report] == ["flat"]
    (img,) = images_of(out)
    background = img[5:30, 5:30]
    text = img[40:52, 40:600]
    assert background.min() >= 245, "background should be (near) white"
    assert lightness(text).mean() < 60, "light text should be dark"


def test_white_screen_is_protected_exactly():
    src = fx.dark_with_screen()
    out, report = convert_pdf_bytes(fx.make_pdf([src]))
    assert report[0]["kind"] == "light-screen"
    (img,) = images_of(out)
    inner = (slice(170, 730), slice(220, 680))       # well inside the screen
    assert np.array_equal(img[inner], src[inner])
    assert img[20:100, 20:150].min() > 200, "dark surroundings become light"


def test_blue_tab_stays_blue():
    src = fx.dark_with_blue_tab()
    out, _ = convert_pdf_bytes(fx.make_pdf([src]))
    (img,) = images_of(out)
    r, g, b = img[30:50, 60:280].reshape(-1, 3).mean(axis=0)
    assert b > r + 40 and b > g + 20, f"tab should stay blue, got {(r, g, b)}"


def test_light_image_unchanged_and_conversion_is_idempotent():
    pdf = fx.make_pdf([fx.light_image()])
    out, report = convert_pdf_bytes(pdf)
    assert report[0]["kind"] == "skipped-light"
    assert np.array_equal(images_of(out)[0], fx.light_image())

    once, _ = convert_pdf_bytes(fx.make_pdf([fx.dark_code(), fx.dark_with_screen()]))
    twice, report2 = convert_pdf_bytes(once)
    assert all(e["kind"].startswith("skipped") for e in report2)
    for a, b in zip(images_of(once), images_of(twice)):
        assert np.array_equal(a, b)


def test_structure_text_and_image_sizes_preserved():
    pdf = fx.make_pdf([fx.dark_with_screen(), fx.dark_code()], pages=3)
    out, report = convert_pdf_bytes(pdf)
    before, after = PdfReader(io.BytesIO(pdf)), PdfReader(io.BytesIO(out))
    assert len(before.pages) == len(after.pages) == 3
    for p, q in zip(before.pages, after.pages):
        assert list(map(float, p.mediabox)) == list(map(float, q.mediabox))
        assert p.extract_text() == q.extract_text()
        assert "Hello print friendly world" in q.extract_text()
    assert [i.shape for i in images_of(pdf)] == [i.shape for i in images_of(out)]
    assert len(report) == 2   # shared images are reported once


def test_jpeg_images_are_written_back_losslessly():
    out, report = convert_pdf_bytes(fx.make_pdf([fx.dark_code()], jpeg=True))
    assert report[0]["kind"] == "flat"
    with pikepdf.open(io.BytesIO(out)) as pdf:
        (obj,) = [o for _, o in pdf.pages[0].images.items()]
        assert obj.Filter == pikepdf.Name.FlateDecode


def test_matches_original_pikepdf_engine():
    sys.path.insert(0, str(ROOT / "engine_ref"))
    original = pytest.importorskip("print_friendly_original")
    pdf = fx.make_pdf([fx.dark_code(), fx.dark_with_screen(), fx.dark_with_blue_tab(), fx.light_image()])
    ours, report_ours = convert_pdf_bytes(pdf)
    theirs, report_theirs = original.convert_pdf_bytes(pdf)
    strip = lambda r: [{k: e[k] for k in ("page", "width", "height", "kind")} for e in r]
    assert strip(report_ours) == strip(report_theirs)
    for a, b in zip(images_of(ours), images_of(theirs)):
        assert np.array_equal(a, b)


@pytest.mark.parametrize("name", ["full.pdf", "real.pdf"])
def test_real_samples_match_original_engine(name, monkeypatch):
    """Runs only when a real sample is present locally (samples/ is not committed).

    The two later additions (light page margins, tinted buttons) are switched
    off here, so everything else must still match the original exactly.
    """
    monkeypatch.setattr(pf, "_tint_badges", lambda *args: None)
    monkeypatch.setattr(pf, "_light_margin", lambda *args: None)
    monkeypatch.setattr(pf, "_is_surround", lambda *args: False)
    monkeypatch.setattr(pf, "_encloses_dark", lambda *args: False)
    path = ROOT / "samples" / name
    if not path.exists():
        pytest.skip("no local sample")
    sys.path.insert(0, str(ROOT / "engine_ref"))
    original = pytest.importorskip("print_friendly_original")
    data = path.read_bytes()
    ours, _ = convert_pdf_bytes(data)
    theirs, _ = original.convert_pdf_bytes(data)
    for a, b in zip(images_of(ours), images_of(theirs)):
        assert np.array_equal(a, b)


# ---- Errors --------------------------------------------------------------------
@pytest.mark.parametrize("data,message", [
    (b"just some text, not a pdf" * 10, "not a PDF"),
    (b"", "not a PDF"),
    (b"%PDF-1.7\n garbage garbage", "not a readable PDF"),
])
def test_bad_input_is_rejected(data, message):
    with pytest.raises(ConversionError, match=message):
        convert_pdf_bytes(data)


def test_password_protected_pdf_is_rejected():
    with pytest.raises(ConversionError, match="password"):
        convert_pdf_bytes(fx.make_pdf([fx.dark_code()], encrypt="secret"))


def test_page_limit():
    pdf = fx.make_pdf([fx.light_image(200, 200)], pages=pf.MAX_PAGES + 1)
    with pytest.raises(ConversionError, match="limit"):
        convert_pdf_bytes(pdf)


def test_progress_is_reported_per_page():
    calls = []
    convert_pdf_bytes(fx.make_pdf([fx.dark_code()], pages=3), progress=lambda n, c: calls.append((n, c)))
    assert calls == [(1, 3), (2, 3), (3, 3)]


# ---- Ink saver -----------------------------------------------------------------
@pytest.mark.parametrize("level", [0.25, 0.4])
def test_ink_saver_makes_nothing_darker_than_grey(level):
    pdf = fx.make_pdf([fx.dark_code(), fx.light_image()], text_colour=(0, 0, 0))
    out, report = convert_pdf_bytes(pdf, ink_saver=level)
    floor = round(level * 255)
    for img in images_of(out):
        assert img.min() >= floor - 1
    assert report[1]["kind"] == "skipped-light"
    assert report[1]["ink_after"] < report[1]["ink_before"]
    # text colour operators are lightened, and text is unchanged
    reader = PdfReader(io.BytesIO(out))
    from pypdf.generic import ContentStream
    ops = ContentStream(reader.pages[0].get_contents(), reader).operations
    colours = [[float(v) for v in operands] for operands, op in ops if op in (b"rg", b"g")]
    assert colours and all(min(c) >= level - 1e-6 for c in colours)
    assert reader.pages[0].extract_text() == PdfReader(io.BytesIO(pdf)).pages[0].extract_text()


def test_ink_saver_greys_default_black_text():
    out, _ = convert_pdf_bytes(fx.make_pdf([fx.light_image()]), ink_saver=0.3)
    reader = PdfReader(io.BytesIO(out))
    from pypdf.generic import ContentStream
    ops = ContentStream(reader.pages[0].get_contents(), reader).operations
    assert ops[0][1] == b"g" and float(ops[0][0][0]) == pytest.approx(0.3)


def test_flip_off_leaves_images_alone():
    pdf = fx.make_pdf([fx.dark_code()])
    out, report = convert_pdf_bytes(pdf, flip=False)
    assert report[0]["kind"] == "skipped-flip-off"
    assert np.array_equal(images_of(out)[0], fx.dark_code())


def test_ink_saver_range_checked():
    with pytest.raises(ConversionError):
        convert_pdf_bytes(fx.make_pdf([fx.light_image()]), ink_saver=0.9)


# ---- Image files ---------------------------------------------------------------
def test_png_screenshot_is_converted_to_png_of_same_size():
    out, report, kind = convert_bytes(fx.png_bytes(fx.dark_code()))
    assert kind == "png" and report[0]["kind"] == "flat"
    img = np.array(Image.open(io.BytesIO(out)).convert("RGB"))
    assert img.shape == fx.dark_code().shape
    assert img[5:30, 5:30].min() >= 245


def test_png_matches_pdf_result():
    """The same pixels give the same result, whether in a PDF or a PNG."""
    png, _, _ = convert_bytes(fx.png_bytes(fx.dark_with_screen()))
    pdf, _ = convert_pdf_bytes(fx.make_pdf([fx.dark_with_screen()]))
    assert np.array_equal(np.array(Image.open(io.BytesIO(png)).convert("RGB")), images_of(pdf)[0])


def test_png_transparency_kept():
    alpha = np.full(fx.dark_code().shape[:2], 255, np.uint8)
    alpha[:50, :50] = 0
    out, _, _ = convert_bytes(fx.png_bytes(fx.dark_code(), alpha))
    image = Image.open(io.BytesIO(out))
    assert image.mode == "RGBA"
    assert np.array_equal(np.array(image.getchannel("A")), alpha)


def test_jpeg_screenshot_and_ink_saver():
    out, report, kind = convert_bytes(fx.jpeg_bytes(fx.dark_with_screen()), ink_saver=0.4)
    assert kind == "png" and report[0]["kind"] == "light-screen"
    assert np.array(Image.open(io.BytesIO(out)).convert("RGB")).min() >= 101


def test_unreadable_image_rejected():
    with pytest.raises(ConversionError, match="readable image"):
        convert_bytes(b"\x89PNG\r\n\x1a\n broken")
    with pytest.raises(ConversionError, match="empty"):
        convert_bytes(b"")


# ---- Command line ----------------------------------------------------------------
def test_command_line(tmp_path):
    import subprocess
    src = tmp_path / "in.pdf"
    src.write_bytes(fx.make_pdf([fx.dark_code()]))
    result = subprocess.run(
        [sys.executable, str(ROOT / "site" / "engine" / "print_friendly.py"),
         str(src), str(tmp_path / "out.pdf"), "--ink-saver", "0.3"],
        capture_output=True, text=True, check=True)
    assert "flat" in result.stdout
    assert (tmp_path / "out.pdf").read_bytes().startswith(b"%PDF-")


@pytest.mark.parametrize("margin", [30, 60, 150])
def test_light_page_around_a_dark_card_stays_light(margin):
    from fixtures import dark_card_on_light_page
    rgb = dark_card_on_light_page(margin=margin)
    out, kind = pf.recolour(rgb.copy())
    assert kind == "flat"
    assert (out[:margin] == rgb[:margin]).all()               # page margin untouched
    assert out[300, 450].min() > 240                  # card turned white
    gray = rgb.min(axis=2)
    gout, gkind = pf._recolour_gray(gray.copy())
    assert gkind == "flat"
    assert (gout[:margin] == gray[:margin]).all() and gout[300, 450] > 240


def test_coloured_button_with_white_text_prints_light_with_dark_text():
    from PIL import ImageDraw
    rgb = np.full((400, 800, 3), (12, 12, 16), np.uint8)
    rgb[40:100, 500:760] = (66, 99, 235)                      # blue button
    img = Image.fromarray(rgb)
    pen = ImageDraw.Draw(img)
    pen.rectangle((540, 60, 720, 80), fill=(255, 255, 255))   # its white label
    pen.line((40, 200, 400, 200), fill=(250, 210, 80), width=3)  # thin yellow line
    rgb = np.asarray(img).copy()
    out, kind = pf.recolour(rgb.copy())
    assert kind == "flat"
    assert out[45, 510].min() > 150 and out[45, 510, 2] > out[45, 510, 0]  # light blue
    assert out[70, 600].max() < 80                                          # dark label
    assert out[200, 200].max() < 200                                        # line still flips dark


def test_dark_slide_inside_a_light_page_between_dark_bars():
    """A desktop screenshot: dark menu bar and dock, light web page, dark slide."""
    rgb = np.full((700, 1000, 3), (246, 245, 242), np.uint8)
    rgb[:60] = (40, 30, 60)                      # dark browser bar
    rgb[640:] = (30, 30, 30)                     # dock
    rgb[150:550, 300:900] = (10, 10, 14)         # the dark slide
    rgb[300:310, 400:700] = (250, 250, 250)      # a white line on it
    rgb[200:215, 50:200] = (20, 20, 20)          # dark text on the page
    out, kind = pf.recolour(rgb.copy())
    assert kind == "flat"
    assert out[100, 100].min() > 240 and (out[100, 100] == rgb[100, 100]).all()  # page kept
    assert out[400, 600].min() > 240             # slide made white
    assert out[305, 500].max() < 60              # its white line printed dark
    assert out[207, 120].max() < 60              # text on the page stays dark
    gout, _ = pf._recolour_gray(rgb.min(axis=2).copy())
    assert gout[400, 600] > 240 and gout[207, 120] < 60
