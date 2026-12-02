'use strict';
const $ = id => document.getElementById(id);
const node = (tag, text, className) => { const el = document.createElement(tag); if (text !== undefined) el.textContent = text; if (className) el.className = className; return el; };
let token = new URLSearchParams(location.hash.slice(1)).get('token');
if (location.hash) history.replaceState(null, '', location.pathname + location.search);
try { if (token) sessionStorage.setItem('panel-token', token); else token = sessionStorage.getItem('panel-token'); } catch (_) { /* Token can still be used for this page. */ }
let state, topicId, selected = new Set(), auto = new Set(), searchIds = null, page = 0, searchGeneration = 0, searchTimer, review, reviewTimer, pending = false, searchPending = false;
let activeView = 'chats', opportunityGeneration = 0, opportunityData = null, opportunityPending = false;
let reportList = [], selectedReport = '', expiryTimer;
const actionPending = new Set();
let opportunityMessage = 'Нажмите «Обновить результаты», чтобы загрузить сводки выбранной темы.';
const decisionLabels = { shortlist: 'Стоит откликнуться', clarify: 'Сначала уточнить', reserve: 'Низкий приоритет', unknown: 'Не оценено' };
const statusLabels = { new: 'Новое', interested: 'Интересно', applied: 'Откликнулись', replied: 'Ответили', closed: 'Закрыто' };
const feedbackLabels = { '': 'Без оценки', useful: 'Полезно', not_fit: 'Не подходит', duplicate: 'Дубль', noise: 'Шум' };
const reasonLabels = { '': 'Без уточнения', direction: 'Направление', conditions: 'Условия', application: 'Способ отклика', other: 'Другое' };
const stateLabels = { ready: 'Сводка готова', partial: 'Частичная обработка: охват неполный', failed: 'Обработка завершилась ошибкой', pending: 'Обработка ожидается или продолжается', stale: 'Сводка устарела: содержимое недоступно' };
const opportunityText = value => typeof value === 'string' && value.trim() ? value : '—';
const knownCount = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : 'неизвестно';
function clearOpportunities(message = 'Тема или её настройки изменились. Нажмите «Обновить результаты».', keepList = false) {
  opportunityGeneration++; clearTimeout(expiryTimer); opportunityData = null; opportunityPending = false;
  if (!keepList) { reportList = []; selectedReport = ''; }
  opportunityMessage = message; renderOpportunities();
}
function sourceURL(value) {
  return typeof value === 'string' && /^https:\/\/t\.me\/(?:[A-Za-z][A-Za-z0-9_]{3,31}\/[1-9]\d*|c\/[1-9]\d*\/[1-9]\d*)$/.test(value) ? value : null;
}
function opportunityDate(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 'не указано';
  const date = new Date(value * 1000);
  return Number.isNaN(date.getTime()) ? 'не указано' : date.toLocaleString('ru-RU', { timeZone: state?.schedule?.timezone || 'Europe/Moscow' });
}
function expired(data) { return typeof data?.expires_at === 'number' && data.expires_at * 1000 <= Date.now(); }
function usable(data) { return data && ['ready', 'partial'].includes(data.state) && !expired(data); }
function filteredReports() { return reportList.filter(report => $('report-origin').value === 'all' || report.origin === $('report-origin').value); }
function renderReportList() {
  const reports = filteredReports();
  $('report-select').replaceChildren(...reports.map(report => {
    const option = node('option', `${opportunityDate(report.generated_at)} · ${report.origin === 'scheduled' ? 'Вечерняя' : 'Ручная'} · ${stateLabels[expired(report) ? 'stale' : report.state] || 'Состояние неизвестно'}`);
    option.value = report.report_id; return option;
  }));
  $('report-select').value = selectedReport; $('report-select').disabled = !reports.length;
}
function filteredOpportunities() {
  return (usable(opportunityData) && Array.isArray(opportunityData.rows) ? opportunityData.rows : []).filter(row => ['project', 'vacancy'].includes(row.category))
    .filter(row => ($('opportunity-category').value === 'all' || row.category === $('opportunity-category').value)
      && ($('opportunity-decision').value === 'all' || (decisionLabels[row.decision] ? row.decision : 'unknown') === $('opportunity-decision').value)
      && ($('action-status-filter').value === 'all' || (row.action?.status || 'new') === $('action-status-filter').value)
      && ($('action-feedback-filter').value === 'all' || (row.action?.feedback || '') === $('action-feedback-filter').value));
}
function appendSources(container, sources) {
  for (const source of Array.isArray(sources) ? sources : []) {
    const url = sourceURL(source.url), label = opportunityText(source.label);
    if (url) { const link = node('a', label); link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer'; container.append(link); }
    else container.append(node('span', `${label} · ссылка недоступна`));
  }
}
function actionSelect(labels, value, label) {
  const select = node('select'); select.setAttribute('aria-label', label);
  for (const [key, text] of Object.entries(labels)) { const option = node('option', text); option.value = key; select.append(option); }
  select.value = value; return select;
}
function renderAction(row) {
  const cell = node('td', undefined, 'row-action'), action = row.action || { status: 'new', feedback: '', reason: '', revision: 0 };
  const status = actionSelect(statusLabels, action.status, `Статус: ${opportunityText(row.title)}`);
  const feedback = actionSelect(feedbackLabels, action.feedback, `Обратная связь: ${opportunityText(row.title)}`);
  const reason = actionSelect(reasonLabels, action.reason, `Причина: ${opportunityText(row.title)}`);
  reason.hidden = feedback.value !== 'not_fit'; feedback.addEventListener('change', () => { reason.hidden = feedback.value !== 'not_fit'; if (reason.hidden) reason.value = ''; });
  const save = node('button', actionPending.has(row.row_id) ? 'Сохранение…' : 'Сохранить', 'button secondary');
  for (const control of [status, feedback, reason, save]) control.disabled = actionPending.has(row.row_id);
  save.addEventListener('click', async () => {
    const data = opportunityData, generation = opportunityGeneration;
    if (!usable(data) || actionPending.has(row.row_id) || !data.rows.includes(row)) return;
    actionPending.add(row.row_id); for (const control of [status, feedback, reason, save]) control.disabled = true;
    save.textContent = 'Сохранение…'; notice();
    try {
      const result = await api('/api/opportunity-action', { report_id: data.report_id, row_id: row.row_id, status: status.value, feedback: feedback.value, reason: feedback.value === 'not_fit' ? reason.value : '', expected_revision: action.revision });
      if (generation !== opportunityGeneration || data !== opportunityData) return;
      if (!result.action || !Number.isInteger(result.action.revision)) throw new Error('Не удалось подтвердить сохранение. Обновите результаты.');
      row.action = result.action; notice('Статус и обратная связь сохранены локально.');
    } catch (error) {
      if (generation !== opportunityGeneration) return;
      if (error.status === 409) { actionPending.delete(row.row_id); clearOpportunities('Данные изменились. Загружаем актуальную сводку…', true); await loadReport(data.report_id); notice('Данные изменились в другой вкладке. Проверьте актуальные значения.'); }
      else { clearOpportunities('Не удалось сохранить действие. Обновите результаты для проверки.', true); notice('Не удалось сохранить действие. Подтверждения сохранения нет.'); }
    } finally { actionPending.delete(row.row_id); if (generation === opportunityGeneration) renderOpportunities(); }
  });
  for (const [text, control] of [['Статус', status], ['Обратная связь', feedback], ['Причина', reason]]) { const label = node('label', text); label.append(control); if (control === reason) { label.hidden = reason.hidden; feedback.addEventListener('change', () => { label.hidden = feedback.value !== 'not_fit'; }); } cell.append(label); } cell.append(save); return cell;
}
function renderOpportunities() {
  const data = opportunityData, rows = filteredOpportunities(), stale = data && (expired(data) || data.state === 'stale'), content = usable(data);
  renderReportList();
  $('opportunity-window').textContent = data ? `Период: ${opportunityDate(data.since)} — ${opportunityDate(data.until)} (${state?.schedule?.timezone || 'Europe/Moscow'}). Создана: ${opportunityDate(data.generated_at)}. Доступна до: ${opportunityDate(data.expires_at)}.` : '';
  $('report-state').textContent = data ? `${stateLabels[stale ? 'stale' : data.state] || 'Состояние неизвестно'}.${typeof data.message === 'string' && data.message.trim() ? ' ' + data.message : ''}` : '';
  $('report-delivery').textContent = data ? `Доставка в Telegram: ${{ pending: 'ожидается', sent: 'отправлено', unknown: 'не подтверждена', cancelled: 'отменена', not_sent: 'не отправлено' }[data.delivery] || 'неизвестно'}. Доставка не определяет полноту обработки.` : '';
  const coverage = !stale && data?.coverage;
  $('report-coverage').hidden = !coverage;
  $('coverage-processing').textContent = coverage ? `Обработка: ${{ complete: 'завершена', partial: 'частичная', failed: 'ошибка', pending: 'ожидается' }[coverage.processing] || 'неизвестно'}.` : '';
  $('coverage-collection').textContent = coverage ? `Сбор истории: ${coverage.collection === 'synced' ? 'чаты синхронизированы к концу периода' : 'полнота не подтверждена'}.` : '';
  $('coverage-counts').textContent = coverage ? [['В архиве', 'stored'], ['Подходит для анализа', 'eligible'], ['Обработано', 'analyzed'], ['Исключено', 'excluded'], ['Осталось', 'remaining']].map(([label, key]) => `${label}: ${knownCount(coverage[key])}`).join(' · ') : '';
  $('coverage-summary').textContent = coverage && coverage.processing !== 'complete' ? opportunityText(coverage.summary) : '';
  $('coverage-details').replaceChildren(...(Array.isArray(coverage?.details) ? coverage.details : []).map(detail => node('li', typeof detail === 'string' ? detail : opportunityText(detail?.message || detail?.detail))));
  const findings = content && Array.isArray(data.findings) ? data.findings : [];
  $('report-findings').hidden = !findings.length;
  $('finding-rows').replaceChildren(...findings.map(finding => { const item = node('article'); item.append(node('small', ({ useful: 'Полезное', thought: 'Мысли', general: 'Общее' })[finding.category] || opportunityText(finding.category)), node('h4', opportunityText(finding.title)), node('p', opportunityText(finding.detail))); appendSources(item, finding.source_links); return item; }));
  $('opportunity-counts').textContent = content ? `Проекты: ${knownCount(data.counts?.project)} · Вакансии: ${knownCount(data.counts?.vacancy)} · Показано: ${rows.length}` : '';
  $('opportunity-refresh').disabled = !currentTopic() || pending;
  $('opportunities').setAttribute('aria-busy', String(opportunityPending));
  $('opportunity-status').hidden = !!rows.length;
  const completeEmpty = data?.state === 'ready' && coverage?.processing === 'complete' && coverage?.collection === 'synced' && coverage?.remaining === 0;
  $('opportunity-status').textContent = !data ? opportunityMessage : stale ? 'Сводка устарела. Содержимое очищено. Обновите результаты.' : !content ? 'Результат пока недоступен. Проверьте состояние обработки и обновите результаты.' : data.rows?.length ? 'По выбранным фильтрам предложений нет.' : completeEmpty ? 'В этой завершённой сводке подходящих предложений не найдено.' : 'Предложений в доступной части нет. Полный охват не подтверждён; это не означает отсутствие предложений.';
  $('opportunity-table-wrap').hidden = !rows.length;
  $('opportunity-rows').replaceChildren(...rows.map(row => {
    const tr = node('tr'), info = node('td'), details = node('details'), facts = node('dl', undefined, 'opportunity-facts');
    info.append(node('span', row.category === 'project' ? 'Проект' : 'Вакансия', 'opportunity-kind'), node('strong', opportunityText(row.title)));
    details.append(node('summary', 'Подробности'));
    for (const [label, value] of [['Описание', row.detail], ['Условия из объявления', row.offer], ['Компания', row.company], ['Позиция', row.position], ['Этапы', row.stages], ['Отклик', row.application], ['Агентство', row.agency], ['Контакты', Array.isArray(row.contacts) ? row.contacts.filter(v => typeof v === 'string').join('\n') : null], ['Сигналы риска', Array.isArray(row.risk_signals) ? row.risk_signals.filter(v => typeof v === 'string').join('\n') : null]]) facts.append(node('dt', label), node('dd', opportunityText(value)));
    details.append(facts); info.append(details);
    const decision = node('td'); decision.append(node('strong', decisionLabels[row.decision] || decisionLabels.unknown), node('p', opportunityText(row.reason), 'opportunity-reason'));
    const sources = node('td'); appendSources(sources, row.source_links); if (!sources.children.length) sources.append(node('span', '—'));
    tr.append(info, node('td', opportunityText(row.role)), decision, sources, renderAction(row)); return tr;
  }));
}
function armExpiry(data) {
  clearTimeout(expiryTimer);
  if (typeof data.expires_at !== 'number') return;
  expiryTimer = setTimeout(() => { if (opportunityData === data) { opportunityGeneration++; opportunityData = { ...data, state: 'stale', rows: [], findings: [], coverage: null }; renderOpportunities(); } }, Math.min(2147483647, Math.max(0, data.expires_at * 1000 - Date.now())));
}
async function loadReport(id) {
  clearOpportunities('Загрузка сводки…', true); selectedReport = id; opportunityPending = true; renderOpportunities();
  const generation = opportunityGeneration, requestedTopic = topicId;
  try {
    const data = await api(`/api/report?report_id=${encodeURIComponent(id)}`);
    if (generation !== opportunityGeneration || requestedTopic !== topicId) return;
    if (data.topic_id !== requestedTopic || data.report_id !== id) throw new Error('Unexpected report');
    opportunityData = expired(data) ? { ...data, state: 'stale', rows: [], findings: [], coverage: null } : data; armExpiry(opportunityData);
  } catch (_) { if (generation === opportunityGeneration) opportunityMessage = 'Не удалось загрузить сводку. Нажмите «Обновить результаты» ещё раз.'; }
  finally { if (generation === opportunityGeneration) { opportunityPending = false; renderOpportunities(); } }
}
async function loadOpportunities() {
  if (!currentTopic() || pending) return;
  const previous = selectedReport;
  clearOpportunities('Загрузка результатов…'); opportunityPending = true; renderOpportunities();
  const generation = opportunityGeneration, requestedTopic = topicId;
  try {
    const data = await api(`/api/reports?topic_id=${encodeURIComponent(requestedTopic)}`);
    if (generation !== opportunityGeneration || requestedTopic !== topicId) return;
    if (!Array.isArray(data.reports) || data.reports.some(report => report.topic_id !== requestedTopic)) throw new Error('Unexpected reports');
    reportList = data.reports.slice().sort((a, b) => (b.generated_at || 0) - (a.generated_at || 0)); const reports = filteredReports();
    const id = reports.find(report => report.report_id === previous)?.report_id || reports[0]?.report_id;
    if (id) { await loadReport(id); return; }
    opportunityMessage = 'Сохранённых сводок в этом режиме нет. Для ручной сводки запустите /summary в боте и выберите эту тему; вечерние сводки появятся после выполнения расписания.';
  } catch (_) { if (generation === opportunityGeneration) opportunityMessage = 'Не удалось загрузить результаты. Нажмите «Обновить результаты» ещё раз.'; }
  finally { if (generation === opportunityGeneration) { opportunityPending = false; renderOpportunities(); } }
}
function renderView() {
  const opportunities = activeView === 'opportunities';
  $('view-switch').hidden = !currentTopic(); $('view-chats').setAttribute('aria-pressed', String(!opportunities)); $('view-opportunities').setAttribute('aria-pressed', String(opportunities));
  $('opportunities').hidden = !opportunities || !currentTopic();
  if (opportunities && currentTopic()) { $('catalog').hidden = true; $('gate').hidden = true; }
  $('draft-bar').hidden = opportunities || !dirty(); renderOpportunities();
}
$('view-chats').addEventListener('click', () => { activeView = 'chats'; render(); });
$('view-opportunities').addEventListener('click', () => { if (!currentTopic() || activeView === 'opportunities') return; activeView = 'opportunities'; render(); loadOpportunities(); });
$('opportunity-refresh').addEventListener('click', loadOpportunities);
$('report-select').addEventListener('change', () => { const id = $('report-select').value; if (filteredReports().some(report => report.report_id === id)) loadReport(id); });
$('report-origin').addEventListener('change', () => { const id = filteredReports()[0]?.report_id; clearOpportunities('В выбранном режиме сохранённых сводок нет.', true); selectedReport = id || ''; if (id) loadReport(id); });
for (const id of ['opportunity-category', 'opportunity-decision', 'action-status-filter', 'action-feedback-filter']) $(id).addEventListener('change', renderOpportunities);
function revalidateResults() { if (document.hidden) { if (expired(opportunityData)) { opportunityGeneration++; opportunityData = null; opportunityMessage = 'Сводка устарела. Обновите результаты.'; renderOpportunities(); } return; } if (activeView === 'opportunities' && currentTopic() && !opportunityPending && !actionPending.size) loadOpportunities(); }
document.addEventListener('visibilitychange', revalidateResults); window.addEventListener('focus', revalidateResults);
const PAGE_SIZE = 50;
const displayName = c => {
  const name = (typeof c.title === 'string' && c.title.trim()) || c.name || (c.username ? `@${c.username.replace(/^@/, '')}` : `Чат ${c.id}`);
  return c.forum_topic ? `${name} › ${c.forum_topic.title}` : name;
};
const currentTopic = () => state?.topics.find(t => t.id === topicId);
const equal = (a, b) => a.size === b.size && [...a].every(id => b.has(id));
const baselineAuto = () => new Set(state.chats.filter(c => c.auto).map(c => c.id));
const dirty = () => !!state && (!equal(selected, new Set(currentTopic()?.chat_ids || [])) || !equal(auto, baselineAuto()));
function notice(text = '') { $('notice').textContent = text; $('notice').hidden = !text; }
async function api(path, body) {
  const response = await fetch(path, { method: body === undefined ? 'GET' : 'POST', headers: { Authorization: `Bearer ${token}`, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) }, ...(body === undefined ? {} : { body: JSON.stringify(body) }), cache: 'no-store' });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) { const error = new Error(data.error || (response.status === 401 ? 'Доступ к панели истёк. Откройте open-panel.command ещё раз.' : 'Не удалось выполнить запрос. Попробуйте ещё раз.')); error.status = response.status; throw error; }
  return data;
}
function acceptState(data, preferred = topicId) {
  state = data; topicId = state.topics.some(t => t.id === preferred) ? preferred : state.topics[0]?.id;
  clearOpportunities();
  selected = new Set(currentTopic()?.chat_ids || []); auto = baselineAuto(); searchIds = null; page = 0; $('search').value = ''; searchGeneration++; searchPending = false; render();
}
function gate(title, message) { $('gate').replaceChildren(node('strong', title), node('p', message)); if (token) { const retry = node('button', 'Обновить панель', 'button secondary'); retry.addEventListener('click', refresh); $('gate').append(retry); } $('gate').hidden = false; $('catalog').hidden = true; }
function render() {
  $('topics').replaceChildren(...state.topics.map(t => {
    const button = node('button', undefined, `topic${t.id === topicId ? ' selected' : ''}`); button.disabled = pending; button.setAttribute('aria-current', t.id === topicId ? 'page' : 'false');
    button.append(node('span', '#'), node('span', t.name, 'topic-name'), node('span', t.id === topicId ? selected.size : t.chat_ids.length, 'topic-count'));
    button.addEventListener('click', () => { if (t.id === topicId || !canDiscard()) return; topicId = t.id; clearOpportunities(); selected = new Set(t.chat_ids); auto = baselineAuto(); page = 0; render(); }); return button;
  }));
  const topic = currentTopic(); $('topic-name').textContent = topic?.name || 'Создайте первую тему'; $('topic-description').textContent = topic ? `${selected.size} чатов в теме. Изменения применяются после проверки.` : 'Объедините чаты и задайте инструкцию для сводки.';
  $('edit-topic').disabled = !topic || pending || state.busy; $('new-topic').disabled = pending || state.busy; $('paste-open').disabled = pending || state.busy; $('busy-notice').hidden = !state.busy;
  const schedule = state.schedule; $('schedule-dot').classList.toggle('active', schedule.state === 'active'); $('schedule-title').textContent = { active: 'Сводки включены', needs_confirmation: 'Нужно подтверждение', off: 'Сводки выключены' }[schedule.state] || 'Расписание';
  $('schedule-description').textContent = schedule.state === 'active' ? `Ежедневно в ${String(schedule.hour).padStart(2, '0')}:00 (${schedule.timezone}).` : schedule.state === 'needs_confirmation' ? 'После изменения доступа подтвердите расписание в боте.' : 'Расписание управляется в боте.';
  if (!state.chats.length) gate('Каталог чатов пока пуст', 'Запустите и разблокируйте бота, затем дождитесь синхронизации Telegram и обновите панель.');
  else if (!topic) gate('Начните с темы', 'Нажмите «+» рядом с «Мои темы», добавьте название и инструкцию для сводки.');
  else { $('gate').hidden = true; $('catalog').hidden = false; renderRows(); }
  renderDraft();
  renderView();
}
function filteredChats() {
  let chats = state.chats;
  if (searchIds !== null) { const byId = new Map(chats.map(c => [c.id, c])); chats = searchIds.map(id => byId.get(id)).filter(Boolean); }
  const filter = $('filter').value;
  return chats.filter(c => filter === 'all' || (filter === 'unassigned' ? c.topic_ids.length === 0 : filter === 'selected' ? selected.has(c.id) : filter === 'auto' ? auto.has(c.id) : filter === 'group' ? ['group', 'supergroup'].includes(c.kind) : filter === 'private' ? ['private', 'user'].includes(c.kind) : c.kind === filter));
}
function visibleChats() { return filteredChats().slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE); }
const kindLabel = kind => ({ channel: 'Канал', group: 'Группа', supergroup: 'Группа', private: 'Личный чат', user: 'Личный чат' }[kind] || 'Чат');
function renderRows() {
  const chats = filteredChats(), pages = Math.max(1, Math.ceil(chats.length / PAGE_SIZE)); page = Math.min(page, pages - 1);
  const visible = visibleChats(); $('results-count').textContent = `Найдено: ${chats.length}`;
  $('chat-list').replaceChildren(...visible.map(c => {
    const row = node('div', undefined, `chat-row${selected.has(c.id) ? ' in-topic' : ''}`);
    const check = node('input'); check.type = 'checkbox'; check.checked = selected.has(c.id); check.disabled = pending || state.busy || searchPending; check.setAttribute('aria-label', `Добавить «${displayName(c)}» в тему`);
    check.addEventListener('change', () => { if (pending || state.busy || searchPending) return; notice(); check.checked ? selected.add(c.id) : selected.delete(c.id); render(); });
    const avatar = node('span', displayName(c).slice(0, 2).toLocaleUpperCase('ru'), 'avatar'); avatar.setAttribute('aria-hidden', 'true');
    const info = node('div', undefined, 'chat-info'); info.append(node('div', displayName(c), 'chat-title'));
    const detail = node('div', `${kindLabel(c.kind)}${c.username ? ` · @${c.username.replace(/^@/, '')}` : ''} · ID ${c.id}${c.active === false ? ' · Неактивен' : ''}`, 'chat-detail');
    const storage = node('span', c.allowed ? ' · Хранение разрешено' : ' · Новый доступ к истории', c.allowed ? 'storage-label' : ''); detail.append(storage);
    if (c.forum_topic) detail.append(node('span', c.forum_topic.state === 'verified' ? ' · Только выбранная тема Telegram' : ' · Тема Telegram ожидает проверки', 'storage-label'));
    info.append(detail);
    const toggle = node('label', undefined, 'auto-control'); const input = node('input'); input.type = 'checkbox'; input.checked = auto.has(c.id); input.disabled = pending || state.busy || searchPending; input.setAttribute('aria-label', `Автоанализ «${displayName(c)}» во всех темах`);
    input.addEventListener('change', () => { if (pending || state.busy || searchPending) return; notice(); input.checked ? auto.add(c.id) : auto.delete(c.id); if (input.checked && !c.allowed) { selected.add(c.id); notice('Чат добавлен в тему: для автоанализа нужно разрешить хранение его истории при проверке.'); } render(); }); toggle.append(input, node('span', undefined, 'switch-track'));
    row.append(check, avatar, info, toggle); return row;
  }));
  $('select-visible').checked = visible.length > 0 && visible.every(c => selected.has(c.id)); $('select-visible').indeterminate = visible.some(c => selected.has(c.id)) && !$('select-visible').checked; $('select-visible').disabled = !visible.length || pending || state.busy || searchPending;
  $('list-empty').hidden = chats.length > 0; $('list-empty').textContent = searchPending ? 'Поиск чатов…' : 'Чатов не найдено. Измените поиск или фильтр.';
  $('page-count').textContent = `${page + 1} из ${pages}`; $('previous').disabled = page === 0; $('next').disabled = page + 1 === pages;
}
function renderDraft() {
  const base = new Set(currentTopic()?.chat_ids || []), oldAuto = baselineAuto();
  const topicChanges = [...new Set([...base, ...selected])].filter(id => base.has(id) !== selected.has(id)).length;
  const autoChanges = [...new Set([...oldAuto, ...auto])].filter(id => oldAuto.has(id) !== auto.has(id)).length;
  $('draft-bar').hidden = !dirty(); $('draft-count').textContent = `Изменения: ${topicChanges} в теме, ${autoChanges} в автоанализе`;
  $('review-open').disabled = pending || state.busy; $('discard').disabled = pending;
}
function canDiscard() { return !pending && (!dirty() || confirm('Есть несохранённые изменения темы или общего автоанализа. Отменить их?')); }
async function refresh() {
  if (!canDiscard()) return;
  pending = true; notice(); clearOpportunities(); if (state) render();
  try { acceptState(await api('/api/state')); }
  catch (error) { notice(error.message); }
  finally { pending = false; if (state) render(); }
}
$('refresh').addEventListener('click', refresh);
$('discard').addEventListener('click', () => { if (canDiscard()) acceptState(state); });
$('filter').addEventListener('change', () => { page = 0; renderRows(); });
$('previous').addEventListener('click', () => { page--; renderRows(); }); $('next').addEventListener('click', () => { page++; renderRows(); });
$('select-visible').addEventListener('change', () => { if (pending || state.busy || searchPending) return; notice(); for (const c of visibleChats()) $('select-visible').checked ? selected.add(c.id) : selected.delete(c.id); render(); });
$('search').addEventListener('input', () => {
  clearTimeout(searchTimer); const generation = ++searchGeneration, query = $('search').value.trim(); page = 0;
  if (!query) { searchPending = false; searchIds = null; renderRows(); return; }
  searchPending = true; searchIds = []; renderRows();
  searchTimer = setTimeout(async () => { try { const result = await api(`/api/search?q=${encodeURIComponent(query)}`); if (generation !== searchGeneration) return; searchPending = false; searchIds = result.ids; renderRows(); notice(result.similar ? 'Показаны также похожие названия. Проверьте выбор.' : ''); } catch (error) { if (generation === searchGeneration) { searchPending = false; searchIds = []; renderRows(); notice(error.message); } } }, 220);
});
document.addEventListener('keydown', event => { if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' && !$('catalog').hidden && !document.querySelector('dialog[open]')) { event.preventDefault(); $('search').focus(); } });
window.addEventListener('beforeunload', event => { if (dirty()) { event.preventDefault(); event.returnValue = ''; } });
function openDialog(id) { const dialog = $(id); dialog.querySelector('.dialog-error').textContent = ''; dialog.showModal(); }
for (const button of document.querySelectorAll('.close')) button.addEventListener('click', () => { const dialog = button.closest('dialog'); if (!pending) dialog.close(); });
for (const dialog of document.querySelectorAll('dialog')) dialog.addEventListener('cancel', event => { if (pending) event.preventDefault(); });
let editingTopic = false;
function editTopic(editing) { if (!canDiscard()) return; if (dirty()) acceptState(state); editingTopic = editing; $('topic-dialog-title').textContent = editing ? 'Настроить тему' : 'Новая тема'; $('topic-title').value = editing ? currentTopic().name : ''; $('topic-prompt').value = editing ? currentTopic().prompt : ''; openDialog('topic-dialog'); }
$('new-topic').addEventListener('click', () => editTopic(false)); $('edit-topic').addEventListener('click', () => editTopic(true));
$('topic-form').addEventListener('submit', async event => {
  event.preventDefault(); if (pending) return; const button = event.submitter; pending = true; button.disabled = true;
  try { const data = await api(editingTopic ? `/api/topics/${encodeURIComponent(topicId)}` : '/api/topics', { name: $('topic-title').value.trim(), prompt: $('topic-prompt').value.trim(), expected_revision: state.revision }); const newId = editingTopic ? topicId : data.topics.find(t => !state.topics.some(old => old.id === t.id))?.id; acceptState(data, newId); $('topic-dialog').close(); notice('Тема сохранена.'); }
  catch (error) { $('topic-dialog').querySelector('.dialog-error').textContent = error.message; }
  finally { pending = false; button.disabled = false; if (state) render(); }
});
$('paste-open').addEventListener('click', () => { $('paste-text').value = ''; $('resolve-results').replaceChildren(); $('resolve-add').disabled = true; openDialog('paste-dialog'); });
$('resolve').addEventListener('click', async () => {
  const button = $('resolve'); if (! $('paste-text').value.trim()) return; button.disabled = true; $('resolve-add').disabled = true; $('resolve-results').replaceChildren();
  try {
    const data = await api('/api/resolve', { text: $('paste-text').value.trim() });
    for (const [index, result] of data.results.entries()) {
      const group = node('div', undefined, 'resolve-group'); group.append(node('strong', result.query));
      if (!result.matches.length) group.append(node('p', 'Совпадений нет. Проверьте название или ссылку.'));
      else group.append(node('p', result.exact && result.matches.length === 1 ? 'Точное совпадение. Проверьте перед добавлением.' : 'Выберите подходящий чат вручную.'));
      if (result.truncated) group.append(node('p', 'Показана часть совпадений. Уточните запрос, если нужного чата нет.'));
      for (const c of result.matches) { const label = node('label', undefined, 'match'), input = node('input'); input.type = result.matches.length > 1 ? 'radio' : 'checkbox'; input.name = `resolve-${index}`; input.value = String(c.id); input.dataset.chatId = String(c.id); input.checked = result.exact && result.matches.length === 1; input.addEventListener('change', updateResolve); label.append(input, node('span', `${displayName(c)} · ID ${c.id}${c.username ? ` · @${c.username}` : ''}`)); group.append(label); }
      $('resolve-results').append(group);
    }
    updateResolve(); $('paste-dialog').querySelector('.dialog-error').textContent = '';
  } catch (error) { $('paste-dialog').querySelector('.dialog-error').textContent = error.message; } finally { button.disabled = false; }
});
function updateResolve() { $('resolve-add').disabled = !$('resolve-results').querySelector('input:checked'); }
$('resolve-add').addEventListener('click', () => { if (pending || state.busy) return; notice(); for (const input of $('resolve-results').querySelectorAll('input:checked')) { const chat = state.chats.find(c => String(c.id) === input.dataset.chatId); if (chat) selected.add(chat.id); } $('paste-dialog').close(); render(); });
function reviewSection(title, chats) {
  if (!chats?.length) return; const section = node('section', undefined, 'review-section'); section.append(node('h3', `${title} (${chats.length})`)); const list = node('ul');
  for (const c of chats) { const item = node('li', displayName(c)); item.append(node('small', `ID ${c.id}${c.username ? ` · @${c.username}` : ''}`)); list.append(item); } section.append(list); $('review-content').append(section);
}
function consent(text) { const label = node('label', undefined, 'match'), input = node('input'); input.type = 'checkbox'; input.addEventListener('change', updateApply); label.append(input, node('span', text)); $('consents').append(label); }
function updateApply() { $('apply').disabled = pending || !review || Date.now() >= review.deadline || [...$('consents').querySelectorAll('input')].some(input => !input.checked); }
$('review-open').addEventListener('click', async () => {
  if (pending || !dirty()) return; pending = true; render(); notice();
  try {
    review = await api('/api/review', { topic_id: topicId, chat_ids: [...selected], auto_chat_ids: [...auto], expected_revision: state.revision, expected_access_revision: state.access_revision });
    review.deadline = Date.now() + review.expires_in * 1000; $('review-intro').textContent = `Тема «${review.topic.name}». Проверьте все чаты перед применением.`;
    $('review-content').replaceChildren(); $('consents').replaceChildren();
    reviewSection('Добавить в тему', review.added); reviewSection('Убрать из темы — история останется', review.removed); reviewSection('Разрешить локальное хранение истории', review.new_storage); reviewSection('Включить общий автоанализ', review.auto_added); reviewSection('Выключить общий автоанализ', review.auto_removed); reviewSection('Затронутые темы', review.affected_topics);
    if (review.schedule_will_pause) $('review-content').append(node('p', 'Расписание сводок будет приостановлено. Для продолжения подтвердите его командой /digests on в боте.', 'muted'));
    if (review.new_storage?.length) consent('Разрешаю локально хранить историю перечисленных чатов для сводок.');
    if (review.auto_added?.length) consent('Разрешаю передавать содержимое перечисленных чатов в GLM / Z.ai для автоанализа. Это общий доступ во всех темах.');
    openDialog('review-dialog'); clearTimeout(reviewTimer); reviewTimer = setTimeout(() => { review = null; updateApply(); $('review-dialog').querySelector('.dialog-error').textContent = 'Время проверки истекло. Вернитесь и проверьте изменения ещё раз.'; }, Math.max(0, review.deadline - Date.now()));
  } catch (error) { notice(error.message); } finally { pending = false; render(); updateApply(); }
});
$('apply').addEventListener('click', async () => {
  if (pending || !review || $('apply').disabled) return; pending = true; updateApply();
  try { const data = await api('/api/apply', { review_token: review.review_token }); clearTimeout(reviewTimer); review = null; acceptState(data); $('review-dialog').close(); notice('Изменения применены.'); }
  catch (error) { $('review-dialog').querySelector('.dialog-error').textContent = error.message; review = null; clearTimeout(reviewTimer); }
  finally { pending = false; render(); updateApply(); }
});
async function start() {
  if (!token) { gate('Откройте панель с вашего Mac', 'Запустите open-panel.command в папке проекта. Он откроет эту страницу с временным ключом доступа.'); $('new-topic').disabled = true; return; }
  try { acceptState(await api('/api/state')); } catch (error) { gate('Не удалось открыть панель', error.message); $('new-topic').disabled = true; }
}
start();
