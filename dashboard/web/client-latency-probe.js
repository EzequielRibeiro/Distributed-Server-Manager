(function () {
  "use strict";

  const PATH = "/.well-known/capivara-latency-v1";
  const TIMEOUT_MS = 1500;
  const CACHE_MS = 60000;
  const MAX_TARGETS = 12;
  const PARALLEL_TARGETS = 3;
  const cache = new Map();

  function destination(value) {
    if (typeof value !== "string") return null;
    try {
      const url = new URL(value);
      const labels = url.hostname.split(".");
      if (url.protocol === "https:" && url.pathname === PATH &&
          url.origin + PATH === value && !url.username && !url.password &&
          labels.length > 1 && /^[a-z]/.test(labels[labels.length - 1]) &&
          !/^(localhost|local|internal|lan|home|corp|test|invalid|example|onion|arpa|alt)$/.test(labels[labels.length - 1])) {
        return url.href;
      }
    } catch (_error) {
      // Older Controllers or malformed destinations do not support measurement.
    }
    return null;
  }

  async function sample(url, signal) {
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal?.addEventListener("abort", abort, {once: true});
    const started = performance.now();
    const timer = setTimeout(abort, TIMEOUT_MS);
    try {
      const response = await fetch(url, {
        method: "GET",
        mode: "cors",
        credentials: "omit",
        redirect: "error",
        cache: "no-store",
        referrerPolicy: "no-referrer",
        signal: controller.signal,
      });
      const elapsed = performance.now() - started;
      return !controller.signal.aborted && elapsed >= 0 && elapsed <= TIMEOUT_MS &&
        response.status === 204 && response.headers.get("X-Capivara-Latency-Probe") === "1"
        ? elapsed : null;
    } catch (_error) {
      return null;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
    }
  }

  async function measure(value, signal) {
    const url = destination(value);
    if (!url || signal?.aborted) return null;
    const entry = cache.get(url);
    if (entry && performance.now() - entry.at < CACHE_MS) return entry.result;

    const times = [];
    for (let index = 0; index < 5 && !signal?.aborted; index += 1) {
      const elapsed = await sample(url, signal);
      if (elapsed !== null) times.push(elapsed);
    }
    if (signal?.aborted) return null;
    times.sort((a, b) => a - b);
    const middle = Math.floor(times.length / 2);
    const result = times.length >= 3 ? Object.freeze({
      value_ms: times.length % 2 ? times[middle] : (times[middle - 1] + times[middle]) / 2,
      measured_at: Date.now(),
    }) : null;
    cache.delete(url);
    if (cache.size >= 128) cache.delete(cache.keys().next().value);
    cache.set(url, {at: performance.now(), result});
    return result;
  }

  async function recommend(regions, signal) {
    const candidates = regions.flatMap(region => region.servers.map(server => ({region, server})));
    // Give the existing recommendation first chance when the list exceeds the measurement budget.
    const targets = candidates.filter(({server}) => destination(server.probeUrl)).slice(0, MAX_TARGETS);
    let next = 0;
    const results = new Map();
    async function worker() {
      while (!signal?.aborted && next < targets.length) {
        const {server} = targets[next++];
        const result = await measure(server.probeUrl, signal);
        if (result) results.set(server.ref, result);
      }
    }
    await Promise.all(Array.from({length: Math.min(PARALLEL_TARGETS, targets.length)}, worker));
    if (signal?.aborted || !results.size) return null;

    let best = null;
    for (const {server} of targets) {
      const result = results.get(server.ref);
      if (result && (!best || result.value_ms < results.get(best).value_ms)) best = server.ref;
    }
    return {best, results};
  }

  function timestamp(result) {
    return new Date(result.measured_at).toLocaleTimeString("pt-BR");
  }

  window.CapivaraClientLatency = Object.freeze({measure, recommend, timestamp});
})();
