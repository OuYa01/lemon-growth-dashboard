'use strict';

const $ = id => document.getElementById(id);
const dayMs = 86_400_000;
const colors = ['#28634a', '#a45627', '#345f83', '#7b527d', '#778031', '#93545d'];
const axis = '#4d6255';
const grid = '#dfe8df';
const fmtDay = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
const fmtTick = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
const fmtTime = new Intl.DateTimeFormat('en-GB', { dateStyle: 'short', timeStyle: 'short' });
const initialZoom = () => ({ scale: 1, offset: 0 });
const state = {
  data: null, anomalies: null, loading: false, preset: 'all', range: null,
  fruit: null, comparison: [], hiddenFruits: new Set(), page: 0, history: [],
  median: true, spread: true, metric: 'diameter',
  historyFruit: '', historySort: 'newest', pageSize: 12, recordConfidence: new Map(),
  zero: { trend: false, fruit: false },
  zoom: { trend: initialZoom(), fruit: initialZoom() },
};
const charts = {};
let expanded = null;
const time = date => Date.parse(date + 'T00:00:00Z');
const isoDay = value => new Date(value).toISOString().slice(0, 10);
const displayDay = date => fmtDay.format(time(date));
const number = value => value.toLocaleString('en-GB');
const cm = value => value.toFixed(2);
const changeInCm = (value, digits) => (value > 0 ? '+' : '') + value.toFixed(digits);
const percent = value => Number.isFinite(value) && value >= 0 && value <= 1 ? (value * 100).toFixed(1) + '%' : '—';
const recordKey = (date, id) => date + '/' + id;

function scopeURL(path) {
  const query = new URLSearchParams(location.search);
  return query.has('scope') && $('experiment-scope')
    ? path + '?' + new URLSearchParams({ scope: query.get('scope') })
    : path;
}

async function requestJSON(path) {
  const response = await fetch(scopeURL(path), { cache: 'no-store', signal: AbortSignal.timeout(12_000) });
  if (!response.ok) throw new Error('Request failed');
  return response.json();
}

function feedback(message, error = false) {
  const region = $('feedback');
  region.textContent = message;
  region.hidden = !message;
  region.classList.toggle('problem', error);
}

function renderSource() {
  const { _meta: meta, summary } = state.data;
  const scope = meta.scope;
  const explicitDemo = scope?.dataset_provenance;
  const label = $('dataset-label');
  const kind = meta.demo ? (explicitDemo === 'synthetic' ? 'Synthetic data' : 'Demonstration data')
    : explicitDemo === 'operator_provided' ? 'Research data' : 'Unclassified data';
  label.textContent = kind;
  label.classList.toggle('demo', meta.demo);
  label.classList.toggle('testing', kind === 'Unclassified data');
  label.hidden = false;
  $('scope-label').textContent = scope ? scope.experiment_id + ' · ' + scope.device_id : '';
  $('dataset-description').textContent = meta.demo ? 'Demonstration measurements for exploring the dashboard'
    : explicitDemo === 'operator_provided' ? 'Laboratory research measurements' : 'Daily fruit measurements';
  const newest = summary.latest_date;
  $('latest-date').textContent = newest ? displayDay(newest) : 'No measurements';
  const age = newest ? Math.floor((time(isoDay(Date.now())) - time(newest)) / dayMs) : null;
  $('data-age').textContent = age === null ? 'No observation date available'
    : age === 0 ? 'Measured today' : age === 1 ? 'Measured yesterday'
    : age > 1 ? 'Measured ' + number(age) + ' days ago' : 'Review the recorded date';
}

function updateRange() {
  const dates = state.data.fleet_daily;
  if (!dates.length) return;
  const first = dates[0].date, last = dates.at(-1).date;
  for (const id of ['date-from', 'date-to']) {
    $(id).min = first;
    $(id).max = last;
  }
  if (state.preset === 'all') state.range = { start: first, end: last };
  else if (state.preset) state.range = {
    start: isoDay(Math.max(time(first), time(last) - (Number(state.preset) - 1) * dayMs)),
    end: last,
  };
  if (state.range) {
    $('date-from').value = state.range.start;
    $('date-to').value = state.range.end;
  }
}

