// metadata_operations.js - 메타데이터 관리 작업 (Series 데이터, 수집 보류, 최근 수집 작업, 글작가 복구, 표지 복원)
//
// 조회(GET)와 실행(POST)을 나눈다. 탭을 여는 것만으로는 조회만 나가고, 실행은 버튼을 눌렀을 때만 보낸다.
// - Series 데이터: 일반 도서에서 관리하는 파일 하나를 쓴다(series-status의 dump_status로 설치 여부를 보인다).
// - 수집 보류: 일반·성인 보관함을 한 목록으로 본다.
// - 최근 수집 작업·글작가 복구·표지 복원: 화면 위에서 고른 보관함(일반/성인) 기준이다.
import { SOURCE_KEYS } from './metadata_settings_model.js';
import { fetchMetadataOperation, runMetadataOperation } from './metadata_settings_api.js';
import {
  confirmAction, describeError, describeFailure, element, externalLink, formatDate, setStatus, t, textButton, toast,
  translated, typeLabel, view,
} from './metadata_settings_dom.js';

const SERIES_RUNNING = ['checking', 'downloading', 'extracting', 'optimizing', 'activating'];
const SERIES_STATES = SERIES_RUNNING.concat(['unchanged', 'updated', 'failed', 'cancelled', 'interrupted']);
// 서버의 Series 데이터 파일 상태(docs/api_endpoints.md). 모르는 값이나 값이 없으면(예전 서버) 줄을 숨긴다.
const SERIES_DUMP = { available: '', missing: 'error', error: 'error', unchecked: '' };
const SERIES_DUMP_BLOCKED = ['missing', 'error'];
const SCOPED_TYPES = ['general', 'adult'];
const EVIDENCE_SOURCES = SOURCE_KEYS.concat(['comicinfo', 'embedded']);
const SERIES_POLL_ACTIVE = 5000;
const SERIES_POLL_IDLE = 30000;
const AUTHOR_POLL = 1500;
const HISTORY_ROWS = 10;

const ops = {
  scope: 'general',
  active: false,       // 유지보수 탭이 화면에 있는 동안만 조회·폴링한다.
  generation: 0,       // 탭을 떠나거나 보관함이 바뀌면 올려, 늦게 온 조회 응답을 버린다.
  abort: null,
  timers: { series: 0, author: 0 },
  busy: new Set(),
  // error: 조회 실패(요청 오류 객체). 문구는 그릴 때 지금 언어로 만든다(describeFailure).
  series: { data: null, error: null, loading: false },
  holds: { items: [], selected: new Set(), error: null, loaded: false, warnings: [] },
  history: { data: null, error: null, type: null },
  author: { data: null, error: null, type: null, selected: new Set(), messages: new Map(), libraries: { type: null, list: [] } },
};
let bound = false;

const identity = item => `${item.db_type}:${item.book_id}`;
const scoped = () => SCOPED_TYPES.includes(ops.scope);
const find = selector => view().querySelector(selector);
const findAll = selector => Array.from(view().querySelectorAll(selector));
const statusNode = block => find(`[data-meta-op-status="${block}"]`);
const repairable = item => item.status === 'repairable' && !!String(item.proposed_author || '').trim();

function maintenanceVisible() {
  return !!find('[data-meta-panel="metadata-maintenance"]')?.getClientRects().length;
}

function sourceLabel(source) {
  return String(source || '').split(' / ').map(part => (EVIDENCE_SOURCES.includes(part) ? t(`source_${part}`) : part))
    .filter(Boolean).join(' / ');
}

function libraryLabel(item) {
  return item.library_name || t('library_fallback', { id: item.library_id });
}

// 조회 실패 한 줄: "불러오지 못했습니다 · 사유" 아래에 문의 번호.
function setLoadFailure(node, error) {
  const { message, reference } = describeFailure(error);
  setStatus(node, t('op_load_error', { error: message }), 'error', reference);
}

// 실행 실패 한 줄: "실패 · 사유" 아래에 문의 번호.
function setOpFailure(node, error) {
  const { message, reference } = describeFailure(error);
  setStatus(node, t('op_failed', { error: message }), 'error', reference);
}

function setBusy(block, on) {
  if (on) ops.busy.add(block);
  else ops.busy.delete(block);
  const root = find(`[data-meta-op-block="${block}"]`);
  if (root) {
    if (on) root.setAttribute('aria-busy', 'true');
    else root.removeAttribute('aria-busy');
  }
  syncControls();
}

