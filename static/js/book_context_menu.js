// book_context_menu.js – 도서 우클릭 단독 스캔 컨텍스트 메뉴 제어 모듈
import { state } from './state.js';
import { canListen, openListen } from './tts_launcher.js';
import { saveSeriesCoverRatio } from './series_cover_ratio.js';
import * as api from './api.js';
import { openBookDetail } from './modal.js';
import { loadBooksList, loadReadingHistory } from './book_list.js';
import { loadDashboardData } from './dashboard.js';
import { enableMenuKeyboard, hideFloatingMenu, isFloatingMenuOpen, keyboardMenuAnchor, positionMenuAtPoint, positionMenuBesideElement } from './context_menu_manager.js';
import { clearBookSelection, getSelectedBookTargets, isBookCardSelected } from './book_selection.js';
import { refreshSystemStatus } from './scan_activity_status.js';
import { shouldOfferMarkAsRead } from './book_context_read_state.js';
import { resolveSeriesDeleteTargets } from './series_delete_targets.js';
import { errorReference, stripErrorReference } from './app_state.js';

// 번역 사전에 키가 없거나 아직 안 불러왔으면 한국어 기본 문구에 변수를 채워 쓴다.
function tr(key, vars = {}, fallback = '') {
  const value = window.i18n?.t?.(key, vars, fallback);
  if (value && value !== key) return value;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match));
}

let currentTargetBook = null;
// 메뉴를 연 요소(카드, 플러그인 상세의 표지). 대화상자를 닫은 뒤 포커스를 돌려줄 곳을 찾는 데 쓴다.
let menuTriggerEl = null;
let lastContextMenuTarget = null;
let pendingTouchTrigger = null;
// 플러그인 상세 화면은 contextmenu 처리기에서 showBookContextMenu만 부른다. 그 이벤트의 대상을 여기서 기억한다.
document.addEventListener('contextmenu', (event) => {
  lastContextMenuTarget = { el: event.composedPath?.()[0] || event.target, at: Date.now() };
}, true);
let contextMenuSuppressUntil = 0;
let dismissPointerGuardUntil = 0;
let longPressTimer = null;
let touchStartX = 0;
let touchStartY = 0;
const touchMoveThreshold = 10;
let contextMenuLoadSeq = 0;
let menuOpenedByTouchUntil = 0;
let menuOpeningTouch = null;
let activeBookMenuTouch = null;
// Plugin detail cards can open the menu via native contextmenu in a ShadowRoot,
// without calling the core long-press helper. Track that gesture at document level.
document.addEventListener('touchstart', event => {
  activeBookMenuTouch = event.touches.length === 1
    ? { identifier: event.touches[0].identifier } : null;
}, { capture: true, passive: true });
let lastEventX = 0;
let lastEventY = 0;
// 키보드(메뉴 키, Shift+F10)로 열었을 때 메뉴를 옆에 붙일 카드. 포인터로 열면 null이다.
let menuAnchorEl = null;
let cachedSearchPlugins = null;
let suppressBookCardClickUntil = 0;
const pluginContextMenuCache = new Map();
const pluginContextMenuCacheTtlMs = 30_000;
const pluginContextMenuCacheMaxEntries = 96;
const pluginMenuPrefetchTimers = new WeakMap();

function isIOSDevice() {
  const ua = navigator.userAgent || '';
  const platform = navigator.platform || '';
  const maxTouchPoints = navigator.maxTouchPoints || 0;
  // iPadOS desktop UA 대응: MacIntel + touch
  return /iphone|ipad|ipod/i.test(ua) || (platform === 'MacIntel' && maxTouchPoints > 1);
}

const isIOS = isIOSDevice();

function canRunLazyScanFromCurrentBookMenu() {
  const user = state.currentUser || window.currentUser || {};
  const dbType = String(state.currentLibraryType || '').toLowerCase();
  return String(user.role || '').trim().toLowerCase() === 'admin'
    && ['general', 'adult', 'audiobook'].includes(dbType);
}

function canRunForceBookScan() {
  const user = state.currentUser || window.currentUser || {};
  const dbType = String(state.currentLibraryType || '').toLowerCase();
  return String(user.role || '').trim().toLowerCase() === 'admin'
    && ['general', 'adult'].includes(dbType);
}

function canDeleteSeriesData() {
  const user = state.currentUser || window.currentUser || {};
  const dbType = String(state.currentLibraryType || '').toLowerCase();
  return String(user.role || '').trim().toLowerCase() === 'admin'
    && ['general', 'adult'].includes(dbType);
}

function getLazyScanSeriesTarget(book) {
  if (!book || book.isVolumeDetail || book.markUnreadScope !== 'series') return null;
  const libraryId = Number(book.libraryId);
  const seriesName = String(book.seriesName || '').trim();
  if (!Number.isInteger(libraryId) || libraryId <= 0 || !seriesName) return null;
  return { libraryId, seriesName };
}

function getImmediateScanSeriesTarget(book) {
  if (!book) return null;
  const libraryId = Number(book.libraryId);
  const seriesName = String(book.seriesName || '').trim();
  if (!Number.isInteger(libraryId) || libraryId <= 0 || !seriesName) return null;
  return { libraryId, seriesName };
}

// 한 대상의 "즉시 스캔"은 그 대상을 스캔한 뒤 시리즈의 누락 표지 보완(Lazy-Scanner)을 이어서 요청한다.
function getScanFollowUpTarget(book) {
  const selectedBooks = Array.isArray(book?.selectedBooks) ? book.selectedBooks : [];
  return selectedBooks.length <= 1 && canRunLazyScanFromCurrentBookMenu()
    ? getImmediateScanSeriesTarget(book)
    : null;
}

// EPUB 원본 갱신은 EPUB 파일만 읽는다(services/embedded_metadata_refresh.py). 대상에 EPUB이 있을 때만 메뉴에 둔다.
// - 권 하나(상세 화면의 권, 권 단위 카드): 그 권의 형식으로 정한다.
// - 시리즈 카드: 서버가 시리즈 전체 권으로 넓힌다. 화면이 아는 것은 대표 권의 형식과 권 수뿐이라,
//   대표 권이 EPUB이거나 한 권짜리면 정확히 알 수 있다. 여러 권 중 대표 권이 EPUB이 아니면 다른 권에 EPUB이
//   있는지 알 수 없으므로 전처럼 보인다. 호출하는 쪽이 epubCount(EPUB 권 수)나 fileFormats(권 형식 목록)를
//   주면 그것으로 정한다.
// - 형식을 모르는 카드는 전처럼 보인다.
export function hasEpubTarget(target) {
  if (!target) return false;
  const format = String(target.fileFormat || '').toLowerCase();
  if (getBookScanScope(target) !== 'series') return !format || format === 'epub';
  const epubCount = Number.parseInt(String(target.epubCount ?? ''), 10);
  if (Number.isInteger(epubCount) && epubCount >= 0) return epubCount > 0;
  const formats = Array.isArray(target.fileFormats)
    ? target.fileFormats.map(value => String(value || '').toLowerCase()).filter(Boolean)
    : [];
  if (formats.length) return formats.includes('epub');
  if (!format || format === 'epub') return true;
  const volumeCount = Number(target.volumeCount);
  return !(Number.isInteger(volumeCount) && volumeCount === 1);
}

function setItemLabel(item, key, vars, fallback) {
  const label = item?.querySelector(':scope > span');
  if (!label) return;
  // 숫자를 넣은 문구는 언어를 바꿀 때 i18n.translateDOM이 변수 없는 원문으로 덮지 않도록 키를 떼어 둔다.
  if (vars && Object.keys(vars).length) label.removeAttribute('data-i18n');
  else label.dataset.i18n = key;
  label.textContent = tr(key, vars || {}, fallback);
}

// 항목 아래 작은 설명 줄. 이름에는 들어가지 않고 aria-describedby로 읽힌다.
function setItemDescription(item, text) {
  if (!item) return;
  let description = item.querySelector(':scope > .context-menu-item-desc');
  if (!text) {
    description?.remove();
    item.removeAttribute('aria-describedby');
    return;
  }
  if (!description) {
    description = document.createElement('small');
    description.className = 'context-menu-item-desc';
    description.id = `${item.id}-desc`;
    description.setAttribute('aria-hidden', 'true');
    item.append(description);
  }
  description.textContent = text;
  item.setAttribute('aria-describedby', description.id);
}

// 대화상자를 닫은 뒤 돌아갈 요소: 키보드로 열었으면 지금 포커스(메뉴가 카드로 돌려놓았다), 아니면 메뉴를 연 카드.
function resolveReturnFocus() {
  const active = document.activeElement;
  const menu = document.getElementById('book-context-menu');
  if (active && active !== document.body && !menu?.contains(active)) return active;
  return menuTriggerEl?.isConnected
    ? menuTriggerEl.closest('.book-card, .vol-grid-card, .volume-card, button, a[href], [tabindex]:not([tabindex="-1"])')
    : null;
}

// 스캔 범위: 시리즈 카드(대표 권 ID만 넘어옴)일 때만 'series'로 서버가 모든 권으로 확장한다.
// 상세 화면의 개별 권 메뉴는 seriesName이 채워져 있어도 그 권 하나만 대상이다.
function getBookScanScope(book) {
  const selectedBooks = Array.isArray(book?.selectedBooks) ? book.selectedBooks : [];
  if (selectedBooks.length > 1) {
    return selectedBooks.every(item => item.markUnreadScope === 'series') ? 'series' : 'book';
  }
  return !book?.isVolumeDetail && book?.markUnreadScope === 'series' ? 'series' : 'book';
}

export function invalidateMetadataPluginsCache() {
  cachedSearchPlugins = null;
  pluginContextMenuCache.clear();
  // metadata_search.js 등 외부 모듈 캐시 무효화가 필요한 경우 트리거
  if (typeof window.invalidateSearchModalPluginsCache === 'function') {
    window.invalidateSearchModalPluginsCache();
  }
}
window.invalidateMetadataPluginsCache = invalidateMetadataPluginsCache;

function getPluginAccentColor(pluginId) {
  const text = String(pluginId || 'plugin');
  let hash = 0;
  for (let i = 0; i < text.length; i += 1) {
    hash = ((hash << 5) - hash) + text.charCodeAt(i);
    hash |= 0;
  }
  const hue = Math.abs(hash) % 360;
  return `hsl(${hue} 72% 60%)`;
}

function buildCurrentContextPayload() {
  if (!currentTargetBook) return {};
  return {
    book_id: currentTargetBook.id,
    book_title: currentTargetBook.title,
    is_volume_detail: !!currentTargetBook.isVolumeDetail,
    library_id: state.currentLibraryId,
  };
}

