// stats_view.js - 사이드바 '통계' 화면. /api/stats/summary 한 번으로 내 활동과 서재 숫자를 그린다.
//
// 서재 종류 선택은 이 화면 안에서만 바뀐다. 위쪽 세션 탭(일반/성인/오디오북)을 바꾸면 홈으로 가므로
// 화면을 열 때만 세션 종류를 처음 값으로 쓴다. 서버가 돌려준 types만 버튼으로 보인다(성인은 권한이 있을 때만,
// 오디오북은 열린 서재가 있을 때만). 숫자는 화면 언어의 숫자 형식으로 쓰고, 언어를 바꾸면 다시 그린다.
import { state } from './state.js';
import { requestJson } from './api.js';
import { renderState, focusStateAction, isSessionEnded, sessionEndedState, errorReference } from './app_state.js';

const STATS_TYPES = ['general', 'adult', 'audiobook'];
const TYPE_LABELS = { general: 'stats.type_general', adult: 'stats.type_adult', audiobook: 'stats.type_audiobook' };
const FORMAT_LABELS = {
  comic: 'stats.format_comic', ebook: 'stats.format_ebook', pdf: 'stats.format_pdf',
  audio: 'stats.format_audio', other: 'stats.format_other',
};
const RETRY_TYPE_CODES = new Set(['stats_type_forbidden', 'stats_type_unsupported', 'stats_type_invalid']);

let requestSerial = 0;
let controller = null;
let selectedType = null;
let knownTypes = [];
let shownSummary = null;
let repaint = null;
let bound = false;
let focusPending = false;          // 본문 안에서 누른 버튼이 다시 읽는 동안 사라졌다(keepFocusInView)

function tr(key, values = {}) {
  return window.i18n?.t?.(key, values) ?? key;
}

function locale() {
  const lang = String(window.i18n?.currentLang || document.documentElement.lang || 'ko');
  return lang.startsWith('ko') ? 'ko-KR' : lang;
}

function formatNumber(value) {
  const number = Math.max(0, Number(value) || 0);
  return new Intl.NumberFormat(locale()).format(number);
}

function formatShare(part, whole) {
  const share = whole > 0 ? part / whole : 0;
  return new Intl.NumberFormat(locale(), { style: 'percent', maximumFractionDigits: share > 0 && share < 0.1 ? 1 : 0 })
    .format(share);
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (hours > 0) return tr('stats.duration_hours', { hours: formatNumber(hours), minutes: formatNumber(minutes) });
  return tr('stats.duration_minutes', { minutes: formatNumber(minutes) });
}

// 'YYYY-MM-DD'(서버 현지 날짜)를 시간대 변환 없이 그 날짜 그대로 쓴다.
function formatDay(value) {
  const [year, month, day] = String(value || '').split('-').map(Number);
  if (!year || !month || !day) return String(value || '');
  return new Intl.DateTimeFormat(locale(), { month: 'short', day: 'numeric', weekday: 'short' })
    .format(new Date(year, month - 1, day));
}

function root() {
  return document.getElementById('library-stats-view');
}

let stylesheetReady;

export function loadStatsStyles() {
  const href = root()?.dataset.stylesheetUrl;
  if (!href) return Promise.resolve();
  if (!stylesheetReady) {
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = href;
    stylesheetReady = new Promise((resolve, reject) => {
      link.addEventListener('load', resolve, { once: true });
      link.addEventListener('error', () => {
        link.remove();
        stylesheetReady = null;
        reject(new Error('Could not load the statistics stylesheet'));
      }, { once: true });
      document.head.append(link);
    });
  }
  return stylesheetReady;
}

function part(role) {
  return root()?.querySelector(`[data-role="${role}"]`) || null;
}

function isShown() {
  const view = root();
  return !!view && view.style.display !== 'none';
}

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function tileList(items) {
  const list = node('dl', 'stats-view__tiles');
  items.forEach(([label, value, sub]) => {
    const tile = node('div', 'stats-tile');
    tile.append(node('dt', 'stats-tile__label', label), node('dd', 'stats-tile__value', value));
    if (sub) tile.append(node('dd', 'stats-tile__sub', sub));
    list.append(tile);
  });
  return list;
}

function section(id, titleKey, children) {
  const block = node('section', 'stats-view__section');
  const heading = node('h3', 'stats-view__section-title', tr(titleKey));
  heading.id = id;
  block.setAttribute('aria-labelledby', id);
  block.append(heading, ...children.filter(Boolean));
  return block;
}

