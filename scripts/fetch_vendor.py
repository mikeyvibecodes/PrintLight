#!/usr/bin/env python3
"""Download the third-party files the site hosts itself, into site/vendor/.

Everything runs in the visitor's browser, so the site serves:
  * Pyodide (Python compiled to WebAssembly) plus the numpy, opencv-python
    and pillow wheels built for it,
  * the pypdf wheel (pure Python),
  * PDF.js for the before/after previews.

Every download is checked against a pinned SHA-256 (from the Pyodide lock
file, PyPI or npm). Run it once after cloning and before deploying:

    python3 scripts/fetch_vendor.py
"""
import base64
import hashlib
import io
import json
import pathlib
import shutil
import ssl
import sys
import tarfile
import urllib.request

PYODIDE_VERSION = "314.0.8"
PDFJS_VERSION = "6.5.438"
PYPDF_VERSION = "7.2.0"
WHEELS = ["numpy", "opencv-python", "pillow"]   # dependencies resolved below
PYODIDE_CORE = [
    "pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm",
    "python_stdlib.zip", "pyodide-lock.json",
]

ROOT = pathlib.Path(__file__).resolve().parent.parent
VENDOR = ROOT / "site" / "vendor"
CDN = f"https://cdn.jsdelivr.net/pyodide/v{PYODIDE_VERSION}/full/"


try:  # python.org builds on macOS ship without CA certificates
    import certifi
    SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL = ssl.create_default_context()


def get(url):
    print("  fetching", url)
    request = urllib.request.Request(url, headers={"User-Agent": "fetch-vendor"})
    with urllib.request.urlopen(request, timeout=120, context=SSL) as response:
        return response.read()


def npm_tarball(name, version):
    meta = json.loads(get(f"https://registry.npmjs.org/{name}/{version}"))
    data = get(meta["dist"]["tarball"])
    algo, digest = meta["dist"]["integrity"].split("-", 1)
    if base64.b64encode(hashlib.new(algo, data).digest()).decode() != digest:
        sys.exit(f"Integrity check failed for {name}@{version}")
    return tarfile.open(fileobj=io.BytesIO(data))


def extract(tar, member, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tar.extractfile(f"package/{member}") as src, open(target, "wb") as dst:
        shutil.copyfileobj(src, dst)


def main():
    if VENDOR.exists():
        shutil.rmtree(VENDOR)
    pyo = VENDOR / "pyodide"

    print("Pyodide", PYODIDE_VERSION)
    tar = npm_tarball("pyodide", PYODIDE_VERSION)
    for name in PYODIDE_CORE:
        extract(tar, name, pyo / name)
    lock = json.loads((pyo / "pyodide-lock.json").read_text())["packages"]
    needed, todo = set(), list(WHEELS)
    while todo:
        name = todo.pop()
        if name not in needed:
            needed.add(name)
            todo += lock[name]["depends"]
    for name in sorted(needed):
        info = lock[name]
        data = get(CDN + info["file_name"])
        if hashlib.sha256(data).hexdigest() != info["sha256"]:
            sys.exit(f"Checksum mismatch for {info['file_name']}")
        (pyo / info["file_name"]).write_bytes(data)

    print("pypdf", PYPDF_VERSION)
    meta = json.loads(get(f"https://pypi.org/pypi/pypdf/{PYPDF_VERSION}/json"))
    wheel = next(u for u in meta["urls"] if u["filename"].endswith(".whl"))
    data = get(wheel["url"])
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        sys.exit("Checksum mismatch for pypdf")
    (pyo / wheel["filename"]).write_bytes(data)
    (pyo / "pypdf-wheel.txt").write_text(wheel["filename"])

    print("PDF.js", PDFJS_VERSION)
    tar = npm_tarball("pdfjs-dist", PDFJS_VERSION)
    for name in ["build/pdf.min.mjs", "build/pdf.worker.min.mjs", "LICENSE"]:
        extract(tar, name, VENDOR / "pdfjs" / pathlib.Path(name).name)

    # What the page downloads before conversion can start, with sizes, so the
    # loading bar can show real progress. Pillow loads later, only if needed.
    preload = [pyo / n for n in PYODIDE_CORE] + [
        pyo / lock[n]["file_name"] for n in sorted(needed) if n != "pillow"] + [
        pyo / wheel["filename"]]
    (VENDOR / "files.json").write_text(json.dumps([
        {"path": str(f.relative_to(VENDOR.parent)), "size": f.stat().st_size} for f in preload]))

    total = sum(f.stat().st_size for f in VENDOR.rglob("*") if f.is_file())
    print(f"Done: {total / 1e6:.1f} MB in {VENDOR.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
