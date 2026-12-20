# Print Friendly PDF

Turns black, dark-theme screenshots (Android Studio, VS Code, terminals, emulators) in
**PDFs and image files** into light ones that are cheap and readable to print.

**Everything runs on the visitor's device.** The conversion engine (`print_friendly.py`)
runs in the browser through [Pyodide](https://pyodide.org) (Python compiled to
WebAssembly). Files are never uploaded. The Content-Security-Policy (`connect-src 'self'`)
stops the page from sending data to any other origin, and the site has no endpoint that
accepts uploads anyway. After the first conversion the site also works offline (service
worker).

## Features

- PDFs: only embedded images are recoloured. Real text stays text (selectable and sharp).
  Page count, page size, image position and resolution don't change. Images are written
  back losslessly (Flate, never JPEG).
- Images: PNG, JPEG, WebP, GIF, BMP and TIFF come back as lossless PNG files of the same size.
  Transparency is kept.
- **Save extra ink** switch: also prints black text, lines and pictures as dark grey (35%),
  so nothing on the page is darker than that. Grey is still printed with black ink, just less
  of it. Flipping the switch reconverts finished files automatically. (The engine accepts any
  level from 0 to 0.6 and can skip the flip; on the command line use `--ink-saver` and `--no-flip`.)
- A loading bar with real download progress (MB) and time left the first time. Each file gets
  its own progress bar driven by converted screenshots, with an estimated time left.
- Light and dark themes: follows the system setting, with a toggle that is remembered.
- Before/after preview with a page switcher, and an estimate of how much less ink the images need.
- Several files at once (converted one after another) and **Download all (ZIP)**.
- Phone-first layout from 360 px, keyboard usable, labelled controls, status changes
  announced to screen readers, and status shown with icons and text, not colour alone.

## How the engine works

| `kind` | Detected when | What happens |
|---|---|---|
| `skipped-light` | under 25% of pixels are dark | unchanged |
| `light-screen` | one bright region fills ≥ 30% | app screen kept (its whole rectangle), the rest flipped, grey outline |
| `dimmed-screen` | one mid-grey region fills ≥ 30% | grey lightened, dialog kept, rest flipped |
| `flat` | any other dark image | flipped, background pushed to white. A light page around the dark part (a screenshot of a website showing a dark slide) is kept as it is, with any text on it. Coloured buttons and badges with text become a light tint with dark text. A dark slide inside a light page (a full desktop screenshot) is flipped while the page is kept |
| `skipped-small` / `-mask` / `-unsupported` / `-flip-off` | icons, masks, odd encodings, option off | unchanged (ink saver still applies to decodable ones) |

"Flipped" reverses lightness but keeps hue: `new = 255 - max - min + channel`, so blue stays blue.

`site/engine/print_friendly.py` is the original script. The colour code (`recolour` and
its helpers) is unchanged. The PDF handling moved from pikepdf to **pypdf**, because pikepdf
(C++/qpdf) is not available in Pyodide and pypdf is pure Python. A test checks that the
output pixels are **identical** to the original pikepdf engine (`engine_ref/`, kept for
that test only). The same file still works on the command line:

```bash
pip install -r requirements.txt
python site/engine/print_friendly.py input.pdf output.pdf
python site/engine/print_friendly.py input.pdf output.pdf --ink-saver 0.3
python site/engine/print_friendly.py screenshot.png output.png
```

## Run locally

```bash
python3 scripts/fetch_vendor.py   # once: Pyodide, wheels, PDF.js into site/vendor (~30 MB, SHA-256 checked)
python3 serve.py                  # http://127.0.0.1:8000
```

`serve.py` is only a static file server that adds the right MIME types and security
headers. Any static server works if it serves `.wasm` as `application/wasm` and `.mjs` as JavaScript.

With Docker:

```bash
docker build -t print-friendly .
docker run --rm -p 8000:8000 print-friendly
```

## Configuration

| Setting | Where | Default |
|---|---|---|
| Max file size | `CONFIG.maxBytes` in `site/app.js` (test override `?maxmb=`) | 50 MB |
| Timeout per file (the worker is terminated, which really stops it) | `CONFIG.timeoutMs` in `site/app.js` (`?timeout=` seconds) | 180 s |
| Max pages | `MAX_PAGES` in `site/engine/print_friendly.py` | 100 |
| Max pixels per image | `MAX_PIXELS` in the engine | 40 M |
| Pinned versions | top of `scripts/fetch_vendor.py` | Pyodide 314.0.8, pypdf 7.2.0, PDF.js 6.5.438 |
| Port / host | `PORT`, `HOST` env vars for `serve.py` | 8000 / 127.0.0.1 (0.0.0.0 in Docker) |

Speed (10-core Mac, Chrome): a 9-page PDF with 33 large screenshots takes about 1.3 s once
the converter has loaded (5.8 s on the very first file, including start-up), and a 20-page PDF
with 74 screenshots about 2.5 s. Several Pyodide workers convert images in parallel: up to 4 on
desktop, 2 on phones, 1 on low-memory devices (`?workers=N` overrides it). The first visit also
downloads the runtime (~30 MB, cached afterwards). Benchmarks: `python tests/bench.py`.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q        # engine: recolouring, structure, errors, ink saver, images, parity
npm install && npm run test:e2e      # real headless Chrome against serve.py
```

All test files are generated in code (`tests/fixtures.py`). If you put your own PDFs in
`samples/` (git-ignored) as `full.pdf` / `real.pdf`, they are checked for parity with the original engine too.

The browser tests cover: convert, preview and download at 360 px, with output pixels equal to
the native engine and text and pages unchanged. They also cover the "nothing changed" message; non-PDF,
empty, password-protected and oversized files; a timeout that kills the worker followed by a
conversion that still works; images, ink saver, convert again and ZIP; keyboard access; no
horizontal scroll; and **no network requests to other origins**.

The original instructions also asked for server-side checks (status codes, queue/503, rate
limiting, temp-file cleanup). They don't apply here because nothing is uploaded. The same
checks happen in the browser (file type by magic bytes, size, page limit, timeout), and
files only ever live in memory.

## Deploy

It is a static site, so any static host works. Run `python3 scripts/fetch_vendor.py`
first, then publish the `site/` folder. The largest file is 10.7 MB (under the 25 MB per-file limits).

- **Cloudflare Pages**: `npx wrangler pages deploy site`. `site/_headers` sets the CSP and caching.
- **Netlify**: drag `site/` into the dashboard, or `npx netlify deploy --dir site --prod`. `_headers` works there too.
- **GitHub Pages** (live at https://mikeyvibecodes.github.io/PrintLight/): run `scripts/deploy_pages.sh`. It copies `site/` with `vendor/` to the `gh-pages` branch. Pages can't send custom headers, so the CSP comes from a `<meta>` tag in `index.html`, which is the same policy minus `frame-ancestors`.
- **Any Docker host** (Fly.io, Render, a VPS): use the Dockerfile.

## Known limits

- Only images are made light. A PDF whose dark background is drawn as shapes, such as a dark
  slide deck exported to PDF, stays dark. (Ink saver still greys its black.)
- A dark photograph looks like a dark screenshot to the engine and would be flipped too.
- Password-protected PDFs are rejected. That includes PDFs encrypted with AES even when they open without a password.
- Editing a digitally signed PDF makes its signature invalid.
- Ink saver changes simple colour operators (gray, RGB, CMYK, ICC/Cal spaces). Patterns,
  shadings and annotation appearances are left as they are.
- HEIC photos aren't supported. Export them as JPEG or PNG first.
