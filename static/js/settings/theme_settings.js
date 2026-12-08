// theme_settings.js - 대시보드 테마(내장 8개 + 커스텀 YAML) 고르기·미리보기 및 독서 통계 위젯 표시 설정
//
// 테마 고르기(설정 > 내 설정 > 화면 테마)는 세 단계로 나뉜다.
// - 미리보기: 카드(라디오)를 고르면 <html data-app-theme>만 바꾼다. 아무것도 저장하지 않는다.
// - 적용: '적용'(또는 라디오에서 Enter)을 누르면 general.js가 넘겨준 저장 함수로 내 계정에 저장한다.
// - 취소: '취소'나 Esc를 누르면 미리보기 전의(=저장된) 테마로 돌아간다.
// 설정을 떠나거나(다른 화면), 다른 설정 탭을 열거나, 페이지가 숨겨지면(다른 탭·앱, 닫기) 저장하지 않고 되돌린다.
// data-app-theme을 지켜보는 플러그인은 미리보기에도 그대로 따라 바뀐다. 미리보기인지 알아야 하는 쪽은
// window의 'bookoasis:theme-preview' 이벤트(detail: theme, savedTheme, previewing, reason)를 들으면 된다.
import * as api from '../api.js';
import { failureText } from './system_actions.js';
import { createErrorReference, errorReference } from '../app_state.js';

const PREVIEW_EVENT = 'bookoasis:theme-preview';
export const DEFAULT_DASHBOARD_THEME = '@system';

let savedTheme = null;    // 계정에 저장된(설정 응답으로 받은) 테마. 취소하면 이 테마로 돌아간다.
let previewTheme = null;  // 미리 보는 중인(저장하지 않은) 테마. 없으면 null.
let applying = false;
let saveTheme = null;     // general.js의 저장 함수: (theme) => Promise. 실패하면 던진다.
let pickerBound = false;

function translate(key) {
  const i18n = window.i18n;
  return i18n && typeof i18n.t === 'function' ? i18n.t(key) : key;
}

function appliedTheme() {
  return savedTheme ?? (document.documentElement.dataset.appThemePreference || DEFAULT_DASHBOARD_THEME);
}

function showTheme(theme) {
  window.applyKiwikiTheme?.(theme);
}

function announce(reason) {
  window.dispatchEvent(new CustomEvent(PREVIEW_EVENT, {
    detail: { theme: previewTheme || appliedTheme(), savedTheme: appliedTheme(), previewing: !!previewTheme, reason },
  }));
}

// 설정 응답(공개 설정·내 설정·저장 결과)이 알려 준 테마. 미리보기 중이면 화면은 그대로 두고 되돌아갈 테마만 바꾼다.
export function changeDashboardTheme(themeName) {
  savedTheme = themeName || DEFAULT_DASHBOARD_THEME;
  if (previewTheme === savedTheme) previewTheme = null;
  if (!previewTheme) showTheme(savedTheme);
  syncThemePicker();
}

function pickerParts() {
  const root = document.querySelector('[data-role="theme-picker"]');
  if (!root) return null;
  return {
    root,
    group: root.querySelector('fieldset'),
    options: root.querySelector('[data-role="theme-options"]'),
    box: root.querySelector('[data-role="theme-preview"]'),
    status: root.querySelector('[data-role="theme-preview-status"]'),
    panel: root.querySelector('[data-role="theme-preview-panel"]'),
    apply: root.querySelector('[data-role="theme-apply"]'),
    cancel: root.querySelector('[data-role="theme-cancel"]'),
    result: root.querySelector('[data-status-for="DASHBOARD_THEME"]'),
  };
}

function themeRadios(parts) {
  return Array.from(parts.options.querySelectorAll('input[type="radio"]'));
}

function radioFor(parts, theme) {
  return themeRadios(parts).find(radio => radio.value === theme) || null;
}

