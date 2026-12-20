import * as pdfjs from "./vendor/pdfjs/pdf.min.mjs";
import { makeZip } from "./zip.js";
import { preloadConverter } from "./loader.js";

pdfjs.GlobalWorkerOptions.workerSrc = new URL("./vendor/pdfjs/pdf.worker.min.mjs", import.meta.url).href;

// ---- Settings (query parameters ?maxmb=, ?timeout= and ?workers= override them)
const params = new URLSearchParams(location.search);

function defaultWorkers() {
  const cores = navigator.hardwareConcurrency || 2;
  const mem = navigator.deviceMemory;   // GB on Chromium; undefined on Safari/Firefox
  const isCoarse = window.matchMedia?.("(pointer: coarse)")?.matches;
  if (mem !== undefined && mem <= 2) return 1;
  if ((mem !== undefined && mem <= 4) || isCoarse) {
    return Math.min(2, Math.max(1, Math.floor(cores / 2)));
  }
  return Math.min(4, Math.max(1, Math.floor(cores / 2)));
}

function resolveWorkers() {
  const raw = params.get("workers");
  if (raw !== null) {
    const n = Number(raw);
    if (Number.isFinite(n) && n >= 1) return Math.min(12, Math.floor(n));
  }
  return defaultWorkers();
}

const CONFIG = {
  maxBytes: Number(params.get("maxmb") || 50) * 1024 * 1024,
  timeoutMs: Number(params.get("timeout") || 180) * 1000,
  workers: resolveWorkers(),
};

const $ = (selector, root = document) => root.querySelector(selector);
const picker = $("#picker");
const drop = $("#drop");
const list = $("#files");
const filesSection = $("#files-section");
const loader = $("#loader");
const loaderText = $("#loader-text");
const loaderEta = $("#loader-eta");
const loaderFill = $("#loader-fill");
const loaderBar = $(".bar", loader);
const loaderNote = $("#loader-note");
const loaderRetry = $("#loader-retry");
const filesCount = $("#files-count");
const live = $("#live");
const template = $("#file-template");
const inkBox = $("#opt-ink");
const zipButton = $("#zip");
const INK_LEVEL = 0.35;

const items = [];        // {id, file, el, state, type, options, timer, ...}
let nextId = 1;
const pool = [];         // [{ index, role, worker, ready, failed, busy }]
let splitJob = null;     // active parallel PDF job coordinated by pool[0]
let helpersStarted = false;
let userHasAddedFiles = false;

// ---- Options -----------------------------------------------------------------
function readOptions() {
  return {
    flip: true,
    inkSaver: inkBox.checked ? INK_LEVEL : 0,
  };
}

function restoreOptions() {
  try {
    const saved = JSON.parse(localStorage.getItem("pf-options") || "null");
    if (!saved) return;
    inkBox.checked = Boolean(saved.inkSaver);
  } catch { /* storage unavailable: use defaults */ }
}

const sameOptions = (a, b) => a.flip === b.flip && a.inkSaver === b.inkSaver;

function onOptionsChange() {
  const options = readOptions();
  try { localStorage.setItem("pf-options", JSON.stringify(options)); } catch { /* ignore */ }
  let changed = false;
  for (const item of items) {
    if ((item.state === "done" || item.state === "failed") && item.options && !sameOptions(item.options, options) && !item.precheckFailed) {
      resetItem(item);
      changed = true;
    }
  }
  if (changed) {
    announce("Converting again with the new options");
    updateZip();
    pump();
  }
}

// ---- Worker pool lifecycle -----------------------------------------------------
function spawnSlot(index) {
  const role = index === 0 ? "full" : "helper";
  const slot = {
    index,
    role,
    worker: new Worker(new URL("./worker.js", import.meta.url), { type: "module" }),
    ready: false,
    failed: false,
    busy: null,
  };
  slot.worker.onmessage = (event) => onWorkerMessage(slot, event.data);
  slot.worker.onerror = (event) => onWorkerError(slot, event);
  slot.worker.postMessage({ type: "warmup", role });
  pool[index] = slot;
  return slot;
}

// Loading: download the runtime with byte progress, then start the workers
// (they read the same files from the cache). Download is 0-85% of the bar,
// start-up 85-100% (estimated at ~2.5 s, never shown as finished early).
const load = { phase: "idle", loaded: 0, total: 0, startedAt: 0, bootAt: 0, timer: null, error: false };

