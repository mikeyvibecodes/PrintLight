#!/usr/bin/env python3
"""Benchmark native (and optionally browser) PDF/image conversion speed and size.

Usage:
    .venv/bin/python tests/bench.py
    .venv/bin/python tests/bench.py --browser --url http://127.0.0.1:8000/
"""
import argparse
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import time

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site" / "engine"))
sys.path.insert(0, str(ROOT / "tests"))

import fixtures as fx  # noqa: E402
import print_friendly as pf  # noqa: E402


def build_20page_pdf(src_path, dst_path):
    """Build a 20-page PDF with 74 distinct (unshared) images from full.pdf."""
    import pikepdf
    page_indices = list(range(9)) + list(range(9)) + [0, 1]
    out = pikepdf.new()
    total_imgs = 0
    for idx in page_indices:
        with pikepdf.open(src_path) as src_copy:
            page = src_copy.pages[idx]
            out.pages.append(page)
            total_imgs += len(page.get_images())
    out.save(dst_path)
    return total_imgs


def bench_native_file(name, data, runs=3, single_thread=False):
    # Warm up once
    if single_thread:
        job, tasks = pf.extract_pdf_job(data)
        res = [pf.process_image_task(raw, meta, 0.0, True) for raw, meta in tasks]
        out, report = pf.assemble_pdf_job(job, res)
    else:
        out, report = pf.convert_pdf_bytes(data)

    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        if single_thread:
            job, tasks = pf.extract_pdf_job(data)
            res = [pf.process_image_task(raw, meta, 0.0, True) for raw, meta in tasks]
            out, report = pf.assemble_pdf_job(job, res)
        else:
            out, report = pf.convert_pdf_bytes(data)
        times.append(time.perf_counter() - t0)
    med = sorted(times)[len(times) // 2]
    print(
        f"  {name:22s}: median={med:.3f}s (min={min(times):.3f}s) | "
        f"in={len(data)/1e6:5.2f} MB -> out={len(out)/1e6:5.2f} MB | images={len(report)}"
    )
    return med, out, report


def run_browser_bench(url, files, workers_list):
    script = r"""
import { chromium } from "./node_modules/playwright-core/index.mjs";
const cfg = JSON.parse(process.argv[1]);
const browser = await chromium.launch({ channel: "chrome", headless: true });

async function runOne(workers, file, warm) {
  const page = await browser.newPage({ viewport: { width: 1200, height: 800 } });
  page.on("pageerror", e => console.error("pageerror:", e.message));
  const sep = cfg.url.includes("?") ? "&" : "?";
  await page.goto(`${cfg.url}${sep}nosw&workers=${workers}`);
  if (warm) {
    await page.setInputFiles("#picker", cfg.warmupFile);
    await page.waitForSelector('.file[data-state="done"], .file[data-state="failed"]', { timeout: 120000 });
    if (workers > 1) await page.waitForTimeout(2500);
    await page.click("#clear");
  }
  const t0 = performance.now();
  await page.setInputFiles("#picker", file);
  await page.waitForSelector('.file[data-state="done"], .file[data-state="failed"]', { timeout: 300000 });
  const dt = (performance.now() - t0) / 1000;
  const state = await page.locator(".file").first().getAttribute("data-state");
  await page.close();
  return { dt, state };
}

for (const w of cfg.workers) {
  const parts = [];
  for (const f of cfg.files) {
    if (f.cold) {
      const r = await runOne(w, f.path, false);
      parts.push(`cold ${f.label}=${r.dt.toFixed(3)}s(${r.state})`);
    }
    if (f.warm) {
      const r = await runOne(w, f.path, true);
      parts.push(`warm ${f.label}=${r.dt.toFixed(3)}s(${r.state})`);
    }
  }
  console.log(`  workers=${w}: ${parts.join(" | ")}`);
}
await browser.close();
"""
    import json
    payload = json.dumps({
        "url": url,
        "warmupFile": str(ROOT / "samples" / "real.pdf"),
        "workers": workers_list,
        "files": files,
    })
    subprocess.run(["node", "--input-type=module", "-e", script, payload], cwd=str(ROOT), check=True)


def main():
    parser = argparse.ArgumentParser(description="Benchmark PrintLight conversion performance.")
    parser.add_argument("--browser", action="store_true", help="Also run headless Chrome benchmarks.")
    parser.add_argument("--url", default="http://127.0.0.1:8000/", help="Base URL of local server.")
    parser.add_argument("--workers", default="1,4", help="Comma-separated worker counts for --browser.")
    args = parser.parse_args()

    real_path = ROOT / "samples" / "real.pdf"
    full_path = ROOT / "samples" / "full.pdf"

    with tempfile.TemporaryDirectory() as tmp:
        p20_path = pathlib.Path(tmp) / "full-20p.pdf"
        has_real = real_path.exists()
        has_full = full_path.exists()

        print("=== Native Python (multi-threaded) ===")
        if has_real:
            bench_native_file("real.pdf (MT)", real_path.read_bytes())
        if has_full:
            bench_native_file("full.pdf (MT)", full_path.read_bytes())
            n20 = build_20page_pdf(full_path, p20_path)
            bench_native_file(f"20p/{n20}img (MT)", p20_path.read_bytes())

        print("\n=== Native Python (single-threaded) ===")
        if has_real:
            bench_native_file("real.pdf (1T)", real_path.read_bytes(), single_thread=True)
        if has_full:
            bench_native_file("full.pdf (1T)", full_path.read_bytes(), single_thread=True)

        # Standalone PNG image benchmark
        png_in = fx.png_bytes(fx.dark_with_screen(1200, 1200))
        pf.convert_image_bytes(png_in)
        t0 = time.perf_counter()
        png_out, _ = pf.convert_image_bytes(png_in)
        print(f"\n=== Native PNG image (1200x1200) ===\n  dark_with_screen.png  : {time.perf_counter()-t0:.3f}s | in={len(png_in)/1024:.1f} KB -> out={len(png_out)/1024:.1f} KB")

        if args.browser and has_real and has_full:
            print("\n=== Browser (Pyodide Web Workers) ===")
            wlist = [int(x) for x in args.workers.split(",") if x.strip()]
            files = [
                {"label": "real.pdf", "path": str(real_path), "cold": True, "warm": True},
                {"label": "full.pdf", "path": str(full_path), "cold": True, "warm": True},
                {"label": "20p", "path": str(p20_path), "cold": False, "warm": True},
            ]
            run_browser_bench(args.url, files, wlist)


if __name__ == "__main__":
    main()