async function refresh() {
  if (state.loading) return;
  state.loading = true;
  $('refresh').disabled = true;
  try {
    const [data, anomalies] = await Promise.all([
      requestJSON('/api/data'), requestJSON('/api/anomalies').catch(() => null),
    ]);
    const before = state.data;
    const changed = !before || JSON.stringify([before.fleet_daily, before.lemon_daily, before._meta.scope,
      before.summary, before._meta.demo, state.anomalies]) !== JSON.stringify([data.fleet_daily, data.lemon_daily,
      data._meta.scope, data.summary, data._meta.demo, anomalies]);
    state.data = data;
    state.anomalies = anomalies;
    $('connection').textContent = 'Server online';
    $('connection').classList.remove('warning');
    $('last-check').textContent = fmtTime.format(new Date());
    renderSource();

    $('dashboard-content').hidden = !data.fleet_daily.length;
    if (!data.fleet_daily.length) {
      feedback('No measurements are available for this experiment yet.');
      return;
    }
    feedback('');
    if (changed) {
      state.recordConfidence.clear();
      const datesChanged = !before || before.fleet_daily[0]?.date !== data.fleet_daily[0]?.date ||
        before.fleet_daily.at(-1)?.date !== data.fleet_daily.at(-1)?.date;
      if (!state.range || (datesChanged && state.preset)) updateRange();
      else {
        for (const id of ['date-from', 'date-to']) {
          $(id).min = data.fleet_daily[0].date;
          $(id).max = data.fleet_daily.at(-1).date;
        }
      }
      if (!before || JSON.stringify(before.lemon_ids) !== JSON.stringify(data.lemon_ids)) updateFruits();
      render();
    }
    if (data._meta.scope && !document.body.hasAttribute('data-public-research')) {
      const confidence = await loadRecordConfidence(data._meta.scope);
      if (confidence) state.recordConfidence = confidence;
      renderHistory();
    }
  } catch (_) {
    $('connection').textContent = 'Server unavailable';
    $('connection').classList.add('warning');
    feedback(state.data?.fleet_daily.length
      ? 'Refresh failed. The dashboard is showing the last successfully loaded measurements.'
      : 'Measurements could not be loaded. Select Refresh to try again.', true);
  } finally {
    state.loading = false;
    $('refresh').disabled = false;
  }
}

async function loadRecordConfidence(scope) {
  try {
    const response = await fetch(scopeURL('/api/download'), { cache: 'no-store', signal: AbortSignal.timeout(4_000) });
    if (!response.ok) return null;
    const [header, ...lines] = (await response.text()).trim().split(/\r?\n/);
    const fields = header.split(',');
    const scopeFields = ['device_id', 'experiment_id', 'dataset_provenance'];
    const [date, id, diameter, confidence, ...scopeColumns] =
      ['date', 'lemon_id', 'diameter_cm', 'confidence', ...scopeFields].map(name => fields.indexOf(name));
    if ([date, id, diameter, confidence, ...scopeColumns].includes(-1)) return null;
    const records = new Map();
    for (const line of lines) {
      // The scoped export contains scalar identifiers, dates and numbers.
      const values = line.split(',');
      if (values.length !== fields.length || !scopeFields.every((name, i) => scope[name] === values[scopeColumns[i]])) continue;
      const key = recordKey(values[date], values[id]);
      const value = values[confidence] === '' ? NaN : Number(values[confidence]);
      records.set(key, records.has(key) ? null : { confidence: value, diameter: Number(values[diameter]) });
    }
    return records;
  } catch (_) {
    return null;
  }
}

const inRange = item => state.range && item.date >= state.range.start && item.date <= state.range.end;
const fleet = () => (state.data?.fleet_daily || []).filter(inRange);
const fruitRows = id => (state.data?.lemon_daily[id] || []).filter(inRange);

function updateFruits() {
  const ids = state.data.lemon_ids.map(String);
  state.fruit = ids.includes(state.fruit) ? state.fruit : ids[0];
  state.comparison = state.comparison.filter(id => ids.includes(id));
  const select = $('fruit-select');
  select.replaceChildren(...ids.map(id => new Option('Fruit ' + id, id)));
  if (state.fruit) select.value = state.fruit;
  if (!ids.includes(state.historyFruit)) state.historyFruit = '';
  const history = $('history-fruit');
  history.replaceChildren(new Option('All fruits', ''), ...ids.map(id => new Option('Fruit ' + id, id)));
  history.value = state.historyFruit;
  renderFruitLegend();
}

function visibleFruitIds() {
  return [state.fruit, ...state.comparison.filter(id => id !== state.fruit)].filter(Boolean).slice(0, 6);
}