function startConverter() {
  if (load.phase !== "idle") return;
  load.phase = "download";
  load.startedAt = performance.now();
  load.error = false;
  preloadConverter((p) => { load.loaded = p.loaded; load.total = p.total; renderLoader(); })
    .then(() => {
      load.phase = "boot";
      load.bootAt = performance.now();
      ensurePrimaryWorker();
      renderLoader();
    })
    .catch((err) => {
      console.error("preload failed", err);
      load.phase = "idle";
      load.error = true;
      renderLoader();
    });
  clearInterval(load.timer);
  load.timer = setInterval(renderLoader, 250);
}

function renderLoader() {
  const ready = pool[0]?.ready;
  if (ready || load.phase === "ready") {
    load.phase = "ready";
    clearInterval(load.timer);
    if (!loader.hidden) {
      setBar(loaderBar, loaderFill, 1);
      setTimeout(() => { loader.hidden = true; }, 300);
    }
    return;
  }
  const waitingFiles = items.some((i) => i.state === "waiting" || i.state === "converting");
  loader.hidden = !(userHasAddedFiles && (waitingFiles || load.error));
  loader.classList.toggle("failed", load.error);
  loaderRetry.hidden = !load.error;
  if (load.error) {
    loaderText.textContent = "The converter could not be downloaded";
    loaderEta.textContent = "";
    loaderNote.textContent = "Check your connection and try again.";
    return;
  }
  const now = performance.now();
  if (load.phase === "download" && load.total) {
    const f = load.loaded / load.total;
    setBar(loaderBar, loaderFill, f * 0.85);
    loaderText.textContent = "Downloading the converter";
    loaderNote.textContent = `${mb(load.loaded)} of ${mb(load.total)} MB. Only the first time, then it works offline.`;
    const elapsed = (now - load.startedAt) / 1000;
    const speed = load.loaded / Math.max(elapsed, 0.001);
    loaderEta.textContent = elapsed > 1 && f > 0.02 ? etaText((load.total - load.loaded) / speed + 2.5) : "";
  } else if (load.phase === "boot") {
    const t = (now - load.bootAt) / 1000;
    setBar(loaderBar, loaderFill, 0.85 + 0.13 * Math.min(1, t / 2.5));
    loaderText.textContent = "Starting the converter";
    loaderNote.textContent = "Downloaded. Getting it ready to run.";
    loaderEta.textContent = t < 2.5 ? etaText(2.5 - t) : "almost ready";
  } else {
    loaderText.textContent = "Getting the converter ready";
    loaderEta.textContent = "";
  }
}

const mb = (bytes) => (bytes / 1e6).toFixed(1);