function contextMenuPayloadForBook(book) {
  return {
    book_id: book.id,
    book_title: book.title,
    is_volume_detail: !!book.isVolumeDetail,
    library_id: state.currentLibraryId,
  };
}

function pluginContextMenuCacheKey(type, payload) {
  return JSON.stringify([String(type || ''), payload]);
}

function fetchPluginContextMenuItems(type, payload) {
  const key = pluginContextMenuCacheKey(type, payload);
  const now = Date.now();
  let entry = pluginContextMenuCache.get(key);
  if (entry?.items && entry.expiresAt > now) {
    pluginContextMenuCache.delete(key);
    pluginContextMenuCache.set(key, entry);
    return Promise.resolve({ success: true, items: entry.items });
  }
  if (entry?.promise) return entry.promise;

  entry = { items: null, expiresAt: 0, promise: null };
  entry.promise = api.fetchBookContextMenuPluginItems(type, payload).then(result => {
    if (!result?.success) throw new Error(result?.error || '플러그인 메뉴를 불러오지 못했습니다.');
    entry.items = Array.isArray(result.items) ? result.items : [];
    entry.expiresAt = Date.now() + pluginContextMenuCacheTtlMs;
    entry.promise = null;
    pluginContextMenuCache.delete(key);
    pluginContextMenuCache.set(key, entry);
    while (pluginContextMenuCache.size > pluginContextMenuCacheMaxEntries) {
      pluginContextMenuCache.delete(pluginContextMenuCache.keys().next().value);
    }
    return { success: true, items: entry.items };
  }).catch(error => {
    pluginContextMenuCache.delete(key);
    throw error;
  });
  pluginContextMenuCache.set(key, entry);
  return entry.promise;
}

function clearPluginContextMenuItems() {
  const bookMenu = document.getElementById('book-context-menu');
  const listEl = bookMenu ? bookMenu.querySelector('.context-menu-list') : null;
  if (!listEl) return;
  listEl.querySelectorAll('.plugin-context-menu-item, .plugin-context-menu-group-title, .plugin-context-menu-separator').forEach((el) => el.remove());
}

// 플러그인 메뉴 항목의 아이콘과 이름. 서버가 준 값은 HTML로 해석하지 않는다.
function pluginItemIcon(iconClass) {
  const icon = document.createElement('i');
  icon.className = `${iconClass} plugin-context-menu-icon`;
  icon.setAttribute('aria-hidden', 'true');
  return icon;
}

function pluginItemLabel(label) {
  const text = document.createElement('span');
  text.className = 'plugin-context-menu-label';
  text.textContent = label;
  return text;
}

function renderPluginContextMenuItems(items) {
  const bookMenu = document.getElementById('book-context-menu');
  const listEl = bookMenu ? bookMenu.querySelector('.context-menu-list') : null;
  if (!listEl) return;

  clearPluginContextMenuItems();

  if (!Array.isArray(items) || items.length === 0) return;

  const closeItem = listEl.querySelector('.context-menu-close-item');
  const groups = new Map();
  items.forEach((item) => {
    const pluginId = String(item.plugin_id || '').trim();
    if (!pluginId) return;
    const pluginName = String(item.plugin_name || pluginId).trim();
    if (!groups.has(pluginId)) {
      groups.set(pluginId, { pluginId, pluginName, items: [] });
    }
    groups.get(pluginId).items.push(item);
  });

  const groupList = Array.from(groups.values());
  groupList.forEach((group, groupIdx) => {
    const accentColor = getPluginAccentColor(group.pluginId);

    if (groupIdx > 0) {
      const sep = document.createElement('li');
      sep.className = 'plugin-context-menu-separator';
      if (closeItem) listEl.insertBefore(sep, closeItem);
      else listEl.appendChild(sep);
    }

    const titleEl = document.createElement('li');
    titleEl.className = 'plugin-context-menu-group-title';
    titleEl.style.setProperty('--plugin-accent', accentColor);
    titleEl.textContent = group.pluginName;
    if (closeItem) listEl.insertBefore(titleEl, closeItem);
    else listEl.appendChild(titleEl);

    group.items.forEach((item) => {
      const pluginId = String(item.plugin_id || '').trim();
      const actionId = String(item.id || '').trim();
      const label = String(item.label || '').trim();
      const iconClass = String(item.icon || 'fa-solid fa-puzzle-piece').trim();
      if (!pluginId || !actionId || !label) return;

      const li = document.createElement('li');
      li.className = 'context-menu-item plugin-context-menu-item';
      li.dataset.pluginId = pluginId;
      li.dataset.actionId = actionId;
      li.style.setProperty('--plugin-accent', accentColor);
      // 플러그인이 정한 이름에는 도서 제목처럼 꺾쇠·&가 든 글이 올 수 있다. 글자로만 넣는다.
      li.append(pluginItemIcon(iconClass), ' ', pluginItemLabel(label));
      li.addEventListener('click', () => {
        triggerBookContextPluginAction(pluginId, actionId);
      });

      if (closeItem) {
        listEl.insertBefore(li, closeItem);
      } else {
        listEl.appendChild(li);
      }
    });
  });

  // 플러그인 항목 렌더링 후 동적으로 확장된 메뉴 높이를 기반으로 위치 재보정
  adjustMenuPosition(lastEventX, lastEventY);
}

function adjustMenuPosition(x, y) {
  const bookMenu = document.getElementById('book-context-menu');
  if (!bookMenu || bookMenu.style.display === 'none') return;
  placeBookMenu(bookMenu, x, y);
}

// 키보드로 열었으면 카드 옆에, 포인터로 열었으면 누른 자리에 둔다.
function placeBookMenu(bookMenu, x, y) {
  if (menuAnchorEl?.isConnected && positionMenuBesideElement(bookMenu, menuAnchorEl, { zIndex: 20060 })) return;
  positionMenuAtPoint(bookMenu, x, y, { zIndex: 20060 });
}

async function loadPluginContextMenuItems() {
  if (!currentTargetBook || !currentTargetBook.id || currentTargetBook.selectedBooks?.length > 1) {
    clearPluginContextMenuItems();
    return;
  }

  const seq = ++contextMenuLoadSeq;
  try {
    const payload = buildCurrentContextPayload();
    const res = await fetchPluginContextMenuItems(state.currentLibraryType, payload);
    if (seq !== contextMenuLoadSeq) return;

    if (res && res.success) {
      renderPluginContextMenuItems(res.items || []);
      return;
    }

    clearPluginContextMenuItems();
  } catch (err) {
    console.error('컨텍스트 메뉴 플러그인 항목 조회 실패:', err);
    if (seq === contextMenuLoadSeq) {
      clearPluginContextMenuItems();
    }
  }
}

function clearLongPressTimer() {
  if (longPressTimer) {
    clearTimeout(longPressTimer);
    longPressTimer = null;
  }
}

function isBookContextMenuOpen() {
  return isFloatingMenuOpen('book-context-menu');
}

function hideBookContextMenu({ suppressMs = 0, clearTarget = true } = {}) {
  hideFloatingMenu('book-context-menu');
  if (clearTarget) currentTargetBook = null;
  menuOpenedByTouchUntil = 0;
  contextMenuLoadSeq += 1;
  clearPluginContextMenuItems();
  clearLongPressTimer();
  if (suppressMs > 0) {
    contextMenuSuppressUntil = Date.now() + suppressMs;
    dismissPointerGuardUntil = Date.now() + suppressMs;
  }
}

// iOS Safari: 메뉴가 보이는 동안 마지막으로 표시된 시각을 기록
let menuLastShownAt = 0;

function closeBookContextMenu() {
  hideBookContextMenu({ suppressMs: 0, clearTarget: true });
}