function renderFruitLegend() {
  const ids = visibleFruitIds();
  $('compare-fruit').disabled = !state.fruit || state.comparison.includes(state.fruit) || state.comparison.length >= 5;
  $('fruit-legend').replaceChildren(...ids.flatMap((id, i) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'legend-button';
    const dot = document.createElement('i');
    dot.style.setProperty('--series', colors[i]);
    button.append(dot, 'Fruit ' + id);
    button.setAttribute('aria-pressed', String(!state.hiddenFruits.has(id)));
    button.addEventListener('click', () => {
      if (state.hiddenFruits.has(id)) state.hiddenFruits.delete(id);
      else state.hiddenFruits.add(id);
      button.setAttribute('aria-pressed', String(!state.hiddenFruits.has(id)));
      draw('fruit');
    });
    if (!state.comparison.includes(id)) return [button];
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'button icon-button';
    remove.textContent = '×';
    remove.setAttribute('aria-label', 'Remove fruit ' + id + ' from comparison');
    remove.addEventListener('click', () => {
      state.comparison = state.comparison.filter(value => value !== id);
      renderFruitLegend();
      $('compare-fruit').focus();
      draw('fruit');
    });
    return [button, remove];
  }));
}

function renderFruitStats() {
  const rows = fruitRows(state.fruit);
  const first = rows[0], latest = rows.at(-1);
  const elapsed = first ? (time(latest.date) - time(first.date)) / dayMs : 0;
  const delta = elapsed > 0 ? latest.median - first.median : null;
  $('fruit-initial').textContent = first ? cm(first.median) + ' cm' : '—';
  $('fruit-latest').textContent = latest ? cm(latest.median) + ' cm' : '—';
  $('fruit-change').textContent = delta === null ? '—' : changeInCm(delta, 2) + ' cm';
  $('fruit-days').textContent = number(rows.length);
  $('fruit-rate').textContent = delta === null ? '—' : changeInCm(delta / elapsed, 3) + ' cm/day';
}

function renderHistory() {
  const selection = state.history.filter(row => !state.historyFruit || row.id === state.historyFruit);
  const sort = {
    oldest: (a, b) => a.date.localeCompare(b.date),
    largest: (a, b) => b.median - a.median,
    smallest: (a, b) => a.median - b.median,
    fruit: (a, b) => Number(a.id) - Number(b.id),
  }[state.historySort];
  if (sort) selection.sort(sort);
  const pages = Math.max(1, Math.ceil(selection.length / state.pageSize));
  state.page = Math.min(state.page, pages - 1);
  const start = state.page * state.pageSize;
  const slice = selection.slice(start, start + state.pageSize);
  const tbody = $('history-rows');
  tbody.replaceChildren();
  if (!slice.length) {
    const cell = tbody.insertRow().insertCell();
    cell.colSpan = 5;
    cell.textContent = 'No measurements match these filters.';
  }
  for (const row of slice) {
    const tr = tbody.insertRow();
    const detail = state.recordConfidence.get(recordKey(row.date, row.id));
    const confidence = row.model_confidence ?? row.confidence ??
      (detail?.diameter === row.median ? detail.confidence : null);
    const count = row.valid_session_count ?? row.observation_count;
    const values = [displayDay(row.date), 'Fruit ' + row.id, cm(row.median), percent(confidence),
      Number.isSafeInteger(count) && count > 0 ? number(count) : '—'];
    for (const value of values) tr.insertCell().textContent = value;
  }
  $('page-status').textContent = slice.length
    ? number(start + 1) + '–' + number(start + slice.length) + ' of ' + number(selection.length)
    : '0 records';
  $('previous-page').disabled = state.page === 0;
  $('next-page').disabled = state.page >= pages - 1;
  $('export-csv').disabled = !state.history.length;
}

function renderAnomalies() {
  const values = state.anomalies?.anomalies?.filter(inRange);
  $('anomaly-count').textContent = values ? number(values.length) : 'Unavailable';
  const list = $('anomaly-list');
  list.replaceChildren();
  const rows = values?.length ? values.slice(0, 20).map(item =>
    displayDay(item.date) + ' · Fruit ' + item.lemon_id + ' · ' + (item.delta > 0 ? '+' : '') + cm(item.delta) + ' cm')
    : [values ? 'No flagged changes in this date range.' : 'Anomaly data could not be loaded.'];
  if (values?.length > 20) rows.push('Showing the 20 largest flagged changes.');
  for (const text of rows) {
    const li = document.createElement('li');
    li.textContent = text;
    list.append(li);
  }
}

function render() {
  const selected = fleet(), latest = selected.at(-1);
  state.history = Object.entries(state.data.lemon_daily).flatMap(([id]) => fruitRows(id).map(row => ({ ...row, id })))
    .sort((a, b) => b.date.localeCompare(a.date) || Number(a.id) - Number(b.id));
  $('stat-count').textContent = latest ? number(latest.count) : '—';
  $('stat-diameter').textContent = latest ? cm(latest.median) + ' cm' : '—';
  $('stat-days').textContent = number(selected.length);
  $('stat-records').textContent = number(state.history.length);
  $('stat-confidence').textContent = percent(state.data.summary.avg_confidence);
  renderFruitStats();
  $('distribution-date').textContent = latest ? displayDay(latest.date) : 'No measured day in range';
  renderHistory();
  renderAnomalies();
  for (const kind of Object.keys(charts)) draw(kind);
}

