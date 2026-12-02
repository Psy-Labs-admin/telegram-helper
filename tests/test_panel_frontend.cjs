'use strict';
// Isolated UI regressions. No browser, server, credentials, or Telegram data.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assets = path.join(__dirname, '..', 'src', 'tg_assistant', 'panel_static');

class Element {
  constructor(tag = 'div') {
    this.tag = tag; this.children = []; this.events = {}; this.className = '';
    this.value = ''; this.hidden = false; this.disabled = false; this.checked = false;
    this.dataset = {}; this.classList = { toggle() {} };
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { const previous = this.events[name]; this.events[name] = previous ? (...args) => { previous(...args); return handler(...args); } : handler; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    const descendants = this.children.flatMap(child => [child, ...child.querySelectorAll('*')]);
    if (selector === '*') return descendants;
    return descendants.filter(child => selector === '.dialog-error' ? child.className === 'dialog-error'
      : selector === 'input:checked' ? child.tag === 'input' && child.checked
      : selector === 'input' ? child.tag === 'input' : false);
  }
}
const tick = () => new Promise(resolve => setImmediate(resolve));
function fixture() {
  return {
    revision: 'synthetic-r1', access_revision: 'synthetic-a1',
    topics: [{ id: 'work', name: 'Работа', prompt: 'Решения', chat_ids: [1] }],
    chats: Array.from({ length: 55 }, (_, i) => ({ id: i + 1, title: `Чат ${i + 1}`,
      kind: 'group', username: null, active: true, allowed: i === 0, auto: false,
      topic_ids: i === 0 ? ['work'] : [] })),
    schedule: { state: 'off', hour: 21, timezone: 'Europe/Moscow' }, busy: false,
  };
}
async function harness(t, state = fixture()) {
  const html = fs.readFileSync(path.join(assets, 'index.html'), 'utf8');
  const elements = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(match => [match[1], new Element()]));
  for (const id of ['topic-dialog', 'paste-dialog', 'review-dialog']) {
    elements[id].append(Object.assign(new Element('p'), { className: 'dialog-error' }));
  }
  elements.filter.value = 'all';
  for (const id of ['opportunity-category', 'opportunity-decision', 'report-origin', 'action-status-filter', 'action-feedback-filter']) elements[id].value = 'all';
  const timers = new Set(), requests = [], documentEvents = {}, windowEvents = {};
  let handler = async url => {
    if (url === '/api/state') return state;
    if (url.startsWith('/api/search?')) return { ids: [54, 55], similar: false };
    throw new Error(`Unexpected request: ${url}`);
  };
  const context = vm.createContext({
    document: { getElementById: id => elements[id], createElement: tag => new Element(tag),
      querySelectorAll: () => [], querySelector: () => null, addEventListener(name, fn) { documentEvents[name] = fn; } },
    location: { hash: '#token=synthetic-token', pathname: '/', search: '' },
    history: { replaceState() {} }, sessionStorage: { setItem() {}, getItem() { return null; } },
    URLSearchParams, confirm: () => true, window: { addEventListener(name, fn) { windowEvents[name] = fn; } },
    setTimeout(fn, ms) { const timer = setTimeout(fn, ms); timers.add(timer); return timer; },
    clearTimeout(timer) { clearTimeout(timer); timers.delete(timer); },
    fetch: async (url, options) => {
      requests.push({ url, options });
      const result = await handler(url, options);
      return result?.httpError ? { ok: false, status: result.status, json: async () => ({ error: result.httpError }) }
        : { ok: true, json: async () => result };
    },
  });
  t.after(() => { for (const timer of timers) clearTimeout(timer); });
  vm.runInContext(fs.readFileSync(path.join(assets, 'panel.js'), 'utf8'), context);
  await tick();
  return { elements, requests, documentEvents, windowEvents, evaluate: code => vm.runInContext(code, context), setHandler: fn => { handler = fn; } };
}