export function showBookContextMenu(x, y, bookId, bookTitle, isVolumeDetail = false, context = {}, anchorEl = null) {
  const bookMenu = document.getElementById('book-context-menu');
  if (!bookMenu) return;

  if (Date.now() < contextMenuSuppressUntil) return;
  menuAnchorEl = anchorEl;
  // 메뉴를 연 요소: 키보드는 기준 카드, 카드 우클릭은 그 카드, 길게 누르기는 누른 카드, 플러그인 상세는 방금 우클릭한 요소.
  const recentContextTarget = lastContextMenuTarget && Date.now() - lastContextMenuTarget.at < 200 ? lastContextMenuTarget.el : null;
  menuTriggerEl = anchorEl || context.triggerEl || pendingTouchTrigger || recentContextTarget || null;
  const openedByTouch = !anchorEl && (!!pendingTouchTrigger || !!activeBookMenuTouch);
  pendingTouchTrigger = null;
  menuLastShownAt = Date.now();
  if (activeBookMenuTouch) {
    menuOpeningTouch = { ...activeBookMenuTouch };
    menuOpenedByTouchUntil = Date.now() + 900;
  }
  
  lastEventX = x;
  lastEventY = y;
  const selectedBooks = Array.isArray(context.selectedBooks) ? context.selectedBooks : [];
  const isMultiSelection = selectedBooks.length > 1;
  const seriesName = String(context.seriesName || (isVolumeDetail ? state.detailSeriesName : '') || '').trim();
  const libraryId = context.libraryId ?? (isVolumeDetail ? state.detailLibraryId : null);
  // 카드가 아는 권 수(시리즈 카드의 data-book-count)와 EPUB 권 수. 넘겨받지 않았으면 메뉴를 연 카드에서 읽는다.
  const triggerCard = menuTriggerEl?.closest?.('.book-card') || null;
  const volumeCount = Number.parseInt(String(context.volumeCount ?? triggerCard?.dataset.bookCount ?? ''), 10) || null;
  const epubCount = context.epubCount ?? triggerCard?.dataset.epubCount;
  currentTargetBook = { id: bookId, title: bookTitle, isVolumeDetail, ...context, selectedBooks, seriesName, libraryId, volumeCount, epubCount };
  delete currentTargetBook.triggerEl;
  bookMenu.querySelectorAll('[data-series-ratio]').forEach(item => item.remove());
  if (!isMultiSelection && !isVolumeDetail && bookId && libraryId) {
    for (const [ratio, key, fallback] of [
      ['16:9', 'context_menu.cover_ratio_wide', '표지 비율 · 와이드 (이 시리즈만)'],
      ['inherit', 'context_menu.cover_ratio_inherit', '표지 비율 · 서재 설정 따르기'],
    ]) {
      const option = document.createElement('div');
      option.className = 'context-menu-item';
      option.dataset.seriesRatio = ratio;
      const icon = document.createElement('i');
      icon.className = ratio === '16:9' ? 'fa-solid fa-image' : 'fa-solid fa-rotate-left';
      icon.setAttribute('aria-hidden', 'true');
      const text = document.createElement('span');
      text.dataset.i18n = key;
      text.textContent = tr(key, {}, fallback);
      option.append(icon, text);
      option.addEventListener('click', async event => {
        event.stopPropagation();
        const type = state.currentLibraryType;
        hideFloatingMenu(bookMenu);
        try { await saveSeriesCoverRatio(type, bookId, ratio); }
        catch (error) { alert(error.message); }
      });
      bookMenu.append(option);
    }
  }

  const menuTitle = bookMenu.querySelector('.context-menu-title');
  if (menuTitle) {
    if (isMultiSelection) {
      menuTitle.removeAttribute('data-i18n');
      menuTitle.textContent = tr('context_menu.book_menu_title_selected', { count: selectedBooks.length }, '도서 메뉴 ({count}개 선택)');
    } else {
      menuTitle.dataset.i18n = 'context_menu.book_menu_title';
      menuTitle.textContent = tr('context_menu.book_menu_title', {}, '도서 메뉴');
    }
  }
  bookMenu.querySelector('.context-menu-close-btn')?.setAttribute('aria-label', tr('common.close', {}, '닫기'));

  // 스캔·보완·원본 갱신은 관리자 전용 API다(일반·성인 도서). 그 밖의 사용자나 서재에서는 항상 실패하므로 감춘다.
  const canForceScan = canRunForceBookScan() && Number(currentTargetBook.id) > 0;
  const scanScope = getBookScanScope(currentTargetBook);
  // 다중 선택에 시리즈 카드가 섞여 권 단위로 보내면, 시리즈 카드는 대표 권 하나만 처리된다.
  const representativeOnly = isMultiSelection && selectedBooks.some(book => book.markUnreadScope === 'series')
    ? tr('context_menu.representative_only_desc', {}, '시리즈 카드는 대표 권 1권만 처리합니다')
    : '';

  const scanItem = document.getElementById('ctx-scan-book');
  if (scanItem) {
    scanItem.style.display = canForceScan ? '' : 'none';
    if (isMultiSelection) {
      setItemLabel(scanItem, scanScope === 'series' ? 'context_menu.scan_selected_series_now' : 'context_menu.scan_selected_now',
        { count: selectedBooks.length },
        scanScope === 'series' ? '선택한 {count}개 시리즈 전체 즉시 스캔' : '선택한 {count}개 즉시 스캔 (표지/메타)');
    } else if (scanScope === 'series') {
      setItemLabel(scanItem, 'context_menu.scan_series_now', {}, '이 시리즈 전체 즉시 스캔 (표지/메타)');
    } else {
      setItemLabel(scanItem, 'context_menu.scan_book_now', {}, '이 권 즉시 스캔 (표지/메타)');
    }
    const parts = [];
    if (!isMultiSelection && scanScope === 'series' && volumeCount) {
      parts.push(tr('context_menu.scan_volume_count', { count: volumeCount }, '대상 {count}권'));
    }
    if (getScanFollowUpTarget(currentTargetBook)) {
      parts.push(tr('context_menu.scan_followup_desc', {}, '이어서 시리즈의 누락 표지를 보완합니다'));
    }
    if (scanScope === 'book' && representativeOnly) parts.push(representativeOnly);
    setItemDescription(scanItem, parts.join(' · '));
  }

  const embeddedRefresh = document.getElementById('ctx-refresh-embedded');
  if (embeddedRefresh) {
    embeddedRefresh.style.display = canForceScan && !isMultiSelection && hasEpubTarget(currentTargetBook) ? '' : 'none';
    setItemLabel(embeddedRefresh, 'context_menu.refresh_embedded', {}, 'EPUB 원본 메타데이터 갱신');
    setItemDescription(embeddedRefresh, scanScope === 'series'
      ? tr('context_menu.refresh_embedded_series_desc', {}, '시리즈의 EPUB 권이 대상입니다 · 적용 전에 미리 봅니다')
      : '');
  }

  const forceSeriesItem = document.getElementById('ctx-force-scan-series');
  if (forceSeriesItem) {
    const showSeriesScan = canForceScan && !isMultiSelection && !!seriesName;
    forceSeriesItem.style.display = showSeriesScan ? '' : 'none';
    setItemLabel(forceSeriesItem, 'context_menu.force_scan_series', {}, '시리즈 폴더 강제 스캔 (신규 권 포함)');
    setItemDescription(forceSeriesItem, tr('context_menu.force_scan_series_desc', {}, '폴더의 새 파일을 등록하고 모든 권을 다시 처리합니다'));
  }

  const forceBookItem = document.getElementById('ctx-force-scan-selected');
  if (forceBookItem) {
    // 단일 권은 즉시 스캔과 동작이 겹치므로, 강제 재스캔은 다중 선택에서만 노출한다.
    const showBookScan = canForceScan && isMultiSelection;
    forceBookItem.style.display = showBookScan ? '' : 'none';
    setItemLabel(forceBookItem, 'context_menu.force_scan_selected', { count: selectedBooks.length }, '선택한 {count}개 강제 재스캔');
    setItemDescription(forceBookItem, representativeOnly);
  }

  const lazyScanItem = document.getElementById('ctx-lazy-scan-book');
  if (lazyScanItem) {
    lazyScanItem.style.display = canRunLazyScanFromCurrentBookMenu() ? '' : 'none';
    const seriesTarget = !isMultiSelection ? getLazyScanSeriesTarget(currentTargetBook) : null;
    if (seriesTarget) setItemLabel(lazyScanItem, 'context_menu.lazy_scan_series', {}, '누락 표지 보완 (시리즈 전체)');
    else if (isMultiSelection) setItemLabel(lazyScanItem, 'context_menu.lazy_scan_selected', { count: selectedBooks.length }, '누락 표지 보완 (선택한 {count}개)');
    else setItemLabel(lazyScanItem, 'context_menu.lazy_scan_book', {}, '누락 표지 보완 (이 권)');
    setItemDescription(lazyScanItem, [
      tr('context_menu.lazy_scan_desc', {}, '백그라운드 보완 스캔 · 표지가 없거나 깨진 권만'),
      representativeOnly,
    ].filter(Boolean).join(' · '));
  }

  // "페이지 넘김으로 보기(실험적)"는 이미지 기반 만화(zip/cbz)에서만 의미가 있음
  const pageTurnItem = document.getElementById('ctx-page-turn-book');
  const diagnoseItem = document.getElementById('ctx-diagnose-book');
  if (diagnoseItem) diagnoseItem.style.display = (!isMultiSelection
    && (state.currentUser || window.currentUser)?.role === 'admin'
    && ['general', 'adult'].includes(state.currentLibraryType)
    && (currentTargetBook.isVolumeDetail || (Number(currentTargetBook.bookCount) || 1) <= 1)) ? '' : 'none';
  if (pageTurnItem) {
    const fmt = String(context.fileFormat || '').toLowerCase();
    pageTurnItem.style.display = (!isMultiSelection && (fmt === 'zip' || fmt === 'cbz')) ? '' : 'none';
  }

  const ttsItem = document.getElementById('ctx-tts-book');
  if (ttsItem) {
    const fmt = String(context.fileFormat || '').toLowerCase();
    const dbType = String(state.currentLibraryType || '').toLowerCase();
    ttsItem.style.display = (!isMultiSelection && ['general', 'adult'].includes(dbType) && canListen(fmt)) ? '' : 'none';
  }

  const addSeriesItem = document.getElementById('ctx-add-series-to-collection');
  if (addSeriesItem) {
    const allSelectedHaveSeries = isMultiSelection && selectedBooks.every(book => String(book.seriesName || '').trim());
    addSeriesItem.style.display = (isMultiSelection ? allSelectedHaveSeries : !!seriesName) ? '' : 'none';
  }

  const deleteSeriesItem = document.getElementById('ctx-delete-series-data');
  if (deleteSeriesItem) {
    const deleteTargets = resolveSeriesDeleteTargets(currentTargetBook);
    deleteSeriesItem.style.display = (
      canDeleteSeriesData()
      && deleteTargets.length > 0
    ) ? '' : 'none';
    const label = deleteSeriesItem.querySelector('span');
    if (label) {
      if (isMultiSelection) setItemLabel(deleteSeriesItem, 'context_menu.delete_selected_series_data', { count: deleteTargets.length }, '선택한 {count}개 시리즈 데이터 삭제 (파일 유지)');
      else setItemLabel(deleteSeriesItem, 'context_menu.delete_series_data', {}, '시리즈 데이터 삭제 (파일 유지)');
    }
  }

  // "커버 정렬"은 개별 권(볼륨) 카드에서만 의미가 있음 (시리즈 카드는 어느 권을 정렬할지 모호함)
  const coverAlignItem = document.getElementById('ctx-cover-align-book');
  if (coverAlignItem) {
    coverAlignItem.style.display = (!isMultiSelection && isVolumeDetail) ? '' : 'none';
  }

  const readToggleItem = document.getElementById('ctx-unread-book');
  const readToggleLabel = readToggleItem?.querySelector('span');
  const readToggleIcon = readToggleItem?.querySelector('i');
  if (readToggleItem && readToggleLabel) {
    // 다중 선택이거나 영상 강좌(완독 처리 인프라 없음)일 때는 기존처럼 항상 "읽지 않음" 액션만 노출.
    // 그 외 단일 대상은 현재 읽음 진행 여부(card.dataset.hasProgress)를 보고 "읽음/읽지 않음"을 토글.
    const isVideoLibrary = state.currentLibraryType === 'video';
    const showMarkAsRead = shouldOfferMarkAsRead({
      hasProgress: context.hasProgress,
      isMultiSelection,
      isVideoLibrary,
    });

    if (showMarkAsRead) {
      readToggleItem.setAttribute('data-action', 'mark-read');
      if (readToggleIcon) {
        readToggleIcon.className = 'fa-solid fa-eye';
        readToggleIcon.style.color = '#22c55e';
      }
      readToggleLabel.textContent = context.markUnreadScope === 'series'
        ? (window.i18n?.t('context_menu.mark_series_as_read') || '이 시리즈 전체를 읽은 상태로 변경 (완독)')
        : (window.i18n?.t('context_menu.mark_as_read') || '읽은 상태로 변경 (완독)');
    } else {
      readToggleItem.setAttribute('data-action', 'mark-unread');
      if (readToggleIcon) {
        readToggleIcon.className = 'fa-solid fa-eye-slash';
        readToggleIcon.style.color = '#ef4444';
      }
      readToggleLabel.textContent = isMultiSelection
        ? tr('context_menu.mark_selected_as_unread', { count: selectedBooks.length }, '선택한 {count}개 작품을 읽지 않은 상태로 변경 (0%)')
        : context.markUnreadScope === 'series'
        ? (window.i18n?.t('context_menu.mark_series_as_unread') || '이 시리즈 전체를 읽지 않은 상태로 변경 (0%)')
        : (window.i18n?.t('context_menu.mark_as_unread') || '읽지 않은 상태로 변경 (0%)');
    }
  }
  
  const multiRead=document.getElementById('ctx-read-selected-books');
  if(multiRead){multiRead.style.display=isMultiSelection&&state.currentLibraryType!=='video'?'':'none';setItemLabel(multiRead,'context_menu.mark_selected_as_read',{count:selectedBooks.length},'선택한 {count}개 작품 읽음 처리 (완독)');}
  // 메타정보 검색 메뉴의 플러그인 활성 상태 동적 검사
  const metaSearchEl = document.getElementById('ctx-search-meta-book');
  if (metaSearchEl) {
    if (cachedSearchPlugins === null) {
      // 1. 아직 로드되지 않은 경우 비동기 로드 시도
      api.fetchMetadataPlugins().then(data => {
        if (data.success && Array.isArray(data.plugins)) {
          cachedSearchPlugins = data.plugins;
          const hasActive = cachedSearchPlugins.some(p => p.enabled);
          // Keep the stylesheet's grid layout when showing the item. Setting `block` here
          // overrides `.context-menu-item { display: grid; }` and shifts this row's label.
          metaSearchEl.style.display = hasActive ? '' : 'none';
          // 메뉴의 높이가 변경될 수 있으므로 재조정 호출
          adjustMenuPosition(lastEventX, lastEventY);
        }
      }).catch(err => {
        console.error('[BookContextMenu] Failed to check search plugins:', err);
      });
    } else {
      // 2. 캐시된 목록 기준 판단
      const hasActive = cachedSearchPlugins.some(p => p.enabled);
      metaSearchEl.style.display = hasActive ? '' : 'none';
    }
  }

  // 임시 표시하여 실제 메뉴 크기 측정
  placeBookMenu(bookMenu, x, y);
  // 길게 눌러 열면 브라우저가 누른 카드에 포커스를 주지 않는다(BODY나 전에 누른 카드에 남는다).
  // 누른 카드에 포커스를 두어 메뉴와 대화상자를 닫은 뒤 그 카드로 돌아오게 한다.
  if (openedByTouch) {
    const pressed = menuTriggerEl?.closest?.('.book-card, .vol-grid-card, .volume-card, button, a[href], [tabindex]:not([tabindex="-1"])');
    if (pressed && pressed !== document.activeElement) pressed.focus({ preventScroll: true });
  }
  
  loadPluginContextMenuItems();
}