function svg(parent, tag, attrs, content) {
  const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
  if (content !== undefined) element.textContent = content;
  parent.append(element);
  return element;
}

function label(parent, x, y, text, attrs = {}) {
  return svg(parent, 'text', { x, y, fill: axis, 'font-size': 12, 'font-family': 'Segoe UI, sans-serif', ...attrs }, text);
}

function line(parent, x1, y1, x2, y2, color, attrs = {}) {
  return svg(parent, 'line', { x1, y1, x2, y2, stroke: color, ...attrs });
}

function scale(min, max, start, end) {
  return value => start + (value - min) / (max - min) * (end - start);
}

function radiusScale(values, integer = false, zeroBased = false) {
  let lo = Infinity, hi = -Infinity;
  for (const value of values) {
    lo = Math.min(lo, value);
    hi = Math.max(hi, value);
  }
  if (integer) {
    const step = Math.max(1, Math.ceil(hi / 4));
    return { lo: 0, hi: 4 * step, step };
  }
  const spread = Math.max(.15, zeroBased ? hi : hi - lo);
  const approx = spread / 4;
  const base = Math.pow(10, Math.floor(Math.log10(approx)));
  const step = [1, 2, 2.5, 5, 10].map(value => value * base).find(value => value >= approx);
  const bottom = zeroBased ? 0 : Math.max(0, Math.floor(lo / step - .2) * step);
  const top = Math.max(bottom + step * 2, Math.ceil(hi / step + .15) * step);
  return { lo: bottom, hi: top, step };
}

function setupChart(chart) {
  const { plot, svgRoot } = chart;
  const width = Math.max(170, Math.round(plot.clientWidth));
  const height = Math.max(170, Math.round(plot.clientHeight));
  svgRoot.replaceChildren();
  svgRoot.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
  svg(svgRoot, 'rect', { width, height, fill: '#fff' });
  chart.points = [];
  chart.cursor = null;
  chart.active = null;
  chart.tip.hidden = true;
  chart.bounds = { width, height, left: 51, right: width - 17, top: 17, bottom: height - 44 };
  return chart.bounds;
}

function chartEmpty(chart, bounds, message) {
  label(chart.svgRoot, bounds.width / 2, bounds.height / 2, message, { 'text-anchor': 'middle' });
  chart.card.querySelector('[data-png]').disabled = true;
}

function levels(chart, bounds, range, unit, digits = 1) {
  const y = scale(range.lo, range.hi, bounds.bottom, bounds.top);
  const { left, right, top, bottom } = bounds;
  for (let i = 0; i <= Math.round((range.hi - range.lo) / range.step); i++) {
    const value = range.lo + i * range.step;
    line(chart.svgRoot, left, y(value), right, y(value), grid);
    label(chart.svgRoot, left - 7, y(value) + 4, value.toFixed(digits), { 'text-anchor': 'end' });
  }
  label(chart.svgRoot, 12, (top + bottom) / 2, unit, {
    transform: 'rotate(-90 12 ' + (top + bottom) / 2 + ')', 'text-anchor': 'middle',
  });
  return y;
}

function dateDomain(selected, zoom) {
  const start = time(selected[0].date), end = time(selected.at(-1).date);
  if (start === end) return { lo: start - dayMs / 2, hi: end + dayMs / 2 };
  return { lo: start + (end - start) * zoom.offset, hi: start + (end - start) * (zoom.offset + 1 / zoom.scale) };
}

function dateTicks(chart, bounds, domain, x) {
  const { left, right, bottom, width, height } = bounds;
  const first = Math.ceil(domain.lo / dayMs), last = Math.floor(domain.hi / dayMs);
  const slots = Math.max(2, Math.floor((right - left) / 72));
  const count = Math.min(slots, last - first + 1);
  line(chart.svgRoot, left, bottom, right, bottom, grid);
  for (let tick = 0; tick < count; tick++) {
    const i = first + Math.round(tick * (last - first) / Math.max(1, count - 1));
    const pixel = x(i * dayMs);
    const align = pixel < left + 22 ? 'start' : pixel > right - 22 ? 'end' : 'middle';
    label(chart.svgRoot, pixel, bottom + 17, fmtTick.format(i * dayMs), { 'text-anchor': align });
  }
  label(chart.svgRoot, width / 2, height - 5, 'Measurement date', { 'text-anchor': 'middle' });
}