// 카드 하나를 더한다(커스텀 테마, 또는 목록에 없는 예전 값). 키위 다크 카드를 복제하므로 모양과 견본 구조가 같다.
// 이름은 반드시 textContent로만 넣는다(플러그인 신뢰 경계와 같다 - innerHTML 금지).
function ensureThemeOption(parts, theme, label) {
  const existing = radioFor(parts, theme);
  const name = existing?.closest('.theme-option')?.querySelector('.theme-option__label');
  if (existing) {
    if (name && !name.hasAttribute('data-i18n')) name.textContent = label || theme;
    return existing;
  }
  const template = radioFor(parts, 'purple')?.closest('.theme-option');
  if (!template) return null;
  const card = template.cloneNode(true);
  const radio = card.querySelector('input[type="radio"]');
  // 복제한 라디오가 선택된 채로 같은 묶음에 들어가면 다른 카드의 선택이 풀린다.
  radio.checked = false;
  radio.defaultChecked = false;
  radio.value = theme;
  card.querySelector('.theme-swatch')?.setAttribute('data-app-theme', theme);
  const cardName = card.querySelector('.theme-option__label');
  cardName.removeAttribute('data-i18n');
  cardName.textContent = label || theme;
  card.querySelector('.theme-option__current')?.setAttribute('hidden', '');
  parts.options.appendChild(card);
  return radio;
}

// 미리 보는 테마(없으면 저장된 테마)를 선택 상태로, 저장된 테마 카드에 '사용 중'을 표시한다.
export function syncThemePicker() {
  const parts = pickerParts();
  if (!parts) return;
  const saved = appliedTheme();
  const shown = previewTheme || saved;
  const radio = radioFor(parts, shown) || ensureThemeOption(parts, shown, shown);
  if (radio && !radio.checked) radio.checked = true;
  for (const option of themeRadios(parts)) {
    option.closest('.theme-option')?.querySelector('.theme-option__current')?.toggleAttribute('hidden', option.value !== saved);
  }
  renderPreview(parts);
}

function previewName(parts, theme) {
  const source = radioFor(parts, theme)?.closest('.theme-option')?.querySelector('.theme-option__label');
  const name = document.createElement('strong');
  name.className = 'theme-preview__name';
  const key = source?.getAttribute('data-i18n');
  if (key) name.setAttribute('data-i18n', key);
  name.textContent = key ? translate(key) : (source?.textContent || theme);
  return name;
}

// 미리보기 상자. 상태 줄(role=status)은 미리 보는 테마가 바뀔 때만 다시 쓴다(같은 안내를 되풀이해 읽지 않게).
function renderPreview(parts = pickerParts()) {
  if (!parts) return;
  const previewing = !!previewTheme;
  if (parts.box) parts.box.dataset.state = previewing ? 'preview' : 'idle';
  if (parts.panel) parts.panel.hidden = !previewing;
  if (parts.apply) parts.apply.disabled = !previewing || applying;
  if (parts.cancel) parts.cancel.disabled = !previewing || applying;
  if (parts.group) parts.group.disabled = applying;
  if (parts.root) parts.root.toggleAttribute('aria-busy', applying);
  renderPreviewStatus(parts);
  dockPreview(parts);
}

function renderPreviewStatus(parts) {
  if (!parts.status || parts.status.dataset.theme === (previewTheme || '')) return;
  parts.status.dataset.theme = previewTheme || '';
  if (!previewTheme) {
    parts.status.replaceChildren();
    return;
  }
  const label = document.createElement('span');
  label.setAttribute('data-i18n', 'settings.theme_preview_active');
  label.textContent = translate('settings.theme_preview_active');
  parts.status.replaceChildren(label, ' ', previewName(parts, previewTheme));
}

// 카드를 담은 스크롤 영역(앱에서는 .library-main-content). 넘칠 것이 없으면 문서다.
function scrollerOf(node) {
  for (let el = node.parentElement; el && el !== document.body; el = el.parentElement) {
    const overflow = getComputedStyle(el).overflowY;
    if ((overflow === 'auto' || overflow === 'scroll') && el.scrollHeight > el.clientHeight) return el;
  }
  return document.scrollingElement || document.documentElement;
}