test('nullable titles render with username or ID fallback, including search results', async t => {
  const state = fixture(); state.chats[0].title = null; state.chats[0].username = 'synthetic';
  state.chats[1].title = null; state.chats[54].title = null;
  const ui = await harness(t, state), el = ui.elements;
  assert.equal(el['chat-list'].children.length, 50);
  assert.equal(el['chat-list'].children[0].children[2].children[0].textContent, '@synthetic');
  assert.equal(el['chat-list'].children[1].children[2].children[0].textContent, 'Чат 2');
  el.search.value = 'synthetic'; el.search.events.input();
  assert.equal(el['chat-list'].children.length, 0, 'old query rows are hidden immediately');
  await new Promise(resolve => setTimeout(resolve, 250));
  assert.equal(el['chat-list'].children[1].children[2].children[0].textContent, 'Чат 55');
  assert.equal(el['chat-list'].children[1].children[0]['aria-label'], 'Добавить «Чат 55» в тему');
});

test('forum restriction remains visible in a row and its selection label', async t => {
  const state = fixture();
  state.chats[0].forum_topic = { id: 70001, title: 'Vacancy – Example jobs', state: 'verified' };
  const ui = await harness(t, state);
  const row = ui.elements['chat-list'].children[0];
  assert.match(row.children[2].children[0].textContent, /Example jobs/);
  assert.match(row.children[0]['aria-label'], /Example jobs/);
  assert.match(row.children[2].children[1].children[1].textContent, /Только выбранная тема Telegram/);
});

test('pending refresh disables edits and rejects a queued checkbox intervention', async t => {
  const ui = await harness(t), el = ui.elements;
  const originalCheckbox = el['chat-list'].children[1].children[0];
  let respond;
  ui.setHandler(() => new Promise(resolve => { respond = resolve; }));
  const refreshing = el.refresh.events.click();
  assert.equal(el['chat-list'].children[1].children[0].disabled, true);
  assert.equal(el['new-topic'].disabled, true);
  assert.equal(el['paste-open'].disabled, true);
  originalCheckbox.checked = true; originalCheckbox.events.change();
  assert.equal(ui.evaluate('selected.has(2)'), false, 'previous DOM handler cannot modify the draft while refresh waits');
  respond(fixture()); await refreshing;
  assert.equal(el['chat-list'].children[1].children[0].disabled, false);
  assert.equal(ui.evaluate('selected.has(2)'), false);
});

test('drafts survive failed refresh and old success notice clears on a new edit', async t => {
  const ui = await harness(t), el = ui.elements;
  ui.evaluate("notice('Изменения применены.');");
  const check = el['chat-list'].children[1].children[0]; check.checked = true; check.events.change();
  assert.equal(el.notice.hidden, true);
  ui.setHandler(async () => ({ httpError: 'Синтетический конфликт', status: 409 }));
  await el.refresh.events.click();
  assert.equal(ui.evaluate('selected.has(2)'), true);
  assert.equal(el.notice.textContent, 'Синтетический конфликт');
  assert.equal(el['chat-list'].children[1].children[0].disabled, false);
});

test('global auto grants topic storage, review requires both consents, and conflict preserves drafts', async t => {
  const ui = await harness(t), el = ui.elements, state = fixture();
  const toggle = el['chat-list'].children[1].children[3].children[0]; toggle.checked = true; toggle.events.change();
  assert.equal(ui.evaluate('selected.has(2) && auto.has(2)'), true);
  el.search.value = 'synthetic'; el.search.events.input();
  await new Promise(resolve => setTimeout(resolve, 250));
  assert.equal(ui.evaluate('selected.has(2) && auto.has(2)'), true);
  ui.setHandler(async url => url === '/api/review' ? {
    review_token: 'synthetic-review', expires_in: 30, topic: state.topics[0], added: [state.chats[1]],
    removed: [], new_storage: [state.chats[1]], auto_added: [state.chats[1]], auto_removed: [],
    affected_topics: [], schedule_will_pause: true,
  } : { httpError: 'Синтетический конфликт', status: 409 });
  await el['review-open'].events.click();
  assert.equal(el.apply.disabled, true);
  assert.equal(el.consents.querySelectorAll('input').length, 2);
  for (const consent of el.consents.querySelectorAll('input')) { consent.checked = true; consent.events.change(); }
  assert.equal(el.apply.disabled, false);
  const payload = JSON.parse(ui.requests.find(request => request.url === '/api/review').options.body);
  assert.deepEqual(payload.chat_ids, [1, 2]); assert.deepEqual(payload.auto_chat_ids, [2]);
  await el.apply.events.click();
  assert.equal(ui.evaluate('selected.has(2) && auto.has(2)'), true);
  assert.equal(el.apply.disabled, true);
});

