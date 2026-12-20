// Runs print_friendly.py inside the browser with Pyodide (Python on WebAssembly).
// The PDF never leaves this device: it arrives here from the page, is converted
// in memory and is posted back.
import { loadPyodide } from "./vendor/pyodide/pyodide.mjs";

const base = new URL("./", import.meta.url);
let ready = null;
let pyodideInstance = null;
let hasPypdf = false;
let hasPillow = false;
let pypdfPromise = null;
let pillowPromise = null;
let wheelNamePromise = null;

function getWheelName() {
  wheelNamePromise ??= fetch(new URL("vendor/pyodide/pypdf-wheel.txt", base))
    .then((r) => r.text())
    .then((t) => t.trim());
  return wheelNamePromise;
}

async function ensurePypdf() {
  if (hasPypdf) return;
  pypdfPromise ??= (async () => {
    const wheel = await getWheelName();
    await pyodideInstance.loadPackage(
      [new URL(`vendor/pyodide/${wheel}`, base).href],
      { messageCallback: () => {}, errorCallback: (m) => console.warn(m) },
    );
    hasPypdf = true;
  })();
  try {
    await pypdfPromise;
  } catch (err) {
    pypdfPromise = null;
    throw err;
  }
}

async function ensurePillow() {
  if (hasPillow) return;
  pillowPromise ??= (async () => {
    await pyodideInstance.loadPackage(
      ["pillow"],
      { messageCallback: () => {}, errorCallback: (m) => console.warn(m) },
    );
    hasPillow = true;
  })();
  try {
    await pillowPromise;
  } catch (err) {
    pillowPromise = null;
    throw err;
  }
}

function isPdfBytes(u8) {
  const limit = Math.min(u8.length, 1024);
  for (let i = 0; i <= limit - 5; i++) {
    if (
      u8[i] === 0x25 &&     // %
      u8[i + 1] === 0x50 && // P
      u8[i + 2] === 0x44 && // D
      u8[i + 3] === 0x46 && // F
      u8[i + 4] === 0x2d    // -
    ) {
      return true;
    }
  }
  return false;
}

async function init(role = "full") {
  const enginePromise = fetch(new URL("engine/print_friendly.py", base), { cache: "no-cache" }).then((r) => r.text());
  const wheelPromise = role === "full" ? getWheelName() : Promise.resolve(null);

  const [pyodide, engine, wheel] = await Promise.all([
    loadPyodide({
      indexURL: new URL("vendor/pyodide/", base).href,
      stdout: () => {},
      stderr: (line) => console.warn(line),
    }),
    enginePromise,
    wheelPromise,
  ]);
  pyodideInstance = pyodide;

  const pkgs = ["numpy", "opencv-python"];
  if (role === "full" && wheel) {
    pkgs.push(new URL(`vendor/pyodide/${wheel}`, base).href);
  }
  await pyodide.loadPackage(pkgs, {
    messageCallback: () => {},
    errorCallback: (m) => console.warn(m),
  });
  if (role === "full" && wheel) {
    hasPypdf = true;
  }

  pyodide.FS.writeFile("/home/pyodide/print_friendly.py", engine);
  await pyodide.runPythonAsync(`
import sys
sys.path.insert(0, "/home/pyodide")
from print_friendly import (
    ConversionError,
    assemble_pdf_job,
    convert_bytes,
    convert_image_bytes,
    extract_pdf_job,
    process_image_task,
)

_ACTIVE_JOBS = {}

def run_conversion_image(js_bytes, ink_saver, flip):
    try:
        out, report = convert_image_bytes(js_bytes.to_py(), ink_saver, flip)
    except ConversionError as error:
        return {"ok": False, "error": str(error)}
    return {"ok": True, "out": out, "report": report, "kind": "png"}

def run_extract_pdf(job_id, js_bytes, ink_saver, flip):
    try:
        job, tasks = extract_pdf_job(js_bytes.to_py(), ink_saver=ink_saver, flip=flip)
    except ConversionError as error:
        return {"ok": False, "error": str(error)}
    _ACTIVE_JOBS[job_id] = job
    return {
        "ok": True,
        "pageCount": job["page_count"],
        "hasFallbacks": bool(job["fallbacks"]),
        "tasks": [{"raw": raw, "meta": meta} for raw, meta in tasks],
    }

def run_process_image(js_bytes, js_meta, ink_saver, flip):
    meta = js_meta.to_py()
    return process_image_task(js_bytes.to_py(), meta, ink_saver=ink_saver, flip=flip)

def run_assemble_pdf(job_id, js_results):
    job = _ACTIVE_JOBS.pop(job_id, None)
    if job is None:
        return {"ok": False, "error": "Conversion was cancelled."}
    results = []
    for item in js_results:
        r = {
            "index": int(item.index),
            "fallback": bool(item.fallback),
        }
        if not r["fallback"]:
            r["kind"] = str(item.kind)
            r["ink_before"] = float(item.ink_before)
            r["ink_after"] = float(item.ink_after)
            r["changed"] = bool(item.changed)
            r["channels"] = int(item.channels)
            r["data"] = item.data.to_py().tobytes() if r["changed"] and item.data is not None else None
        results.append(r)
    try:
        out, report = assemble_pdf_job(job, results)
    except ConversionError as error:
        return {"ok": False, "error": str(error)}
    return {"ok": True, "out": out, "report": report, "kind": "pdf"}

def run_abort_pdf(job_id):
    _ACTIVE_JOBS.pop(job_id, None)
`);
  return pyodide;
}