function segments(rows) {
  const groups = [];
  for (const row of rows) {
    const group = groups.at(-1);
    if (!group || time(row.date) - time(group.at(-1).date) !== dayMs) groups.push([row]);
    else group.push(row);
  }
  return groups;
}

function pathFor(rows, x, y, key) {
  return rows.map((row, i) => (i ? 'L' : 'M') + x(time(row.date)).toFixed(2) + ' ' + y(row[key]).toFixed(2)).join(' ');
}

function timeline(chart, bounds, selected, series, { band = false, count = false } = {}) {
  if (!selected.length) return chartEmpty(chart, bounds, 'No observations in this range');
  const zoom = state.zoom[chart.kind];
  const domain = dateDomain(selected, zoom);
  const x = scale(domain.lo, domain.hi, bounds.left, bounds.right);
  const inside = row => time(row.date) >= domain.lo && time(row.date) <= domain.hi;
  const drawn = series.flatMap(item => item.rows);
  if (!drawn.length && !band) return chartEmpty(chart, bounds, 'No observations in the selected series');
  const values = drawn.filter(inside).map(row => row.median);
  if (band) {
    for (const row of selected.filter(inside)) values.push(row.q25, row.q75);
  }
  if (!values.length) return chartEmpty(chart, bounds, 'No observations in this view');
  const range = radiusScale(values, count, state.zero[chart.kind]);
  const precision = range.step < .1 ? 2 : 1;
  const y = levels(chart, bounds, range, count ? 'Fruits detected' : 'Diameter (cm)', count ? 0 : precision);
  dateTicks(chart, bounds, domain, x);
  const defs = svg(chart.svgRoot, 'defs', {});
  const clipName = 'clip-' + chart.kind;
  const clip = svg(defs, 'clipPath', { id: clipName });
  svg(clip, 'rect', { x: bounds.left, y: bounds.top, width: bounds.right - bounds.left, height: bounds.bottom - bounds.top });
  const layer = svg(chart.svgRoot, 'g', { 'clip-path': 'url(#' + clipName + ')' });
  if (band) {
    for (const group of segments(selected)) {
      if (group.length === 1) {
        const row = group[0];
        line(layer, x(time(row.date)), y(row.q25), x(time(row.date)), y(row.q75), '#96b49d', { 'stroke-width': 4 });
      } else {
        const top = pathFor(group, x, y, 'q75');
        const bottom = pathFor([...group].reverse(), x, y, 'q25');
        svg(layer, 'path', { d: top + ' L' + bottom.slice(1) + ' Z', fill: '#dce9dc', 'data-band': '' });
      }
    }
  }
  const byDate = new Map();
  for (const item of series) {
    for (const group of segments(item.rows)) {
      if (group.length > 1) svg(layer, 'path', { d: pathFor(group, x, y, 'median'), fill: 'none',
        stroke: item.color, 'stroke-width': 2.3, 'stroke-linecap': 'round', 'data-series': item.label });
    }
    for (const row of item.rows.filter(inside)) {
      const px = x(time(row.date)), py = y(row.median);
      svg(layer, 'circle', { cx: px, cy: py, r: item.rows.length > 65 ? 2.7 : 4, fill: item.color, stroke: '#fff', 'stroke-width': 1 });
      const point = byDate.get(row.date) || { x: px, y: py, title: displayDay(row.date), labels: [] };
      point.labels.push(count ? number(row.median) + ' fruits detected' : item.label + ' ' + cm(row.median) + ' cm');
      byDate.set(row.date, point);
    }
  }
  if (band) {
    for (const row of selected.filter(inside)) {
      const point = byDate.get(row.date) ||
        { x: x(time(row.date)), y: y(row.q75), title: displayDay(row.date), labels: [] };
      point.labels.push('Middle 50%: ' + cm(row.q25) + '–' + cm(row.q75) + ' cm');
      byDate.set(row.date, point);
    }
  }
  chart.points = [...byDate.values()].sort((a, b) => a.x - b.x);
  chart.card.querySelector('[data-png]').disabled = !chart.points.length;
}