function opportunities(topic = 'work', id = 'manual-1') {
  const row = { row_id: 'opaque-1', category: 'project', title: 'Проект', detail: 'Задача', offer: 'Условия синтетического объявления', role: 'Дизайнер', decision: 'shortlist', reason: 'Подходит', company: null, contacts: [], risk_signals: [], source_links: [], action: { status: 'new', feedback: '', reason: '', revision: 0 } };
  return { report_id: id, origin: id.startsWith('manual') ? 'manual' : 'scheduled', state: 'ready', topic_id: topic, since: 100, until: 200, generated_at: 300, expires_at: Date.now() / 1000 + 3600, delivery: 'not_sent', coverage: { stored: 20, eligible: 10, analyzed: 10, excluded: 10, remaining: 0, processing: 'complete', collection: 'synced', summary: 'Обработано', details: [] }, counts: { project: 1, vacancy: 1 }, findings: [{ category: 'useful', title: 'Полезное', detail: 'Мысль', source_links: [] }], rows: [row, { ...row, row_id: 'opaque-2', category: 'vacancy', title: 'Вакансия', decision: 'clarify' }] };
}
function reportsHandler(reports) {
  return async url => url.startsWith('/api/reports?') ? { reports: reports.map(({ rows, findings, ...header }) => header) }
    : reports.find(report => url === `/api/report?report_id=${encodeURIComponent(report.report_id)}`);
}
async function openResults(ui, reports = [opportunities()]) {
  ui.setHandler(reportsHandler(reports)); ui.elements['view-opportunities'].events.click(); await tick();
}

test('results opening reads list and detail only, preserves chat drafts and filters modes by date', async t => {
  const ui = await harness(t), el = ui.elements;
  const check = el['chat-list'].children[1].children[0]; check.checked = true; check.events.change();
  await openResults(ui, [opportunities(), opportunities('work', 'scheduled-2')]);
  assert.equal(el.catalog.hidden, true); assert.equal(el['draft-bar'].hidden, true);
  assert.equal(el['opportunity-rows'].children.length, 2); assert.equal(el['report-select'].children.length, 2);
  assert.equal(el['report-findings'].hidden, false);
  const facts = el['opportunity-rows'].children[0].children[0].children[2].children[1];
  assert.equal(facts.children[2].textContent, 'Условия из объявления');
  assert.equal(facts.children[3].textContent, 'Условия синтетического объявления');
  el['report-origin'].value = 'scheduled'; el['report-origin'].events.change();
  assert.equal(el['opportunity-rows'].children.length, 0, 'old report clears synchronously'); await tick();
  assert.equal(el['report-select'].children.length, 1); assert.equal(ui.evaluate('selectedReport'), 'scheduled-2');
  el['report-select'].value = 'scheduled-2'; el['report-select'].events.change(); await tick();
  el['view-chats'].events.click(); assert.equal(ui.evaluate('selected.has(2)'), true);
  assert.ok(ui.requests.every(request => request.options.method === 'GET'));
  assert.ok(ui.requests.some(request => request.url === '/api/reports?topic_id=work'));
});

test('category, decision, status and feedback filters operate on acknowledged saved rows', async t => {
  const ui = await harness(t), el = ui.elements, report = opportunities();
  report.rows[1].action = { status: 'applied', feedback: 'useful', reason: '', revision: 1 };
  await openResults(ui, [report]); const requestCount = ui.requests.length;
  for (const [id, value] of [['opportunity-category', 'vacancy'], ['opportunity-decision', 'clarify'], ['action-status-filter', 'applied'], ['action-feedback-filter', 'useful']]) { el[id].value = value; el[id].events.change(); assert.equal(el['opportunity-rows'].children.length, 1); }
  el['action-feedback-filter'].value = 'noise'; el['action-feedback-filter'].events.change();
  assert.equal(el['opportunity-rows'].children.length, 0); assert.equal(ui.requests.length, requestCount);
});