// 다시 그리면서 사라진 버튼에 있던 포커스를 묶음 안의 쓸 수 있는 조작부로 돌려준다.
function keepFocus(block, fallbackSelector) {
  if (document.activeElement && document.activeElement !== document.body) return;
  const root = find(`[data-meta-op-block="${block}"]`);
  if (!root || !root.getClientRects().length) return;
  root.querySelector(`${fallbackSelector}:not(:disabled)`)?.focus();
}

// ── 조작부 사용 가능 여부 ───────────────────────────────────

function syncControls() {
  const seriesBusy = ops.busy.has('series');
  const seriesRunning = SERIES_RUNNING.includes(ops.series.data?.state?.status);
  // 파일이 없거나 읽을 수 없으면 최적화할 것이 없다. 이유는 버튼 옆 안내로 알린다.
  const dumpBlocked = SERIES_DUMP_BLOCKED.includes(ops.series.data?.dump_status);
  findAll('[data-meta-op="series-refresh"]').forEach(button => { button.disabled = seriesBusy || seriesRunning; });
  findAll('[data-meta-op="series-optimize"]').forEach(button => {
    button.disabled = seriesBusy || seriesRunning || dumpBlocked;
    const note = find('[data-meta-series-optimize-blocked]');
    if (note) {
      note.hidden = !dumpBlocked;
      const described = dumpBlocked ? [note.id, 'meta-series-optimize-desc'] : ['meta-series-optimize-desc'];
      button.setAttribute('aria-describedby', described.join(' '));
    }
  });

  const holds = ops.holds;
  const holdsBusy = ops.busy.has('holds');
  const selectedHolds = holds.items.filter(hold => holds.selected.has(identity(hold))).length;
  const holdsAll = find('[data-meta-holds-select-all]');
  if (holdsAll) {
    holdsAll.disabled = holdsBusy || !holds.items.length;
    holdsAll.checked = holds.items.length > 0 && selectedHolds === holds.items.length;
    holdsAll.indeterminate = selectedHolds > 0 && selectedHolds < holds.items.length;
  }
  findAll('[data-meta-op="holds-reload"]').forEach(button => { button.disabled = holdsBusy; });
  findAll('[data-meta-op="holds-apply"]').forEach(button => { button.disabled = holdsBusy || !selectedHolds; });
  findAll('[data-meta-hold-apply], [data-meta-hold-select]').forEach(control => { control.disabled = holdsBusy; });
  findAll('[data-meta-hold-select]').forEach(input => { input.checked = holds.selected.has(input.dataset.metaHoldSelect); });
  const holdsCount = find('[data-meta-holds-count]');
  if (holdsCount) {
    holdsCount.textContent = holds.loaded ? t('holds_count', { count: holds.items.length, selected: selectedHolds }) : t('holds_loading');
  }

  const author = ops.author;
  const authorBusy = ops.busy.has('author');
  const scanning = author.data?.status === 'running';
  const items = authorItems();
  const candidates = items.filter(repairable);
  const selectedAuthors = candidates.filter(item => author.selected.has(identity(item))).length;
  const supported = scoped();
  findAll('[data-meta-op="author-scan"]').forEach(button => { button.disabled = !supported || authorBusy || scanning; });
  findAll('[data-meta-author-library]').forEach(select => { select.disabled = !supported || authorBusy || scanning; });
  findAll('[data-meta-op="author-apply"]').forEach(button => {
    button.disabled = !supported || authorBusy || scanning || !selectedAuthors;
  });
  const authorAll = find('[data-meta-author-select-all]');
  if (authorAll) {
    authorAll.disabled = !supported || authorBusy || !candidates.length;
    authorAll.checked = candidates.length > 0 && selectedAuthors === candidates.length;
    authorAll.indeterminate = selectedAuthors > 0 && selectedAuthors < candidates.length;
  }
  findAll('[data-meta-author-select]').forEach(input => {
    input.disabled = authorBusy;
    input.checked = author.selected.has(input.dataset.metaAuthorSelect);
  });
  const authorCount = find('[data-meta-author-count]');
  if (authorCount) {
    const scanned = !!author.data && author.data.status !== 'idle';
    authorCount.textContent = scanned
      ? t('author_count', { total: items.length, repairable: candidates.length, selected: selectedAuthors })
      : t('author_idle_count');
  }

  findAll('[data-meta-op="history-reload"]').forEach(button => { button.disabled = !supported; });
  findAll('[data-meta-op="cover-restore"]').forEach(button => { button.disabled = !supported || ops.busy.has('cover'); });
}