function distribution(chart, bounds, selected) {
  const latest = selected.at(-1)?.date;
  const values = state.history.filter(row => row.date === latest).map(row => row.median);
  $('distribution-note').textContent = '';
  if (!values.length) return chartEmpty(chart, bounds, 'No diameters in this date range');
  const min = Math.min(...values), max = Math.max(...values);
  const count = min === max ? 1 : Math.min(18, Math.max(4, values.length));
  const span = min === max ? .2 : (max - min) / count;
  const begin = min === max ? min - span / 2 : min;
  const bins = Array.from({length: count}, (_, i) => ({ start: begin + i * span, end: begin + (i + 1) * span, count: 0 }));
  for (const value of values) bins[Math.min(count - 1, Math.floor((value - begin) / span))].count++;
  const x = scale(begin, bins.at(-1).end, bounds.left, bounds.right);
  const y = levels(chart, bounds, radiusScale(bins.map(bin => bin.count), true), 'Fruit count', 0);
  for (const bin of bins) {
    if (!bin.count) continue;
    const left = x(bin.start), right = x(bin.end), top = y(bin.count);
    svg(chart.svgRoot, 'rect', { x: left + 1, y: top, width: Math.max(1, right - left - 3),
      height: bounds.bottom - top, fill: '#58856a', rx: 2 });
    chart.points.push({ x: (left + right) / 2, y: top,
      title: cm(bin.start) + '–' + cm(bin.end) + ' cm', labels: [number(bin.count) + ' fruits'] });
  }
  const mean = values.reduce((sum, value) => sum + value, 0) / values.length;
  line(chart.svgRoot, x(mean), bounds.top, x(mean), bounds.bottom, '#a45627', { 'stroke-dasharray': '5 4', 'stroke-width': 2 });
  for (const value of (min === max ? [min] : [min, (min + max) / 2, max])) {
    label(chart.svgRoot, x(value), bounds.bottom + 17, cm(value), { 'text-anchor': value === min && min !== max
      ? 'start' : value === max && min !== max ? 'end' : 'middle' });
  }
  label(chart.svgRoot, bounds.width / 2, bounds.height - 5, 'Diameter (cm)', { 'text-anchor': 'middle' });
  $('distribution-note').textContent = number(values.length) + ' fruits observed · Mean ' + cm(mean) + ' cm (dashed line)';
  chart.card.querySelector('[data-png]').disabled = false;
}

function draw(kind) {
  const chart = charts[kind];
  if (!state.data || $('dashboard-content').hidden || !chart.plot.clientWidth) return;
  const bounds = setupChart(chart);
  const selected = fleet();
  if (kind === 'distribution') return distribution(chart, bounds, selected);
  if (kind === 'fruit') {
    const items = visibleFruitIds().map((id, i) => ({ id, color: colors[i], label: 'Fruit ' + id, rows: fruitRows(id) }));
    timeline(chart, bounds, selected, items.filter(item => !state.hiddenFruits.has(item.id)));
  } else {
    const count = state.metric === 'count';
    $('trend-legend').hidden = count;
    $('trend-axis').hidden = count;
    $('trend-description').textContent = count ? 'Unique fruits on each observed day'
      : 'Fleet median and middle 50% of diameters';
    const rows = count ? selected.map(row => ({ date: row.date, median: row.count })) : selected;
    const series = count || state.median ? [{ label: 'Median', color: colors[0], rows }] : [];
    timeline(chart, bounds, selected, series, { band: !count && state.spread, count });
  }
  updateZoomControls(chart);
}

function updateZoomControls(chart) {
  const zoom = state.zoom[chart.kind];
  const enabled = fleet().length > 1;
  chart.card.querySelector('[data-zoom="in"]').disabled = !enabled || zoom.scale >= 12;
  chart.card.querySelector('[data-zoom="out"]').disabled = !enabled || zoom.scale <= 1;
  chart.card.querySelector('[data-zoom="left"]').disabled = !enabled || zoom.offset <= 0;
  chart.card.querySelector('[data-zoom="right"]').disabled = !enabled || zoom.offset >= 1 - 1 / zoom.scale - .00001;
  chart.card.querySelector('[data-zoom="reset"]').disabled = !enabled || zoom.scale <= 1;
}

function clampZoom(zoom, offset) {
  zoom.offset = Math.min(1 - 1 / zoom.scale, Math.max(0, offset));
}

function zoomAction(kind, action) {
  const zoom = state.zoom[kind];
  if (action === 'reset') state.zoom[kind] = initialZoom();
  else if (action === 'left' || action === 'right') clampZoom(zoom, zoom.offset + (action === 'left' ? -.3 : .3) / zoom.scale);
  else {
    const center = zoom.offset + .5 / zoom.scale;
    zoom.scale = action === 'in' ? Math.min(12, zoom.scale * 1.6) : Math.max(1, zoom.scale / 1.6);
    clampZoom(zoom, center - .5 / zoom.scale);
  }
  draw(kind);
}