// 응답을 기다리는 동안 미리 열어 둔 창에 보이는 안내. 언어 팩 문구를 글자로 넣는다.
function writePendingPopup(popup) {
  const escape = value => String(value).replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
  const lang = escape(document.documentElement.lang || 'ko');
  const title = escape(tr('context_menu.plugin_popup_title', {}, '작업 처리 중...'));
  const body = escape(tr('context_menu.plugin_popup_body', {}, '플러그인 작업을 처리하는 중입니다.'));
  popup.document.write(`<!doctype html><html lang="${lang}"><meta charset="utf-8"><title>${title}</title><p>${body}</p>`);
}

export async function triggerBookContextPluginAction(pluginId, actionId) {
  if (!pluginId || !actionId) return;
  if (!currentTargetBook || !currentTargetBook.id) return;

  let pendingPopup = null;
  try {
    // 팝업 차단을 피하려면 비동기 응답을 기다리기 전, 사용자 클릭 시점에 미리 창을 열어둬야
    // 한다(open_url이 있는 플러그인 액션 전용 placeholder — 없는 액션이면 아래에서 바로 닫음).
    pendingPopup = window.open('', '_blank');
    if (pendingPopup) {
      writePendingPopup(pendingPopup);
      pendingPopup.document.close();
    }

    const payload = buildCurrentContextPayload();
    console.log('[BookContextMenu] run plugin action', {
      pluginId,
      actionId,
      payload,
    });
    const res = await api.runBookContextMenuPluginAction(
      state.currentLibraryType,
      pluginId,
      actionId,
      payload
    );

    console.log('[BookContextMenu] action response', res);

    const vm = await import('./view_manager.js');
    if (!res || !res.success) {
      if (pendingPopup) {
        pendingPopup.close();
      }
      showActionFailure(vm, res, PLUGIN_FAILURE);
      return;
    }

    if (res.open_category) {
      // 외부 새 탭이 아니라 앱 내부의 카테고리 플러그인 풀페이지로 바로 이동하는 경우
      // (예: 'plugin_<plugin_id>'). 미리 열어둔 placeholder 팝업은 필요 없으므로 닫는다.
      if (pendingPopup) {
        pendingPopup.close();
      }
      selectCategory(res.open_category);
    } else if (res.open_url) {
      if (pendingPopup) {
        pendingPopup.location.href = res.open_url;
      } else {
        window.open(res.open_url, '_blank');
      }
    } else if (pendingPopup) {
      // 액션이 성공했지만 이동할 URL이 없는 경우(YAML 저장 등) 미리 열어둔
      // 플레이스홀더 팝업을 그대로 두면 about:blank(정확히는 "검색 중..." 문구)로 남는다.
      pendingPopup.close();
    }

    if (res.message) {
      vm.showToast(res.message, 'success');
    }
  } catch (err) {
    if (pendingPopup) {
      pendingPopup.close();
    }
    console.error('플러그인 컨텍스트 메뉴 액션 실행 실패:', err);
    if (err?.name === 'AbortError') return;
    const vm = await import('./view_manager.js');
    showActionFailure(vm, err?.error_code ? err : null, PLUGIN_FAILURE);
  }
}

export function triggerPageTurnAction() {
  if (!currentTargetBook || !currentTargetBook.id) return;
  const url = '/experimental/page-turn?book_id=' + encodeURIComponent(currentTargetBook.id) +
    '&db_type=' + encodeURIComponent(state.currentLibraryType || 'general') + '&format=comic';
  window.open(url, '_blank');
  closeBookContextMenu();
}
window.triggerPageTurnAction = triggerPageTurnAction;

export function triggerTtsAction() {
  if (!currentTargetBook?.id || !['general', 'adult'].includes(String(state.currentLibraryType || '').toLowerCase())) return;
  openListen(currentTargetBook.id, state.currentLibraryType);
  closeBookContextMenu();
}
window.triggerTtsAction = triggerTtsAction;

// 연결 실패·시간 초과·읽을 수 없는 응답. api.js가 예외 대신 이런 실패 객체를 돌려줄 수도 있다.
const CONNECTION_FAILURES = new Set(['network_error', 'timeout', 'invalid_response']);

// 같은 스캔이 이미 대기 중이거나 실행 중(409, already_queued)이면 실패가 아니라 안내다(api/routes/scan_routes.py).
function isAlreadyQueued(result) {
  return result?.already_queued === true || result?.error_code === 'scan_already_queued';
}

// 서버 안내(끝의 " [문의 번호]"를 뗀 것)를 붙인 실패 안내와 문의 번호. 안내가 없거나 연결 문제면 연결 안내를 쓴다.
// 예외 객체의 글(Failed to fetch 등)은 보이지 않는다.
function scanFailure(result) {
  const reference = errorReference(result);
  const error = CONNECTION_FAILURES.has(result?.error_code) ? '' : stripErrorReference(result?.error, reference);
  return {
    message: error
      ? tr('context_menu.toast_scan_failed', { error }, '스캔을 요청하지 못했습니다: {error}')
      : tr('context_menu.toast_request_failed', {}, '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.'),
    reference,
  };
}

function showScanFailure(vm, result) {
  const failure = scanFailure(result);
  vm.showToast(failure.message, 'error', failure.reference ? { reference: failure.reference } : undefined);
}

// 예외로 끝난 요청. 사용자가 그만둔 요청(AbortError)은 알리지 않는다.
function showScanException(vm, error) {
  if (error?.name === 'AbortError') return;
  showScanFailure(vm, null);
}

// 플러그인 작업·읽음 상태 변경의 실패 안내. 서버 안내(끝의 " [문의 번호]"를 뗀 것)를 붙이고 문의 번호를 따로 넘긴다.
// 연결 문제면 연결 안내를, 서버 안내가 없으면 무엇을 못 했는지만 보인다. 예외 원문은 보이지 않는다.
const PLUGIN_FAILURE = {
  reason: ['context_menu.toast_plugin_failed', '플러그인 작업을 실행하지 못했습니다: {error}'],
  plain: ['context_menu.toast_plugin_failed_plain', '플러그인 작업을 실행하지 못했습니다.'],
};
const READ_STATE_FAILURE = {
  reason: ['context_menu.toast_read_state_failed', '읽음 상태를 바꾸지 못했습니다: {error}'],
  plain: ['context_menu.toast_read_state_failed_plain', '읽음 상태를 바꾸지 못했습니다.'],
};