function renderScope() {
  const supported = scoped();
  findAll('[data-meta-ops-scoped]').forEach(block => {
    const note = block.querySelector('[data-meta-ops-unsupported]');
    const body = block.querySelector('[data-meta-ops-body]');
    if (note) note.hidden = supported;
    if (body) body.hidden = !supported;
  });
  findAll('[data-meta-ops-scope-name]').forEach(node => { node.textContent = typeLabel(ops.scope); });
}

// ── Series 데이터 ───────────────────────────────────────────

function renderSeriesDump(data) {
  const node = find('[data-meta-series-dump]');
  if (!node) return;
  const value = data?.dump_status;
  const known = Object.hasOwn(SERIES_DUMP, value ?? '');
  [node, node.previousElementSibling].forEach(part => { if (part) part.hidden = !known; });
  if (known) setStatus(node, t(`series_dump_${value}`), SERIES_DUMP[value]);
}

function renderSeries() {
  const { data, error } = ops.series;
  const stateNode = find('[data-meta-series-state]');
  const pathNode = find('[data-meta-series-path]');
  if (pathNode) pathNode.textContent = data?.active_path || t('series_path_unknown');
  renderSeriesDump(data);
  if (stateNode) {
    if (!data) {
      if (error) setLoadFailure(stateNode, error);
      else setStatus(stateNode, t('series_status_loading'));
    } else {
      const state = data.state && typeof data.state === 'object' ? data.state : {};
      const label = SERIES_STATES.includes(state.status) ? t(`series_state_${state.status}`) : '';
      const parts = [data.enabled ? t('series_auto_on', { schedule: data.schedule || '' }) : t('series_auto_off')];
      parts.push([label, state.message].filter(Boolean).join(' — ') || t('series_waiting'));
      const checked = formatDate(state.checked_at || state.updated_at);
      if (checked) parts.push(t('series_checked_at', { time: checked }));
      const failure = error ? describeFailure(error) : null;
      if (failure) parts.push(t('op_load_error', { error: failure.message }));
      const kind = error || ['failed', 'interrupted'].includes(state.status) ? 'error' : '';
      setStatus(stateNode, parts.join(' · '), kind, failure?.reference);
    }
  }
  syncControls();
}

function scheduleSeries(delay) {
  clearTimeout(ops.timers.series);
  if (!ops.active) return;
  ops.timers.series = setTimeout(() => {
    if (ops.active && !document.hidden && maintenanceVisible()) loadSeries();
  }, delay);
}

async function loadSeries() {
  const generation = ops.generation;
  clearTimeout(ops.timers.series);
  try {
    const data = await fetchMetadataOperation('series-status', { type: 'general' }, { signal: ops.abort?.signal });
    if (generation !== ops.generation) return;
    ops.series = { data, error: null };
  } catch (error) {
    if (error.name === 'AbortError' || generation !== ops.generation) return;
    ops.series = { data: ops.series.data, error };
  }
  renderSeries();
  scheduleSeries(SERIES_RUNNING.includes(ops.series.data?.state?.status) ? SERIES_POLL_ACTIVE : SERIES_POLL_IDLE);
}

async function refreshSeries() {
  if (ops.busy.has('series')) return;
  setBusy('series', true);
  setStatus(statusNode('series'), t('op_running'));
  try {
    const data = await runMetadataOperation('series-refresh', { type: 'general' });
    ops.series = { data, error: null };
    setStatus(statusNode('series'), t(data.queued === false ? 'series_refresh_running' : 'series_refresh_started'),
      data.queued === false ? '' : 'success');
  } catch (error) {
    setOpFailure(statusNode('series'), error);
  } finally {
    setBusy('series', false);
    renderSeries();
    scheduleSeries(SERIES_POLL_ACTIVE);
    keepFocus('series', '[data-meta-op="series-refresh"]');
  }
}

async function optimizeSeries() {
  if (ops.busy.has('series') || !confirmAction(t('series_optimize_confirm'))) return;
  setBusy('series', true);
  setStatus(statusNode('series'), t('series_optimizing'));
  try {
    const data = await runMetadataOperation('series-optimize', { type: 'general' });
    const backup = data.backup_path ? ` · ${t('series_backup', { path: data.backup_path })}` : '';
    setStatus(statusNode('series'), (data.message || t('series_optimize_done')) + backup, 'success');
  } catch (error) {
    setOpFailure(statusNode('series'), error);
  } finally {
    setBusy('series', false);
    if (ops.active) loadSeries();
    keepFocus('series', '[data-meta-op="series-optimize"]');
  }
}

// ── 수집 보류 ───────────────────────────────────────────────

