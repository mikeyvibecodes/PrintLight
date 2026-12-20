// End-to-end tests in a real browser (system Chrome, headless).
// Run:  npm run test:e2e   (needs .venv with the Python test deps, see README)
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { spawn, execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const PY = process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
const PORT = 8800 + Math.floor(Math.random() * 100);
const BASE = `http://127.0.0.1:${PORT}/`;
let server, browser, dir;

before(async () => {
  dir = mkdtempSync(path.join(tmpdir(), "pf-e2e-"));
  execFileSync(PY, [path.join(ROOT, "tests/fixtures.py"), dir]);
  server = spawn(PY, [path.join(ROOT, "serve.py")], { env: { ...process.env, PORT: String(PORT), QUIET: "1" }, stdio: "ignore" });
  for (let i = 0; i < 50; i++) {
    try { if ((await fetch(BASE)).ok) break; } catch { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 100));
  }
  browser = await chromium.launch({ channel: process.env.CHROME_CHANNEL || "chrome", headless: true });
});

after(async () => {
  await browser?.close();
  server?.kill();
  rmSync(dir, { recursive: true, force: true });
});

const fixture = (name) => path.join(dir, name);

async function openPage(query = "", viewport = { width: 360, height: 780 }) {
  const context = await browser.newContext({ viewport, acceptDownloads: true });
  const page = await context.newPage();
  const foreign = [];
  page.on("request", (r) => { if (!r.url().startsWith(BASE) && !r.url().startsWith("blob:") && !r.url().startsWith("data:")) foreign.push(r.url()); });
  page.on("pageerror", (e) => console.error("pageerror:", e.message));
  await page.goto(`${BASE}?nosw${query}`);
  return { page, context, foreign };
}

async function waitFinished(page, count = 1) {
  await page.waitForFunction(
    (n) => document.querySelectorAll('.file[data-state="done"], .file[data-state="failed"]').length >= n,
    count, { timeout: 180000 });
}

const fileText = (page, i = 0) => page.locator(".file").nth(i).innerText();

test("converts a dark PDF on a phone-sized screen, previews and downloads it", async () => {
  const { page, context, foreign } = await openPage();
  await page.setInputFiles("#picker", fixture("dark-screen.pdf"));
  await waitFinished(page);
  const text = await fileText(page);
  assert.match(text, /Done/);
  assert.match(text, /2 dark screenshots made light/);
  await page.waitForSelector(".fig-after canvas");
  assert.equal(await page.locator(".page-label").textContent(), "Page 1 of 2");
  await page.click(".next");
  await page.waitForFunction(() => document.querySelector(".page-label").textContent === "Page 2 of 2");
  await page.click(".view-before");
  await page.waitForSelector(".fig-before canvas");

  const [download] = await Promise.all([page.waitForEvent("download"), page.click(".download")]);
  assert.equal(download.suggestedFilename(), "dark-screen - Print Friendly.pdf");
  const out = path.join(dir, "out.pdf");
  await download.saveAs(out);
  // Same pixels as the native engine, same structure as the input.
  const check = execFileSync(PY, ["-c", `
import sys, io; sys.path[:0] = ["${ROOT}/site/engine", "${ROOT}/tests"]
from test_engine import images_of
from print_friendly import convert_pdf_bytes
from pypdf import PdfReader
import numpy as np
src = open("${fixture("dark-screen.pdf")}", "rb").read(); got = open("${out}", "rb").read()
want, _ = convert_pdf_bytes(src)
assert len(PdfReader(io.BytesIO(got)).pages) == 2
assert all(np.array_equal(a, b) for a, b in zip(images_of(got), images_of(want)))
assert PdfReader(io.BytesIO(got)).pages[0].extract_text() == PdfReader(io.BytesIO(src)).pages[0].extract_text()
print("ok")`]).toString().trim();
  assert.equal(check, "ok");

  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  assert.ok(overflow <= 0, `no horizontal scroll at 360px (overflow ${overflow}px)`);
  assert.deepEqual(foreign, [], "no requests to other origins");
  await context.close();
});

test("light PDF says nothing was changed", async () => {
  const { page, context } = await openPage();
  await page.setInputFiles("#picker", fixture("light.pdf"));
  await waitFinished(page);
  assert.match(await fileText(page), /No dark screenshots found, so none were changed/);
  await context.close();
});