function activitySection(activity) {
  const listening = activity.kind === 'listening';
  const month = value => tr('stats.month_value', { value });
  const items = listening ? [
    [tr('stats.listening_time_week'), formatDuration(activity.seconds_week), month(formatDuration(activity.seconds_month))],
    [tr('stats.listened_completed_week'), formatNumber(activity.completed_week), month(formatNumber(activity.completed_month))],
    [tr('stats.titles_week'), formatNumber(activity.books_week), tr('stats.days_listened_week', { count: formatNumber(activity.days_week) })],
    [tr('stats.listening_streak'), formatNumber(activity.streak_days), ''],
  ] : [
    [tr('stats.pages_week'), formatNumber(activity.pages_week), month(formatNumber(activity.pages_month))],
    [tr('stats.reading_time_week'), formatDuration(activity.seconds_week), month(formatDuration(activity.seconds_month))],
    [tr('stats.completed_week'), formatNumber(activity.completed_week), month(formatNumber(activity.completed_month))],
    [tr('stats.streak'), formatNumber(activity.streak_days), tr('stats.days_read_week', { count: formatNumber(activity.days_week) })],
  ];
  const quietMonth = !['pages_month', 'seconds_month', 'completed_month'].some(key => Number(activity[key]) > 0);
  return section('stats-activity-heading', listening ? 'stats.listening_heading' : 'stats.reading_heading', [
    tileList(items),
    quietMonth ? node('p', 'stats-view__note', tr('stats.activity_empty')) : null,
    node('p', 'stats-view__note', tr(listening ? 'stats.listening_time_note' : 'stats.reading_time_note')),
  ]);
}

// 형식별 도서: 한 가지 색의 가로 막대를 많은 순으로(기타는 맨 아래). 수와 비율은 글자로 함께 쓴다.
function formatList(collection) {
  const total = Number(collection.books) || 0;
  const rows = Object.keys(FORMAT_LABELS)
    .map(key => [key, Math.max(0, Number(collection.formats?.[key]) || 0)])
    .filter(([, count]) => count > 0)
    .sort((a, b) => (a[0] === 'other') - (b[0] === 'other') || b[1] - a[1]);
  if (!rows.length || total <= 0) return null;
  const wrap = node('div', 'stats-formats');
  const heading = node('h4', 'stats-formats__title', tr('stats.formats_heading'));
  heading.id = 'stats-formats-heading';
  const list = node('ul', 'stats-formats__list');
  list.setAttribute('aria-labelledby', heading.id);
  rows.forEach(([key, count]) => {
    const item = node('li', 'stats-format');
    item.dataset.format = key;
    const bar = node('span', 'stats-format__bar');
    bar.setAttribute('aria-hidden', 'true');
    const fill = node('span', 'stats-format__fill');
    fill.style.width = `${Math.min(100, (count / total) * 100)}%`;
    bar.append(fill);
    item.append(
      node('span', 'stats-format__label', tr(FORMAT_LABELS[key])),
      bar,
      node('span', 'stats-format__value', `${formatNumber(count)} · ${formatShare(count, total)}`),
    );
    list.append(item);
  });
  wrap.append(heading, list);
  return wrap;
}

function collectionSection(collection, type) {
  const audio = type === 'audiobook';
  const empty = !(Number(collection.books) > 0 || Number(collection.series) > 0);
  const items = [
    [tr(audio ? 'stats.audio_titles' : 'stats.series'), formatNumber(collection.series), ''],
    [tr(audio ? 'stats.audio_tracks' : 'stats.books'), formatNumber(collection.books), ''],
    [tr('stats.added_week'), formatNumber(collection.added_week),
      tr('stats.month_value', { value: formatNumber(collection.added_month) })],
  ];
  return section('stats-collection-heading', 'stats.collection_heading', [
    node('p', 'stats-view__note', tr('stats.collection_note')),
    tileList(items),
    empty ? node('p', 'stats-view__note', tr('stats.collection_empty')) : null,
    audio || empty ? null : formatList(collection),
  ]);
}

function renderTypes() {
  const group = part('stats-types');
  const holder = part('stats-type-buttons');
  if (!group || !holder) return;
  group.hidden = knownTypes.length < 2;
  const current = Array.from(holder.querySelectorAll('[data-stats-type]')).map(button => button.dataset.statsType);
  if (current.join() !== knownTypes.join()) {
    const hadFocus = holder.contains(document.activeElement);
    holder.replaceChildren(...knownTypes.map((type) => {
      const button = node('button', 'stats-view__type');
      button.type = 'button';
      button.dataset.statsType = type;
      return button;
    }));
    if (hadFocus) holder.querySelector(`[data-stats-type="${selectedType}"]`)?.focus({ preventScroll: true });
  }
  holder.querySelectorAll('[data-stats-type]').forEach((button) => {
    button.textContent = tr(TYPE_LABELS[button.dataset.statsType]);
    button.setAttribute('aria-pressed', button.dataset.statsType === selectedType ? 'true' : 'false');
  });
}

function renderPeriod(period) {
  const line = part('stats-period');
  if (!line) return;
  line.textContent = period?.week_start && period?.month_start
    ? tr('stats.period', { week: formatDay(period.week_start), month: formatDay(period.month_start) })
    : '';
}