function renderHolds() {
  const list = find('[data-meta-holds]');
  if (!list) return;
  const holds = ops.holds;
  const opened = new Set(Array.from(list.querySelectorAll('details[open]')).map(node => node.dataset.metaHoldDetails));
  list.replaceChildren();
  // 불러오기 실패는 위의 상태 줄 하나로만 알린다(문의 번호 포함). 목록에는 같은 내용을 다시 쓰지 않는다.
  if (!holds.items.length && !holds.error) {
    list.append(translated(element('li', 'meta-empty'), holds.loaded ? 'holds_empty' : 'holds_loading'));
  }
  holds.items.forEach(hold => {
    const id = identity(hold);
    const card = element('li', 'meta-card');
    const head = element('div', 'meta-card-head');
    const check = element('input');
    check.type = 'checkbox';
    check.dataset.metaHoldSelect = id;
    check.setAttribute('aria-label', t('hold_select', { name: hold.series_name }));
    const titles = element('div', 'meta-card-titles');
    titles.append(element('strong', 'meta-card-title', hold.series_name));
    const facts = [typeLabel(hold.db_type), libraryLabel(hold)];
    if (hold.book_count) facts.push(t('hold_files', { count: hold.book_count }));
    const checkedAt = formatDate(hold.checked_at);
    if (checkedAt) facts.push(t('hold_checked_at', { time: checkedAt }));
    titles.append(element('span', 'meta-card-sub', facts.join(' · ')));
    if (hold.auto_status) titles.append(element('span', 'meta-card-sub', hold.auto_status));
    if (hold.auto_last_message) titles.append(element('span', 'meta-card-sub', t('hold_last_message', { message: hold.auto_last_message })));
    head.append(check, titles);

    const candidates = Array.isArray(hold.candidates) ? hold.candidates : [];
    const details = element('details', 'meta-card-details');
    details.dataset.metaHoldDetails = id;
    details.open = opened.has(id);
    details.append(element('summary', '', t('hold_candidates', { count: candidates.length })));
    const candidateList = element('ul', 'meta-candidates');
    candidates.forEach(candidate => {
      const row = element('li', 'meta-candidate');
      row.append(element('span', 'meta-badge', sourceLabel(candidate.source)),
        element('span', 'meta-candidate-title', candidate.title),
        element('span', 'meta-card-sub', t('hold_candidate_author', { author: candidate.author })));
      const link = externalLink(candidate.url, t('hold_open_source'));
      if (link) row.append(link);
      candidateList.append(row);
    });
    if (!candidates.length) candidateList.append(translated(element('li', 'meta-empty'), 'hold_no_candidates'));
    details.append(candidateList);

    const actions = element('div', 'meta-card-actions');
    const apply = textButton('meta-button', 'hold_apply');
    apply.dataset.metaHoldApply = id;
    apply.setAttribute('aria-label', `${t('hold_apply')}: ${hold.series_name}`);
    actions.append(apply);
    card.append(head, details, actions);
    list.append(card);
  });
  syncControls();
}

async function loadHolds({ quiet = false } = {}) {
  const generation = ops.generation;
  const holds = ops.holds;
  if (!quiet) setStatus(statusNode('holds'), t('holds_loading'));
  let ok = true;
  try {
    const data = await fetchMetadataOperation('holds', { type: 'all' }, { signal: ops.abort?.signal });
    if (generation !== ops.generation) return false;
    holds.items = Array.isArray(data.holds) ? data.holds.filter(hold => hold && hold.book_id && hold.series_name) : [];
    holds.warnings = Array.isArray(data.warnings) ? data.warnings.filter(Boolean) : [];
    holds.error = null;
  } catch (error) {
    if (error.name === 'AbortError' || generation !== ops.generation) return false;
    holds.items = [];
    holds.warnings = [];
    holds.error = error;
    ok = false;
  }
  holds.loaded = true;
  const known = new Set(holds.items.map(identity));
  holds.selected = new Set([...holds.selected].filter(id => known.has(id)));
  renderHolds();
  if (holds.error) setLoadFailure(statusNode('holds'), holds.error);
  else if (!quiet) {
    // 보류가 없으면 목록의 안내 한 줄로 충분하다. 경고만 상태 줄에 남긴다.
    const text = holds.items.length ? t('holds_loaded', { count: holds.items.length }) : '';
    setStatus(statusNode('holds'), [text, ...holds.warnings].filter(Boolean).join(' '), holds.warnings.length ? 'error' : '');
  }
  return ok;
}