test('refresh clears content immediately, rejects older list replies and clears on error', async t => {
  const ui = await harness(t), el = ui.elements; await openResults(ui);
  const replies = []; const handler = reportsHandler([opportunities('work', 'manual-new')]);
  ui.setHandler(url => url.startsWith('/api/reports?') ? new Promise(resolve => replies.push(resolve)) : handler(url));
  const first = el['opportunity-refresh'].events.click(); assert.equal(el['opportunity-rows'].children.length, 0); assert.equal(el['finding-rows'].children.length, 0);
  const second = el['opportunity-refresh'].events.click(); replies[1]({ reports: [opportunities('work', 'manual-new')] }); await second;
  replies[0]({ reports: [opportunities()] }); await first;
  assert.equal(ui.evaluate('selectedReport'), 'manual-new');
  ui.setHandler(async () => ({ httpError: '<internal-error>', status: 500 })); await el['opportunity-refresh'].events.click();
  assert.equal(el['opportunity-rows'].children.length, 0); assert.match(el['opportunity-status'].textContent, /Не удалось загрузить/);
  assert.doesNotMatch(el['opportunity-status'].textContent, /internal-error/);
});

test('topic change rejects delayed detail and leaves content cleared', async t => {
  const state = fixture(); state.topics.push({ id: 'other', name: 'Другая', prompt: 'Тема', chat_ids: [] });
  const ui = await harness(t, state), el = ui.elements; let respond;
  ui.setHandler(async url => url.startsWith('/api/reports?') ? { reports: [opportunities()] } : new Promise(resolve => { respond = resolve; }));
  el['view-opportunities'].events.click(); await tick(); el.topics.children[1].events.click();
  respond(opportunities()); await tick(); assert.equal(el['opportunity-rows'].children.length, 0);
  assert.equal(el['finding-rows'].children.length, 0); assert.match(el['opportunity-status'].textContent, /Обновить результаты/);
});

test('failed, pending, stale and partial empty never imply complete successful empty', async t => {
  const ui = await harness(t), el = ui.elements;
  for (const state of ['partial', 'failed', 'pending', 'stale']) {
    const report = { ...opportunities(), state, rows: [] }; ui.setHandler(reportsHandler([report])); await el['opportunity-refresh'].events.click();
    assert.equal(el['opportunity-rows'].children.length, 0); assert.doesNotMatch(el['opportunity-status'].textContent, /завершённой сводке/);
    assert.match(el['report-state'].textContent, /Частичная|ошибкой|ожидается|устарела/);
  }
  const report = { ...opportunities(), rows: [], counts: { project: 0, vacancy: 0 } }; ui.setHandler(reportsHandler([report])); await el['opportunity-refresh'].events.click();
  assert.match(el['opportunity-status'].textContent, /завершённой сводке/); assert.match(el['opportunity-counts'].textContent, /Вакансии: 0/);
  assert.match(el['opportunity-window'].textContent, /Europe\/Moscow/);
  report.coverage = { ...report.coverage, collection: 'unconfirmed', analyzed: null, remaining: null }; ui.setHandler(reportsHandler([report])); await el['opportunity-refresh'].events.click();
  assert.match(el['coverage-counts'].textContent, /Обработано: неизвестно/); assert.match(el['coverage-collection'].textContent, /не подтверждена/);
  assert.doesNotMatch(el['opportunity-status'].textContent, /завершённой сводке/);
});

test('actions submit exact independent values, guard pending clicks and acknowledge persistence', async t => {
  const ui = await harness(t), el = ui.elements; await openResults(ui);
  const cell = el['opportunity-rows'].children[0].children[4], [statusLabel, feedbackLabel, reasonLabel, save] = cell.children, status = statusLabel.children[0], feedback = feedbackLabel.children[0], reason = reasonLabel.children[0];
  status.value = 'applied'; feedback.value = 'not_fit'; feedback.events.change(); reason.value = 'conditions'; assert.equal(reason.hidden, false);
  let respond; ui.setHandler(() => new Promise(resolve => { respond = resolve; }));
  const saving = save.events.click(); save.events.click(); assert.equal(save.disabled, true);
  assert.equal(ui.evaluate('opportunityData.rows[0].action.status'), 'new');
  const actionRequests = ui.requests.filter(request => request.url === '/api/opportunity-action'); assert.equal(actionRequests.length, 1);
  assert.deepEqual(JSON.parse(actionRequests[0].options.body), { report_id: 'manual-1', row_id: 'opaque-1', status: 'applied', feedback: 'not_fit', reason: 'conditions', expected_revision: 0 });
  respond({ action: { status: 'applied', feedback: 'not_fit', reason: 'conditions', revision: 1 } }); await saving;
  assert.equal(el['opportunity-rows'].children[0].children[4].children[0].children[0].value, 'applied'); assert.match(el.notice.textContent, /сохранены локально/);
});