function showActionFailure(vm, result, failure) {
  const reference = errorReference(result);
  const connection = CONNECTION_FAILURES.has(result?.error_code);
  const error = connection ? '' : stripErrorReference(result?.error || result?.message || '', reference);
  let message;
  if (error) message = tr(failure.reason[0], { error }, failure.reason[1]);
  else if (connection) message = tr('context_menu.toast_request_failed', {}, '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
  else message = tr(failure.plain[0], {}, failure.plain[1]);
  vm.showToast(message, 'error', reference ? { reference } : undefined);
}

function scanAlreadyQueuedMessage() {
  return withActivityHint(tr('context_menu.toast_scan_already_queued', {}, '같은 스캔이 이미 대기 중이거나 실행 중입니다.'));
}

function withActivityHint(message) {
  return `${message} ${tr('context_menu.toast_activity_hint', {}, '스캔 활동에서 진행 상황을 볼 수 있습니다.')}`;
}

export async function triggerScanSingleBookAction() {
  if (!currentTargetBook || !currentTargetBook.id) return;
  const { id, title } = currentTargetBook;

  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];
  const seriesTarget = getScanFollowUpTarget(currentTargetBook);
  const scanScope = getBookScanScope(currentTargetBook);
  if (selectedBooks.length > 1) {
    const vm = await import('./view_manager.js');
    try {
      const result = await api.enqueueBatchBookScan(
        state.currentLibraryType,
        selectedBooks.map(book => book.id),
        { scope: scanScope }
      );
      if (!result?.success && !isAlreadyQueued(result)) {
        showScanFailure(vm, result);
        return;
      }
      closeBookContextMenu();
      clearBookSelection();
      if (isAlreadyQueued(result)) {
        vm.showToast(scanAlreadyQueuedMessage(), 'info');
        return;
      }
      vm.showToast(withActivityHint(scanScope === 'series'
        ? tr('context_menu.toast_scan_queued_selected_series', { count: selectedBooks.length }, '선택한 {count}개 시리즈의 모든 권 스캔을 대기열에 추가했습니다.')
        : tr('context_menu.toast_scan_queued_selected', { count: selectedBooks.length }, '선택한 {count}개의 스캔을 대기열에 추가했습니다.')), 'success');
    } catch (error) {
      console.error('[BookContextMenu] 다중 스캔 요청 실패:', error);
      showScanException(vm, error);
    }
    return;
  }
  
  import('./view_manager.js').then(async (vm) => {
    try {
      const result = await api.enqueueBatchBookScan(state.currentLibraryType, [id], { scope: scanScope });
      if (!result?.success && !isAlreadyQueued(result)) {
        showScanFailure(vm, result);
        return;
      }

      closeBookContextMenu();
      clearBookSelection();
      if (isAlreadyQueued(result)) {
        vm.showToast(scanAlreadyQueuedMessage(), 'info');
        return;
      }
      let message = withActivityHint(scanScope === 'series'
        ? tr('context_menu.toast_scan_queued_series', { title }, '"{title}" 시리즈 전체 스캔을 대기열에 추가했습니다.')
        : tr('context_menu.toast_scan_queued_book', { title }, '"{title}" 스캔을 대기열에 추가했습니다.'));
      let toastType = 'success';
      if (seriesTarget) {
        let lazyResult;
        try {
          lazyResult = await api.triggerSeriesLazyScan(
            state.currentLibraryType,
            seriesTarget.libraryId,
            seriesTarget.seriesName,
            true,
          );
        } catch (lazyError) {
          // 예외 글은 보이지 않고 연결 안내로 알린다.
          lazyResult = { success: false, error_code: 'network_error' };
        }
        let followupReference = '';
        if (lazyResult?.success || isAlreadyQueued(lazyResult)) {
          // scan_queued=false 또는 409: 이미 대기 중인 같은 작업이나 전체 보완 스캔이 맡는다(api/routes/scan_routes.py).
          message += ' ' + (lazyResult.scan_queued === false || isAlreadyQueued(lazyResult)
            ? tr('context_menu.toast_followup_existing', {}, '시리즈의 누락 표지는 이미 대기열에 있는 작업에서 보완합니다.')
            : tr('context_menu.toast_followup_queued', {}, '이어서 시리즈의 누락 표지를 보완합니다.'));
        } else {
          followupReference = errorReference(lazyResult);
          const reason = CONNECTION_FAILURES.has(lazyResult?.error_code) ? '' : stripErrorReference(lazyResult?.error, followupReference);
          const error = reason || tr('context_menu.toast_request_failed', {}, '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
          message += ' ' + tr('context_menu.toast_followup_failed', { error }, '시리즈 누락 표지 보완은 등록하지 못했습니다: {error}');
          toastType = 'warning';
        }
        refreshSystemStatus();
        vm.showToast(message, toastType, followupReference ? { reference: followupReference } : undefined);
        return;
      }
      refreshSystemStatus();
      vm.showToast(message, toastType);
    } catch (err) {
      console.error('단일 도서 스캔 대기열 등록 오류:', err);
      showScanException(vm, err);
    }
  });
}

window.triggerScanSingleBookAction = triggerScanSingleBookAction;

async function enqueueForceBookScan(scope) {
  if (!currentTargetBook?.id || !canRunForceBookScan()) return;

  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];
  if (scope === 'series' && (selectedBooks.length > 1 || !String(currentTargetBook.seriesName || '').trim())) return;
  const bookIds = selectedBooks.length > 1
    ? selectedBooks.map(book => Number(book.id)).filter(id => Number.isInteger(id) && id > 0)
    : [Number(currentTargetBook.id)];
  if (!bookIds.length) return;
  const seriesName = String(currentTargetBook.seriesName || '').trim();

  const vm = await import('./view_manager.js');
  try {
    const result = await api.enqueueBatchBookScan(
      state.currentLibraryType,
      bookIds,
      { scope, force: true }
    );
    if (!result?.success && !isAlreadyQueued(result)) {
      showScanFailure(vm, result);
      return;
    }

    closeBookContextMenu();
    clearBookSelection();
    refreshSystemStatus();
    if (isAlreadyQueued(result)) {
      vm.showToast(scanAlreadyQueuedMessage(), 'info');
      return;
    }
    vm.showToast(withActivityHint(scope === 'series'
      ? tr('context_menu.toast_force_queued_series', { title: seriesName }, '"{title}" 시리즈 폴더 강제 스캔을 대기열에 추가했습니다. 새 권도 등록합니다.')
      : tr('context_menu.toast_force_queued_selected', { count: bookIds.length }, '선택한 {count}개의 강제 재스캔을 대기열에 추가했습니다.')), 'success');
  } catch (error) {
    console.error('[BookContextMenu] 강제 재스캔 요청 실패:', error);
    showScanException(vm, error);
  }
}

export function triggerForceBookScanAction() {
  return enqueueForceBookScan('book');
}
window.triggerForceBookScanAction = triggerForceBookScanAction;

export function triggerForceSeriesScanAction() {
  return enqueueForceBookScan('series');
}
window.triggerForceSeriesScanAction = triggerForceSeriesScanAction;

export async function triggerLazyScanBookAction() {
  if (!currentTargetBook || !canRunLazyScanFromCurrentBookMenu()) return;

  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];
  const seriesTarget = selectedBooks.length > 1 ? null : getLazyScanSeriesTarget(currentTargetBook);
  const bookIds = selectedBooks.length > 1
    ? selectedBooks.map(book => Number(book.id)).filter(id => Number.isInteger(id) && id > 0)
    : [Number(currentTargetBook.id)];
  if (!seriesTarget && (!currentTargetBook.id || !bookIds.length)) return;
  const title = String(currentTargetBook.title || '').trim();

  closeBookContextMenu();
  const vm = await import('./view_manager.js');
  try {
    const result = seriesTarget
      ? await api.triggerSeriesLazyScan(state.currentLibraryType, seriesTarget.libraryId, seriesTarget.seriesName)
      : await api.triggerBooksLazyScan(state.currentLibraryType, bookIds);
    if (!result?.success && !isAlreadyQueued(result)) {
      showScanFailure(vm, result);
      return;
    }
    let message;
    const existing = result.scan_queued === false || isAlreadyQueued(result);
    if (existing) message = tr('context_menu.toast_lazy_existing', {}, '이미 대기열에 있는 작업에서 처리합니다.');
    else if (seriesTarget) message = tr('context_menu.toast_lazy_queued_series', { title: seriesTarget.seriesName }, '"{title}" 시리즈의 누락 표지 보완을 대기열에 추가했습니다.');
    else if (bookIds.length > 1) message = tr('context_menu.toast_lazy_queued_selected', { count: bookIds.length }, '선택한 {count}개의 누락 표지 보완을 대기열에 추가했습니다.');
    else message = tr('context_menu.toast_lazy_queued_book', { title }, '"{title}"의 누락 표지 보완을 대기열에 추가했습니다.');
    // 이미 있는 작업이 맡는 경우는 새로 등록한 것이 아니므로 안내(info)로 알린다.
    vm.showToast(withActivityHint(message), existing ? 'info' : 'success');
    clearBookSelection();
  } catch (error) {
    console.error('[BookContextMenu] Lazy-Scanner 요청 실패:', error);
    showScanException(vm, error);
  }
}
window.triggerLazyScanBookAction = triggerLazyScanBookAction;

let seriesDeletionPending = false;
export async function triggerDeleteSeriesDataAction() {
  if (seriesDeletionPending) return;
  seriesDeletionPending = true;
  try {
    await deleteSelectedSeriesData();
  } finally {
    seriesDeletionPending = false;
  }
}

async function deleteSelectedSeriesData() {
  if (!currentTargetBook || !canDeleteSeriesData()) return;

  const targets = resolveSeriesDeleteTargets(currentTargetBook);
  if (targets.length === 0) return;
  const isMultiSelection = Array.isArray(currentTargetBook.selectedBooks)
    && currentTargetBook.selectedBooks.length > 1;
  const targetNames = targets.slice(0, 5).map(target => `• ${target.seriesName}`).join('\n');
  const remainingCount = Math.max(0, targets.length - 5);
  const question = [isMultiSelection
    ? tr('context_menu.delete_series_confirm_many', { count: targets.length },
      '선택한 시리즈 {count}개의 BookOasis DB 정보와 만든 표지·배너를 삭제할까요?')
    : tr('context_menu.delete_series_confirm_one', { name: targets[0].seriesName },
      '"{name}" 시리즈의 BookOasis DB 정보와 만든 표지·배너를 삭제할까요?')];
  if (isMultiSelection) {
    question.push('', targetNames
      + (remainingCount ? `\n${tr('context_menu.delete_series_more', { count: remainingCount }, '• 외 {count}개')}` : ''));
  }
  question.push('', tr('context_menu.delete_series_keep_files', {}, '원본 도서 파일은 삭제되지 않으며, 서재를 다시 스캔하면 다시 등록됩니다.'));

  const confirmed = window.confirm(question.join('\n'));
  if (!confirmed) return;

  const dbType = state.currentLibraryType;
  const vm = await import('./view_manager.js');
  const successes = [];
  const failures = [];
  for (let offset = 0; offset < targets.length; offset += 100) {
    const batch = targets.slice(offset, offset + 100);
    try {
      const response = await api.deleteSeriesDataBatch(dbType, batch);
      const results = new Map((response.results || []).map(item => [Number(item.book_id), item]));
      let mediaCountAssigned = false;
      for (const target of batch) {
        const result = results.get(Number(target.id));
        if (response.success && result?.success) {
          if (!mediaCountAssigned) {
            result.result.deleted_media_count = response.deleted_media_count;
            result.result.warnings = response.warnings;
            mediaCountAssigned = true;
          }
          successes.push({ target, result });
        } else {
          // 서버 안내(끝의 " [문의 번호]"를 뗀 것)와 문의 번호. 연결 문제의 안내는 보이지 않고 연결 안내를 쓴다.
          const reference = errorReference(result) || errorReference(response);
          const reason = CONNECTION_FAILURES.has(response?.error_code) ? ''
            : stripErrorReference(result?.error || response.error || '', reference);
          failures.push({ target, error: reason || (CONNECTION_FAILURES.has(response?.error_code)
            ? tr('context_menu.delete_series_connection', {}, '서버와 연결하지 못했습니다. 목록을 확인해 주세요.') : ''), reference });
        }
      }
    } catch (error) {
      console.error('[BookContextMenu] 시리즈 일괄 삭제 실패:', error);
      failures.push(...batch.map(target => ({
        target, error: tr('context_menu.delete_series_connection', {}, '서버와 연결하지 못했습니다. 목록을 확인해 주세요.'), reference: '',
      })));
    }
  }

  if (successes.length > 0) {
    closeBookContextMenu();
    clearBookSelection();
    window.invalidateBookListAfterScan?.();

    if (!isMultiSelection && targets[0].isVolumeDetail && typeof window.goBackToList === 'function') {
      window.goBackToList(false);
    }
    if (state.currentLibraryId === 'home') {
      await loadDashboardData({force: true});
    } else if (state.currentLibraryId === 'history') {
      await loadReadingHistory();
    } else if (isMultiSelection || !targets[0].isVolumeDetail) {
      await loadBooksList(false);
    }

    const deletedBookCount = successes.reduce(
      (sum, item) => sum + Number(item.result?.result?.deleted_count || 0),
      0,
    );
    const deletedMediaCount = successes.reduce(
      (sum, item) => sum + Number(item.result?.result?.deleted_media_count || 0),
      0,
    );
    const warningCount = successes.reduce(
      (sum, item) => sum + (Array.isArray(item.result?.result?.warnings) ? item.result.result.warnings.length : 0),
      0,
    );
    const message = [
      tr('context_menu.delete_series_done', { series: successes.length, books: deletedBookCount, images: deletedMediaCount },
        '시리즈 {series}개의 DB 데이터 {books}권과 생성 이미지 {images}개를 삭제했습니다.'),
      failures.length ? tr('context_menu.delete_series_some_failed', { count: failures.length }, '{count}개 시리즈는 삭제하지 못했습니다.') : '',
      warningCount ? tr('context_menu.delete_series_image_warnings', { count: warningCount }, '이미지 정리 경고가 {count}건 있습니다.') : '',
      tr('context_menu.delete_series_files_kept', {}, '원본 파일은 그대로 있습니다.'),
    ].filter(Boolean).join(' ');
    const reference = failures.find(failure => failure.reference)?.reference;
    vm.showToast(
      message,
      (failures.length || warningCount) ? 'warning' : 'success',
      reference ? { reference } : undefined,
    );
  } else {
    const firstFailure = failures[0];
    vm.showToast(
      firstFailure?.error
        ? tr('context_menu.delete_series_failed', { name: firstFailure.target.seriesName, error: firstFailure.error },
          '"{name}" 시리즈를 삭제하지 못했습니다: {error}')
        : tr('context_menu.delete_series_failed_plain', {}, '시리즈 데이터를 삭제하지 못했습니다.'),
      'error',
      firstFailure?.reference ? { reference: firstFailure.reference } : undefined,
    );
  }
}
window.triggerDeleteSeriesDataAction = triggerDeleteSeriesDataAction;