async function applyHolds(targets) {
  if (ops.busy.has('holds') || !targets.length) return;
  if (targets.length > 1 && !confirmAction(t('holds_apply_confirm', { count: targets.length }))) return;
  setBusy('holds', true);
  let applied = 0;
  const failures = [];
  for (let index = 0; index < targets.length; index += 1) {
    const hold = targets[index];
    setStatus(statusNode('holds'), t('hold_applying', { index: index + 1, total: targets.length, name: hold.series_name }));
    try {
      await runMetadataOperation('hold-confirm', { type: hold.db_type, book_id: hold.book_id });
      applied += 1;
      ops.holds.selected.delete(identity(hold));
    } catch (error) {
      failures.push(`${hold.series_name}: ${describeError(error)}`);
    }
  }
  setBusy('holds', false);
  const refreshed = await loadHolds({ quiet: true });
  let message = failures.length
    ? t('holds_partial', { applied, total: targets.length, failed: failures.length, detail: failures.slice(0, 3).join(' · ') })
    : t('holds_applied', { count: applied });
  if (!refreshed) message += ` ${t('holds_refresh_failed')}`;
  const kind = failures.length ? (applied ? '' : 'error') : (refreshed ? 'success' : 'error');
  setStatus(statusNode('holds'), message, kind);
  if (applied) toast(t('holds_applied', { count: applied }), 'success');
  if (failures.length) toast(t('holds_failed_toast', { count: failures.length }), 'error');
  keepFocus('holds', '[data-meta-op="holds-reload"]');
}

// ── 최근 수집 작업 ──────────────────────────────────────────

function renderHistory() {
  const list = find('[data-meta-history]');
  if (!list) return;
  const { data, error, type } = ops.history;
  list.replaceChildren();
  if (!scoped() || type !== ops.scope || !data) {
    // 실패는 상태 줄 하나로만 알린다(문의 번호 포함).
    if (scoped() && !error) list.append(translated(element('li', 'meta-empty'), 'history_loading'));
    if (error && scoped()) setLoadFailure(statusNode('history'), error);
    else setStatus(statusNode('history'), '');
    return;
  }
  const runs = Array.isArray(data.items) ? data.items.slice(0, HISTORY_ROWS) : [];
  if (!runs.length) list.append(translated(element('li', 'meta-empty'), 'metadata_history.empty'));
  runs.forEach(run => {
    const row = element('li', 'meta-run');
    const status = ['running', 'completed', 'retry_pending', 'failed', 'interrupted'].includes(run.status)
      ? t(`metadata_history.${run.status}`) : String(run.status || '');
    const badge = element('span', 'meta-badge', status);
    badge.dataset.state = run.status === 'completed' ? 'success' : ['failed', 'interrupted'].includes(run.status) ? 'error' : '';
    const where = run.library_id == null ? t('metadata_history.all_categories') : libraryLabel(run);
    row.append(element('span', 'meta-run-when', formatDate(run.started)), element('span', 'meta-run-where', where), badge,
      element('span', 'meta-card-sub', t('history_counts', {
        processed: run.processed ?? 0, total: run.total ?? 0, matched: run.matched ?? 0, applied: run.applied ?? 0,
      })));
    if (run.current_title) row.append(element('span', 'meta-card-sub', `${t('metadata_history.current')}: ${run.current_title}`));
    list.append(row);
  });
  setStatus(statusNode('history'), t('history_count', { shown: runs.length, total: data.total ?? runs.length }));
}

async function loadHistory() {
  if (!scoped()) {
    renderHistory();
    return;
  }
  const generation = ops.generation;
  const type = ops.scope;
  if (ops.history.type !== type) ops.history = { data: null, error: null, type };
  renderHistory();
  try {
    const data = await fetchMetadataOperation('history', { type, page: 1 }, { signal: ops.abort?.signal });
    if (generation !== ops.generation) return;
    ops.history = { data, error: null, type };
  } catch (error) {
    if (error.name === 'AbortError' || generation !== ops.generation) return;
    ops.history = { data: null, error, type };
  }
  renderHistory();
}

// ── 글작가 복구 ─────────────────────────────────────────────

function authorItems() {
  const { data, type } = ops.author;
  return type === ops.scope && Array.isArray(data?.items) ? data.items : [];
}

function renderAuthorLibraries() {
  const select = find('[data-meta-author-library]');
  if (!select) return;
  const { type, list } = ops.author.libraries;
  const chosen = select.value;
  select.replaceChildren(new Option(t('author_all_libraries'), ''));
  if (type === ops.scope) list.forEach(library => select.add(new Option(library.name, String(library.id))));
  select.value = Array.from(select.options).some(option => option.value === chosen) ? chosen : '';
}