// 미리보기 상자를 스크롤 영역 아래에 붙일지(data-docked → sticky) 정한다. 붙이면 카드를 넘겨 보는 동안에도 '적용'·'취소'가
// 보이지만 그만큼 카드를 덮는다. 그래서 위에 붙은 머리말(--library-header-h, header_scroll_behavior.js)과 붙인 상자 사이에
// 가장 큰 카드가 들어갈 때만 붙인다. 낮은 화면(작은 휴대폰, 가로로 든 휴대폰, 크게 확대한 화면)에서는 붙이지 않는다.
// 그때 '적용'·'취소'는 카드 바로 아래 제자리에 있다(카드에서 Tab 한 번).
// 붙였을 때는 상자가 차지하는 높이를 --theme-preview-dock으로 넘긴다. 카드의 scroll-margin(settings_my.css)이 이 값과
// 머리말 높이를 비켜 가므로, revealCard가 초점 카드를 머리말과 상자 사이에 보이게 스크롤한다.
const DOCK_GAP = 8; // 상자의 bottom(0.5rem), 카드와 상자 사이 여유(0.5rem)
const DOCK_SLACK = 24; // 상태 줄 한 줄쯤. 붙이지 않은 상자를 새로 붙일 때만 더 요구한다.
let dockObserver = null;
let dockObserved = null;
function dockPreview(parts = pickerParts()) {
  const box = parts?.box;
  if (!box) return;
  let reserve = 0;
  if (box.dataset.state === 'preview') {
    const scroller = scrollerOf(parts.root);
    const style = getComputedStyle(scroller);
    const view = scroller === document.scrollingElement ? window.innerHeight : scroller.clientHeight;
    const header = parseFloat(style.getPropertyValue('--library-header-h')) || 0;
    const tallest = Math.max(0, ...themeRadios(parts).map(radio => radio.closest('.theme-option')?.offsetHeight || 0));
    const space = box.offsetHeight + (parseFloat(style.paddingBottom) || 0) + DOCK_GAP;
    const room = view - header - space - tallest - 2 * DOCK_GAP;
    // 테마 이름 길이에 따라 상자가 한 줄 늘고 줄 때마다 붙였다 뗐다 하지 않게, 떼어 둔 상자는 한 줄 넘게 남을 때만 붙인다.
    // 붙인 상자는 카드가 들어가지 않는 즉시 뗀다(초점 카드를 가리지 않는 쪽이 먼저다).
    if (room >= (box.hasAttribute('data-docked') ? 0 : DOCK_SLACK)) reserve = space;
    // 언어를 바꾸거나 화면 폭이 바뀌면 상자 높이가 달라진다. 한 번만 지켜본다(다시 observe하면 매번 다시 불린다).
    if (dockObserved !== box && typeof ResizeObserver === 'function') {
      dockObserver ??= new ResizeObserver(() => dockPreview());
      dockObserver.observe(box);
      dockObserved = box;
    }
  }
  box.toggleAttribute('data-docked', reserve > 0);
  parts.root.style.setProperty('--theme-preview-dock', `${reserve}px`);
}

// 초점이 간(또는 방금 미리 본) 카드가 위에 붙은 머리말이나 아래에 붙은 미리보기 상자 밑에 가려지지 않게 스크롤한다.
// 브라우저가 초점을 옮기며 하는 스크롤은 붙어 있는 요소를 모르므로, 카드의 scroll-margin을 따르는 scrollIntoView로 고친다.
function revealCard(radio) {
  const card = radio?.closest?.('.theme-option');
  if (card?.getClientRects().length) card.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
}

function showResult(parts, key, failure) {
  const result = parts?.result;
  if (!result) return;
  result.replaceChildren();
  delete result.dataset.state;
  if (!key) return;
  const line = document.createElement('p');
  line.className = 'my-settings-save-status__line';
  line.setAttribute('data-i18n', key);
  line.textContent = translate(key);
  result.appendChild(line);
  if (failure !== undefined) {
    result.dataset.state = 'error';
    const reference = createErrorReference(errorReference(failure));
    if (reference) result.appendChild(reference);
  }
}

// 잠그거나 숨긴 컨트롤에 있던 초점은 <body>로 빠진다. 그때만 preferred(누른 컨트롤)로, 그것도 못 받으면 선택된 카드로 돌려준다.
function restoreFocus(parts, preferred = null, force = false) {
  const now = document.activeElement;
  const lost = !now || now === document.body || now === document.documentElement
    || (parts.root.contains(now) && (now.disabled || !now.getClientRects().length));
  if (!force && !lost) return;
  const usable = (node) => node && node.isConnected && !node.disabled && node.getClientRects().length > 0;
  const target = usable(preferred) ? preferred : themeRadios(parts).find(option => option.checked);
  if (usable(target)) target.focus({ preventScroll: true });
}