test('action conflict clears stale content and reloads, other save error gives no success', async t => {
  const ui = await harness(t), el = ui.elements; await openResults(ui);
  let respond; const fresh = opportunities(); fresh.rows[0].action = { status: 'closed', feedback: '', reason: '', revision: 2 };
  ui.setHandler(async url => url === '/api/opportunity-action' ? { httpError: 'Conflict', status: 409 } : new Promise(resolve => { respond = resolve; }));
  const saving = el['opportunity-rows'].children[0].children[4].children[3].events.click(); await tick();
  assert.equal(el['opportunity-rows'].children.length, 0); respond(fresh); await saving;
  assert.equal(el['opportunity-rows'].children[0].children[4].children[0].children[0].value, 'closed'); assert.match(el.notice.textContent, /другой вкладке/);
  const actionCell = el['opportunity-rows'].children[0].children[4];
  for (const label of actionCell.children.slice(0, 3)) assert.equal(label.children[0].disabled, false, 'reloaded conflict controls are enabled');
  assert.equal(actionCell.children[3].disabled, false, 'reloaded save button is enabled');
  assert.equal(actionCell.children[3].textContent, 'Сохранить');
  ui.setHandler(async () => ({ httpError: 'Failure', status: 500 })); await el['opportunity-rows'].children[0].children[4].children[3].events.click();
  assert.equal(el['opportunity-rows'].children.length, 0); assert.match(el.notice.textContent, /Подтверждения сохранения нет/);
});

test('untrusted report, finding and row fields remain text; sources allow only canonical message links', async t => {
  const ui = await harness(t), el = ui.elements, data = opportunities(), dangerous = '<img src=x onerror=alert(1)>';
  const urls = ['https://t.me/public_chat/123', 'https://t.me/c/1234/56', 'javascript:alert(1)', 'https://t.me.evil.test/public_chat/1', 'https://user@t.me/public_chat/1', 'https://t.me/public_chat/1?thread=2', 'https://t.me/public_chat/1#x', 'https://t.me/public_chat/1/../2', 'https://t.me/public_chat', 'http://t.me/public_chat/1', 'https://t.me:443/public_chat/1'];
  data.message = dangerous; data.findings[0].title = dangerous; data.findings[0].source_links = urls.map(url => ({ url, label: dangerous }));
  data.rows = [{ ...data.rows[0], title: dangerous, detail: dangerous, contacts: [dangerous], source_links: urls.map(url => ({ label: dangerous, url })) }]; await openResults(ui, [data]);
  const row = el['opportunity-rows'].children[0]; assert.equal(row.children[0].children[1].textContent, dangerous);
  for (const container of [row, el['finding-rows']]) { const descendants = container.querySelectorAll('*'); assert.equal(descendants.some(child => child.tag === 'img'), false); const links = descendants.filter(child => child.tag === 'a'); assert.equal(links.length, 2); for (const link of links) { assert.equal(link.target, '_blank'); assert.equal(link.rel, 'noopener noreferrer'); } }
});

test('expiry timer clears rows and findings, focus revalidates read-only', async t => {
  const ui = await harness(t), el = ui.elements, report = opportunities(); report.expires_at = Date.now() / 1000 + 0.04;
  await openResults(ui, [report]); assert.equal(el['opportunity-rows'].children.length, 2);
  await new Promise(resolve => setTimeout(resolve, 65));
  assert.equal(el['opportunity-rows'].children.length, 0); assert.equal(el['finding-rows'].children.length, 0); assert.match(el['report-state'].textContent, /устарела/);
  ui.setHandler(reportsHandler([opportunities()])); ui.windowEvents.focus(); await tick(); assert.equal(el['opportunity-rows'].children.length, 2);
  assert.ok(ui.requests.every(request => request.options.method === 'GET'));
});