function renderAuthor() {
  const list = find('[data-meta-author]');
  if (!list) return;
  const author = ops.author;
  const data = author.type === ops.scope ? author.data : null;
  const items = authorItems();
  const scanned = !!data && data.status !== 'idle';
  const shown = items.filter(item => repairable(item) || ['applied', 'conflict'].includes(item.status));
  list.replaceChildren();
  if (!shown.length) {
    // 실패는 진행 상태 줄 하나로만 알린다(문의 번호 포함).
    const key = !scoped() || author.error ? '' : !data ? 'author_loading'
      : data.status === 'running' ? 'author_scanning' : scanned ? 'author_empty_done' : 'author_empty_idle';
    if (key) list.append(translated(element('li', 'meta-empty'), key));
  }
  shown.forEach(item => {
    const id = identity(item);
    const done = item.status === 'applied';
    const card = element('li', 'meta-card');
    card.dataset.state = item.status;
    const head = element('div', 'meta-card-head');
    if (repairable(item)) {
      const check = element('input');
      check.type = 'checkbox';
      check.dataset.metaAuthorSelect = id;
      check.setAttribute('aria-label', t('author_select', { name: item.series_name }));
      head.append(check);
    }
    const titles = element('div', 'meta-card-titles');
    titles.append(element('strong', 'meta-card-title', item.series_name));
    const facts = [libraryLabel(item)];
    if (item.book_count) facts.push(t('hold_files', { count: item.book_count }));
    titles.append(element('span', 'meta-card-sub', facts.join(' · ')));
    head.append(titles);

    const compare = element('div', 'meta-compare');
    const credit = (captionKey, value, className) => {
      const box = element('div', `meta-credit${className}`);
      box.append(translated(element('span', 'meta-card-sub'), captionKey), element('strong', '', value));
      return box;
    };
    const arrow = element('span', 'meta-conversion-arrow', '→');
    arrow.setAttribute('aria-hidden', 'true');
    compare.append(credit(done ? 'author_before' : 'author_current', item.current_author || t('author_unknown'), ''), arrow,
      credit(done ? 'author_after' : 'author_proposed', item.proposed_author || t('author_unknown'), ' meta-credit--proposed'));

    const evidence = element('div', 'meta-card-evidence');
    evidence.append(element('span', 'meta-card-sub', t('author_evidence', { source: sourceLabel(item.source) || t('author_unknown') })));
    if (item.reason) evidence.append(element('span', 'meta-card-sub', item.reason));
    const link = externalLink(item.source_url || item.url, t('author_evidence_link'));
    if (link) evidence.append(link);
    card.append(head, compare, evidence);

    const outcome = author.messages.get(id)
      || (item.status === 'applied' ? t('author_status_applied') : item.status === 'conflict' ? t('author_status_conflict') : '');
    if (outcome) card.append(element('span', 'meta-card-outcome', outcome));
    list.append(card);
  });

  const progress = find('[data-meta-author-progress]');
  if (progress && author.error && scoped()) {
    setLoadFailure(progress, author.error);
  } else if (progress) {
    let text = '';
    let kind = '';
    if (scanned) {
      const checked = Number(data.checked || 0);
      const total = Number(data.total || 0);
      const values = { progress: total ? `${checked}/${total}` : String(checked), count: items.filter(repairable).length };
      const warnings = Array.isArray(data.warnings) ? data.warnings.filter(Boolean) : [];
      text = [t(data.status === 'running' ? 'author_progress_running' : 'author_progress_done', values),
        data.status === 'interrupted' ? t('author_interrupted') : '', ...warnings].filter(Boolean).join(' ');
      kind = warnings.length || data.status === 'interrupted' ? 'error' : '';
    }
    setStatus(progress, text, kind);
  }
  syncControls();
}

function receiveAuthor(data, type) {
  const author = ops.author;
  author.data = data;
  author.type = type;
  author.error = null;
  const known = new Set((Array.isArray(data.items) ? data.items : []).filter(repairable).map(identity));
  author.selected = new Set([...author.selected].filter(id => known.has(id)));
  renderAuthor();
  clearTimeout(ops.timers.author);
  if (data.status === 'running' && ops.active) {
    ops.timers.author = setTimeout(() => {
      if (ops.active && !document.hidden && maintenanceVisible()) loadAuthor();
    }, AUTHOR_POLL);
  }
}