function showObservation(chart, index) {
  const point = chart.points[index];
  if (!point) return;
  chart.active = index;
  const title = document.createElement('strong');
  title.textContent = point.title;
  const labels = point.labels.map(value => {
    const row = document.createElement('span');
    row.textContent = value;
    return row;
  });
  chart.tip.replaceChildren(title, ...labels);
  const { width, left, right, top, bottom } = chart.bounds;
  chart.tip.style.left = point.x > width / 2 ? '9px' : 'auto';
  chart.tip.style.right = point.x > width / 2 ? 'auto' : '9px';
  chart.tip.hidden = false;
  chart.cursor?.remove();
  chart.cursor = svg(chart.svgRoot, 'g', { 'data-cursor': '', 'pointer-events': 'none' });
  const dash = { 'stroke-dasharray': '4 4' };
  line(chart.cursor, point.x, top, point.x, bottom, '#617c6a', dash);
  line(chart.cursor, left, point.y, right, point.y, '#617c6a', dash);
  svg(chart.cursor, 'circle', { cx: point.x, cy: point.y, r: 6, fill: 'none', stroke: '#ad602b', 'stroke-width': 2 });
}

function hideObservation(chart) {
  chart.tip.hidden = true;
  chart.cursor?.remove();
  chart.cursor = null;
}

function pickObservation(chart, clientX) {
  const position = clientX - chart.plot.getBoundingClientRect().left;
  let best = -1;
  chart.points.forEach((point, index) => {
    if (best < 0 || Math.abs(point.x - position) < Math.abs(chart.points[best].x - position)) best = index;
  });
  showObservation(chart, best);
}

function attachChart(card) {
  const kind = card.dataset.chart;
  const plot = card.querySelector('[data-plot]');
  const chart = { kind, card, plot, svgRoot: plot.querySelector('svg'), tip: plot.querySelector('.chart-tip'), points: [] };
  charts[kind] = chart;
  let drag = null;
  plot.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    drag = { x: event.clientX, offset: state.zoom[kind]?.offset, moved: false };
    plot.setPointerCapture(event.pointerId);
  });
  plot.addEventListener('pointermove', event => {
    const zoom = state.zoom[kind];
    if (drag && zoom?.scale > 1 && (drag.moved || Math.abs(event.clientX - drag.x) >= 8)) {
      drag.moved = true;
      clampZoom(zoom, drag.offset + (drag.x - event.clientX) / (plot.clientWidth * zoom.scale));
      draw(kind);
    } else if (!drag && event.pointerType === 'mouse') pickObservation(chart, event.clientX);
  });
  plot.addEventListener('pointerup', event => {
    if (!drag?.moved) pickObservation(chart, event.clientX);
    drag = null;
  });
  plot.addEventListener('pointercancel', () => { drag = null; });
  plot.addEventListener('lostpointercapture', () => { drag = null; });
  plot.addEventListener('pointerleave', event => { if (!drag && event.pointerType === 'mouse') hideObservation(chart); });
  plot.addEventListener('blur', () => hideObservation(chart));
  plot.addEventListener('keydown', event => {
    if (event.key === 'Escape') return hideObservation(chart);
    if (!chart.points.length || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const last = chart.active ?? (event.key === 'ArrowRight' ? -1 : chart.points.length);
    showObservation(chart, Math.max(0, Math.min(chart.points.length - 1, last + (event.key === 'ArrowRight' ? 1 : -1))));
  });
  for (const button of card.querySelectorAll('[data-zoom]')) button.addEventListener('click', () => zoomAction(kind, button.dataset.zoom));
  card.querySelector('[data-expand]').addEventListener('click', event => expand(chart, event.currentTarget));
  card.querySelector('[data-png]').addEventListener('click', () => exportPNG(chart));
  new ResizeObserver(() => draw(kind)).observe(plot);
}

function expand(chart, button) {
  const placeholder = document.createElement('div');
  placeholder.className = 'chart-placeholder';
  chart.card.before(placeholder);
  expanded = { chart, placeholder, button };
  $('expanded-title').textContent = chart.card.querySelector('h3').textContent;
  button.hidden = true;
  $('expanded-chart').append(chart.card);
  $('chart-dialog').showModal();
  $('close-chart').focus();
}

function download(blob, name) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 500);
}

