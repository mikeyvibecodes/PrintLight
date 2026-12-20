// Downloads the converter files once, with real byte progress, so the page can
// show a loading bar. The workers then load the same files from the browser cache.
let running = null;

/** onProgress({loaded, total, done}) is called as bytes arrive. */
export function preloadConverter(onProgress = () => {}) {
  running ??= (async () => {
    const list = await (await fetch("vendor/files.json")).json();
    const total = list.reduce((sum, f) => sum + f.size, 0);
    let loaded = 0;
    const report = () => onProgress({ loaded: Math.min(loaded, total), total, done: false });
    report();
    // Two at a time keeps the bar moving without starving the page.
    const queue = [...list];
    async function next() {
      const file = queue.shift();
      if (!file) return;
      const response = await fetch(file.path);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      let got = 0;
      if (response.body) {
        const reader = response.body.getReader();
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          got += value.length;
          loaded += value.length;
          report();
        }
      } else {
        await response.arrayBuffer();
      }
      loaded += Math.max(0, file.size - got);   // compressed transfer or no stream
      report();
      return next();
    }
    await Promise.all([next(), next()]);
    onProgress({ loaded: total, total, done: true });
    return total;
  })();
  running.catch(() => { running = null; });
  return running;
}