async function loadAuthor() {
  clearTimeout(ops.timers.author);
  const author = ops.author;
  if (!scoped()) {
    renderAuthor();
    return;
  }
  const generation = ops.generation;
  const type = ops.scope;
  if (author.type !== type) {
    author.data = null;
    author.type = type;
    author.selected = new Set();
    author.messages = new Map();
  }
  author.error = null;
  renderAuthor();
  try {
    const data = await fetchMetadataOperation('author-status', { type }, { signal: ops.abort?.signal });
    if (generation !== ops.generation) return;
    receiveAuthor(data, type);
  } catch (error) {
    if (error.name === 'AbortError' || generation !== ops.generation) return;
    author.error = error;
    renderAuthor();
  }
}

async function scanAuthor() {
  if (ops.busy.has('author') || !scoped()) return;
  const type = ops.scope;
  const libraryId = Number(find('[data-meta-author-library]')?.value || 0);
  setBusy('author', true);
  setStatus(statusNode('author'), t('author_scanning'));
  try {
    const body = { type };
    if (libraryId > 0) body.library_id = libraryId;
    const data = await runMetadataOperation('author-scan', body);
    if (ops.scope === type) {
      ops.author.selected = new Set();
      ops.author.messages = new Map();
      setStatus(statusNode('author'), '');
      receiveAuthor(data, type);
    }
  } catch (error) {
    setOpFailure(statusNode('author'), error);
  } finally {
    setBusy('author', false);
    keepFocus('author', '[data-meta-op="author-scan"], [data-meta-author-select-all]');
  }
}

async function applyAuthor() {
  const author = ops.author;
  const type = ops.scope;
  const targets = authorItems().filter(item => repairable(item) && author.selected.has(identity(item)));
  if (ops.busy.has('author') || !scoped() || !targets.length) return;
  if (!confirmAction(t('author_apply_confirm', { count: targets.length }))) return;
  setBusy('author', true);
  let books = 0;
  let series = 0;
  let skipped = 0;
  const failures = [];
  const warnings = [];
  for (let index = 0; index < targets.length; index += 1) {
    const item = targets[index];
    const id = identity(item);
    setStatus(statusNode('author'), t('author_applying', { index: index + 1, total: targets.length, name: item.series_name }));
    try {
      const data = await runMetadataOperation('author-apply', { type, book_ids: [item.book_id] });
      const changed = Number(data.updated_books || 0);
      books += changed;
      series += Number(data.updated_series || (changed ? 1 : 0));
      skipped += Number(data.skipped || 0);
      const notes = Array.isArray(data.warnings) ? data.warnings.filter(Boolean) : [];
      warnings.push(...notes);
      author.selected.delete(id);
      // 복구 뒤에는 서버가 같은 작품을 다른 대표 도서 번호로 돌려줄 수 있다.
      const refreshed = Array.isArray(data.items) ? data.items.find(value =>
        String(value.library_id) === String(item.library_id) && value.series_name === item.series_name) : null;
      author.messages.set(refreshed ? identity(refreshed) : id,
        [changed ? t('author_item_applied', { count: changed }) : t('author_item_skipped'), ...notes].join(' · '));
      if (ops.scope === type && Array.isArray(data.items)) author.data = { ...author.data, items: data.items };
    } catch (error) {
      const reason = describeError(error);
      author.messages.set(id, reason);
      failures.push(`${item.series_name}: ${reason}`);
    }
    if (ops.scope === type) renderAuthor();
  }
  setBusy('author', false);
  const parts = [t('author_applied_summary', { series, books })];
  if (skipped) parts.push(t('author_skipped', { count: skipped }));
  if (failures.length) parts.push(`${t('author_failed', { count: failures.length })} ${failures.slice(0, 3).join(' · ')}`);
  if (warnings.length) parts.push([...new Set(warnings)].slice(0, 3).join(' · '));
  const kind = failures.length || warnings.length ? 'error' : 'success';
  setStatus(statusNode('author'), parts.join(' · '), kind);
  toast(parts.join(' · '), kind);
  keepFocus('author', '[data-meta-op="author-scan"]');
}

// ── 표지 복원 ───────────────────────────────────────────────

async function restoreCovers() {
  if (ops.busy.has('cover') || !scoped()) return;
  const type = ops.scope;
  if (!confirmAction(t('cover_restore_confirm', { name: typeLabel(type) }))) return;
  setBusy('cover', true);
  setStatus(statusNode('cover'), t('op_running'));
  try {
    const data = await runMetadataOperation('cover-restore', { type });
    const count = Number(data.updated_books || 0);
    setStatus(statusNode('cover'), count ? t('cover_restored', { count, name: typeLabel(type) }) : t('cover_restored_none'), 'success');
  } catch (error) {
    setOpFailure(statusNode('cover'), error);
  } finally {
    setBusy('cover', false);
    keepFocus('cover', '[data-meta-op="cover-restore"]');
  }
}

