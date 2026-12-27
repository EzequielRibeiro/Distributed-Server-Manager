// Exercise the asset actually served for the Controller, against both page DOMs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = path.resolve(__dirname, "..");
const read = name => fs.readFileSync(path.join(root, name), "utf8");
const routes = read("dashboard/server_part14.py");
const asset = routes.match(/"\/controller-instance-core\.js": legacy\.WEB_DIR \/ "([^"]+)"/)[1];
const source = read("dashboard/web/" + asset);
const tick = () => new Promise(resolve => setImmediate(resolve));

function fixture(area, game = "dayz", marker = area, validProposal = true) {
  const html = read(`dashboard/web/${area}-instance.html`);
  const nodes = new Map(), tabs = [], calls = [];
  function element(attributes = "") {
    const classes = new Set((attributes.match(/class="([^"]+)"/)?.[1] || "").split(" "));
    return {
      value: attributes.match(/value="([^"]*)"/)?.[1] || "", disabled: /\bdisabled\b/.test(attributes),
      textContent: "", options: [], dataset: {}, listeners: {},
      classList: { add: x => classes.add(x), remove: x => classes.delete(x),
        contains: x => classes.has(x), toggle: (x, on) => on ? classes.add(x) : classes.delete(x) },
      addEventListener(event, fn) { this.listeners[event] = fn; },
      append(...items) { this.options.push(...items); }, replaceChildren() {},
      removeAttribute() {}, setAttribute() {}, querySelectorAll() { return []; }
    };
  }
  for (const [tag] of html.matchAll(/<[^>]+>/g)) {
    const id = tag.match(/\bid="([^"]+)"/)?.[1];
    const view = tag.match(/\bdata-view="([^"]+)"/)?.[1];
    if (id) nodes.set(id, element(tag));
    if (view) { const node = id ? nodes.get(id) : element(tag); node.dataset.view = view; tabs.push(node); }
  }
  const node = id => nodes.get(id) || null;
  const document = { getElementById: node, querySelectorAll: selector => selector === "[data-view]" ? tabs : [],
    addEventListener() {}, createElement: () => element(), createTextNode: text => ({textContent: text}) };
  const response = data => ({ok: true, status: 200, json: async () => data});
  const fetch = async (url, options) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({url, method: options.method || "GET", headers: options.headers, body});
    if (url.startsWith("/api/admin/instance/log-retention/proposal?")) {
      return response({mode: "proposal_only", execution_authorized: !validProposal, policy_persisted: false,
        proposal: {policy: Object.fromEntries(["log","rpt","adm","mdmp"].map(k => [k, {days: 14, count: 10}])), investigation_holds: []}});
    }
    if (url.startsWith("/api/admin/instance/log-retention/policy?")) {
      return response({execution_authorized: false, status: "completed", action: body?.action || new URLSearchParams(url.split("?")[1]).get("action"), operation_id: "operation-1", proposal_sha256: "revision"});
    }
    if (url.includes("/telemetry?")) return new Promise(() => {});
    if (url.includes("/backup-policy")) return response({enabled: true, schedule_time: "03:42", schedule_timezone: "UTC", retention_mode: "single"});
    if (url.includes("/backups?")) return response({jobs: []});
    assert.match(url, /\/api\/customer\/instance\/workspace\?instance_id=fixture$/);
    return response({instance: {id: "fixture", name: "Fixture", game_id: game}, permissions: ["backup.read", "backup.create"], storage: {used_bytes: 10}});
  };
  const context = {document, location: {pathname: `/${area}-instance.html`, search: "?instance=fixture&auth_area=controller"},
    window: {CAPIVARA_INSTANCE_AUTH_AREA: marker, addEventListener() {}, confirm: () => { throw Error("unexpected confirmation"); }},
    URLSearchParams, Option: function(label, value) { this.value = value; }, fetch,
    setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {}};
  vm.runInNewContext(source, context, {filename: asset});
  return {node, tabs, calls};
}

(async () => {
  const admin = fixture("controller"), customer = fixture("customer", "dayz", "controller");
  const minecraft = fixture("controller", "minecraft"), rejected = fixture("controller", "dayz", "controller", false);
  await tick();
  for (const f of [admin, customer, minecraft, rejected]) assert.equal(f.node("title").textContent, "Fixture");
  assert.equal(admin.node("startup-apply-battleye"), null);
  assert.equal(typeof customer.node("startup-apply-battleye").onclick, "function");
  assert.equal(admin.node("log-policy-panel").classList.contains("hidden"), false);
  for (const f of [minecraft, rejected]) assert.equal(f.node("log-policy-panel").classList.contains("hidden"), true);
  assert.equal(customer.calls.filter(x => x.url.startsWith("/api/admin/")).length, 0);
  assert.equal(minecraft.calls.filter(x => x.url.startsWith("/api/admin/")).length, 0);
  assert.equal(admin.calls.filter(x => x.method !== "GET").length, 0);
  assert.equal(admin.node("log-store-save").disabled, true);
  for (const action of ["show", "audit"]) {
    await admin.node("log-store-" + action).listeners.click();
    await admin.node("log-store-status").listeners.click();
  }
  const writes = admin.calls.filter(x => x.method === "POST");
  assert.deepEqual(writes.map(x => x.body.action), ["show", "audit-show"]);
  for (const call of writes) {
    assert.equal(call.headers["X-Capivara-Auth-Area"], "controller");
    assert.equal(call.body.instance_id, "fixture");
  }
  assert.equal(admin.node("log-store-save").disabled, true);
  for (const f of [admin, customer]) {
    f.tabs.find(tab => tab.dataset.view === "backups").onclick();
    await tick();
    if (f === admin) assert.equal(f.node("backup-time").value, "03:42");
    else { assert.equal(f.node("backup-hour").value, "03"); assert.equal(f.node("backup-minute").value, "42"); }
    await f.node("backup-save").onclick();
    assert.equal(f.calls.find(x => x.method === "PATCH").body.schedule_time, "03:42");
  }
  console.log("Controller/customer initialization, admin-only dry-run controls and both backup schedules passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
