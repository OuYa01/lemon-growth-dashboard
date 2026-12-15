// Run with Node 22+ and Chromium/Edge. Uses CDP directly; no npm packages required.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const screenshots = path.resolve(process.env.DASHBOARD_SCREENSHOTS || path.join(root, 'runtime', 'ui-screenshots'));
const browser = process.env.DASHBOARD_BROWSER ||
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const day = i => new Date(Date.UTC(2026, 8, 1 + i)).toISOString().slice(0, 10);
const finite = n => +n.toFixed(2);

function fixture(days, fruits) {
  const fleet_daily = [], lemon_daily = {};
  let latest_dist = [];
  for (let i = 0; i < days; i++) {
    if (i % 13 === 4) continue;
    const date = day(i);
    latest_dist = [];
    for (let fruit = 1; fruit <= fruits; fruit++) {
      if ((i + fruit) % 9 === 4) continue;
      const median = finite(2.25 + i * .031 + fruit * .021 + Math.sin(i / 6 + fruit) * .25);
      latest_dist.push(median);
      (lemon_daily[fruit] ||= []).push({ date, median });
    }
    const sorted = [...latest_dist].sort((a, b) => a - b);
    if (sorted.length) fleet_daily.push({ date, count: sorted.length, median: sorted[Math.floor(sorted.length / 2)],
      q25: sorted[Math.floor(sorted.length / 4)], q75: sorted[Math.floor(sorted.length * .75)] });
  }
  const measurements = Object.values(lemon_daily).reduce((sum, rows) => sum + rows.length, 0);
  return { fleet_daily, lemon_daily, latest_dist, lemon_ids: Object.keys(lemon_daily).map(Number),
    summary: { measurements, avg_confidence: measurements ? .86 : null, latest_date: fleet_daily.at(-1)?.date || null },
    _meta: { demo: true, scope: { device_id: 'demo-pi', experiment_id: 'dashboard-preview', dataset_provenance: 'synthetic' } } };
}

function child(executable, args, options = {}) {
  const process = spawn(executable, args, { cwd: root, windowsHide: true, ...options });
  const failure = new Promise((_, reject) => {
    process.once('error', reject);
    process.once('exit', code => reject(new Error(executable + ' exited with code ' + code)));
  });
  failure.catch(() => {});
  return { process, failure };
}

async function until(callback, label) {
  const start = Date.now();
  while (Date.now() - start < 12_000) {
    const result = await callback();
    if (result) return result;
    await delay(75);
  }
  throw new Error('Timed out waiting for ' + label);
}

async function makeCDP(webSocketURL) {
  const socket = new WebSocket(webSocketURL);
  const pending = new Map();
  let id = 0;
  socket.addEventListener('message', event => {
    const reply = JSON.parse(event.data);
    const request = pending.get(reply.id);
    if (!request) return;
    pending.delete(reply.id);
    if (reply.error) request.reject(new Error(reply.error.message));
    else request.resolve(reply.result);
  });
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });
  return {
    close: () => socket.close(),
    call: (method, params = {}) => new Promise((resolve, reject) => {
      const next = ++id;
      const timer = setTimeout(() => { pending.delete(next); reject(new Error('CDP timed out: ' + method)); }, 15_000);
      pending.set(next, {
        resolve: value => { clearTimeout(timer); resolve(value); },
        reject: error => { clearTimeout(timer); reject(error); },
      });
      socket.send(JSON.stringify({ id: next, method, params }));
    }),
  };
}