function show(summary) {
  shownSummary = summary;
  repaint = null;
  selectedType = summary.type;
  knownTypes = (Array.isArray(summary.types) ? summary.types : []).filter(type => STATS_TYPES.includes(type));
  renderTypes();
  renderPeriod(summary.period);
  const body = part('stats-body');
  if (!body) return;
  const collection = summary.collection || {};
  const activity = summary.activity || {};
  const nothing = !(Number(collection.books) > 0 || Number(collection.series) > 0)
    && !['pages_month', 'seconds_month', 'completed_month', 'streak_days'].some(key => Number(activity[key]) > 0);
  body.dataset.statsShown = summary.type;
  if (nothing) {
    body.dataset.statsState = 'empty';
    renderState(body, { kind: 'empty', icon: 'fa-chart-column', titleKey: 'stats.empty_title', descKey: 'stats.empty_desc' });
    return;
  }
  body.dataset.statsState = 'ready';
  body.replaceChildren(activitySection(activity), collectionSection(collection, summary.type));
}

function fail(failure, type) {
  const body = part('stats-body');
  if (!body) return;
  const code = failure?.error_code;
  shownSummary = null;
  if (RETRY_TYPE_CODES.has(code) && type !== 'general') {
    // 권한이 바뀌었거나 이 종류를 지원하지 않으면 일반 서재로 돌아간다.
    selectedType = 'general';
    void load();
    return;
  }
  if (isSessionEnded(failure)) {
    body.dataset.statsState = 'session';
    repaint = () => renderState(body, sessionEndedState());
  } else if (code === 'stats_disabled') {
    body.dataset.statsState = 'disabled';
    state.statsEnabled = false;
    window.loadLibraries?.();
    part('stats-types')?.setAttribute('hidden', '');
    repaint = () => renderState(body, {
      kind: 'empty', icon: 'fa-chart-column', titleKey: 'stats.disabled_title', descKey: 'stats.disabled_desc',
    });
  } else {
    body.dataset.statsState = 'error';
    const reference = errorReference(failure);
    repaint = () => renderState(body, {
      kind: 'error', titleKey: 'stats.error_title', descKey: 'stats.error_desc', reference,
      actions: [{ id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true, onClick: () => load() }],
    });
  }
  focusStateAction(repaint());
  keepFocusInView(body);
}

// 본문 안의 버튼('다시 시도')으로 다시 읽으면 그 버튼이 로딩 안내로 바뀌며 사라져 초점이 문서 처음으로 간다.
// 새로 그린 뒤 초점이 갈 곳을 잃었으면 본문의 첫 버튼, 없으면 첫 소제목(없으면 화면 제목)으로 옮긴다.
// 그 사이 다른 곳으로 초점을 옮겼거나 화면을 떠났으면 건드리지 않는다.
function keepFocusInView(body) {
  if (!focusPending) return;
  focusPending = false;
  const active = document.activeElement;
  const focusIsFree = !active || active === document.body || !active.isConnected || active.getClientRects().length === 0;
  if (!focusIsFree || !isShown() || history.state?.view === 'viewer') return;
  const target = body.querySelector('.app-state__action')
    || body.querySelector('.stats-view__section-title')
    || document.getElementById('stats-view-title');
  if (!target) return;
  if (!target.matches('button, a[href], [tabindex]')) target.setAttribute('tabindex', '-1');
  target.focus({ preventScroll: true });
}

async function load() {
  const body = part('stats-body');
  if (!body) return;
  const serial = ++requestSerial;
  controller?.abort();
  controller = new AbortController();
  const type = selectedType || 'general';
  renderTypes();
  body.setAttribute('aria-busy', 'true');
  if (body.contains(document.activeElement)) focusPending = true;
  if (shownSummary?.type !== type) {
    shownSummary = null;
    body.dataset.statsState = 'loading';
    renderState(body, { kind: 'loading', titleKey: 'stats.loading' });
  }
  let result;
  try {
    result = await requestJson(`/api/stats/summary?type=${encodeURIComponent(type)}`, {
      signal: controller.signal, cache: 'no-store',
    });
  } catch (error) {
    if (error?.name === 'AbortError') return;
    result = error;
  }
  if (serial !== requestSerial) return;
  body.removeAttribute('aria-busy');
  if (result?.success) {
    show(result);
    keepFocusInView(body);
  }
  else fail(result, type);
}

function bind() {
  if (bound) return;
  const view = root();
  if (!view) return;
  bound = true;
  view.addEventListener('click', (event) => {
    const button = event.target?.closest?.('button[data-stats-type]');
    if (!button || !view.contains(button)) return;
    const type = button.dataset.statsType;
    if (!STATS_TYPES.includes(type) || type === selectedType) return;
    selectedType = type;
    void load();
  });
  window.addEventListener('kiwiki_language_changed', () => {
    if (!isShown()) return;
    if (shownSummary) show(shownSummary);
    else {
      renderTypes();
      repaint?.();
    }
  });
}

// 사이드바에서 '통계'를 고를 때마다 부른다(tab_media_library.js selectCategory).
export function renderStatsView() {
  bind();
  const sessionType = STATS_TYPES.includes(state.currentLibraryType) ? state.currentLibraryType : 'general';
  if (selectedType !== sessionType) shownSummary = null;
  selectedType = sessionType;
  return load();
}

// 다른 화면으로 떠나면 진행 중인 요청을 끊고, 늦게 온 응답은 버린다.
export function cancelStatsRequests() {
  ++requestSerial;
  focusPending = false;
  controller?.abort();
  controller = null;
  part('stats-body')?.removeAttribute('aria-busy');
}
