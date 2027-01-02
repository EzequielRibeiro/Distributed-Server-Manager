'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {performance} = require('node:perf_hooks');
const {chromium} = require('playwright');

async function main() {
  assert.equal(process.env.GITHUB_ACTIONS, 'true');
  assert.equal(process.env.RUNNER_ENVIRONMENT, 'github-hosted');
  assert.equal(process.env.CAPIVARA_RUN_1233_BROWSER_E2E, '1');
  const info = JSON.parse(fs.readFileSync(process.env.DSM_1233_BROWSER_READY_FILE, 'utf8'));
  assert.match(info.base_url, /^https:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({headless: true});
  try {
    // Only the disposable self-signed browser certificate is accepted here.
    // Agent requests verify the certificate via SSL_CERT_FILE.
    const context = await browser.newContext({ignoreHTTPSErrors: true, viewport: {width: 1320, height: 900}});
    await context.addCookies([{name: 'capivara_customer_session', value: info.customer_token,
      url: info.base_url, httpOnly: true, secure: true, sameSite: 'Lax'}]);
    const page = await context.newPage();
    const prefix = '/api/customer/instance/workspace';
    const who = await context.request.get(info.base_url + '/api/whoami', {headers: {'X-Capivara-Auth-Area': 'customer'}});
    assert.equal(who.status(), 200);
    assert.equal((await who.json()).role, 'customer');
    const opened = await page.goto(info.base_url + '/customer-instance.html?instance_id=' + encodeURIComponent(info.instance_id));
    assert.equal(opened.status(), 200);
    await page.waitForFunction(() => window.CapivaraCustomerInstanceOverview?.permissions?.includes('files.read'));
    const times = [];
    async function navigate(click, label, entry, measure = false) {
      const start = performance.now();
      const request = page.waitForResponse(r => r.url().endsWith(prefix + '/files') &&
        r.request().method() === 'POST' && r.request().postDataJSON().action === 'list');
      await click.click();
      assert.equal((await request).status(), 202);
      await page.waitForFunction(({label, entry}) => {
        const labelEl = document.getElementById('file-page-label');
        return labelEl?.textContent === label && [...document.querySelectorAll('#file-body tr td:first-child')]
          .some(td => td.textContent === entry);
      }, {label, entry}, {timeout: 10000});
      if (measure) times.push(performance.now() - start);
      assert.equal(await page.locator('#file-body tr').count(), 100);
    }
    const usage = page.waitForResponse(r => r.url().endsWith(prefix + '/files') &&
      r.request().method() === 'POST' && r.request().postDataJSON().action === 'usage');
    await navigate(page.locator('button[data-view="files"]'), '1–100 de 100', 'small-000.log');
    assert.equal((await usage).status(), 202);
    fs.writeFileSync(info.usage_gate, 'one ordinary usage only');
    await page.waitForFunction(() => {
      const value = document.getElementById('files-storage-label')?.textContent;
      return value && !value.includes('Calculando') && value.includes('/');
    }, null, {timeout: 10000});
    assert.equal(JSON.parse(fs.readFileSync(info.evidence, 'utf8')).fallback_usage, 1);
    for (let i = 0; i < 20; i++) {
      await navigate(page.locator('#file-refresh'), '1–100 de 100', 'small-000.log', true);
    }
    await navigate(page.locator('#file-body tr').filter({hasText: 'large'}).getByRole('button', {name: 'Abrir', exact: true}),
      '1–100 de 5001', 'log-00000.log');
    await navigate(page.locator('#file-page-next'), '101–200 de 5001', 'log-00100.log');
    await page.locator('#file-body tr').filter({hasText: 'log-00100.log'}).getByRole('button', {name: 'Visualizar', exact: true}).click();
    await page.waitForFunction(() => document.getElementById('file-editor')?.value === 'large-100\n');
    await page.locator('#file-editor-close').click();
    const ordered = [...times].sort((a, b) => a - b);
    const p50 = (ordered[9] + ordered[10]) / 2;
    const p95 = ordered[Math.ceil(0.95 * ordered.length) - 1];
    console.log('DSM1233_CHROMIUM_FILE_METRICS', JSON.stringify({n: times.length, p50_ms: p50, p95_ms: p95}));
    assert.ok(p95 < 2000, 'healthy local 100-entry p95 must be under 2s');
    const evidence = JSON.parse(fs.readFileSync(info.evidence, 'utf8'));
    console.log('DSM1233_TRANSPORT_EVIDENCE', JSON.stringify(evidence));
    assert.equal(evidence.fast_list, 23);
    assert.equal(evidence.fast_read_text, 1);
    assert.equal(evidence.fallback_read, 0);
    const anonymous = await browser.newContext({ignoreHTTPSErrors: true});
    const denied = await anonymous.request.get(info.base_url + prefix + '?instance_id=' + encodeURIComponent(info.instance_id),
      {headers: {'X-Capivara-Auth-Area': 'customer'}, maxRedirects: 0});
    assert.equal(denied.status(), 401);
    await anonymous.close();
    await context.close();
    console.log('DSM1233_REAL_CHROMIUM_DOM_PASS');
  } finally {
    await browser.close();
  }
}
main().catch(error => {console.error(error); process.exitCode = 1;});