function pyBytesToUint8Array(pyObj) {
  if (!pyObj) return null;
  const arr = pyObj.toJs();
  return arr instanceof Uint8Array ? arr : new Uint8Array(arr);
}

self.onmessage = async ({ data }) => {
  if (data.type === "warmup") {
    try {
      ready ??= init(data.role || "full");
      await ready;
      self.postMessage({ type: "ready" });
    } catch (err) {
      console.error(err);
      ready = null;
      self.postMessage({ type: "init-failed" });
    }
    return;
  }

  if (data.type === "abort-pdf") {
    if (pyodideInstance) {
      const fn = pyodideInstance.globals.get("run_abort_pdf");
      try {
        fn(data.id);
      } finally {
        fn.destroy();
      }
    }
    return;
  }

  if (data.type === "extract-pdf") {
    const { id, bytes, options } = data;
    let res = null;
    try {
      ready ??= init("full");
      const pyodide = await ready;
      await ensurePypdf();
      self.postMessage({ type: "started", id });
      const fn = pyodide.globals.get("run_extract_pdf");
      const input = new Uint8Array(bytes);
      res = fn(id, input, options.inkSaver, options.flip);
      fn.destroy();
      if (!res.get("ok")) {
        self.postMessage({ type: "failed", id, error: res.get("error") });
        return;
      }
      const pageCount = res.get("pageCount");
      const hasFallbacks = res.get("hasFallbacks");
      const pyTasks = res.get("tasks");
      const tasks = [];
      const transfers = [];
      const n = pyTasks.length;
      for (let i = 0; i < n; i++) {
        const pyTask = pyTasks.get(i);
        const pyRaw = pyTask.get("raw");
        const pyMeta = pyTask.get("meta");
        const rawBytes = pyBytesToUint8Array(pyRaw);
        const meta = pyMeta.toJs({ dict_converter: Object.fromEntries });
        pyRaw.destroy();
        pyMeta.destroy();
        pyTask.destroy();
        transfers.push(rawBytes.buffer);
        tasks.push({ rawBytes, meta });
      }
      pyTasks.destroy();
      self.postMessage({ type: "extracted", id, pageCount, hasFallbacks, tasks }, transfers);
    } catch (err) {
      console.error(err);
      self.postMessage({ type: "failed", id, error: null });
    } finally {
      res?.destroy?.();
    }
    return;
  }

  if (data.type === "process-image") {
    const { id, bytes, meta, options } = data;
    let res = null;
    try {
      ready ??= init("helper");
      const pyodide = await ready;
      if (meta.filters && meta.filters.includes("DCTDecode")) {
        await ensurePillow();
      }
      const fn = pyodide.globals.get("run_process_image");
      const input = new Uint8Array(bytes);
      res = fn(input, meta, options.inkSaver, options.flip);
      fn.destroy();
      const fallback = Boolean(res.get("fallback"));
      const outResult = { index: res.get("index"), fallback };
      const transfers = [];
      if (!fallback) {
        outResult.kind = res.get("kind");
        outResult.ink_before = res.get("ink_before");
        outResult.ink_after = res.get("ink_after");
        outResult.changed = Boolean(res.get("changed"));
        outResult.channels = res.get("channels");
        if (outResult.changed) {
          const pyData = res.get("data");
          outResult.data = pyBytesToUint8Array(pyData);
          pyData?.destroy?.();
          if (outResult.data) transfers.push(outResult.data.buffer);
        } else {
          outResult.data = null;
        }
      }
      self.postMessage({ type: "image-done", id, result: outResult }, transfers);
    } catch (err) {
      console.error(err);
      // Fallback to coordinator if anything unexpected occurred in helper
      self.postMessage({ type: "image-done", id, result: { index: meta.index, fallback: true } });
    } finally {
      res?.destroy?.();
    }
    return;
  }

  if (data.type === "assemble-pdf") {
    const { id, results, hasFallbacks } = data;
    let res = null;
    try {
      ready ??= init("full");
      const pyodide = await ready;
      if (hasFallbacks || results.some((r) => r.fallback)) {
        await ensurePillow();
      }
      const fn = pyodide.globals.get("run_assemble_pdf");
      res = fn(id, results);
      fn.destroy();
      if (!res.get("ok")) {
        self.postMessage({ type: "failed", id, error: res.get("error") });
        return;
      }
      const pyOut = res.get("out");
      const pyRep = res.get("report");
      const out = pyBytesToUint8Array(pyOut);
      const report = pyRep.toJs({ dict_converter: Object.fromEntries });
      const kind = res.get("kind");
      pyOut.destroy();
      pyRep.destroy();
      self.postMessage({ type: "done", id, out, report, kind }, [out.buffer]);
    } catch (err) {
      console.error(err);
      self.postMessage({ type: "failed", id, error: null });
    } finally {
      res?.destroy?.();
    }
    return;
  }

  if (data.type !== "convert") return;
  const { id, bytes, options } = data;
  let result = null;
  try {
    ready ??= init("full");
    const pyodide = await ready;
    const input = new Uint8Array(bytes);
    const pdf = isPdfBytes(input);
    if (!pdf) {
      if (input.length === 0) {
        self.postMessage({ type: "started", id });
        self.postMessage({ type: "failed", id, error: "This file is empty." });
        return;
      }
      await ensurePillow();
      self.postMessage({ type: "started", id });
      const fn = pyodide.globals.get("run_conversion_image");
      result = fn(input, options.inkSaver, options.flip);
      fn.destroy();
      if (!result.get("ok")) {
        self.postMessage({ type: "failed", id, error: result.get("error") });
        return;
      }
      const pyOut = result.get("out");
      const pyRep = result.get("report");
      const out = pyBytesToUint8Array(pyOut);
      const report = pyRep.toJs({ dict_converter: Object.fromEntries });
      const kind = result.get("kind");
      pyOut.destroy();
      pyRep.destroy();
      self.postMessage({ type: "done", id, out, report, kind }, [out.buffer]);
      return;
    }

    // Single-worker PDF conversion: still uses lazy Pillow loading!
    await ensurePypdf();
    self.postMessage({ type: "started", id });
    const extractFn = pyodide.globals.get("run_extract_pdf");
    const extracted = extractFn(id, input, options.inkSaver, options.flip);
    extractFn.destroy();
    if (!extracted.get("ok")) {
      const errMsg = extracted.get("error");
      extracted.destroy();
      self.postMessage({ type: "failed", id, error: errMsg });
      return;
    }
    const pageCount = extracted.get("pageCount");
    const hasFallbacks = extracted.get("hasFallbacks");
    const pyTasks = extracted.get("tasks");
    const tasks = [];
    const n = pyTasks.length;
    const remainingPerPage = new Array(pageCount + 1).fill(0);
    let needsPillow = Boolean(hasFallbacks);
    for (let i = 0; i < n; i++) {
      const pyTask = pyTasks.get(i);
      const pyRaw = pyTask.get("raw");
      const pyMeta = pyTask.get("meta");
      const rawBytes = pyBytesToUint8Array(pyRaw);
      const meta = pyMeta.toJs({ dict_converter: Object.fromEntries });
      pyRaw.destroy();
      pyMeta.destroy();
      pyTask.destroy();
      remainingPerPage[meta.page] += 1;
      if (meta.filters && meta.filters.includes("DCTDecode")) needsPillow = true;
      tasks.push({ rawBytes, meta });
    }
    pyTasks.destroy();
    extracted.destroy();

    if (needsPillow) await ensurePillow();

    let nextPage = 1;
    const emitPages = () => {
      while (nextPage <= pageCount && remainingPerPage[nextPage] === 0) {
        self.postMessage({ type: "progress", id, page: nextPage, count: pageCount });
        nextPage++;
      }
    };
    emitPages();

    const procFn = pyodide.globals.get("run_process_image");
    const results = [];
    let anyFallback = Boolean(hasFallbacks);
    try {
      for (const { rawBytes, meta } of tasks) {
        const pyRes = procFn(rawBytes, meta, options.inkSaver, options.flip);
        const fallback = Boolean(pyRes.get("fallback"));
        const outResult = { index: pyRes.get("index"), fallback };
        if (fallback) {
          anyFallback = true;
        } else {
          outResult.kind = pyRes.get("kind");
          outResult.ink_before = pyRes.get("ink_before");
          outResult.ink_after = pyRes.get("ink_after");
          outResult.changed = Boolean(pyRes.get("changed"));
          outResult.channels = pyRes.get("channels");
          if (outResult.changed) {
            const pyData = pyRes.get("data");
            outResult.data = pyBytesToUint8Array(pyData);
            pyData?.destroy?.();
          } else {
            outResult.data = null;
          }
        }
        pyRes.destroy();
        results.push(outResult);
        remainingPerPage[meta.page] -= 1;
        emitPages();
      }
    } finally {
      procFn.destroy();
    }

    if (anyFallback) await ensurePillow();
    const asmFn = pyodide.globals.get("run_assemble_pdf");
    result = asmFn(id, results);
    asmFn.destroy();
    if (!result.get("ok")) {
      self.postMessage({ type: "failed", id, error: result.get("error") });
      return;
    }
    const pyOut = result.get("out");
    const pyRep = result.get("report");
    const out = pyBytesToUint8Array(pyOut);
    const report = pyRep.toJs({ dict_converter: Object.fromEntries });
    const kind = result.get("kind");
    pyOut.destroy();
    pyRep.destroy();
    self.postMessage({ type: "done", id, out, report, kind }, [out.buffer]);
  } catch (err) {
    console.error(err);   // never log file contents or names
    self.postMessage({ type: "failed", id, error: null });
  } finally {
    result?.destroy?.();
  }
};