test("rejects non-PDF, empty, password-protected and oversized files with reasons", async () => {
  const { page, context } = await openPage("&maxmb=0.05");
  await page.setInputFiles("#picker", [fixture("not-a-pdf.pdf"), fixture("empty.pdf"), fixture("password.pdf"), fixture("big-dark.pdf")]);
  await waitFinished(page, 4);
  assert.match(await fileText(page, 0), /Failed[\s\S]*not a PDF or a supported image/);
  assert.match(await fileText(page, 1), /Failed[\s\S]*empty/);
  assert.match(await fileText(page, 2), /Failed[\s\S]*password protected/);
  assert.match(await fileText(page, 3), /Failed[\s\S]*over 51 KB/);
  await context.close();
});

test("a timed-out conversion is stopped and the next one still works", async () => {
  const { page, context } = await openPage("&timeout=1");
  await page.setInputFiles("#picker", [fixture("big-dark.pdf"), fixture("dark-flat.pdf")]);
  await waitFinished(page, 2);
  assert.match(await fileText(page, 0), /Failed[\s\S]*longer than 1 second\b/);
  assert.match(await fileText(page, 1), /Done/);
  await context.close();
});

test("images, ink saver, convert-again and ZIP download", async () => {
  const { page, context, foreign } = await openPage("", { width: 1280, height: 900 });
  await page.click("label[for=opt-ink]");
  await page.setInputFiles("#picker", [fixture("dark.png"), fixture("dark.jpg")]);
  await waitFinished(page, 2);
  assert.match(await fileText(page, 0), /Made light\.[\s\S]*Black printed as grey/);
  assert.match(await fileText(page, 1), /Download PNG/);
  await page.waitForSelector(".fig-before img");

  const [png] = await Promise.all([page.waitForEvent("download"), page.locator(".download").nth(1).click()]);
  assert.equal(png.suggestedFilename(), "dark - Print Friendly.png");
  const pngPath = path.join(dir, "out.png");
  await png.saveAs(pngPath);
  const min = execFileSync(PY, ["-c", `from PIL import Image; import numpy as np; print(np.array(Image.open("${pngPath}").convert("RGB")).min())`]).toString().trim();
  assert.ok(Number(min) >= 88, `nothing darker than the grey (min ${min})`);

  await page.click("label[for=opt-ink]");   // switching off redoes finished files
  await page.waitForFunction(() => document.querySelectorAll('.file[data-state="done"]').length === 2 &&
    ![...document.querySelectorAll(".file-message")].some((m) => m.textContent.includes("grey")), null, { timeout: 120000 });

  const [zip] = await Promise.all([page.waitForEvent("download"), page.click("#zip")]);
  assert.equal(zip.suggestedFilename(), "Print Friendly files.zip");
  const zipPath = path.join(dir, "all.zip");
  await zip.saveAs(zipPath);
  const names = execFileSync(PY, ["-c", `import zipfile; z = zipfile.ZipFile("${zipPath}"); assert z.testzip() is None; print("|".join(z.namelist()))`]).toString().trim();
  assert.equal(names, "dark - Print Friendly.png|dark - Print Friendly (2).png");
  assert.deepEqual(foreign, []);
  await context.close();
});

test("works with the keyboard: the file picker is reachable and labelled", async () => {
  const { page, context } = await openPage();
  let focused = "";
  for (let i = 0; i < 6 && focused !== "picker"; i++) {   // skip link, logo, theme, picker
    await page.keyboard.press("Tab");
    focused = await page.evaluate(() => document.activeElement.id);
  }
  assert.equal(focused, "picker");
  const label = await page.evaluate(() => document.querySelector("#picker").labels[0].textContent);
  assert.equal(label, "Choose files");
  await context.close();
});

test("light and dark themes, with a toggle that is remembered", async () => {
  const context = await browser.newContext({ colorScheme: "dark", viewport: { width: 360, height: 780 } });
  const page = await context.newPage();
  await page.goto(`${BASE}?nosw`);
  const bg = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  assert.equal(await bg(), "rgb(22, 22, 22)", "follows the system dark mode");
  await page.click("#theme-toggle");
  assert.equal(await bg(), "rgb(250, 250, 249)");
  await page.reload();
  assert.equal(await bg(), "rgb(250, 250, 249)", "choice is remembered");
  await context.close();
});

test("serves security headers that block sending data elsewhere", async () => {
  const res = await fetch(BASE);
  assert.match(res.headers.get("content-security-policy"), /connect-src 'self'/);
  assert.ok(readFileSync(path.join(ROOT, "site/vendor/pyodide/pyodide.asm.wasm")).length > 1e6);
});
