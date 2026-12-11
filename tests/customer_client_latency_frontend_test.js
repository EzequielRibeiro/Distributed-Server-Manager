"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = file => fs.readFileSync(path.join(__dirname, "../dashboard/web", file), "utf8");
const endpoint = host => `https://${host}.example.net/.well-known/capivara-latency-v1`;
const a = endpoint("agent-a");
const b = endpoint("agent-b");
const failed = endpoint("agent-c");
const ok = {status: 204, headers: {get: name => name === "X-Capivara-Latency-Probe" ? "1" : null}};

function browser(fetch) {
  const clock = {now: 0, timer: null};
  const context = {
    window: {}, URL, AbortController, Date,
    performance: {now: () => clock.now},
    fetch: (url, options) => fetch(url, options, clock),
    setTimeout: (callback, delay) => { assert.equal(delay, 1500); clock.timer = callback; },
    clearTimeout: () => {},
  };
  vm.runInNewContext(source("client-latency-probe.js"), context);
  return {client: context.window.CapivaraClientLatency, clock};
}

(async () => {
  const timings = {[a]: [42, 55, 36, 40, 43], [b]: [8, 6, 4, 10, 7]};
  const calls = [];
  const {client, clock} = browser((url, options, timeline) => {
    calls.push(url);
    assert.equal(options.credentials, "omit");
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.referrerPolicy, "no-referrer");
    assert.equal(options.mode, "cors");
    timeline.now += timings[url]?.shift() ?? 0;
    return url === failed ? {status: 200, headers: ok.headers} : ok;
  });
  assert.equal((await client.measure(a)).value_ms, 42);
  assert.equal((await client.measure(b)).value_ms, 7);
  assert.equal(calls.length, 10);
  assert.equal((await client.measure(a)).value_ms, 42);
  assert.equal(calls.length, 10);
  assert.equal(await client.measure("http://localhost/path"), null);
  const result = await client.recommend([{servers: [
    {ref: "existing", probeUrl: a, latency_ms: 12},
    {ref: "fast", probeUrl: b, latency_ms: 95},
    {ref: "failed", probeUrl: failed, latency_ms: 5},
    {ref: "legacy", latency_ms: 2},
  ]}]);
  assert.equal(result.best, "fast");
  assert.equal(result.results.size, 2);
  assert.equal(await client.recommend([{servers: [{ref: "legacy", latency_ms: 2}]}]), null);
  assert.equal(await client.measure(failed), null);
  assert.equal(calls.length, 15);
  clock.now += 60001;
  timings[a] = [50, 49, 49, 50, 55];
  assert.equal((await client.measure(a)).value_ms, 50);

  const timeoutFixture = browser((_url, options, timeline) => new Promise(resolve => {
    options.signal.addEventListener("abort", () => resolve(ok), {once: true});
    timeline.now += 1500;
    timeline.timer();
  }));
  assert.equal(await timeoutFixture.client.measure(a), null, "late successful responses cannot count");

  const mixedTimings = [7, null, 12, null, 9];
  const partial = browser((_url, _options, timeline) => {
    const elapsed = mixedTimings.shift();
    timeline.now += elapsed ?? 1;
    return elapsed === null ? {status: 503, headers: ok.headers} : ok;
  });
  assert.equal((await partial.client.measure(a)).value_ms, 9);

  const abort = new AbortController();
  let attempted = 0;
  const canceled = browser((_url, options) => {
    attempted += 1;
    abort.abort();
    assert.equal(options.signal.aborted, true);
    return ok;
  });
  assert.equal(await canceled.client.measure(b, abort.signal), null);
  assert.equal(attempted, 1);

  let active = 0;
  let peak = 0;
  let requests = 0;
  const bounded = browser(async () => {
    active += 1;
    requests += 1;
    peak = Math.max(peak, active);
    await Promise.resolve();
    active -= 1;
    return ok;
  });
  await bounded.client.recommend([{servers: Array.from({length: 20}, (_, index) => ({
    ref: String(index), probeUrl: endpoint(`agent-${index}`),
  }))}]);
  assert.equal(peak, 3);
  assert.equal(requests, 60);

  const instanceScript = source("customer-instance-v2.js");
  const instanceUi = instanceScript.slice(instanceScript.indexOf("let latencySelection"), instanceScript.indexOf("async function loadOverview()"));
  const status = {textContent: ""};
  const pending = [];
  const instanceWindow = {
    addEventListener() {},
    CapivaraClientLatency: {
      measure: (url, signal) => new Promise(resolve => pending.push({url, signal, resolve})),
      timestamp: () => "12:00:00",
    },
  };
  const update = vm.runInNewContext(instanceUi + "\nupdateClientLatency;", {
    window: instanceWindow, $: () => status, AbortController, fmtMs: value => `${value} ms`,
  });
  update({instance: {id: "i1", runtime_id: "r1"}, client_latency_probe_url: a});
  update({instance: {id: "i2", runtime_id: "r2"}, client_latency_probe_url: b});
  assert.equal(pending[0].signal.aborted, true);
  pending[1].resolve({value_ms: 7});
  pending[0].resolve({value_ms: 42});
  await new Promise(resolve => setImmediate(resolve));
  assert.match(status.textContent, /7 ms medidos via HTTPS/);
  update({instance: {id: "i3"}, telemetry: {latency_ms: 1}});
  assert.equal(status.textContent, "Indisponível", "legacy telemetry is never a fallback");
  console.log("client latency measurement, stale selection and recommendation: OK");
})().catch(error => { console.error(error); process.exitCode = 1; });