function previewDashboardTheme(theme) {
  if (applying) return;
  const parts = pickerParts();
  if (!theme || theme === appliedTheme()) {
    // 저장된 테마 카드를 다시 고르면 미리보기만 끝낸다('사용 중' 카드라 따로 안내하지 않는다).
    cancelThemePreview('reselect');
    return;
  }
  if (previewTheme === theme) return;
  previewTheme = theme;
  showTheme(theme);
  showResult(parts, null);
  syncThemePicker();
  announce('preview');
}

/**
 * 미리보기를 끝내고 저장된 테마로 돌아간다. 저장하지 않는다.
 * @param {'cancel'|'reselect'|'leave'|'tab'|'hidden'} [reason] - cancel: '취소'·Esc(안내를 쓴다),
 *   reselect: 저장된 테마 카드를 다시 고름, leave·tab·hidden: 설정을 떠나거나 탭을 바꾸거나 페이지가 숨겨져 자동으로 되돌림
 * @returns {boolean} 되돌린 미리보기가 있었는지
 */
export function cancelThemePreview(reason = 'leave') {
  if (!previewTheme) return false;
  previewTheme = null;
  showTheme(appliedTheme());
  const parts = pickerParts();
  syncThemePicker();
  showResult(parts, reason === 'cancel' ? 'settings.theme_preview_cancelled' : null);
  announce(reason);
  return true;
}

async function applyThemePreview() {
  const theme = previewTheme;
  const parts = pickerParts();
  if (!theme || applying || !saveTheme || !parts) return;
  const focused = parts.root.contains(document.activeElement) ? document.activeElement : null;
  applying = true;
  renderPreview(parts);
  showResult(parts, 'settings.advanced_saving');
  let failure;
  try {
    // 성공하면 general.js가 설정 응답처럼 반영한다 → changeDashboardTheme(theme)이 미리보기를 끝낸다.
    await saveTheme(theme);
    if (previewTheme === theme) previewTheme = null;
    if (savedTheme !== theme) changeDashboardTheme(theme);
  } catch (error) {
    failure = error || {};
    console.error('[Settings] 테마 저장 실패:', error);
  } finally {
    applying = false;
  }
  syncThemePicker();
  if (failure !== undefined) {
    // 저장하지 못했다. 미리보기(저장 안 됨 표시)를 그대로 두고 다시 적용하거나 취소할 수 있게 한다.
    // 저장하는 사이 설정을 떠나거나 페이지가 숨겨져 이미 되돌렸다면 그대로 두고, 되돌렸다고 알린다(적용·취소할 미리보기가 없다).
    const kept = previewTheme === theme;
    showResult(parts, kept ? 'settings.theme_apply_failed' : 'settings.theme_apply_failed_reverted', failure);
    restoreFocus(parts, focused);
    return;
  }
  showResult(parts, 'settings.theme_applied');
  announce('apply');
  // '적용' 버튼은 미리보기 상자와 함께 사라지므로 방금 적용한 카드로 초점을 옮긴다.
  restoreFocus(parts, focused?.type === 'radio' ? focused : null);
}

/**
 * 테마 고르기를 한 번만 묶는다. save는 general.js가 넘겨준다(내 계정 저장 + 설정 상태 반영).
 * @param {{save?: (theme: string) => Promise<void>}} [options]
 */