function etaText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${Math.max(1, Math.ceil(seconds))} s left`;
  return `${Math.ceil(seconds / 60)} min left`;
}

function setBar(bar, fill, fraction) {
  const pct = Math.max(0, Math.min(100, Math.round(fraction * 100)));
  fill.style.width = `${pct}%`;
  bar.setAttribute("aria-valuenow", String(pct));
}

function ensurePrimaryWorker() {
  if (load.phase !== "boot" && load.phase !== "ready") { startConverter(); return; }
  if (!pool[0] || pool[0].failed) {
    spawnSlot(0);
  }
}

function ensureHelperWorkers() {
  if (helpersStarted || CONFIG.workers <= 1) return;
  if (load.phase !== "boot" && load.phase !== "ready") return;   // not while downloading
  helpersStarted = true;
  for (let i = 1; i < CONFIG.workers; i++) {
    if (!pool[i] || pool[i].failed) {
      spawnSlot(i);
    }
  }
}

function replaceSlot(slot) {
  slot.worker?.terminate();
  return spawnSlot(slot.index);
}

function showEngineStatus(text) {
  if (text) { load.error = true; load.phase = "idle"; loaderText.textContent = text; }
  renderLoader();
}

function clearItemTimer(item) {
  if (item?.timer) {
    clearTimeout(item.timer);
    item.timer = null;
  }
}

function startItemTimer(item) {
  clearItemTimer(item);
  item.timer = setTimeout(() => onTimeout(item), CONFIG.timeoutMs);
}

function onWorkerError(slot, event) {
  console.error("worker error", event.message);
  const busy = slot.busy;
  slot.busy = null;
  replaceSlot(slot);
  if (!busy) {
    pump();
    return;
  }
  if (busy.kind === "image" && splitJob && busy.split === splitJob) {
    // Re-route this single image to coordinator fallback so conversion succeeds.
    completeSplitTask(splitJob, { index: busy.task.meta.index, fallback: true }, busy.task.meta.page);
    return;
  }
  if ((busy.kind === "extract" || busy.kind === "assemble") && splitJob && busy.split === splitJob) {
    const item = splitJob.item;
    abortSplitWorkers(splitJob);
    splitJob = null;
    clearItemTimer(item);
    finishFailed(item, null);
    pump();
    return;
  }
  if (busy.kind === "direct") {
    clearItemTimer(busy.item);
    finishFailed(busy.item, null);
    pump();
  }
}

function onWorkerMessage(slot, data) {
  if (data.type === "ready") {
    slot.ready = true;
    if (slot.index === 0) {
      renderLoader();
      if (CONFIG.workers > 1) ensureHelperWorkers();
    }
    pump();
    return;
  }

  if (data.type === "init-failed") {
    slot.failed = true;
    if (slot.index === 0) {
      showEngineStatus("The converter could not load. Check your connection and reload the page.");
      if (splitJob) {
        const item = splitJob.item;
        clearItemTimer(item);
        abortSplitWorkers(splitJob);
        splitJob = null;
        setFailed(item, "The converter could not load.");
      }
      for (const s of pool) {
        if (s?.busy?.kind === "direct") {
          const item = s.busy.item;
          s.busy = null;
          clearItemTimer(item);
          setFailed(item, "The converter could not load.");
        }
      }
      for (const item of items) {
        if (item.state === "waiting") setFailed(item, "The converter could not load.");
      }
    }
    pump();
    return;
  }

  if (data.type === "started") {
    const busy = slot.busy;
    const item = busy?.kind === "direct" ? busy.item : (busy?.kind === "extract" ? busy.split.item : null);
    if (item && data.id === item.id) {
      startItemTimer(item);
      item.startedAt = performance.now();
      setProgress(item, 0.02, item.type === "image" ? "Converting the image" : "Reading the PDF");
    }
    return;
  }

  if (data.type === "extracted") {
    const busy = slot.busy;
    if (!busy || busy.kind !== "extract" || busy.split !== splitJob || data.id !== splitJob.item.id) {
      // Stale result (e.g. cancelled)
      slot.worker.postMessage({ type: "abort-pdf", id: data.id });
      return;
    }
    slot.busy = null;
    const job = splitJob;
    job.pageCount = data.pageCount;
    job.hasFallbacks = data.hasFallbacks;
    job.totalTasks = data.tasks.length;
    job.queue = data.tasks;
    job.remainingPerPage = new Array(data.pageCount + 1).fill(0);
    for (const t of data.tasks) {
      job.remainingPerPage[t.meta.page] += 1;
    }
    job.nextPage = 1;
    job.phase = "processing";
    setProgress(job.item, 0.05, imagesText(0, job.totalTasks));
    emitSplitProgress(job);
    if (job.totalTasks === 0) {
      triggerSplitAssemble(job);
    } else {
      pump();
    }
    return;
  }

  if (data.type === "image-done") {
    const busy = slot.busy;
    if (!busy || busy.kind !== "image") return;
    slot.busy = null;
    const job = busy.split;
    if (job !== splitJob || data.id !== job.item.id) {
      pump();
      return;
    }
    completeSplitTask(job, data.result, busy.task.meta.page);
    return;
  }

  if (data.type === "progress") {
    const busy = slot.busy;
    if (busy?.kind === "direct" && data.id === busy.item.id) {
      setProgress(busy.item, 0.05 + 0.9 * (data.page - 1) / data.count, `Page ${data.page} of ${data.count}`);
    }
    return;
  }

  if (data.type === "done") {
    const busy = slot.busy;
    if (!busy) return;
    if (busy.kind === "assemble" && busy.split === splitJob && data.id === splitJob.item.id) {
      slot.busy = null;
      const item = splitJob.item;
      splitJob = null;
      clearItemTimer(item);
      finishDone(item, data.out, data.report, data.kind);
      pump();
      return;
    }
    if (busy.kind === "direct" && data.id === busy.item.id) {
      slot.busy = null;
      const item = busy.item;
      clearItemTimer(item);
      finishDone(item, data.out, data.report, data.kind);
      pump();
    }
    return;
  }

  if (data.type === "failed") {
    const busy = slot.busy;
    if (!busy) return;
    if ((busy.kind === "extract" || busy.kind === "assemble") && busy.split === splitJob && data.id === splitJob.item.id) {
      slot.busy = null;
      const item = splitJob.item;
      abortSplitWorkers(splitJob);
      splitJob = null;
      clearItemTimer(item);
      finishFailed(item, data.error);
      pump();
      return;
    }
    if (busy.kind === "direct" && data.id === busy.item.id) {
      slot.busy = null;
      const item = busy.item;
      clearItemTimer(item);
      finishFailed(item, data.error);
      pump();
    }
  }
}

function emitSplitProgress(job) {
  while (job.nextPage <= job.pageCount && job.remainingPerPage[job.nextPage] === 0) job.nextPage++;
  if (job.totalTasks) {
    const done = job.results.length;
    setProgress(job.item, 0.05 + 0.9 * done / job.totalTasks, imagesText(done, job.totalTasks));
  }
}

function imagesText(done, total) {
  return total === 1 ? "Converting 1 screenshot" : `Converting screenshots · ${done} of ${total}`;
}

function setProgress(item, fraction, text) {
  const box = $(".progress", item.el);
  box.hidden = false;
  setBar($(".bar", box), $(".bar > span", box), fraction);
  const elapsed = item.startedAt ? (performance.now() - item.startedAt) / 1000 : 0;
  const left = fraction > 0.08 && elapsed > 0.6 ? elapsed * (1 - fraction) / fraction : NaN;
  const eta = left >= 1 ? ` · ${etaText(left)}` : "";
  $(".progress-text", item.el).textContent = text + eta;
}

function hideProgress(item) {
  $(".progress", item.el).hidden = true;
}

function completeSplitTask(job, result, page) {
  job.results.push(result);
  job.inFlight -= 1;
  job.remainingPerPage[page] -= 1;
  emitSplitProgress(job);
  if (job.queue.length === 0 && job.inFlight === 0) {
    triggerSplitAssemble(job);
  } else {
    pump();
  }
}

function triggerSplitAssemble(job) {
  if (job.phase === "assembling") return;
  const coord = job.coordinator;
  if (coord.busy) return;   // wait until coordinator finishes its current image task
  job.phase = "assembling";
  setProgress(job.item, 0.96, "Saving the PDF");
  coord.busy = { kind: "assemble", split: job };
  const transfers = [];
  for (const r of job.results) {
    if (r.changed && r.data) transfers.push(r.data.buffer);
  }
  coord.worker.postMessage(
    { type: "assemble-pdf", id: job.item.id, results: job.results, hasFallbacks: job.hasFallbacks },
    transfers,
  );
}

function abortSplitWorkers(job) {
  for (const s of pool) {
    if (!s || !s.busy) continue;
    if (s.busy.split === job) {
      s.busy = null;
      replaceSlot(s);
    }
  }
  if (job.coordinator && !job.coordinator.failed) {
    job.coordinator.worker.postMessage({ type: "abort-pdf", id: job.item.id });
  }
}

function onTimeout(item) {
  if (item.state !== "converting") return;
  clearItemTimer(item);
  const secs = CONFIG.timeoutMs / 1000;
  const limit = secs >= 60 ? `${Math.round(secs / 60)} minutes` : `${secs} second${secs === 1 ? "" : "s"}`;
  setFailed(item, `This file took longer than ${limit} and was stopped. Try a smaller file.`);
  if (splitJob && splitJob.item === item) {
    const job = splitJob;
    splitJob = null;
    abortSplitWorkers(job);
  } else {
    for (const s of pool) {
      if (s?.busy?.kind === "direct" && s.busy.item === item) {
        s.busy = null;
        replaceSlot(s);
      }
    }
  }
  pump();
}

// ---- Queue -----------------------------------------------------------------------
function findIdleSlot(requireReady = true) {
  for (const s of pool) {
    if (s && !s.failed && !s.busy && (!requireReady || s.ready)) return s;
  }
  return null;
}

function pump() {
  if (!pool[0] || pool[0].failed) return;

  // 1. Keep all ready workers fed with tasks from an active split PDF job.
  if (splitJob && splitJob.phase === "processing") {
    while (splitJob.queue.length > 0) {
      const slot = findIdleSlot(true);
      if (!slot) break;
      const task = splitJob.queue.shift();
      splitJob.inFlight += 1;
      slot.busy = { kind: "image", split: splitJob, task };
      slot.worker.postMessage(
        {
          type: "process-image",
          id: splitJob.item.id,
          bytes: task.rawBytes.buffer,
          meta: task.meta,
          options: splitJob.item.options,
        },
        [task.rawBytes.buffer],
      );
    }
    if (splitJob.queue.length === 0 && splitJob.inFlight === 0) {
      triggerSplitAssemble(splitJob);
    }
    // Don't starve an active split PDF; if tasks are still queued, wait.
    if (splitJob && splitJob.queue.length > 0) return;
  }

  // 2. Dispatch waiting files.
  while (true) {
    const item = items.find((i) => i.state === "waiting");
    if (!item) return;

    // Multi-worker split PDF path on pool[0]
    if (item.type === "pdf" && CONFIG.workers > 1 && !splitJob && !pool[0].busy) {
      ensureHelperWorkers();
      startSplitPdf(pool[0], item);
      continue;
    }

    // Direct conversion on any idle worker (used when workers===1, for image files,
    // or for additional files while pool[0] is busy and no split tasks are queued).
    let slot = null;
    if (CONFIG.workers === 1) {
      slot = !pool[0].busy ? pool[0] : null;
    } else if (!splitJob || splitJob.phase === "assembling") {
      slot = findIdleSlot(true) || (!pool[0].busy && !pool[0].ready ? pool[0] : null);
    } else if (item.type === "image") {
      slot = findIdleSlot(true);
    }
    if (!slot) return;
    startDirectConvert(slot, item);
  }
}

async function startSplitPdf(coord, item) {
  item.options = readOptions();
  setStatus(item, "converting", "Converting", false);
  if (!coord.ready) setProgress(item, 0, "Waiting for the converter to start");
  const job = {
    item,
    coordinator: coord,
    pageCount: 0,
    hasFallbacks: false,
    totalTasks: 0,
    queue: [],
    results: [],
    inFlight: 0,
    remainingPerPage: [],
    nextPage: 1,
    phase: "extracting",
  };
  splitJob = job;
  coord.busy = { kind: "extract", split: job };
  try {
    const bytes = await item.file.arrayBuffer();
    if (splitJob !== job || item.state !== "converting") return;
    coord.worker.postMessage(
      { type: "extract-pdf", id: item.id, bytes, options: item.options },
      [bytes],
    );
  } catch {
    if (splitJob === job) {
      coord.busy = null;
      splitJob = null;
      setFailed(item, "This file could not be read.");
      pump();
    }
  }
}

async function startDirectConvert(slot, item) {
  item.options = readOptions();
  setStatus(item, "converting", "Converting", false);
  if (!slot.ready) setProgress(item, 0, "Waiting for the converter to start");
  slot.busy = { kind: "direct", item };
  try {
    const bytes = await item.file.arrayBuffer();
    if (slot.busy?.item !== item || item.state !== "converting") return;
    slot.worker.postMessage(
      { type: "convert", id: item.id, bytes, options: item.options },
      [bytes],
    );
  } catch {
    if (slot.busy?.item === item) {
      slot.busy = null;
      setFailed(item, "This file could not be read.");
      pump();
    }
  }
}

async function addFiles(fileList) {
  const files = [...fileList];
  if (!files.length) return;
  userHasAddedFiles = true;
  ensurePrimaryWorker();
  renderLoader();
  if (CONFIG.workers > 1 && files.length > 1) ensureHelperWorkers();
  filesSection.hidden = false;
  const added = [];
  for (const file of files) {
    const item = { id: nextId++, file, state: "waiting", timer: null };
    item.el = template.content.firstElementChild.cloneNode(true);
    $(".file-name", item.el).textContent = file.name;
    $(".file-size", item.el).textContent = formatSize(file.size);
    wireItem(item);
    list.append(item.el);
    items.push(item);
    added.push(item);
  }
  for (const item of added) {
    const { type, problem } = await sniff(item.file);
    item.type = type;
    if (problem) { item.precheckFailed = true; setFailed(item, problem); }
    else if (type === "pdf" && CONFIG.workers > 1 && item.file.size >= 512 * 1024) ensureHelperWorkers();
  }
  announce(`${files.length} file${files.length === 1 ? "" : "s"} added`);
  updateCount();
  renderLoader();
  pump();
}

async function sniff(file) {
  if (file.size === 0) return { problem: "This file is empty." };
  if (file.size > CONFIG.maxBytes) return { problem: `This file is over ${formatSize(CONFIG.maxBytes)}.` };
  const head = new Uint8Array(await file.slice(0, 1024).arrayBuffer());
  const text = new TextDecoder("latin1").decode(head);
  if (text.includes("%PDF-")) return { type: "pdf" };
  const starts = (...bytes) => bytes.every((b, i) => head[i] === b);
  if (starts(0x89, 0x50, 0x4e, 0x47) || starts(0xff, 0xd8, 0xff) || starts(0x47, 0x49, 0x46, 0x38) ||
      starts(0x42, 0x4d) || (text.startsWith("RIFF") && text.slice(8, 12) === "WEBP") ||
      starts(0x49, 0x49, 0x2a, 0x00) || starts(0x4d, 0x4d, 0x00, 0x2a)) {
    return { type: "image" };
  }
  if (/\.(heic|heif)$/i.test(file.name)) return { problem: "HEIC photos are not supported. Export them as JPEG or PNG first." };
  return { problem: "This file is not a PDF or a supported image (PNG, JPEG, WebP)." };
}

// ---- Item states -------------------------------------------------------------------
function setStatus(item, state, text, speak = true) {
  item.state = state;
  item.el.dataset.state = state;
  $(".status-text", item.el).textContent = text;
  if (state !== "converting") hideProgress(item);
  if (state !== "done") $(".download", item.el).hidden = true;
  updateCount();
  if (speak) announce(`${item.file.name}: ${text}`);
}

function updateCount() {
  const done = items.filter((i) => i.state === "done").length;
  filesCount.textContent = items.length > 1 ? `· ${done} of ${items.length} done` : "";
}

function setMessage(item, text) {
  const msg = $(".file-message", item.el);
  msg.hidden = !text;
  msg.textContent = text || "";
}

function setFailed(item, reason) {
  clearItemTimer(item);
  setStatus(item, "failed", "Failed", false);
  setMessage(item, reason);
  announce(`${item.file.name}: failed. ${reason}`);
}

function finishFailed(item, error) {
  setFailed(item, error || "Something went wrong while converting this file.");
}

function resetItem(item) {
  clearItemTimer(item);
  releaseResult(item);
  setMessage(item, "");
  $(".result", item.el).hidden = true;
  setStatus(item, "waiting", "Waiting", false);
}

function releaseResult(item) {
  for (const url of [item.url, item.beforeUrl]) if (url) URL.revokeObjectURL(url);
  item.before?.destroy?.();
  item.after?.destroy?.();
  Object.assign(item, { url: null, beforeUrl: null, before: null, after: null, blob: null });
}

async function finishDone(item, out, report, kind) {
  const total = report.length;
  const changed = report.filter((e) => !e.kind.startsWith("skipped")).length;
  const ink = report.filter((e) => e.ink_before !== undefined);
  const px = (e) => e.width * e.height;
  const before = ink.reduce((s, e) => s + e.ink_before * px(e), 0);
  const after = ink.reduce((s, e) => s + e.ink_after * px(e), 0);
  const saving = before > 0 ? Math.round((1 - after / before) * 100) : 0;

  const parts = [];
  if (item.options.flip) {
    if (changed === 0) parts.push("No dark screenshots found, so none were changed.");
    else if (kind === "png") parts.push("Made light.");
    else parts.push(`${changed} dark screenshot${changed === 1 ? "" : "s"} made light.`);
  }
  if (item.options.inkSaver) parts.push("Black printed as grey.");
  if (saving >= 5) parts.push(`Needs about ${saving}% less ink.`);
  if (!parts.length) parts.push("No options selected, so nothing was changed.");
  setStatus(item, "done", "Done", false);
  setMessage(item, parts.join(" "));
  announce(`${item.file.name}: done. ${parts.join(" ")}`);

  const ext = kind === "png" ? "png" : "pdf";
  item.blob = new Blob([out], { type: kind === "png" ? "image/png" : "application/pdf" });
  item.url = URL.createObjectURL(item.blob);
  item.outName = `${cleanName(item.file.name)} - Print Friendly.${ext}`;
  const link = $(".download", item.el);
  link.href = item.url;
  link.download = item.outName;
  link.textContent = `Download ${ext.toUpperCase()}`;
  link.hidden = false;
  link.setAttribute("aria-label", `Download ${item.outName}`);

  item.page = 1;
  item.kind = kind;
  try {
    if (kind === "png") {
      item.beforeUrl = URL.createObjectURL(item.file);
    } else {
      const [beforeBuf, afterBuf] = await Promise.all([
        item.file.arrayBuffer(),
        Promise.resolve(out.slice()),
      ]);
      const [beforeDoc, afterDoc] = await Promise.all([
        pdfjs.getDocument({ data: new Uint8Array(beforeBuf) }).promise,
        pdfjs.getDocument({ data: afterBuf }).promise,
      ]);
      if (item.state !== "done") {
        beforeDoc.destroy();
        afterDoc.destroy();
        return;
      }
      item.before = beforeDoc;
      item.after = afterDoc;
    }
  } catch (err) {
    console.error("preview failed", err);
  }
  if (item.state !== "done") return;
  $(".pager", item.el).hidden = kind === "png" || !item.after || item.after.numPages < 2;
  $(".result", item.el).hidden = false;
  renderPreview(item);
  updateZip();
  if (!sameOptions(item.options, readOptions()) && !item.precheckFailed) {
    resetItem(item);
    updateZip();
    pump();
  }
}

// ---- Previews ----------------------------------------------------------------------
function wireItem(item) {
  const el = item.el;
  $(".pager", el).setAttribute("aria-label", `Pages of ${item.file.name}`);
  $(".prev", el).onclick = () => { if (item.page > 1) { item.page--; renderPreview(item); } };
  $(".next", el).onclick = () => { if (item.after && item.page < item.after.numPages) { item.page++; renderPreview(item); } };
  for (const view of ["before", "after"]) {
    $(`.view-${view}`, el).onclick = () => {
      $(".compare", el).dataset.view = view;
      $(".view-before", el).setAttribute("aria-pressed", String(view === "before"));
      $(".view-after", el).setAttribute("aria-pressed", String(view === "after"));
      renderPreview(item);
    };
  }
}

function renderPreview(item) {
  if (item.state !== "done") return;
  const [beforeSheet, afterSheet] = [$(".fig-before .sheet", item.el), $(".fig-after .sheet", item.el)];
  if (item.kind === "png") {
    showImage(beforeSheet, item.beforeUrl, "Before");
    showImage(afterSheet, item.url, "After");
    return;
  }
  if (!item.after) return;
  const count = item.after.numPages;
  $(".page-label", item.el).textContent = `Page ${item.page} of ${count}`;
  $(".prev", item.el).disabled = item.page <= 1;
  $(".next", item.el).disabled = item.page >= count;
  const token = (item.renderToken = (item.renderToken || 0) + 1);
  renderPage(item.before, item.page, beforeSheet, "Before", token, item);
  renderPage(item.after, item.page, afterSheet, "After", token, item);
}

function showImage(sheet, url, label) {
  let img = $("img", sheet);
  if (!img) { sheet.replaceChildren((img = document.createElement("img"))); }
  img.src = url;
  img.alt = `${label} preview`;
}

async function renderPage(doc, number, sheet, label, token, item) {
  if (!doc || sheet.offsetParent === null) return;   // hidden on narrow screens
  const page = await doc.getPage(number);
  if (token !== item.renderToken) return;
  const cssWidth = sheet.clientWidth || 300;
  const base = page.getViewport({ scale: 1 });
  const ratio = Math.min(window.devicePixelRatio || 1, 2);
  const viewport = page.getViewport({ scale: (cssWidth / base.width) * ratio });
  const scratch = document.createElement("canvas");
  scratch.width = Math.floor(viewport.width);
  scratch.height = Math.floor(viewport.height);
  await page.render({ canvas: scratch, canvasContext: scratch.getContext("2d"), viewport }).promise;
  if (token !== item.renderToken) return;
  scratch.setAttribute("role", "img");
  scratch.setAttribute("aria-label", `${label}, page ${number}`);
  sheet.replaceChildren(scratch);
}

let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => items.forEach(renderPreview), 200);
});

// ---- Download all ----------------------------------------------------------------------
function updateZip() {
  zipButton.hidden = items.filter((i) => i.state === "done" && i.blob).length < 2;
}

async function downloadZip() {
  const done = items.filter((i) => i.state === "done" && i.blob);
  const used = new Set();
  const entries = [];
  for (const item of done) {
    let name = item.outName;
    for (let n = 2; used.has(name.toLowerCase()); n++) name = item.outName.replace(/(\.\w+)$/, ` (${n})$1`);
    used.add(name.toLowerCase());
    entries.push({ name, data: new Uint8Array(await item.blob.arrayBuffer()) });
  }
  const url = URL.createObjectURL(makeZip(entries));
  const a = Object.assign(document.createElement("a"), { href: url, download: "Print Friendly files.zip" });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  announce(`Downloading ${entries.length} files as a ZIP`);
}

// ---- Helpers -----------------------------------------------------------------------------
function cleanName(name) {
  const stem = name.replace(/\.(pdf|png|jpe?g|webp|gif|bmp|tiff?)$/i, "")
    .replace(/[\u0000-\u001f\u007f<>:"/\\|?*]+/g, " ")
    .replace(/\s+/g, " ").trim().slice(0, 150);
  return stem || "document";
}

function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  const mb = bytes / 1024 / 1024;
  return `${Number.isInteger(mb) ? mb : mb.toFixed(1)} MB`;
}

function announce(text) {
  live.textContent = "";
  requestAnimationFrame(() => { live.textContent = text; });
}

function clearAll() {
  for (const item of items) {
    clearItemTimer(item);
    releaseResult(item);
  }
  if (splitJob) {
    const job = splitJob;
    splitJob = null;
    abortSplitWorkers(job);
  }
  for (const s of pool) {
    if (s?.busy) {
      s.busy = null;
      replaceSlot(s);
    }
  }
  items.length = 0;
  list.replaceChildren();
  filesSection.hidden = true;
  renderLoader();
  announce("All files cleared");
  picker.focus();
}

// ---- Events ----------------------------------------------------------------------------
restoreOptions();
picker.addEventListener("change", () => { addFiles(picker.files); picker.value = ""; });
$("#clear").addEventListener("click", clearAll);
zipButton.addEventListener("click", downloadZip);
inkBox.addEventListener("change", onOptionsChange);
$("#limit-note").textContent = `PDF, PNG, JPEG or WebP, up to ${formatSize(CONFIG.maxBytes)}.`;
loaderRetry.addEventListener("click", () => { load.error = false; startConverter(); renderLoader(); });

// Light / dark: follows the system until the visitor picks one.
const themeButton = $("#theme-toggle");
const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
const isDark = () => (document.documentElement.dataset.theme || (systemDark.matches ? "dark" : "light")) === "dark";
function syncThemeButton() {
  themeButton.setAttribute("aria-label", isDark() ? "Switch to light mode" : "Switch to dark mode");
}
themeButton.addEventListener("click", () => {
  const next = isDark() ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("pf-theme", next); } catch { /* ignore */ }
  syncThemeButton();
});
systemDark.addEventListener?.("change", syncThemeButton);
syncThemeButton();

for (const type of ["dragenter", "dragover"]) {
  window.addEventListener(type, (e) => {
    if (!e.dataTransfer?.types?.includes("Files")) return;
    e.preventDefault();
    drop.classList.add("dragging");
  });
}
window.addEventListener("dragleave", (e) => { if (!e.relatedTarget) drop.classList.remove("dragging"); });
window.addEventListener("drop", (e) => {
  if (!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  drop.classList.remove("dragging");
  addFiles(e.dataTransfer.files);
});

// Start downloading and warming the converter right away, unless the visitor
// asked to save data; then it starts when the first file is added.
const saveData = navigator.connection?.saveData || /(^|-)2g$/.test(navigator.connection?.effectiveType || "");
if (!saveData) startConverter();

// Offline support: cache the site and converter after the first visit.
if ("serviceWorker" in navigator && !params.has("nosw")) {
  const hadController = Boolean(navigator.serviceWorker.controller);
  navigator.serviceWorker.register("sw.js").then((reg) => {
    // A tab left open checks for a new version when it comes back into view.
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") reg.update().catch(() => {});
    });
  }).catch((err) => console.warn("service worker", err));
  // A new version took over: reload to get it, but never while files are listed.
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (hadController && !userHasAddedFiles && items.length === 0) location.reload();
  });
}