// ── 진입점 ──────────────────────────────────────────────────

const ACTIONS = {
  'series-refresh': refreshSeries,
  'series-optimize': optimizeSeries,
  'holds-reload': () => loadHolds(),
  'holds-apply': () => applyHolds(ops.holds.items.filter(hold => ops.holds.selected.has(identity(hold)))),
  'history-reload': loadHistory,
  'author-scan': scanAuthor,
  'author-apply': applyAuthor,
  'cover-restore': restoreCovers,
};

export function bindMetadataOperations() {
  if (bound) return;
  bound = true;
  document.addEventListener('click', event => {
    const single = event.target.closest?.('[data-meta-hold-apply]');
    if (single && !single.disabled) {
      const hold = ops.holds.items.find(item => identity(item) === single.dataset.metaHoldApply);
      if (hold) applyHolds([hold]);
      return;
    }
    const button = event.target.closest?.('[data-meta-op]');
    if (button && !button.disabled) ACTIONS[button.dataset.metaOp]?.();
  });
  document.addEventListener('change', event => {
    const input = event.target;
    if (!input?.matches) return;
    const holds = ops.holds;
    const author = ops.author;
    if (input.matches('[data-meta-hold-select]')) {
      if (input.checked) holds.selected.add(input.dataset.metaHoldSelect);
      else holds.selected.delete(input.dataset.metaHoldSelect);
    } else if (input.matches('[data-meta-holds-select-all]')) {
      holds.selected = new Set(input.checked ? holds.items.map(identity) : []);
    } else if (input.matches('[data-meta-author-select]')) {
      if (input.checked) author.selected.add(input.dataset.metaAuthorSelect);
      else author.selected.delete(input.dataset.metaAuthorSelect);
    } else if (input.matches('[data-meta-author-select-all]')) {
      author.selected = new Set(input.checked ? authorItems().filter(repairable).map(identity) : []);
    } else {
      return;
    }
    syncControls();
  });
  document.addEventListener('visibilitychange', () => {
    if (!ops.active) return;
    if (document.hidden) {
      clearTimeout(ops.timers.series);
      clearTimeout(ops.timers.author);
    } else if (maintenanceVisible()) {
      loadSeries();
      if (ops.author.data?.status === 'running') loadAuthor();
    }
  });
}

// 화면 위 보관함 종류가 바뀌면 그 보관함 기준 작업의 이전 결과를 지운다.
export function setMetadataOperationScope(type) {
  if (ops.scope !== type) {
    ops.scope = type;
    ops.history = { data: null, error: null, type: null };
    ops.author.data = null;
    ops.author.type = null;
    ops.author.error = null;
    ops.author.selected = new Set();
    ops.author.messages = new Map();
    clearTimeout(ops.timers.author);
    ['history', 'author', 'cover'].forEach(block => setStatus(statusNode(block), ''));
  }
  renderScope();
  renderAuthorLibraries();
  renderHistory();
  renderAuthor();
}

// 설정 화면이 이미 받아 둔 라이브러리 목록을 글작가 복구의 범위 선택에 쓴다.
export function setMetadataOperationLibraries(type, libraries) {
  ops.author.libraries = {
    type,
    list: (Array.isArray(libraries) ? libraries : []).filter(library => library && library.id != null)
      .map(library => ({ id: library.id, name: String(library.name || t('library_fallback', { id: library.id })) })),
  };
  renderAuthorLibraries();
}

// 유지보수 탭을 열 때 호출한다. 조회만 보낸다.
export function openMetadataOperations() {
  ops.active = true;
  ops.generation += 1;
  ops.abort?.abort();
  ops.abort = new AbortController();
  renderScope();
  renderSeries();
  renderHolds();
  loadSeries();
  loadHolds({ quiet: ops.holds.loaded });
  loadHistory();
  loadAuthor();
}

export function stopMetadataOperations() {
  if (!ops.active) return;
  ops.active = false;
  ops.generation += 1;
  ops.abort?.abort();
  ops.abort = null;
  clearTimeout(ops.timers.series);
  clearTimeout(ops.timers.author);
}

export function refreshMetadataOperationText() {
  renderScope();
  renderAuthorLibraries();
  renderSeries();
  renderHolds();
  if (ops.holds.error) setLoadFailure(statusNode('holds'), ops.holds.error);
  renderHistory();
  renderAuthor();
}