export function initThemePicker({ save } = {}) {
  if (save) saveTheme = save;
  if (pickerBound) return;
  pickerBound = true;

  document.addEventListener('change', (event) => {
    const radio = event.target;
    if (!radio?.matches?.('[data-role="theme-picker"] input[type="radio"]') || !radio.checked) return;
    previewDashboardTheme(radio.value);
    revealCard(radio);
  }, true);

  // Tab·Shift+Tab으로 카드에 올 때도 그 카드를 머리말·미리보기 상자 밖으로 꺼낸다.
  document.addEventListener('focusin', (event) => {
    if (event.target?.matches?.('[data-role="theme-picker"] input[type="radio"]')) revealCard(event.target);
  });
  // 화면 높이만 바뀌는 경우(휴대폰 주소창이 접히거나 화면을 돌릴 때)는 상자 크기가 그대로라 따로 다시 잰다.
  window.addEventListener('resize', () => { if (previewTheme) dockPreview(); });

  // '적용' 버튼과 라디오에서의 Enter는 #my-theme-form 제출로 온다. 페이지를 이동하지 않게 항상 막는다.
  document.addEventListener('submit', (event) => {
    if (event.target?.id !== 'my-theme-form') return;
    event.preventDefault();
    void applyThemePreview();
  }, true);

  document.addEventListener('click', (event) => {
    const button = event.target?.closest?.('[data-role="theme-picker"] [data-role="theme-cancel"]');
    if (!button || button.disabled) return;
    event.preventDefault();
    if (cancelThemePreview('cancel')) restoreFocus(pickerParts(), null, true);
  });

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !previewTheme || applying || event.defaultPrevented) return;
    if (!event.target?.closest?.('[data-role="theme-picker"]')) return;
    event.preventDefault();
    event.stopPropagation();
    if (cancelThemePreview('cancel')) restoreFocus(pickerParts(), null, true);
  });

  // 설정을 떠나면(다른 화면) 저장하지 않고 되돌린다. 다른 설정 탭은 settings_tab.js가 되돌린다.
  window.addEventListener('bookoasis:view-changing', (event) => {
    if (event.detail?.viewName !== 'settings') cancelThemePreview('leave');
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) cancelThemePreview('hidden');
  });
  window.addEventListener('pagehide', () => cancelThemePreview('hidden'));
}

let customThemesLoaded = false;

// themes/*.yaml 검증 통과분을 테마 카드로 동적으로 추가한다.
// (플러그인 신뢰 경계와 동일하게, label은 반드시 textContent로만 넣는다 - innerHTML 금지)
export async function populateCustomThemeOptions() {
  if (customThemesLoaded) return;
  if (!pickerParts()) return;
  try {
    const data = await api.fetchCustomThemes();
    if (!data || !data.success || !Array.isArray(data.themes)) return;
    const parts = pickerParts();
    if (!parts) return;
    data.themes.forEach((theme) => {
      if (!theme || !theme.id) return;
      ensureThemeOption(parts, String(theme.id), String(theme.label || theme.id));
    });
    customThemesLoaded = true;
    // 카드가 이제서야 생겼으므로, 이미 선택돼 있어야 할 커스텀 테마가 있다면 반영
    syncThemePicker();
  } catch (e) {
    console.error('[Settings] 커스텀 테마 목록 로드 실패:', e);
  }
}

export async function rescanCustomThemesUi() {
  const resultEl = document.getElementById('custom-theme-rescan-result');
  try {
    const data = await api.rescanCustomThemes();
    if (!data || !data.success) throw Object.assign(new Error(data?.error || ''), { data });
    customThemesLoaded = false;
    await populateCustomThemeOptions();
    if (resultEl) {
      const rejected = Array.isArray(data.rejected) ? data.rejected : [];
      let msg = i18n.t('settings.themes_rescan_result', { loaded: data.loaded_count });
      if (rejected.length > 0) {
        const list = rejected.map((r) => `${r.file}: ${r.reason}`).join(', ');
        msg += ` / ${i18n.t('settings.themes_rescan_rejected', { count: rejected.length, list })}`;
      }
      resultEl.textContent = msg;
      resultEl.style.color = rejected.length > 0 ? '#f87171' : 'var(--app-text-muted)';
    }
  } catch (e) {
    console.error('[Settings] 커스텀 테마 재스캔 실패:', e);
    if (resultEl) {
      resultEl.textContent = i18n.t('settings.themes_rescan_failed', { error: failureText(e) });
      resultEl.style.color = '#f87171';
    }
  }
}

export function toggleDashboardInsightsSetting(enabled) {
  const isShow = !!enabled;
  document.documentElement.dataset.showDashboardInsights = isShow ? '1' : '0';

  const container = document.querySelector('.dashboard-insights-container');
  const slot = document.querySelector('[data-widget-id="core.reading_insights"]');
  if (container) container.style.display = isShow ? 'block' : 'none';
  if (slot) slot.style.display = isShow ? '' : 'none';
  window.refreshHomeWidgetDividers?.();
}

if (typeof window !== 'undefined') {
  window.changeDashboardTheme = changeDashboardTheme;
  window.toggleDashboardInsightsSetting = toggleDashboardInsightsSetting;
}