async function main() {
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'citrus-ui-'));
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith('LEMON_')));
  const web = child(process.env.DASHBOARD_PYTHON || 'python', ['-B', '-u', '-c',
    'from werkzeug.serving import make_server; from server import app; ' +
    'server=make_server("127.0.0.1",0,app); print("DASHBOARD_URL=http://127.0.0.1:"+str(server.server_port)); server.serve_forever()'],
    { env, stdio: ['ignore', 'pipe', 'ignore'] });
  let output = '';
  web.process.stdout.on('data', data => { output += data.toString(); });
  const edge = child(browser, ['--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1',
    '--user-data-dir=' + profile, 'about:blank'], { stdio: 'ignore' });
  let cdp;
  try {
    const base = await Promise.race([web.failure, until(() => output.match(/DASHBOARD_URL=(http:\/\/127\.0\.0\.1:\d+)/)?.[1], 'Flask port')]);
    const port = await Promise.race([edge.failure, until(async () => {
      try { return (await fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
    }, 'browser port')]);
    const targets = await fetch('http://127.0.0.1:' + port + '/json/list').then(result => result.json());
    cdp = await makeCDP(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
    const call = cdp.call;
    await call('Page.enable');
    await call('Runtime.enable');
    const evaluate = async expression => {
      const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
      if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
      return result.result.value;
    };
    const set = expression => evaluate('(() => { ' + expression + ' })()');
    const click = selector => set('document.querySelector(' + JSON.stringify(selector) + ').click()');
    const bounded = async width => {
      const layout = await set('return [innerWidth, document.documentElement.clientWidth, document.documentElement.scrollWidth, ' +
        '...Array.from(document.querySelectorAll(".plot"),node=>Math.round(node.getBoundingClientRect().width))]');
      assert.equal(layout[0], width);
      assert.ok(layout[2] <= layout[1] + 1, 'Horizontal overflow at ' + width + ': ' + layout);
      assert.ok(layout.slice(3).every(w => w >= 170), 'Chart width too small at ' + width + ': ' + layout);
    };
    const viewport = async (width, height, mobile) => {
      await call('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile,
        screenWidth: width, screenHeight: height });
      await call('Emulation.setTouchEmulationEnabled', { enabled: mobile, maxTouchPoints: 1 });
    };
    const init = await call('Page.addScriptToEvaluateOnNewDocument', { source: '(' + function (data) {
      window.fixture = data;
      const schedule = window.setInterval;
      window.setInterval = (...args) => {
        if (args[1] === 60_000) window.pollDashboard = args[0];
        return schedule(...args);
      };
      window.fixtureAnomalies = { anomalies: [] };
      window.previewFailure = false;
      const fetchReal = window.fetch;
      window.fetch = async (url, options) => {
        const name = new URL(url, location.href).pathname;
        if (name === '/api/data') return new Response(JSON.stringify(window.fixture), { status: window.previewFailure ? 503 : 200 });
        if (name === '/api/anomalies') return new Response(JSON.stringify(window.fixtureAnomalies));
        if (name === '/api/download') {
          const row = window.fixture.lemon_daily[1]?.at(-1);
          const header = 'date,lemon_id,diameter_cm,confidence,device_id,experiment_id,dataset_provenance';
          if (!row) return new Response(header);
          return new Response([header,
            [row.date, 1, row.median, .91, 'demo-pi', 'dashboard-preview', 'synthetic'].join(','),
            [row.date, 2, row.median, .99, 'demo-pi', 'other', 'synthetic'].join(',')].join('\n'));
        }
        return fetchReal(url, options);
      };
      window.downloads = [];
      const urlCreate = URL.createObjectURL;
      URL.createObjectURL = blob => {
        if (blob.type !== 'image/svg+xml;charset=utf-8;') window.downloads.push(blob);
        return urlCreate(blob);
      };
      const click = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () { if (!this.download) click.call(this); };
    }.toString() + ')(' + JSON.stringify(fixture(96, 18)) + ')' });
    await call('Page.navigate', { url: base });
    await until(() => evaluate('document.querySelector("#stat-records")?.textContent !== "—" && document.querySelector("#trend-card svg circle") !== null'), 'rendered demo');
    assert.equal(await evaluate('typeof window.fixture'), 'object', 'Browser dataset fixture was not installed');
    assert.equal(await evaluate('document.querySelector("#stat-confidence").textContent'), '86.0%');
    await until(() => evaluate('document.querySelector("#history-rows tr td:nth-child(4)").textContent==="91.0%"'), 'scoped record confidence');
    assert.equal(await evaluate('document.querySelector("#history-rows tr td:nth-child(5)").textContent'), '—');
    assert.equal(await evaluate('document.querySelector("#history-rows tr:nth-child(2) td:nth-child(4)").textContent'), '—');
    await fs.mkdir(screenshots, { recursive: true });

    async function shot(name, full = false) {
      const params = { format: 'png' };
      if (full) {
        const { cssContentSize } = await call('Page.getLayoutMetrics');
        Object.assign(params, { captureBeyondViewport: true,
          clip: { x: 0, y: 0, width: await evaluate('innerWidth'), height: cssContentSize.height, scale: 1 } });
      }
      const result = await call('Page.captureScreenshot', params);
      await fs.writeFile(path.join(screenshots, name), Buffer.from(result.data, 'base64'));
    }

    for (const width of [320, 375, 390, 768, 1024, 1440, 1920]) {
      await viewport(width, width < 768 ? 844 : 1040, width < 768);
      await delay(100);
      await bounded(width);
      assert.ok(await set('return [...document.querySelectorAll("button:not([hidden])")].every(n=>!n.offsetWidth || n.getBoundingClientRect().height>=44)'),
        'Touch target smaller than 44px at ' + width);
      const header = await evaluate('document.querySelector(".topbar").getBoundingClientRect().height');
      assert.ok(header <= (width < 768 ? 104 : 47), 'Header height at ' + width + ': ' + header);
    }
    assert.equal(await evaluate('document.querySelector("#dataset-label").textContent'), 'Synthetic data');
    assert.ok(await evaluate('document.querySelectorAll("#trend-card [data-series]").length > 1'), 'Missing days break the line');

    await viewport(390, 844, true);
    await click('#trend-card [data-expand]');
    await until(() => evaluate('document.querySelector("#chart-dialog").open'), 'expanded chart');
    await bounded(390);
    const box = await set('const r=document.querySelector("#expanded-chart [data-plot]").getBoundingClientRect(); return [r.left+r.width*.5,r.top+r.height*.45]');
    await call('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: box[0], y: box[1] }] });
    await call('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await until(() => evaluate('!document.querySelector("#expanded-chart .chart-tip").hidden'), 'touch observation');
    assert.equal(await evaluate('document.querySelectorAll("#expanded-chart [data-cursor] line").length'), 2);
    assert.match(await evaluate('document.querySelector("#expanded-chart .chart-tip span").textContent'), /cm/);
    await click('#close-chart');
    await until(() => evaluate('!document.querySelector("#chart-dialog").open && document.activeElement.matches("#trend-card [data-expand]")'), 'restored focus');

    const yLabels = () => set('return [...document.querySelectorAll("#trend-card svg text[text-anchor=end]")].map(node=>node.textContent)');
    assert.ok(!(await yLabels()).includes('0.0'));
    await click('#trend-zero');
    assert.ok((await yLabels()).includes('0.0'));
    await click('#trend-zero');

    await click('[data-days="14"]');
    assert.equal(await evaluate('document.querySelector("#date-from").value'), day(81));
    await set('document.querySelector("#date-from").value=' + JSON.stringify(day(12)) +
      '; document.querySelector("#date-to").value=' + JSON.stringify(day(55)) + '; document.querySelector("#date-form").requestSubmit()');
    await click('#trend-card [data-zoom="in"]');
    assert.equal(await evaluate('document.querySelector("#trend-card [data-zoom=reset]").disabled'), false);
    const originalView = await set('return [document.querySelector("#date-from").value,document.querySelector("#date-to").value]');
    assert.deepEqual(originalView, [day(12), day(55)]);
    const shifted = await evaluate('document.querySelector("#trend-card [data-series]")?.getAttribute("d")');
    await click('#trend-card [data-zoom="right"]');
    assert.notEqual(await evaluate('document.querySelector("#trend-card [data-series]")?.getAttribute("d")'), shifted);
    await click('#compare-fruit');
    await set('const f=document.querySelector("#fruit-select"); f.value="2"; f.dispatchEvent(new Event("change"))');
    assert.equal(await evaluate('document.querySelectorAll("#fruit-legend [aria-pressed=true]").length'), 2);
    await set('window.fixture.fleet_daily[20].median += .12');
    await set('return window.pollDashboard()');
    await until(() => evaluate('!document.querySelector("#refresh").disabled'), 'automatic refresh');
    assert.deepEqual(await set('return [document.querySelector("#date-from").value,document.querySelector("#date-to").value]'), originalView);
    assert.equal(await evaluate('document.querySelector("#trend-card [data-zoom=reset]").disabled'), false);
    assert.equal(await evaluate('document.querySelector("#fruit-select").value'), '2');
    assert.equal(await evaluate('document.querySelectorAll("#fruit-legend [aria-pressed=true]").length'), 2);

    const fruit = fixture(96, 18).lemon_daily[2].filter(row => row.date >= day(12) && row.date <= day(55));
    const magnitude = fruit.at(-1).median - fruit[0].median;
    const elapsed = (Date.parse(fruit.at(-1).date) - Date.parse(fruit[0].date)) / 86_400_000;
    assert.equal(await evaluate('document.querySelector("#fruit-initial").textContent'), fruit[0].median.toFixed(2) + ' cm');
    assert.equal(await evaluate('document.querySelector("#fruit-latest").textContent'), fruit.at(-1).median.toFixed(2) + ' cm');
    assert.equal(await evaluate('document.querySelector("#fruit-days").textContent'), String(fruit.length));
    assert.equal(await evaluate('document.querySelector("#fruit-rate").textContent'), '+' + (magnitude / elapsed).toFixed(3) + ' cm/day');

    const selectOption = (id, value) => set('const el=document.getElementById(' + JSON.stringify(id) +
      '); el.value=' + JSON.stringify(value) + '; el.dispatchEvent(new Event("change"))');
    await selectOption('history-fruit', '2');
    await selectOption('history-sort', 'smallest');
    await selectOption('history-page-size', '24');
    const history = await set('return [...document.querySelectorAll("#history-rows tr")].map(tr=>[...tr.cells].map(td=>td.textContent))');
    assert.equal(history.length, 24);
    assert.ok(history.every(row => row[1] === 'Fruit 2'));
    const diameters = history.map(row => Number(row[2]));
    assert.deepEqual(diameters, [...diameters].sort((a, b) => a - b));
    await selectOption('history-fruit', '');
    await selectOption('history-sort', 'newest');
    await selectOption('history-page-size', '12');
    await click('#next-page');
    assert.match(await evaluate('document.querySelector("#page-status").textContent'), /^13/);
    await click('#export-csv');
    const csv = await evaluate('window.downloads.find(blob=>blob.type.startsWith("text/csv")).text()');
    assert.match(csv, /dataset_provenance/);
    assert.match(csv, /dashboard-preview/);
    await click('#trend-card [data-png]');
    await until(() => evaluate('window.downloads.some(blob=>blob.type==="image/png")'), 'PNG export');

    await set('window.previewFailure=true');
    await click('#refresh');
    await until(() => evaluate('document.querySelector("#feedback").textContent.includes("last successfully loaded")'), 'refresh error');
    assert.equal(await evaluate('document.querySelector("#connection").textContent'), 'Server unavailable');
    assert.notEqual(await evaluate('document.querySelector("#latest-date").textContent'), '—');
    await set('window.previewFailure=false; window.fixture=' + JSON.stringify(fixture(0, 0)));
    await click('#refresh');
    await until(() => evaluate('document.querySelector("#dashboard-content").hidden'), 'empty dashboard');
    assert.match(await evaluate('document.querySelector("#feedback").textContent'), /No measurements/);

    await set('window.fixture=' + JSON.stringify(fixture(1, 1)));
    await click('#refresh');
    await until(() => evaluate('!document.querySelector("#dashboard-content").hidden'), 'single dataset loaded');
    await click('[data-days="all"]');
    await until(() => evaluate('document.querySelector("#stat-records").textContent==="1"'), 'single observation');
    assert.equal(await evaluate('document.querySelectorAll("#trend-card svg [data-series]").length'), 0);
    assert.equal(await evaluate('document.querySelector("#fruit-rate").textContent'), '—');
    await bounded(390);

    await set('window.fixture=' + JSON.stringify(fixture(190, 60)));
    await click('#refresh');
    await until(() => evaluate('document.querySelectorAll("#fruit-select option").length===60'), 'large dataset');
    assert.equal(await evaluate('document.querySelectorAll("#history-rows tr").length'), 12);
    await bounded(390);
    await call('Page.navigate', { url: base });
    await until(() => evaluate('document.querySelector("#trend-card [data-series]") !== null'), 'screenshot fixture');
    await delay(120);
    await shot('mobile-390.png', true);
    await viewport(1440, 1040, false);
    await delay(120);
    await shot('desktop-1440.png', true);
    await viewport(390, 844, true);
    await call('Page.removeScriptToEvaluateOnNewDocument', { identifier: init.identifier });
    await call('Page.navigate', { url: base });
    await until(() => evaluate('document.querySelector("#connection")?.textContent==="Server online"'), 'live demo API');
    await bounded(390);
    console.log('Browser checks passed at 320, 375, 390, 768, 1024, 1440 and 1920 px.');
    console.log('Screenshots: ' + screenshots);
  } finally {
    cdp?.close();
    for (const { process } of [edge, web]) {
      if (process.exitCode !== null) continue;
      const ended = once(process, 'exit');
      process.kill();
      await Promise.race([ended, delay(3000)]).catch(() => {});
    }
    await fs.rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => {});
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