export function triggerSearchMetadataAction() {
  if (!currentTargetBook || !currentTargetBook.id) return;
  const { id, title } = currentTargetBook;

  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];
  if (selectedBooks.length > 1) {
    if (typeof window.openMetadataSearchQueue === 'function') {
      window.openMetadataSearchQueue(selectedBooks.map(book => ({ id: book.id, title: book.title })));
    } else {
      import('./view_manager.js').then(vm => vm.showToast(tr('context_menu.toast_metadata_queue_unavailable', {}, '여러 권 메타데이터 검색을 불러오지 못했습니다.'), 'error'));
    }
    return;
  }
  
  if (typeof window.openMetadataSearchModal === 'function') {
    window.openMetadataSearchModal(id, title);
  } else if (typeof window.openAladinSearchModal === 'function') {
    window.openAladinSearchModal(id, title);
  } else {
    console.error('[Global Trigger ERROR] window.openMetadataSearchModal 함수가 바인딩되지 않았습니다.');
  }
}
window.triggerSearchMetadataAction = triggerSearchMetadataAction;
window.triggerSearchAladinMetadataAction = triggerSearchMetadataAction;

function removeUnreadTargetCards({ id, isSeriesScope, seriesName, libraryId }) {
  if (state.currentLibraryId !== 'home' && state.currentLibraryId !== 'history') return;

  const historyContainer = state.currentLibraryId === 'home'
    ? document.getElementById('dashboard-history-row')
    : document.getElementById('books-list-container');
  if (!historyContainer) return;

  historyContainer.querySelectorAll('.book-card').forEach((card) => {
    const sameBook = String(card.dataset.bookId || '') === String(id);
    const sameSeries = isSeriesScope
      && String(card.dataset.seriesName || '') === String(seriesName || '')
      && String(card.dataset.libraryId || '') === String(libraryId ?? '');
    if (sameBook || sameSeries) card.remove();
  });
}

export async function triggerMarkAsUnreadAction() {
  if (!currentTargetBook || !currentTargetBook.id) return;
  const { id, title, markUnreadScope, seriesName, libraryId } = currentTargetBook;
  const isSeriesScope = markUnreadScope === 'series';
  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];

  import('./view_manager.js').then(async (vm) => {
    let changed = false;
    try {
      if (selectedBooks.length > 1) {
        const uniqueTargets = new Map();
        selectedBooks.forEach((book) => {
          const scope = book.markUnreadScope === 'series'
            && String(book.seriesName || '').trim()
            && book.libraryId !== null
            ? 'series'
            : 'book';
          const key = scope === 'series'
            ? `${scope}:${book.libraryId ?? ''}:${String(book.seriesName || '').trim()}`
            : `${scope}:${book.libraryId ?? ''}:${book.id}`;
          if (!uniqueTargets.has(key)) uniqueTargets.set(key, { ...book, scope });
        });

        let succeeded = 0;
        const failures = [];
        for (const book of uniqueTargets.values()) {
          try {
            const result = await api.markBookAsUnread(state.currentLibraryType, book.id, {
              scope: book.scope,
              seriesName: book.seriesName,
              libraryId: book.libraryId,
            });
            if (result?.success) {
              succeeded += 1;
              document.dispatchEvent(new CustomEvent('book-reading-reset', { detail: { ...book, type: state.currentLibraryType } }));
            }
            else failures.push({ title: book.title, error: result?.error || '변경 실패' });
          } catch (error) {
            failures.push({ title: book.title, error: error.message || '서버 통신 오류' });
          }
        }

        changed = true;
        const total = uniqueTargets.size;
        vm.showToast(failures.length
          ? tr('context_menu.toast_unread_selected_partial', { total, done: succeeded, failed: failures.length },
            '선택한 {total}개 중 {done}개를 읽지 않은 상태로 바꿨습니다. {failed}개는 바꾸지 못했습니다.')
          : tr('context_menu.toast_unread_selected_done', { total }, '선택한 {total}개를 읽지 않은 상태로 바꿨습니다.'),
        failures.length ? 'warning' : 'success');
        if (failures.length) console.warn('[BookContextMenu] 다중 읽지 않음 처리 실패:', failures);
        closeBookContextMenu();
        clearBookSelection();
        if (state.currentLibraryId === 'home') await loadDashboardData({ force: true });
        else if (state.currentLibraryId === 'history') await loadReadingHistory();
        else await loadBooksList();
        return;
      }

      const res = await api.markBookAsUnread(state.currentLibraryType, id, {
        scope: isSeriesScope ? 'series' : 'book',
        seriesName,
        libraryId,
      });
      if (res.success) {
        changed = true;
        document.dispatchEvent(new CustomEvent('book-reading-reset', { detail: {
          id, seriesName, libraryId, scope: isSeriesScope ? 'series' : 'book', type: state.currentLibraryType
        } }));
        vm.showToast(isSeriesScope
          ? tr('context_menu.toast_unread_series_done', { title }, '"{title}" 시리즈 전체를 읽지 않은 상태(0%)로 바꿨습니다.')
          : tr('context_menu.toast_unread_book_done', { title }, '"{title}" 도서를 읽지 않은 상태(0%)로 바꿨습니다.'), 'success');
        removeUnreadTargetCards({ id, isSeriesScope, seriesName, libraryId });
        closeBookContextMenu();
        
        // 화면 리프레시: 현재 위치한 탭/뷰에 맞추어 라이브 리로드 실행
        if (state.currentLibraryId === 'home') {
          await loadDashboardData({ force: true });
        } else if (state.currentLibraryId === 'history') {
          await loadReadingHistory();
        } else {
          // 상세 뷰 혹은 일반 도서 목록 새로고침
          // (구 모달 구조 시절의 #book-detail-modal / .detail-title-text 참조는 지금의
          // #book-detail-view / state.detailSeriesName 구조로 바뀐 뒤 갱신되지 않아 죽은
          // 참조로 남아있었음 — 상세 화면에서 읽지 않음 처리해도 진행률 표시가 새로고침
          // 안 되던 원인)
          const detailView = document.getElementById('book-detail-view');
          const isDetailViewOpen = !!detailView && detailView.style.display !== 'none';
          if (isDetailViewOpen) {
            const currentSeriesName = String(state.detailSeriesName || '').trim();
            if (currentSeriesName) {
              openBookDetail(null, currentSeriesName, libraryId || state.currentLibraryId);
            }
          } else {
            await loadBooksList();
          }
        }
      } else {
        showActionFailure(vm, res, READ_STATE_FAILURE);
      }
    } catch (err) {
      console.error('도서 읽지않음 처리 API 에러:', err);
      // 이미 바뀐 뒤 목록·상세를 다시 그리다 실패했으면 '바꾸지 못했습니다'로 알리지 않는다.
      if (changed || err?.name === 'AbortError') return;
      showActionFailure(vm, err?.error_code ? err : null, READ_STATE_FAILURE);
    }
  });
}

window.triggerMarkAsUnreadAction = triggerMarkAsUnreadAction;