function exportPNG(chart) {
  const clone = chart.svgRoot.cloneNode(true);
  clone.querySelector('[data-cursor]')?.remove();
  const [, , width, height] = clone.getAttribute('viewBox').split(' ').map(Number);
  clone.setAttribute('width', width);
  clone.setAttribute('height', height + 42);
  clone.setAttribute('viewBox', '0 0 ' + width + ' ' + (height + 42));
  svg(clone, 'rect', { x: 0, y: height, width, height: 42, fill: '#fff' });
  label(clone, 10, height + 16, chart.card.querySelector('h3').textContent + ' · ' + $('dataset-label').textContent);
  label(clone, 10, height + 33, state.range.start + ' to ' + state.range.end + ' · El Guerdane');
  const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(clone)], { type: 'image/svg+xml;charset=utf-8' }));
  const image = new Image();
  image.onload = () => {
    const canvas = document.createElement('canvas');
    canvas.width = width * 2;
    canvas.height = (height + 42) * 2;
    canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
    canvas.toBlob(blob => {
      if (blob) download(blob, 'citrus-' + chart.kind + '.png');
      else $('action-status').textContent = 'Chart export failed.';
    });
    URL.revokeObjectURL(url);
  };
  image.onerror = () => { URL.revokeObjectURL(url); $('action-status').textContent = 'Chart export failed.'; };
  image.src = url;
}

function exportCSV() {
  const scope = state.data._meta.scope;
  const fields = ['date', 'lemon_id', 'diameter_cm'];
  if (scope) fields.push('device_id', 'experiment_id', 'dataset_provenance');
  const rows = [...state.history].sort((a, b) => a.date.localeCompare(b.date) || Number(a.id) - Number(b.id));
  const csv = [fields, ...rows.map(row => [row.date, row.id, row.median,
    ...(scope ? [scope.device_id, scope.experiment_id, scope.dataset_provenance] : [])])]
    .map(row => row.map(item => '"' + String(item).replaceAll('"', '""') + '"').join(',')).join('\r\n');
  download(new Blob([csv], { type: 'text/csv;charset=utf-8' }),
    'citrus-' + state.range.start + '-to-' + state.range.end + '.csv');
}

function applyRange(preset) {
  state.preset = preset;
  $('date-error').hidden = true;
  for (const button of document.querySelectorAll('[data-days]')) {
    button.setAttribute('aria-pressed', String(button.dataset.days === preset));
  }
  updateRange();
  state.page = 0;
  state.zoom.trend = initialZoom();
  state.zoom.fruit = initialZoom();
  render();
}

for (const card of document.querySelectorAll('[data-chart]')) attachChart(card);
$('refresh').addEventListener('click', refresh);
$('export-csv').addEventListener('click', exportCSV);
$('previous-page').addEventListener('click', () => { state.page--; renderHistory(); });
$('next-page').addEventListener('click', () => { state.page++; renderHistory(); });
for (const [id, key] of [['history-fruit', 'historyFruit'], ['history-sort', 'historySort'], ['history-page-size', 'pageSize']]) {
  $(id).addEventListener('change', event => {
    state[key] = key === 'pageSize' ? Number(event.target.value) : event.target.value;
    state.page = 0;
    renderHistory();
  });
}
for (const kind of ['trend', 'fruit']) {
  $(kind + '-zero').addEventListener('change', event => {
    state.zero[kind] = event.target.checked;
    draw(kind);
  });
}
$('close-chart').addEventListener('click', () => $('chart-dialog').close());
$('chart-dialog').addEventListener('close', () => {
  if (!expanded) return;
  const { chart, placeholder, button } = expanded;
  placeholder.replaceWith(chart.card);
  button.hidden = false;
  button.focus();
  expanded = null;
});
$('date-presets').addEventListener('click', event => {
  const button = event.target.closest('[data-days]');
  if (button) applyRange(button.dataset.days);
});
$('date-form').addEventListener('submit', event => {
  event.preventDefault();
  const start = $('date-from').value, end = $('date-to').value;
  if (start > end) {
    $('date-error').textContent = 'The end date must be on or after the start date.';
    $('date-error').hidden = false;
    return;
  }
  state.range = { start, end };
  applyRange(null);
});
$('fruit-select').addEventListener('change', event => {
  state.fruit = event.target.value;
  renderFruitLegend();
  renderFruitStats();
  draw('fruit');
});
$('compare-fruit').addEventListener('click', () => {
  state.comparison.push(state.fruit);
  state.hiddenFruits.delete(state.fruit);
  renderFruitLegend();
  $('fruit-select').focus();
  draw('fruit');
});
$('trend-metric').addEventListener('change', event => { state.metric = event.target.value; draw('trend'); });
for (const [id, key] of [['toggle-median', 'median'], ['toggle-spread', 'spread']]) {
  $(id).addEventListener('click', () => {
    state[key] = !state[key];
    $(id).setAttribute('aria-pressed', String(state[key]));
    draw('trend');
  });
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
setInterval(() => { if (!document.hidden) refresh(); }, 60_000);
refresh();