// Single targets keep their progress toggle; mixed selections expose both actions.
let markReadBusy=false;
export async function triggerMarkAsReadAction() {
  if(markReadBusy)return;
  if (!currentTargetBook || !currentTargetBook.id) return;
  const { id, title, markUnreadScope, seriesName, libraryId } = currentTargetBook;
  const isSeriesScope = markUnreadScope === 'series';
  const selected=[...(currentTargetBook.selectedBooks||[])],dbType=state.currentLibraryType;
  if(selected.length>1){
    markReadBusy=true;
    try{
      const vm=await import('./view_manager.js');
      const targets=[...new Map(selected.map(book=>[`${book.libraryId}:${book.id}`,book])).values()];
      let succeeded=0;
      for(const book of targets){
        try{const result=await api.markBookAsRead(dbType,book.id,{scope:book.markUnreadScope==='series'?'series':'book',seriesName:book.seriesName,libraryId:book.libraryId});if(result?.success)succeeded++;}
        catch(error){console.warn('[BookContextMenu] 읽음 처리 실패',book.id,error.message);}
      }
      const total=targets.length,failed=total-succeeded;
      vm.showToast(failed
        ?tr('context_menu.toast_read_selected_partial',{total,done:succeeded,failed},'선택한 {total}개 중 {done}개를 읽은 상태(완독)로 바꿨습니다. {failed}개는 바꾸지 못했으니 다시 시도해 주세요.')
        :tr('context_menu.toast_read_selected_done',{total},'선택한 {total}개를 읽은 상태(완독)로 바꿨습니다.'),failed?'warning':'success');
      closeBookContextMenu();if(succeeded===targets.length)clearBookSelection();
      if(state.currentLibraryType===dbType){if(state.currentLibraryId==='home')await loadDashboardData({force:true});else if(state.currentLibraryId==='history')await loadReadingHistory();else await loadBooksList();}
    }finally{markReadBusy=false;}
    return;
  }

  import('./view_manager.js').then(async (vm) => {
    let changed = false;
    try {
      const res = await api.markBookAsRead(state.currentLibraryType, id, {
        scope: isSeriesScope ? 'series' : 'book',
        seriesName,
        libraryId,
      });
      if (res.success) {
        changed = true;
        vm.showToast(isSeriesScope
          ? tr('context_menu.toast_read_series_done', { title }, '"{title}" 시리즈 전체를 읽은 상태(완독)로 바꿨습니다.')
          : tr('context_menu.toast_read_book_done', { title }, '"{title}" 도서를 읽은 상태(완독)로 바꿨습니다.'), 'success');
        closeBookContextMenu();

        if (state.currentLibraryId === 'home') {
          await loadDashboardData();
        } else if (state.currentLibraryId === 'history') {
          await loadReadingHistory();
        } else {
          const detailView = document.getElementById('book-detail-view');
          const isDetailViewOpen = !!detailView && detailView.style.display !== 'none';
          if (isDetailViewOpen) {
            const currentSeriesName = String(state.detailSeriesName || '').trim();
            if (currentSeriesName) {
              openBookDetail(null, currentSeriesName, libraryId || state.currentLibraryId);
            }
          } else {
            await loadBooksList();
          }
        }
      } else {
        showActionFailure(vm, res, READ_STATE_FAILURE);
      }
    } catch (err) {
      console.error('도서 읽음 처리 API 에러:', err);
      // 이미 바뀐 뒤 목록·상세를 다시 그리다 실패했으면 '바꾸지 못했습니다'로 알리지 않는다.
      if (changed || err?.name === 'AbortError') return;
      showActionFailure(vm, err?.error_code ? err : null, READ_STATE_FAILURE);
    }
  });
}
window.triggerMarkAsReadAction = triggerMarkAsReadAction;

window.triggerBookContextPluginAction = triggerBookContextPluginAction;
export { triggerSearchMetadataAction as triggerSearchAladinMetadataAction };

window.showBookContextMenu = showBookContextMenu;
window.closeBookContextMenu = closeBookContextMenu;

function resolveBookContextTarget(event) {
  if (!event || !event.target || typeof event.target.closest !== 'function') return null;

  const card = event.target.closest('.book-card, .vol-grid-card, .volume-card, .plugin-item-card');
  if (!card) return null;
  // 작가별 모음 카드는 여러 시리즈의 집계라 단일 책/시리즈 전제 컨텍스트 메뉴 액션이 성립하지 않음
  if (card.dataset?.isAuthorGroup === '1') return null;

  const rawId = card.getAttribute('data-book-id') || card.dataset?.bookId || card.dataset?.id || '';
  const parsedId = Number.parseInt(String(rawId), 10);
  if (!Number.isFinite(parsedId) || parsedId <= 0) return null;

  const title = (card.getAttribute('data-title') || card.dataset?.title || '').trim() || '도서';
  const isVolumeDetail = card.classList.contains('vol-grid-card') || card.classList.contains('volume-card');
  const markUnreadScope = card.dataset?.markUnreadScope || 'book';
  const seriesName = card.dataset?.seriesName || '';
  const rawLibraryId = card.dataset?.libraryId || '';
  const parsedLibraryId = Number.parseInt(rawLibraryId, 10);
  const libraryId = Number.isFinite(parsedLibraryId) ? parsedLibraryId : null;
  const coverAlign = card.dataset?.coverAlign || 'center';
  const fileFormat = (card.dataset?.fileFormat || '').toLowerCase();
  // .book-card(ui.js)는 data-has-progress를 직접 갖고 있지만, 상세뷰의 .vol-grid-card/.volume-card는
  // data-pages-read/data-is-completed만 있으므로 그걸로 동일하게 계산한다.
  const hasProgress = card.dataset?.hasProgress !== undefined
    ? card.dataset.hasProgress === '1'
    : (card.dataset?.isCompleted === '1' || Number(card.dataset?.pagesRead || 0) > 0);
  return { id: parsedId, title, isVolumeDetail, markUnreadScope, seriesName, libraryId, coverAlign, fileFormat, hasProgress, el: card };
}

function schedulePluginContextMenuPrefetch(event) {
  const card = event.target?.closest?.('.book-card, .vol-grid-card, .volume-card, .plugin-item-card');
  if (!card || (event.relatedTarget && card.contains(event.relatedTarget))) return;
  const previous = pluginMenuPrefetchTimers.get(card);
  if (previous) clearTimeout(previous);
  const timer = setTimeout(() => {
    pluginMenuPrefetchTimers.delete(card);
    const target = resolveBookContextTarget({ target: card });
    if (!target) return;
    const payload = contextMenuPayloadForBook(target);
    fetchPluginContextMenuItems(state.currentLibraryType, payload).catch(() => {});
  }, 90);
  pluginMenuPrefetchTimers.set(card, timer);
}

document.addEventListener('pointerover', schedulePluginContextMenuPrefetch, { passive: true });
document.addEventListener('focusin', schedulePluginContextMenuPrefetch);

// 카드별 개별 바인딩 누락/재렌더 타이밍 이슈가 있어도 우클릭 메뉴를 보장한다.
document.addEventListener('contextmenu', (event) => {
  const target = resolveBookContextTarget(event);
  if (!target) return;

  const card = event.target.closest('.book-card');
  const selected = getSelectedBookTargets();
  let selectedBooks = [];
  if (selected.length > 1 && card && isBookCardSelected(card)) {
    selectedBooks = selected;
  } else if (selected.length > 0 && (!card || !isBookCardSelected(card))) {
    clearBookSelection();
  }

  suppressBookCardClickUntil = Date.now() + 700;

  event.preventDefault();
  event.stopPropagation();
  if (typeof event.stopImmediatePropagation === 'function') {
    event.stopImmediatePropagation();
  }

  showBookContextMenu(event.clientX, event.clientY, target.id, target.title, target.isVolumeDetail, {
    markUnreadScope: target.markUnreadScope,
    seriesName: target.seriesName,
    libraryId: target.libraryId,
    coverAlign: target.coverAlign,
    fileFormat: target.fileFormat,
    hasProgress: target.hasProgress,
    selectedBooks,
    triggerEl: target.el,
  }, keyboardMenuAnchor(event, '.book-card, .vol-grid-card, .volume-card, .plugin-item-card'));
}, true);

// 우클릭 직후 브라우저/플랫폼별 합성 click으로 상세 열기(onclick)가 발동하는 케이스 차단
document.addEventListener('click', (event) => {
  if (Date.now() >= suppressBookCardClickUntil) return;
  const card = event && event.target && typeof event.target.closest === 'function'
    ? event.target.closest('.book-card, .vol-grid-card, .volume-card, .plugin-item-card')
    : null;
  if (!card) return;

  event.preventDefault();
  event.stopPropagation();
  if (typeof event.stopImmediatePropagation === 'function') {
    event.stopImmediatePropagation();
  }
}, true);

// 도서 우클릭 메뉴 클릭 이외 시 닫기 핸들러 추가
function shouldIgnoreBookMenuDismiss(event) {
  const bookMenu = document.getElementById('book-context-menu');
  if (!bookMenu || !event || !event.target) return false;
  return bookMenu.contains(event.target) || event.composedPath?.().includes(bookMenu);
}

// Track the opening gesture, not how long the user continues holding it.
// Cancel its compatibility click before detail/card click handlers can run.
function finishMenuOpeningTouch(event) {
  if (activeBookMenuTouch && Array.from(event.changedTouches || []).some(
    touch => touch.identifier === activeBookMenuTouch.identifier)) activeBookMenuTouch = null;
  if (!menuOpeningTouch || !Array.from(event.changedTouches || []).some(
    touch => touch.identifier === menuOpeningTouch.identifier)) return;
  menuOpeningTouch = null;
  clearLongPressTimer();
  menuOpenedByTouchUntil = Date.now() + 900;
  suppressBookCardClickUntil = Date.now() + 900;
  if (event.cancelable) event.preventDefault();
  event.stopImmediatePropagation();
}
document.addEventListener('touchend', finishMenuOpeningTouch, { capture: true, passive: false });
document.addEventListener('touchcancel', finishMenuOpeningTouch, { capture: true, passive: false });
// 손을 뗄 때 pointerup이 touchend보다 먼저 온다. 카드는 pointerup으로 열리므로(ui.js), 메뉴를 연 그 손가락의
// pointerup이 카드까지 가면 메뉴와 함께 상세 화면이 열린다. 메뉴 안에서 뗀 경우와 카드가 아닌 곳은 그대로 둔다.
document.addEventListener('pointerup', (event) => {
  if (event.pointerType === 'mouse' || !menuOpeningTouch || shouldIgnoreBookMenuDismiss(event)) return;
  if (!event.target?.closest?.('.book-card')) return;
  event.stopImmediatePropagation();
}, true);

function dismissBookMenuOutside(event, suppressMs = 350) {
  // 롱터치로 메뉴를 연 직후의 동일 터치 종료/지연 클릭 이벤트는 무시합니다.
  if (Date.now() < menuOpenedByTouchUntil && event && (event.type === 'touchend' || event.type === 'click')) {
    return;
  }
  if (shouldIgnoreBookMenuDismiss(event)) return;
  const bookMenu = document.getElementById('book-context-menu');
  if (bookMenu && bookMenu.style.display !== 'none') {
    hideBookContextMenu({ suppressMs });
  }
}

function blockUnderlyingBookCardInteraction(event) {
  if (Date.now() < dismissPointerGuardUntil) {
    if (event) {
      event.preventDefault();
      event.stopPropagation();
      if (typeof event.stopImmediatePropagation === 'function') {
        event.stopImmediatePropagation();
      }
    }
    return true;
  }
  return false;
}

document.addEventListener('pointerdown', (event) => {
  if (blockUnderlyingBookCardInteraction(event)) return;
  if (event.pointerType === 'mouse' && event.button !== 0) return;
  dismissBookMenuOutside(event, 500);
}, true);

// iOS Safari: touchstart 단계에서도 메뉴 외부 터치 시 suppress 설정
// (touchend보다 먼저 발생하므로 롱프레스 타이머 등록 전에 suppress 가드를 세울 수 있음)
if (isIOS) {
  document.addEventListener('touchstart', (event) => {
    if (!isBookContextMenuOpen()) return;
    if (shouldIgnoreBookMenuDismiss(event)) return;
    // 메뉴가 열린 상태에서 외부 터치 → 즉시 suppress 시작
    contextMenuSuppressUntil = Date.now() + 600;
    dismissPointerGuardUntil = Date.now() + 600;
  }, { passive: true });
}

document.addEventListener('touchend', (event) => {
  if (blockUnderlyingBookCardInteraction(event)) return;
  dismissBookMenuOutside(event, 600);
  // iOS Safari: touchend 이후 지연 click 이벤트 방지
}, { passive: false });

document.addEventListener('click', (event) => {
  if (blockUnderlyingBookCardInteraction(event)) return;
  dismissBookMenuOutside(event, 500);
}, true);

// 모바일 터치 기기용 롱 프레스 감지 헬퍼 함수
window.handleLongPressTouchStart = function(event, callback) {
  if (event.touches.length > 1) return;
  
  // iOS Safari: 메뉴가 열려 있거나 suppress 기간이면 롱프레스 타이머 등록 금지
  if (isBookContextMenuOpen()) {
    clearLongPressTimer();
    return;
  }
  if (Date.now() < contextMenuSuppressUntil) {
    clearLongPressTimer();
    return;
  }
  // iOS Safari: 메뉴가 최근 표시됐던 직후에도 추가 suppress (동일 터치 이벤트 여파 방지)
  if (isIOS && (Date.now() - menuLastShownAt < 700)) {
    clearLongPressTimer();
    return;
  }
  
  const touch = event.touches[0];
  touchStartX = touch.clientX;
  touchStartY = touch.clientY;
  
  clearLongPressTimer();
  
  longPressTimer = setTimeout(() => {
    // 타이머 발화 시점에도 suppress 재확인 (iOS의 비동기 이벤트 딜레이 방어)
    if (Date.now() < contextMenuSuppressUntil) {
      longPressTimer = null;
      return;
    }
    if (typeof callback === 'function') {
      // 동일 롱터치의 touchend/click에 의한 즉시 닫힘 방지
      menuOpenedByTouchUntil = Date.now() + 900;
      pendingTouchTrigger = event.target?.nodeType === 1 ? event.target : null;
      // 기본 터치 홀드 효과 방지 (돋보기, 텍스트 선택 등 방어)
      if (event.cancelable) {
        event.preventDefault();
      }
      callback(touch.clientX, touch.clientY);
      pendingTouchTrigger = null;
      if (isBookContextMenuOpen()) menuOpeningTouch = { identifier: touch.identifier };
    }
    longPressTimer = null;
  }, 650); // 650ms 길게 누름 감지
};

window.handleLongPressTouchMove = function(event) {
  if (!longPressTimer || isBookContextMenuOpen()) return;
  const touch = event.touches[0];
  const diffX = Math.abs(touch.clientX - touchStartX);
  const diffY = Math.abs(touch.clientY - touchStartY);
  if (diffX > touchMoveThreshold || diffY > touchMoveThreshold) {
    clearTimeout(longPressTimer);
    longPressTimer = null;
  }
};

window.handleLongPressTouchEnd = function(event) {
  clearLongPressTimer();
};

const bookMenuEl = document.getElementById('book-context-menu');
if (bookMenuEl) {
  enableMenuKeyboard(bookMenuEl, { close: closeBookContextMenu });
  // "커버 정렬" 항목으로만 들어가는 하위 메뉴도 같은 키로 쓴다.
  enableMenuKeyboard('volume-cover-align-context-menu');
  // iOS Safari: passive:false 로 전파 차단 가능하게 설정
  bookMenuEl.addEventListener('touchstart', (event) => {
    event.stopPropagation();
  }, { passive: false });
  bookMenuEl.addEventListener('touchend', (event) => {
    event.stopPropagation();
  }, { passive: false });
  bookMenuEl.addEventListener('pointerdown', (event) => {
    blockUnderlyingBookCardInteraction(event);
    event.stopPropagation();
  }, true);
  bookMenuEl.addEventListener('click', (event) => {
    blockUnderlyingBookCardInteraction(event);
    const item = event.target.closest('.context-menu-item');
    // "커버 정렬"은 여기서 끝나는 액션이 아니라 다른 서브메뉴(volume-cover-align-context-menu)를
    // 새로 여는 액션이라, 이 억제 타이머를 걸면 700ms 안에 이어지는 다음 카드의 메뉴 클릭이
    // dismissPointerGuardUntil에 막혀 씹혀버린다(서브메뉴가 안 뜨는 증상) - 제외한다.
    // These actions transfer interaction into a new UI. A global 700ms
    // pointer guard would swallow its first close/rerun tap.
    if (item && !['cover-align', 'diagnose', 'refresh-embedded'].includes(item.getAttribute('data-action'))) {
      // 메뉴 항목 클릭 시 suppress를 충분히 길게 설정 (iOS 지연 이벤트 방어)
      setTimeout(() => {
        hideBookContextMenu({ suppressMs: 700, clearTarget: false });
      }, 0);
    }
  }, true);
}

export function triggerAddToCollectionAction() {
  if (!currentTargetBook || !currentTargetBook.id) return;
  const { id, title } = currentTargetBook;
  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];
  import('./tab_collections.js').then((colls) => {
    if (selectedBooks.length > 1) {
      colls.openAddToCollectionModal({
        title: tr('context_menu.collection_selected_titles', { count: selectedBooks.length }, '선택한 {count}개 작품'),
        items: selectedBooks.map(book => ({ book_id: book.id, title: book.title })),
      });
    } else {
      colls.openAddToCollectionModal({ book_id: id, title: title });
    }
  });
}
window.triggerAddToCollectionAction = triggerAddToCollectionAction;

export function triggerAddSeriesToCollectionAction() {
  if (!currentTargetBook) return;
  const selectedBooks = Array.isArray(currentTargetBook.selectedBooks) ? currentTargetBook.selectedBooks : [];
  if (selectedBooks.length > 1) {
    const seriesItems = Array.from(new Map(
      selectedBooks
        .map(book => String(book.seriesName || '').trim())
        .filter(Boolean)
        .map(name => [name, { series_name: name, title: name }])
    ).values());
    if (!seriesItems.length) return;
    import('./tab_collections.js').then((colls) => {
      colls.openAddToCollectionModal({
        title: tr('context_menu.collection_selected_series', { count: seriesItems.length }, '선택한 {count}개 시리즈'),
        items: seriesItems,
      });
    });
    return;
  }

  const seriesName = String(currentTargetBook.seriesName || '').trim();
  if (!seriesName) return;
  import('./tab_collections.js').then((colls) => {
    colls.openAddToCollectionModal({ series_name: seriesName, title: seriesName });
  });
}
window.triggerAddSeriesToCollectionAction = triggerAddSeriesToCollectionAction;

if (!window.__bookContextActionBound) {
  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="book-context-action"], [data-role="book-context-close"]')
      : null;
    if (!target) return;

    event.preventDefault();
    const role = target.getAttribute('data-role');
    if (role === 'book-context-close') {
      // 닫기(×)를 누르면 메뉴가 숨으며 초점이 BODY로 떨어졌다. Escape처럼 메뉴를 연 카드·단추로 돌려놓는다.
      const returnFocus = resolveReturnFocus();
      closeBookContextMenu();
      const menu = document.getElementById('book-context-menu');
      const lost = !document.activeElement || document.activeElement === document.body || menu?.contains(document.activeElement);
      if (lost && returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
      return;
    }

    const action = target.getAttribute('data-action');
    if (action === 'refresh-embedded') {
      const book={...currentTargetBook},type=state.currentLibraryType,scope=getBookScanScope(book);
      // 키보드로 고른 항목은 메뉴가 먼저 카드로 포커스를 돌려놓는다. 포인터로 고르면 메뉴를 연 카드로 돌아간다.
      const returnFocus = resolveReturnFocus();
      const returnFocusFallback = () => document.querySelector(`.book-card[data-book-id="${Number(book.id)}"]`);
      closeBookContextMenu();
      return import('./embedded_metadata_refresh.js').then(m=>m.openEmbeddedMetadataRefresh(type,[Number(book.id)],scope,async()=>{
        window.invalidateDashboardData?.(type);
        if (state.currentLibraryId==='home') await loadDashboardData({force:true});
        else await loadBooksList(false);
        const detail=document.getElementById('book-detail-view');
        if (detail && detail.style.display!=='none' && book.seriesName) await openBookDetail(null,book.seriesName,book.libraryId,book.id);
      }, { title: book.title, returnFocus, returnFocusFallback }));
    }
    if (action === 'diagnose') {
      const book = { ...currentTargetBook }, dbType = state.currentLibraryType;
      closeBookContextMenu();
      return import('./book_diagnosis.js').then(m => m.openBookDiagnosis(dbType, book.id, book.title || ''));
    }
    if (action === 'scan') return window.triggerScanSingleBookAction?.();
    if (action === 'force-scan-selected') return window.triggerForceBookScanAction?.();
    if (action === 'force-scan-series') return window.triggerForceSeriesScanAction?.();
    if (action === 'lazy-scan') return window.triggerLazyScanBookAction?.();
    if (action === 'search-meta') return window.triggerSearchMetadataAction?.();
    if (action === 'add-to-collection') return window.triggerAddToCollectionAction?.();
    if (action === 'add-series-to-collection') return window.triggerAddSeriesToCollectionAction?.();
    if (action === 'page-turn') return window.triggerPageTurnAction?.();
    if (action === 'mark-unread') return window.triggerMarkAsUnreadAction?.();
    if (action === 'mark-read') return window.triggerMarkAsReadAction?.();
    if (action === 'delete-series-data') return window.triggerDeleteSeriesDataAction?.();
    if (action === 'cover-align') {
      const bookId = currentTargetBook?.id;
      const coverAlign = currentTargetBook?.coverAlign;
      // 키보드로 카드 옆에 연 메뉴라면 하위 메뉴도 그 자리에 연다.
      const rect = menuAnchorEl ? document.getElementById('book-context-menu')?.getBoundingClientRect() : null;
      closeBookContextMenu();
      return window.showVolumeCoverAlignContextMenu?.(rect ? rect.left : lastEventX, rect ? rect.top : lastEventY, bookId, coverAlign);
    }
  }, true);
  window.__bookContextActionBound = true;
}
