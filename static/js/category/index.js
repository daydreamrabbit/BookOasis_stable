// index.js – 사이드바 카테고리 목록 로드 및 순서 드래그 앤 드롭 오케스트레이터
import { state } from '../state.js';
import { trashBadgeHtml } from './trash_badge.js';
import * as api from '../api.js';
import { selectCategory } from '../category_navigation.js';
import { updateCurrentCategoryIndicator } from '../category_indicator.js';
import { hideFloatingMenu } from '../context_menu_manager.js';
import { bindSidebarContextMenu } from './context_menu.js';
import { triggerAddLibrary, triggerAddLibraryGroup } from './crud_controller.js';
import { runAfterMobileSidebarClose } from '../sidebar_manager.js';
import { normalizeCoverAspectRatio, resolveCoverAspectRatio } from '../utils/cover_ratio.js';
import { renderState, errorReference, stripErrorReference } from '../app_state.js';

// 고정 포함 전체 15개 이상부터 "더 보기" 버튼 노출
const SIDEBAR_MORE_THRESHOLD = 15;

// 부문(일반/성인/오디오북/영상) 빠른 연속 전환 시, 먼저 보낸 요청이 나중에 도착해
// 최신 사이드바를 오래된 내용으로 덮어쓰는 것을 막기 위한 레이스 가드.
// static/js/dashboard.js의 dashboardLoadToken/pluginsLoadToken과 동일한 관례.
let sidebarLoadToken = 0;
let countsRequestToken = 0;
// 마지막으로 배지를 그린 수 요청의 번호와, 가장 최근에 시작한 수 요청. 사이드바를 그린 뒤의 다시 받기가
// 다른 곳(스캔 알림, 휴지통)의 수 요청에 일을 맡겨도 되는지 볼 때 쓴다(refreshCountsAfterPaint).
let countsPaintedToken = 0;
let latestCountsRequest = Promise.resolve();
// 종류별로 마지막에 받은 서재 수. 사이드바를 다시 그릴 때(서재 추가·수정 뒤) 수를 새로 받는 동안 배지가 사라졌다 생기지 않게 쓴다.
const knownLibraryCounts = new Map();
// 사이드바에 그려 둔 서재 목록: 종류, 그린 요청 번호, 서재 번호들. 수 응답의 서재 목록과 비교한다.
let shownLibraries = null;

// Update badges only: keep selection, expanded groups, scroll and drag bindings.
// 다만 수 응답의 서재 목록이 그려 둔 목록과 다르면(옮겨 온 서재, 되돌아온 서재, 다른 곳에서 지운 서재) 사이드바를 다시 그린다.
// 서버 변경 알림(library_auto_refresh.js)과 스캔 활동이 멈출 때(scan_activity_status.js) 이 비교로 목록이 바뀐 것을 안다.
// 사이드바를 그린 직후의 수 요청(refreshCountsAfterPaint)은 방금 받은 목록이라 비교하지 않는다(checkList: false).
export async function refreshLibraryCounts(type = state.currentLibraryType, { checkList = true } = {}) {
  const request = fetchAndPaintLibraryCounts(type, checkList);
  latestCountsRequest = request;
  return request;
}

// 이 종류를 마지막 사이드바 요청으로 그렸고, 그 목록과 받은 목록의 서재가 다른지. 그리는 중이거나 그리지 못했으면 비교하지 않는다.
function libraryListChanged(type, sectionId, libraries) {
  if (!shownLibraries || shownLibraries.type !== type || shownLibraries.sectionId !== sectionId
      || shownLibraries.token !== sidebarLoadToken) return false;
  const ids = (libraries || []).map(lib => String(lib.id));
  return ids.length !== shownLibraries.ids.size || ids.some(id => !shownLibraries.ids.has(id));
}

async function fetchAndPaintLibraryCounts(type, checkList) {
  const token = ++countsRequestToken;
  const sidebarToken = sidebarLoadToken;
  const sectionId = state.currentLibrarySectionId;
  const data = await api.fetchLibraries(type);
  if (!data.success) throw new Error('카테고리 개수 조회 실패');
  if (token !== countsRequestToken || sidebarToken !== sidebarLoadToken
      || type !== state.currentLibraryType || sectionId !== state.currentLibrarySectionId) return false;
  // DB가 바빠 수를 세지 못하면 서버는 200, degraded: true, 빈 libraries와 Retry-After로 답한다(media_library_routes.py).
  // 그릴 수가 없으니 배지는 그대로 두고 'degraded'를 돌려준다. 참 값이라 스캔 알림(library_auto_refresh.js)과
  // 휴지통(settings_trash.js)은 전과 같이 받고, 사이드바를 그린 뒤의 수 요청만 이것을 실패로 보고 다시 받는다.
  // 유형 목록만 못 읽은 응답도 degraded: true지만 수가 다 있으므로 아래에서 그대로 그린다.
  if (data.degraded === true && !(data.libraries || []).some(lib => lib.book_count !== undefined)) return 'degraded';
  const counts = new Map((data.libraries || []).map(lib => [String(lib.id), Number(lib.book_count || 0)]));
  const trashCounts = new Map((data.libraries || []).filter(lib => lib.trash_count != null).map(lib => [String(lib.id), Number(lib.trash_count)]));
  if (data.degraded !== true) knownLibraryCounts.set(type + ':' + (sectionId ?? ''), { counts, trashCounts });
  countsPaintedToken = token;
  document.querySelectorAll('[data-type="custom"][data-category-id]').forEach(item => {
    const count = counts.get(item.dataset.categoryId);
    if (count === undefined) return;
    const trashCount = trashCounts.get(item.dataset.categoryId);
    if (trashCount !== undefined) {
      item.querySelector('.category-trash-badge')?.remove();
      if (trashCount > 0) item.querySelector('.category-scan-spinner')?.insertAdjacentHTML('beforebegin', trashBadgeHtml(item.dataset.categoryId,trashCount,type,item.dataset.name));
    }
    let badge = item.querySelector('.category-count-badge');
    if (count <= 0) { badge?.remove(); return; }
    if (!badge) {
      const container = item.querySelector('.category-scan-spinner')?.parentElement;
      if (!container) return;
      badge = document.createElement('span');
      badge.className = 'category-count-badge';
      container.prepend(badge);
    }
    badge.textContent = formatCompactCount(count);
    badge.title = count.toLocaleString();
  });
  // 일부만 받은 응답은 목록이 온전한지 모르므로 비교하지 않는다.
  if (checkList && data.degraded !== true && libraryListChanged(type, sectionId, data.libraries)) {
    window.dispatchEvent(new CustomEvent('kiwiki:libraries-changed', { detail: { type } }));
    await loadLibraries();
  }
  return true;
}
window.refreshLibraryCounts = refreshLibraryCounts;

// 사이드바를 그린 뒤 따로 받는 서재 수로 배지를 그리지 못하면 배지 없이 남지 않게 잠시 뒤 두 번까지 다시 받는다.
// 요청이 실패한 경우, 서버가 바빠 수 없이 답한 경우, 기다리는 사이 다른 곳(스캔 알림, 휴지통)이 더 새 수 요청을
// 시작해 이 응답을 버린 경우다. 서버가 알려 주는 Retry-After(1초)보다 늦게 보낸다.
// 그 사이 사이드바를 다시 그렸거나 종류를 바꿨거나 더 새 수 요청이 배지를 그렸으면 그만둔다. 더 새 요청이 실패하거나
// 바쁨 응답을 받았으면 그만두지 않는다. 스캔 알림은 바쁨 응답도 끝난 것으로 치고(library_auto_refresh.js)
// 휴지통은 실패를 콘솔에만 남겨서, 그대로 두면 아무도 다시 받지 않는다.
// 수는 볼 수 있는 책을 모두 세는 무거운 요청이라 횟수를 늘리지 않고, 다른 수 요청이 기다리는 중에는 겹쳐 보내지 않는다.
const COUNTS_RETRY_DELAYS_MS = [4000, 15000];

async function refreshCountsAfterPaint(type, attempt = 0) {
  const sidebarToken = sidebarLoadToken;
  const request = refreshLibraryCounts(type, { checkList: false });
  // refreshLibraryCounts는 응답을 기다리기 전에 요청 번호를 올린다. 이 시도의 번호를 바로 적어 둔다.
  // 실패한 뒤에 읽으면, 기다리는 사이 다른 곳이 시작한 요청의 번호를 이 시도의 것으로 잘못 알게 된다.
  const countsToken = countsRequestToken;
  let result = false;
  try {
    result = await request;
    if (result === 'degraded') console.warn('[Category] Library counts busy, retrying later');
  } catch (error) {
    console.warn('[Category] Failed to fetch library counts:', error);
  }
  if (result === true) return true;
  const delay = COUNTS_RETRY_DELAYS_MS[attempt];
  if (delay !== undefined && countsStillMissing(type, sidebarToken, countsToken)) {
    setTimeout(() => { void retryCountsAfterPaint(type, attempt + 1, sidebarToken, countsToken); }, delay);
  }
  return false;
}

// 이 시도를 시작할 때의 사이드바와 종류가 그대로이고, 이 시도(countsToken) 뒤의 수 요청도 배지를 그리지 않았는지.
function countsStillMissing(type, sidebarToken, countsToken) {
  return sidebarToken === sidebarLoadToken && type === state.currentLibraryType && countsPaintedToken < countsToken;
}

async function retryCountsAfterPaint(type, attempt, sidebarToken, countsToken) {
  // 이 시도 뒤에 다른 곳이 시작한 수 요청이 아직 기다리는 중이면 끝날 때까지 기다렸다가 그 결과를 본다.
  for (let newest = countsToken; newest !== countsRequestToken && countsStillMissing(type, sidebarToken, countsToken);) {
    newest = countsRequestToken;
    await latestCountsRequest.catch(() => {});
  }
  if (countsStillMissing(type, sidebarToken, countsToken)) void refreshCountsAfterPaint(type, attempt);
}

function getLegacyCustomOrderStorageKey(libraryType) {
  return `libraries_order_${libraryType}`;
}

function getMixedOrderStorageKey(libraryType) {
  return `libraries_order_mixed_${libraryType}`;
}

function getMovableCategoryItems(sidebar) {
  if (!sidebar) return [];
  return Array.from(sidebar.children).filter((el) => el.matches('li[data-type="custom"], li[data-type="plugin"]'));
}

function getMovableCategoryToken(el) {
  if (!el || !el.dataset) return '';
  const type = String(el.dataset.type || '').trim();
  if (type === 'plugin') {
    const pluginId = String(el.dataset.pluginId || '').trim();
    if (!pluginId) return '';
    return `plugin:${pluginId}`;
  }

  const customId = String(el.dataset.id || '').trim();
  if (!customId) return '';
  return `custom:${customId}`;
}

function applySavedMixedOrder(sidebar) {
  if (!sidebar) return;

  let savedOrder = [];
  try {
    savedOrder = JSON.parse(localStorage.getItem(getMixedOrderStorageKey(state.currentLibraryType)) || '[]');
  } catch (_) {
    savedOrder = [];
  }
  if (!Array.isArray(savedOrder) || savedOrder.length === 0) return;

  const movableItems = getMovableCategoryItems(sidebar);
  if (movableItems.length === 0) return;

  const itemByToken = new Map();
  movableItems.forEach((el) => {
    const token = getMovableCategoryToken(el);
    if (token) itemByToken.set(token, el);
  });

  const ordered = [];
  savedOrder.forEach((token) => {
    if (itemByToken.has(token)) {
      ordered.push(itemByToken.get(token));
      itemByToken.delete(token);
    }
  });

  if (itemByToken.size > 0) {
    // 신규 항목은 현재 렌더 순서(custom -> plugin fallback)를 유지
    movableItems.forEach((el) => {
      const token = getMovableCategoryToken(el);
      if (token && itemByToken.has(token)) {
        ordered.push(el);
        itemByToken.delete(token);
      }
    });
  }

  const systemItems = Array.from(sidebar.querySelectorAll('li[data-type="system"]'));
  if (systemItems.length === 0) return;

  ordered.forEach((el) => el.remove());
  const groupItems = Array.from(sidebar.children).filter((el) => el.matches('li[data-library-group-id]'));
  let insertAfterEl = groupItems[groupItems.length - 1] || systemItems[systemItems.length - 1];
  ordered.forEach((el) => {
    insertAfterEl.after(el);
    insertAfterEl = el;
  });
}

function isCurrentUserAdmin() {
  const user = state.currentUser || window.currentUser || {};
  return String(user.role || '').trim().toLowerCase() === 'admin';
}

// The 'Statistics' entry needs the admin switch and the account's own sidebar choice.
function isStatsMenuVisible() {
  return state.statsEnabled !== false && state.showSidebarStats !== false;
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

const _compactCountFormatter = (typeof Intl !== 'undefined' && Intl.NumberFormat)
  ? new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 0 })
  : null;

function formatCompactCount(n) {
  const value = Number(n) || 0;
  if (_compactCountFormatter) return _compactCountFormatter.format(value);
  return value.toLocaleString();
}

function renderLibraryItem(lib, isPinned) {
  const isActive = String(state.currentLibraryId) === String(lib.id) ? 'active' : '';
  const draggableAttr = !isPinned ? 'draggable="true"' : '';
  const safeName = escapeHtml(lib.name || '');
  const safePath = escapeHtml(lib.physical_path || '');
  const safeRclone = escapeHtml(lib.rclone_rc_url || '');
  const safeIcon = escapeHtml(lib.icon || 'fa-book');
  const safeColor = escapeHtml(lib.color || '#94a3b8');
  const contentKind = escapeHtml(lib.content_kind || 'unspecified');
  const libraryType = escapeHtml(state.currentLibraryType || 'general');
  const hideCover = Number(lib.hide_cover || 0) ? 1 : 0;
  const hideTitle = Number(lib.hide_title || 0) ? 1 : 0;
  const useFolderCover = Number(lib.use_folder_cover || 0) ? 1 : 0;
  const coverAspectRatio = normalizeCoverAspectRatio(lib.cover_aspect_ratio);
  const groupId = lib.group_id == null ? '' : String(lib.group_id);
  const safeGdriveCopyRemote = escapeHtml(lib.gdrive_copy_remote || '');
  const safeGdriveViewMirrorPath = escapeHtml(lib.gdrive_view_local_mirror_path || '');
  const bookCount = Number(lib.book_count || 0);
  const countBadgeHtml = bookCount > 0
    ? `<span class="category-count-badge" title="${bookCount.toLocaleString()}">${formatCompactCount(bookCount)}</span>`
    : '';
  // 스캔 표시는 이름 있는 그림으로 두고 안의 아이콘은 숨긴다(아이콘 글자가 사이드바 항목 이름에 섞이지 않는다).
  const scanningTitle = escapeHtml(i18n.t('notify.scan.running.library_scan', '서재 스캔 진행 중'));
  const trashHtml = trashBadgeHtml(lib.id,Number(lib.trash_count || 0),state.currentLibraryType,lib.name);
  return `<li class="menu-item ${isActive}" data-type="custom" data-role="sidebar-category-dynamic" data-id="${lib.id}" data-category-id="${lib.id}" data-name="${safeName}" data-path="${safePath}" data-remote="${lib.is_remote || 0}" data-rclone-url="${safeRclone}" data-icon="${safeIcon}" data-color="${safeColor}" data-hide-cover="${hideCover}" data-hide-title="${hideTitle}" data-use-folder-cover="${useFolderCover}" data-content-kind="${contentKind}" data-cover-aspect-ratio="${coverAspectRatio}" data-group-id="${groupId}" data-gdrive-copy-remote="${safeGdriveCopyRemote}" data-gdrive-view-local-mirror-path="${safeGdriveViewMirrorPath}" ${draggableAttr} style="display: flex; align-items: center; justify-content: space-between; gap: 0.4rem;"><span style="display: inline-flex; align-items: center; gap: 0.6rem; min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis;"><i aria-hidden="true" class="fa-solid ${safeIcon}" style="color: ${safeColor}; flex-shrink: 0;"></i><span class="sidebar-bare-label" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${safeName}</span></span><div style="display: inline-flex; align-items: center; gap: 0.4rem; flex-shrink: 0;">${countBadgeHtml}${trashHtml}<span class="category-scan-spinner" role="img" style="display:none; color:var(--app-accent-text); font-size:0.75rem;" title="${scanningTitle}"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i></span></div></li>`;
}

function renderPluginItem(cp) {
  const catId = cp.category_id;
  const isActive = String(state.currentLibraryId) === String(catId) ? 'active' : '';
  const safeTitle = escapeHtml(cp.title || cp.name);
  const safeIcon = escapeHtml(cp.icon || 'fa-puzzle-piece');
  return `<li class="menu-item ${isActive}" data-type="plugin" data-role="sidebar-category-dynamic" id="category-${catId}" data-id="${catId}" data-category-id="${catId}" data-plugin-id="${cp.id}"><i aria-hidden="true" class="${safeIcon}" style="color: #38bdf8;"></i> ${safeTitle}</li>`;
}

// Keep the user's preference separate from temporary expansion for an active page.
const HOME_SUB_COLLAPSED_STORAGE_KEY = 'sidebar_home_sub_collapsed';

function isHomeSubCollapsedPreferred() {
  try {
    return localStorage.getItem(HOME_SUB_COLLAPSED_STORAGE_KEY) !== 'false';
  } catch (_) {
    return true;
  }
}

function applyHomeSubCollapsed(sidebar, collapsed = isHomeSubCollapsedPreferred()) {
  if (!sidebar) return;
  const effective = collapsed && !sidebar.querySelector('.sidebar-home-sub.active');
  sidebar.classList.toggle('home-sub-collapsed', effective);
  sidebar.querySelector('[data-role="sidebar-home-sub-toggle"]')?.setAttribute('aria-expanded', effective ? 'false' : 'true');
}

function getGroupCollapsedStorageKey(groupId) {
  return `library_group_collapsed_${state.currentLibraryType}_${groupId}`;
}

// selectCategory()가 사이드바 렌더링 이후(loadLibraries()가 그룹 접힘 상태를 저장된
// localStorage 값만으로 결정한 뒤) 실제 활성 카테고리를 복원할 때 호출된다. loadLibraries()
// 렌더 시점엔 아직 state.currentLibraryId가 최종 값으로 갱신되지 않아 containsActive 판정이
// 항상 false로 나오므로, 활성 카테고리가 이전에 접혀있던 그룹 안에 있으면 그룹 자체는 계속
// collapsed로 렌더된다 - 항목엔 .active가 붙지만 CSS(.collapsed .sidebar-library-group-items)로
// 화면엔 안 보이는 버그. 여기서 그 그룹을 강제로 펼쳐 해소한다.
export function expandGroupContainingCategory(categoryId) {
  if (!categoryId) return;
  const activeItem = document.querySelector(`#sidebar-categories [data-category-id="${categoryId}"]`);
  if (!activeItem) return;
  if (activeItem.classList.contains('sidebar-home-sub')) {
    applyHomeSubCollapsed(activeItem.closest('#sidebar-categories'), false);
    return;
  }
  const groupContainer = activeItem.closest('.sidebar-library-group');
  if (!groupContainer || !groupContainer.classList.contains('collapsed')) return;
  groupContainer.classList.remove('collapsed');
  const toggle = groupContainer.querySelector('[data-role="sidebar-group-toggle"]');
  toggle?.setAttribute('aria-expanded', 'true');
  const groupId = groupContainer.dataset.libraryGroupId;
  if (groupId) {
    localStorage.setItem(getGroupCollapsedStorageKey(groupId), 'false');
  }
}

/**
 * Plex 스타일 사이드바 "더 보기" 제어
 * - 총 카테고리 항목 수 >= SIDEBAR_MORE_THRESHOLD 일 때 (THRESHOLD-1)번째 항목 이후를 접어서 보여줌
 * - 활성 카테고리가 숨겨지는 영역에 있으면 자동 전개
 * - localStorage(sidebar_more_expanded)로 상태 기억
 */
export function applySidebarShowMore(sidebar, currentLibraryId) {
  if (!sidebar) return;

  // 기존 "더 보기" / "접기" 버튼 제거
  sidebar.querySelectorAll('[data-role="sidebar-show-more"]').forEach(el => el.remove());

  if (sidebar.querySelector('[data-type="group"]')) {
    sidebar.querySelectorAll('li[data-role="sidebar-category-dynamic"]').forEach(item => item.style.removeProperty('display'));
    return;
  }

  // Home children have their own collapse control and must not consume the limit.
  const items = Array.from(sidebar.querySelectorAll('li[data-role="sidebar-category-dynamic"]:not(.sidebar-home-sub)'));
  sidebar.querySelectorAll('li.sidebar-home-sub').forEach(item => item.style.removeProperty('display'));
  const total = items.length;

  if (total < SIDEBAR_MORE_THRESHOLD) {
    // 15개 미만이면 모두 노출하고 종료
    items.forEach(item => { item.style.display = ''; });
    return;
  }

  const savedExpanded = localStorage.getItem('sidebar_more_expanded') === 'true';

  // 활성 카테고리가 숨겨질 영역에 있으면 자동 전개
  const activeItem = currentLibraryId
    ? sidebar.querySelector(`[data-category-id="${currentLibraryId}"]`)
    : null;
  const activeIdx = activeItem ? items.indexOf(activeItem) : -1;
  const forceExpand = activeIdx >= SIDEBAR_MORE_THRESHOLD - 1;

  const expanded = savedExpanded || forceExpand;
  const visibleCount = SIDEBAR_MORE_THRESHOLD - 1; // 14개까지 노출

  items.forEach((item, idx) => {
    if (idx >= visibleCount && !expanded) {
      item.style.display = 'none';
    } else {
      // style.display를 완전히 제거하면 HTML의 인라인 style="display: flex"가 자연스럽게 복원됨
      item.style.removeProperty('display');
    }
  });

  // "더 보기" / "접기" 버튼 생성
  // data-type="system"을 부여하여 Sortable.js filter에 걸리도록 하여 드래그 간섭 방지
  const moreBtn = document.createElement('li');
  moreBtn.className = 'menu-item sidebar-more-btn';
  moreBtn.dataset.role = 'sidebar-show-more';
  moreBtn.dataset.type = 'system';  // Sortable filter 제외 등록
  const hiddenCount = total - visibleCount;
  if (expanded) {
    moreBtn.innerHTML = `<i aria-hidden="true" class="fa-solid fa-chevron-up"></i> <span>접기</span>`;
    sidebar.appendChild(moreBtn);
  } else {
    moreBtn.innerHTML = `<span>더 보기 (${hiddenCount})</span> <i aria-hidden="true" class="fa-solid fa-chevron-right"></i>`;
    // visibleCount - 1번째 항목 바로 뒤에 삽입
    const insertAfter = items[visibleCount - 1];
    if (insertAfter && insertAfter.parentNode) {
      insertAfter.after(moreBtn);
    } else {
      sidebar.appendChild(moreBtn);
    }
  }
  normalizeSidebarBareLabels(moreBtn);
}

// 사이드바가 접힘(아이콘 전용 레일) 상태일 때는 가상 그룹의 하위 카테고리들이 CSS로
// 완전히 숨겨져 있어(style.css .library-sidebar.collapsed .sidebar-library-group-items)
// 그룹 아이콘을 눌러도 펼칠 공간이 없다. 대신 그룹 아이콘 옆에 하위 카테고리 목록을
// 보여주는 플라이아웃 팝업을 띄운다. 원본 목록(Sortable.js 드래그 바인딩이 걸린)은 건드리지
// 않고 내용만 복제해서 보여주며, 클릭은 기존 전역 delegation(sidebar-category-dynamic)이
// data-category-id만 보고 그대로 처리해준다.
let sidebarGroupFlyoutEl = null;

function closeSidebarGroupFlyout() {
  if (sidebarGroupFlyoutEl) {
    sidebarGroupFlyoutEl.remove();
    sidebarGroupFlyoutEl = null;
    document.removeEventListener('click', handleSidebarGroupFlyoutOutsideClick, true);
    document.removeEventListener('keydown', handleSidebarGroupFlyoutEscape, true);
  }
}

function handleSidebarGroupFlyoutOutsideClick(event) {
  if (!sidebarGroupFlyoutEl) return;
  if (sidebarGroupFlyoutEl.contains(event.target)) return;
  if (event.target.closest && event.target.closest('[data-role="sidebar-group-toggle"]')) return;
  closeSidebarGroupFlyout();
}

function handleSidebarGroupFlyoutEscape(event) {
  if (event.key === 'Escape') closeSidebarGroupFlyout();
}

function openSidebarGroupFlyout(groupToggle, groupContainer) {
  const wasOpenForSameGroup = sidebarGroupFlyoutEl && sidebarGroupFlyoutEl.dataset.groupId === groupToggle.dataset.id;
  closeSidebarGroupFlyout();
  if (wasOpenForSameGroup) return; // 같은 그룹 아이콘을 다시 누르면 닫기만 함

  const itemsList = groupContainer.querySelector('.sidebar-library-group-items');
  if (!itemsList) return;

  const flyout = document.createElement('div');
  flyout.className = 'sidebar-group-flyout';
  flyout.dataset.groupId = groupToggle.dataset.id;

  const title = document.createElement('div');
  title.className = 'sidebar-group-flyout-title';
  title.textContent = groupToggle.dataset.name || '';
  flyout.appendChild(title);

  const list = document.createElement('ul');
  list.className = 'sidebar-menu sidebar-group-flyout-list';
  list.innerHTML = itemsList.innerHTML;
  // 원본 목록과 id가 중복되지 않도록 복제본에서는 id를 제거 (클릭 처리는 data-category-id로 충분)
  list.querySelectorAll('[id]').forEach((el) => el.removeAttribute('id'));
  flyout.appendChild(list);

  document.body.appendChild(flyout);

  // 하위 카테고리가 많으면 화면 아래를 침범하니, 항목 5개 높이로 캡을 걸고 그 이상은 스크롤
  const MAX_VISIBLE_ITEMS = 5;
  const firstItem = list.children[0];
  if (firstItem && list.children.length > MAX_VISIBLE_ITEMS) {
    const itemHeight = firstItem.getBoundingClientRect().height;
    const gap = Number.parseFloat(getComputedStyle(list).rowGap || getComputedStyle(list).gap || '0') || 0;
    list.style.maxHeight = `${itemHeight * MAX_VISIBLE_ITEMS + gap * (MAX_VISIBLE_ITEMS - 1)}px`;
    list.style.overflowY = 'auto';
  }

  const rect = groupToggle.getBoundingClientRect();
  const flyoutRect = flyout.getBoundingClientRect();
  let top = rect.top;
  if (top + flyoutRect.height > window.innerHeight - 8) {
    top = Math.max(8, window.innerHeight - flyoutRect.height - 8);
  }
  flyout.style.top = `${top}px`;
  flyout.style.left = `${rect.right + 8}px`;

  sidebarGroupFlyoutEl = flyout;

  // 플라이아웃 안의 항목 클릭 시(선택 처리는 전역 delegation이 하고) 팝업만 닫아준다
  flyout.addEventListener('click', (event) => {
    if (event.target.closest('[data-role="sidebar-category-dynamic"]')) {
      closeSidebarGroupFlyout();
    }
  });

  // 다음 tick에 바인딩해야 지금 이 클릭 이벤트 자체가 바로 outside-click으로 잡히지 않는다
  window.setTimeout(() => {
    document.addEventListener('click', handleSidebarGroupFlyoutOutsideClick, true);
    document.addEventListener('keydown', handleSidebarGroupFlyoutEscape, true);
  }, 0);
}

// 아이콘 뒤에 붙는 라벨 텍스트가 <span>이 아니라 그냥 텍스트 노드로 있는 항목이 많다
// (예: "<i class='...'></i> ${title}"). 접힘(아이콘 레일) 모드에서 이 텍스트를 감출 때
// CSS만으로는 텍스트 노드를 선택할 수 없어 지금까지 font-size:0 트릭을 썼는데, 공백
// 텍스트 노드(아이콘과 라벨 사이 띄어쓰기)가 폭을 조금이라도 차지해 아이콘이 중앙에서
// 미묘하게 밀려 보이는 문제가 있었다. 그래서 렌더링 시점에 한 번, 의미 없는 공백은
// 아예 제거하고(아이콘-라벨 간격은 이미 flex gap이 담당) 실제 라벨 텍스트는 <span>으로
// 감싸서 display:none으로 완전히(폭 0으로) 감출 수 있게 정규화한다.
function normalizeSidebarBareLabels(root) {
  if (!root) return;
  const targets = root.querySelectorAll('.menu-item, .menu-item > span, .sidebar-group-header, .sidebar-group-header > span, .sidebar-more-btn');
  targets.forEach((el) => {
    Array.from(el.childNodes).forEach((node) => {
      if (node.nodeType !== Node.TEXT_NODE) return;
      if (!node.textContent.trim()) {
        node.remove();
        return;
      }
      const span = document.createElement('span');
      span.className = 'sidebar-bare-label';
      span.textContent = node.textContent.trim();
      node.replaceWith(span);
    });
  });
}

function initDynamicSidebarDelegation() {
  if (window.__dynamicSidebarDelegationBound) return;
  console.log('[Category-Delegation] initDynamicSidebarDelegation() 바인딩 완료');

  document.addEventListener('click', (event) => {
    const rawTarget = event && event.target && typeof event.target.closest === 'function' ? event.target : null;
    if (!rawTarget) return;

    const addBtn = rawTarget.closest('[data-role="sidebar-add-library"]');
    if (addBtn) {
      console.log('[Category-Delegation] + (카테고리 추가) 버튼 감지됨:', addBtn, 'rawTarget:', rawTarget);
      event.preventDefault();
      event.stopPropagation();
      if (typeof triggerAddLibrary === 'function') {
        console.log('[Category-Delegation] triggerAddLibrary() 모듈 함수 직접 호출');
        triggerAddLibrary();
      } else if (typeof window.triggerAddLibrary === 'function') {
        console.log('[Category-Delegation] window.triggerAddLibrary() 전역 함수 호출');
        window.triggerAddLibrary();
      } else {
        console.error('[Category-Delegation] Error: triggerAddLibrary 함수를 찾을 수 없습니다!');
      }
      return;
    }

    const addGdriveCopyBtn = rawTarget.closest('[data-role="sidebar-add-gdrive-copy"]');
    if (addGdriveCopyBtn) {
      event.preventDefault();
      event.stopPropagation();
      if (typeof window.triggerAddGdriveCopy === 'function') {
        window.triggerAddGdriveCopy();
      }
      return;
    }

    const addGroupBtn = rawTarget.closest('[data-role="sidebar-add-library-group"]');
    if (addGroupBtn) {
      event.preventDefault();
      event.stopPropagation();
      triggerAddLibraryGroup();
      return;
    }

    const groupToggle = rawTarget.closest('[data-role="sidebar-group-toggle"]');
    if (groupToggle) {
      event.preventDefault();
      event.stopPropagation();
      const groupContainer = groupToggle.closest('[data-library-group-id]');
      const sidebarEl = document.querySelector('.library-sidebar');

      // 아이콘 전용 레일(접힘) 상태에선 하위 카테고리를 펼칠 공간이 없으니 플라이아웃 팝업으로 대신 보여준다
      if (sidebarEl && sidebarEl.classList.contains('collapsed')) {
        if (groupContainer) openSidebarGroupFlyout(groupToggle, groupContainer);
        return;
      }

      const groupId = groupToggle.dataset.id;
      const isCollapsed = groupContainer?.classList.toggle('collapsed') || false;
      groupToggle.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
      localStorage.setItem(getGroupCollapsedStorageKey(groupId), isCollapsed ? 'true' : 'false');
      return;
    }

    const homeSubToggle = rawTarget.closest('[data-role="sidebar-home-sub-toggle"]');
    if (homeSubToggle) {
      event.preventDefault();
      event.stopPropagation();
      const sidebarEl = document.getElementById('sidebar-categories');
      if (!sidebarEl) return;
      const collapsed = !sidebarEl.classList.contains('home-sub-collapsed');
      try { localStorage.setItem(HOME_SUB_COLLAPSED_STORAGE_KEY, String(collapsed)); } catch (_) {}
      // An explicit click can collapse even the currently active child.
      sidebarEl.classList.toggle('home-sub-collapsed', collapsed);
      homeSubToggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      return;
    }

    const pinBtn = rawTarget.closest('[data-role="sidebar-pin-categories"]');
    if (pinBtn) {
      console.log('[Category-Delegation] 핀 고정 버튼 감지됨:', pinBtn);
      event.preventDefault();
      event.stopPropagation();
      toggleCategoryOrderPin();
      return;
    }

    // 더 보기 / 접기 버튼 클릭 처리
    const moreBtn = rawTarget.closest('[data-role="sidebar-show-more"]');
    if (moreBtn) {
      event.preventDefault();
      event.stopPropagation();
      const isExpanded = localStorage.getItem('sidebar_more_expanded') === 'true';
      localStorage.setItem('sidebar_more_expanded', isExpanded ? 'false' : 'true');
      const sidebarEl = document.getElementById('sidebar-categories');
      applySidebarShowMore(sidebarEl, state.currentLibraryId);
      return;
    }

    const trashButton = rawTarget.closest('[data-role="category-trash"]');
    if (trashButton) {
      event.preventDefault(); event.stopPropagation(); closeSidebarGroupFlyout();
      if (window.currentUser?.role !== 'admin') return;
      const libraryName = trashButton.closest('[data-category-id]')?.dataset.name || '';
      runAfterMobileSidebarClose(() => {
        window.setTrashLibraryFilter?.(trashButton.dataset.dbType,trashButton.dataset.libraryId,libraryName);
        selectCategory('settings', false, {settingsTab: 'trash'});
      });
      return;
    }
    const dynamicItem = rawTarget.closest('[data-role="sidebar-category-dynamic"]');
    if (dynamicItem) {
      const catId = dynamicItem.getAttribute('data-category-id') || dynamicItem.getAttribute('data-id') || 'home';
      console.log('[Category-Delegation] 동적 카테고리 항목 클릭 감지됨:', catId, dynamicItem);
      event.preventDefault();
      event.stopPropagation();
      // 플라이아웃 내부 항목 클릭은 이 캡처 단계 stopPropagation() 때문에 플라이아웃 자체의
      // 버블 단계 클릭 리스너(openSidebarGroupFlyout 참고)까지 이벤트가 도달하지 못해 닫히지
      // 않던 버그 - 카테고리 전환이 확정된 시점(여기)에서 직접 닫아준다.
      closeSidebarGroupFlyout();
      runAfterMobileSidebarClose(() => selectCategory(catId));
      return;
    }
  }, true);

  window.__dynamicSidebarDelegationBound = true;
}

// 서재 목록을 일부만 받았을 때(서버가 200과 degraded: true로 알림) 사이드바 위에 띄우는 안내.
// 받은 서재·그룹은 그대로 보여 주고, 정말 서재가 없는 경우와 구분되게 이유·문의 번호·'다시 시도'를 준다.
// 문의 번호는 이 안내에만 둔다. 설정의 서재 탭은 이 안내가 번호를 보이는 동안 자기 번호를 감춘다(settings/libraries.js).
const LIBRARIES_NOTICE_ID = 'sidebar-libraries-degraded';

// 설정의 서재 탭이 적어 둔 문의 번호를 감추거나 다시 보인다. 지우지 않고 감추므로, 이 안내가 나중에 번호 없이
// 다시 그려지거나(연결 끊김) 사라져도 그 탭의 번호가 다시 보인다. 한 화면에 번호는 한 번만 나온다.
function showSettingsLibrariesReference(visible) {
  document.querySelectorAll('#settings-tab-libraries .settings-library-status .app-state__ref').forEach(line => { line.hidden = !visible; });
}

// 목록 요청 자체가 실패했을 때(success: false)도 같은 안내를 쓴다. 그때 이유는 warning 대신 error에 있다.
function renderLibrariesNotice(sidebar, data, hasLibraries) {
  const existing = document.getElementById(LIBRARIES_NOTICE_ID);
  const focusWasInside = !!existing?.contains(document.activeElement);
  const failed = data?.success === false;
  if (data?.degraded !== true && !failed) {
    existing?.remove();
    showSettingsLibrariesReference(true);
    // '다시 시도'로 되살렸다면 사라진 버튼 대신 지금 보고 있는 메뉴 항목에 초점을 둔다.
    // 메뉴 항목에 초점을 줄 수 없으면(아직 tabindex가 없으면) 사이드바의 다른 버튼으로 옮긴다.
    if (focusWasInside) {
      [sidebar.querySelector('.menu-item.active'), ...sidebar.querySelectorAll('.menu-item, button')]
        .find(element => element && element.tabIndex >= 0 && element.getClientRects().length > 0)
        ?.focus({ preventScroll: true });
    }
    return;
  }
  const host = existing || document.createElement('div');
  if (!existing) {
    host.id = LIBRARIES_NOTICE_ID;
    host.className = 'sidebar-libraries-notice';
    sidebar.before(host);
  }
  const reference = errorReference(data);
  const block = renderState(host, {
    kind: 'warning',
    compact: true,
    titleKey: hasLibraries ? 'category.libraries_degraded' : 'category.libraries_unavailable',
    // 서버가 사용자 언어로 보낸 안내. 끝의 " [번호]"는 떼고 번호는 아래 한 줄로만 보여 준다.
    detailText: stripErrorReference(failed ? data.error : data.warning, reference),
    reference,
    actions: [{ id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', onClick: () => loadLibraries() }],
  });
  if (focusWasInside) block?.querySelector('.app-state__action')?.focus({ preventScroll: true });
  // 이 안내가 번호를 보이면 설정의 서재 탭이 먼저 적어 둔 번호를 감춘다. 번호 없이 그렸으면 그 번호를 다시 보인다.
  showSettingsLibrariesReference(!reference);
}

// 사이드바를 다시 그리면 포커스가 있던 버튼(고정 토글, 추가 버튼, 메뉴 항목)이 새 요소로 바뀐다.
// 다시 그리기 전에 그 조작을 찾을 선택자를 적어 두었다가, 다시 그린 뒤 같은 조작으로 포커스를 옮긴다.
function describeSidebarFocus(sidebar) {
  const active = document.activeElement;
  if (!active || active === sidebar || !sidebar.contains(active)) return null;
  const escape = value => (window.CSS?.escape ? window.CSS.escape(value) : String(value).replace(/["\\]/g, '\\$&'));
  if (active.id) return `#${escape(active.id)}`;
  const marks = ['data-role', 'data-id', 'data-category-id']
    .filter(name => active.hasAttribute(name))
    .map(name => `[${name}="${escape(active.getAttribute(name))}"]`);
  return marks.length ? active.localName + marks.join('') : null;
}

// 언어를 바꾸면 홈 줄 버튼(고정·그룹 추가·새 카테고리·하위 메뉴)의 이름만 다시 붙인다. 사이드바는 다시 그리지 않는다.
function relabelSidebarHomeControls() {
  const sidebar = document.getElementById('sidebar-categories');
  if (!sidebar || !window.i18n?.t) return;
  const pin = sidebar.querySelector('[data-role="sidebar-pin-categories"]');
  if (pin) pin.title = i18n.t(localStorage.getItem('category_order_pinned') !== 'false' ? 'category.pin_pinned' : 'category.pin_unpinned');
  const add = sidebar.querySelector('[data-role="sidebar-add-library"]');
  if (add) add.title = i18n.t('category.add_new_tooltip');
  const addGroup = sidebar.querySelector('[data-role="sidebar-add-library-group"]');
  if (addGroup) addGroup.title = i18n.t('category.add_group_tooltip', '그룹 추가');
  const sub = sidebar.querySelector('[data-role="sidebar-home-sub-toggle"]');
  if (sub) {
    const label = i18n.t('category.home_sub_toggle', '하위 메뉴 펼치기/접기');
    sub.title = label;
    sub.setAttribute('aria-label', label);
  }
  const copy = sidebar.querySelector('[data-role="sidebar-add-gdrive-copy"]');
  if (copy) {
    const label = i18n.t('modal.gdrive_copy_title', 'Drive에서 복사해오기 (실험적)');
    copy.title = label;
    copy.setAttribute('aria-label', label);
  }
}
if (typeof window !== 'undefined') window.addEventListener('kiwiki_language_changed', relabelSidebarHomeControls);

function restoreSidebarFocus(sidebar, selector) {
  if (!selector) return;
  const active = document.activeElement;
  if (active && active !== document.body && active.isConnected) return;
  sidebar.querySelector(selector)?.focus({ preventScroll: true });
}

export async function loadLibraries() {
  initDynamicSidebarDelegation();
  window.loadLibraries = loadLibraries;
  const sidebar = document.getElementById('sidebar-categories');
  if (!sidebar) return;
  const requestToken = ++sidebarLoadToken;
  const requestType = state.currentLibraryType;
  const requestSection = state.currentLibrarySectionId;
  const scope = requestType + ':' + (requestSection ?? '');
  if (sidebar.dataset.libraryScope && sidebar.dataset.libraryScope !== scope) {
    // Numeric IDs and group/kind choices belong to the collection that supplied them.
    closeSidebarGroupFlyout();
    hideFloatingMenu('library-context-menu');
    sidebar.querySelectorAll('[data-type="custom"], [data-type="plugin"], .sidebar-library-group, [data-role="sidebar-show-more"]')
      .forEach(item => item.remove());
    const add = sidebar.querySelector('[data-role="sidebar-add-library"]');
    if (add) add.disabled = true;
    state.libraryGroups = [];
    state.libraryKinds = [];
    document.getElementById(LIBRARIES_NOTICE_ID)?.remove();
  }
  sidebar.dataset.libraryType = requestType;
  sidebar.dataset.libraryScope = scope;
  try {
    // 두 요청 모두 이 시점 기준으로 즉시 병렬 발사한다 - category-plugins는 원래 라이브러리
    // 목록을 다 받은 "뒤에" 순차로 조회했는데, 세션(일반/성인/오디오북 등) 전환마다 이
    // 두 왕복이 그대로 직렬로 쌓여 체감 지연의 큰 축이었다. 실제 사용은 아래 그룹 렌더링
    // 시점이라 그때까지 기다렸다가 await해도 결과는 동일하다.
    // 서재 수는 볼 수 있는 책을 모두 세는 무거운 쿼리라 첫 그림을 막지 않게 빼고 받는다. 그리고 나서
    // refreshLibraryCounts()가 배지만 채운다(첫 화면은 이 목록을 기다려 앱을 보여 준다: tab_media_library.js).
    const librariesPromise = api.fetchLibraries(requestType, { counts: false });
    const categoryPluginsPromise = state.librarySectionsEnabled ? Promise.resolve(null)
      : fetch(`/api/media/category-plugins?type=${requestType}`)
      .then((res) => (res.ok ? res.json() : null))
      .catch((e) => {
        console.warn('[Category] Failed to fetch category plugins:', e);
        return null;
      });

    const [data, catPluginData] = await Promise.all([librariesPromise, categoryPluginsPromise]);
    if (requestToken !== sidebarLoadToken || requestType !== state.currentLibraryType
          || requestSection !== state.currentLibrarySectionId) return;
    if (data.success) {
      const degraded = data.degraded === true;
      const receivedLibraries = Array.isArray(data.libraries) ? data.libraries : [];
      const countsMissing = receivedLibraries.some(lib => lib.book_count === undefined);
      // DB가 바빠 서재를 하나도 못 받았는데 이 종류의 서재를 이미 보여 주고 있다면 지우지 않고 그대로 둔다.
      // (종류를 바꾸면 위에서 먼저 비우므로, 남아 있는 서재는 언제나 지금 종류의 것이다.)
      if (degraded && receivedLibraries.length === 0 && sidebar.querySelector('[data-type="custom"]')) {
        renderLibrariesNotice(sidebar, data, true);
        return;
      }
      // 수는 따로 받는다. 전에 받은 수가 있으면 그 수로 먼저 그려 배지가 깜박이지 않게 한다.
      const known = knownLibraryCounts.get(scope);
      if (known) {
        receivedLibraries.forEach((lib) => {
          const id = String(lib.id);
          if (lib.book_count === undefined && known.counts.has(id)) lib.book_count = known.counts.get(id);
          if (lib.trash_count === undefined && known.trashCounts.has(id)) lib.trash_count = known.trashCounts.get(id);
        });
      }
      // 일부만 받은 응답에 그룹이 빠져 있으면 알던 그룹을 지우지 않는다. 유형은 api.js가 알던 목록으로 채워 준다.
      if (Array.isArray(data.groups) || !degraded) state.libraryGroups = Array.isArray(data.groups) ? data.groups : [];
      state.libraryKinds = Array.isArray(data.kinds) ? data.kinds : [];
      const isPinned = localStorage.getItem('category_order_pinned') !== 'false';
      const pinBtnStyle = isPinned
        ? "color: var(--app-accent); transform: none;"
        : "color: var(--app-text-muted); transform: rotate(45deg);";
      const pinTitle = isPinned ? i18n.t('category.pin_pinned') : i18n.t('category.pin_unpinned');

      const isAdmin = isCurrentUserAdmin();
      const addBtnHtml = isAdmin
        ? `<button data-role="sidebar-add-library" style="background: none; border: none; color: var(--app-accent); cursor: pointer; padding: 0.2rem 0.4rem; font-size: 0.9rem; display: inline-flex; align-items: center; justify-content: center; border-radius: 4px;" title="${i18n.t('category.add_new_tooltip')}">
            <i class="fa-solid fa-plus" aria-hidden="true"></i>
          </button>`
        : '';
      const addGroupBtnHtml = isAdmin
        ? `<button data-role="sidebar-add-library-group" style="background: none; border: none; color: var(--app-accent); cursor: pointer; padding: 0.2rem 0.4rem; font-size: 0.9rem; display: inline-flex; align-items: center; justify-content: center; border-radius: 4px;" title="${escapeHtml(i18n.t('category.add_group_tooltip', '그룹 추가'))}">
            <i class="fa-solid fa-folder-plus" aria-hidden="true"></i>
          </button>`
        : '';
      const addGdriveCopyBtnHtml = (isAdmin && window.DEVELOP_MODE)
        ? `<button data-role="sidebar-add-gdrive-copy" style="background: none; border: none; color: #60a5fa; cursor: pointer; padding: 0.2rem 0.4rem; font-size: 0.9rem; display: inline-flex; align-items: center; justify-content: center; border-radius: 4px;" title="${escapeHtml(i18n.t('modal.gdrive_copy_title', 'Drive에서 복사해오기 (실험적)'))}" aria-label="${escapeHtml(i18n.t('modal.gdrive_copy_title', 'Drive에서 복사해오기 (실험적)'))}">
            <i class="fa-brands fa-google-drive" aria-hidden="true"></i>
          </button>`
        : '';
      
      const tHome = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.home', 'Home') : 'Home';
      const tHistory = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.history', '최근 읽은 도서') : '최근 읽은 도서';
      const tFavorite = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.favorite', '즐겨찾기') : '즐겨찾기';
      const tCollection = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.collection', '컬렉션') : '컬렉션';
      const tSmartRec = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.smart_recommend', '스마트 추천') : '스마트 추천';
      const tStats = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('sidebar.statistics', '통계') : '통계';
      const tPlugins = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.plugins', '플러그인') : '플러그인';
      const tAll = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.all', '전체보기') : '전체보기';
      const tHomeSubToggle = (window.i18n && typeof window.i18n.t === 'function') ? window.i18n.t('category.home_sub_toggle', '하위 메뉴 펼치기/접기') : '하위 메뉴 펼치기/접기';

      let html = `<li class="menu-item ${state.currentLibraryId === 'home' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-home" data-id="home" data-category-id="home" style="display: flex; justify-content: space-between; align-items: center; box-sizing: border-box;">
        <span style="display: inline-flex; align-items: center; gap: 0.6rem;"><span class="sidebar-home-label">${tHome}</span></span>
        <div style="display: inline-flex; align-items: center; gap: 0.4rem;">
          <button id="btn-pin-categories" data-role="sidebar-pin-categories" style="background: none; border: none; cursor: pointer; padding: 0.2rem 0.4rem; font-size: 0.9rem; display: inline-flex; align-items: center; justify-content: center; border-radius: 4px; ${pinBtnStyle}" title="${pinTitle}">
            <i class="fa-solid fa-thumbtack" aria-hidden="true"></i>
          </button>
          ${addGroupBtnHtml}
          ${addBtnHtml}
          ${addGdriveCopyBtnHtml}
          <button type="button" class="sidebar-home-sub-toggle" data-role="sidebar-home-sub-toggle" aria-expanded="true" title="${escapeHtml(tHomeSubToggle)}" aria-label="${escapeHtml(tHomeSubToggle)}"><i class="fa-solid fa-chevron-down" aria-hidden="true"></i></button>
        </div>
      </li>`;

      html += `<li class="menu-item ${state.currentLibraryId === 'history' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-history" data-id="history" data-category-id="history"><i aria-hidden="true" class="fa-solid fa-clock-rotate-left"></i> ${tHistory}</li>`;
      html += `<li class="menu-item ${state.currentLibraryId === 'favorite' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-favorite" data-id="favorite" data-category-id="favorite"><i aria-hidden="true" class="fa-solid fa-star" style="color: #eab308;"></i> ${tFavorite}</li>`;
      html += `<li class="menu-item ${state.currentLibraryId === 'collection' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-collection" data-id="collection" data-category-id="collection"><i aria-hidden="true" class="fa-solid fa-bookmark" style="color: var(--app-accent);"></i> ${tCollection}</li>`;
      if (state.smartRecommendEnabled !== false) {
        html += `<li class="menu-item ${state.currentLibraryId === 'smart_rec' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-smart-rec" data-id="smart_rec" data-category-id="smart_rec"><i aria-hidden="true" class="fa-solid fa-wand-magic-sparkles" style="color: #34d399;"></i> ${tSmartRec}</li>`;
      }
      // Built-in statistics: the admin switch (STATS_ENABLED) and the account's sidebar choice (SHOW_SIDEBAR_STATS).
      if (isStatsMenuVisible()) {
        html += `<li class="menu-item ${state.currentLibraryId === 'stats' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-stats" data-id="stats" data-category-id="stats"><i aria-hidden="true" class="fa-solid fa-chart-column" style="color: var(--app-accent);"></i> ${escapeHtml(tStats)}</li>`;
      }
      if (!state.librarySectionsEnabled) {
        const summaryTitle = window.i18n?.t?.('category.reading_summary') || '내 독서 요약';
        html += `<li class="menu-item ${state.currentLibraryId === 'reading_summary' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" data-id="reading_summary" data-category-id="reading_summary"><i aria-hidden="true" class="fa-solid fa-calendar-days"></i> ${escapeHtml(summaryTitle)}</li>`;
        const tTop100Comics = window.i18n?.t?.('top100.comics_title') || '만화 TOP 100';
        const tTop100Novel = window.i18n?.t?.('top100.novel_title') || '소설 TOP 100';
        html += `<li class="menu-item ${state.currentLibraryId === 'top100_comics' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-top100-comics" data-id="top100_comics" data-category-id="top100_comics"><i aria-hidden="true" class="fa-solid fa-trophy" style="color: #f59e0b;"></i> ${escapeHtml(tTop100Comics)}</li>`;
        html += `<li class="menu-item ${state.currentLibraryId === 'top100_novel' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-top100-novel" data-id="top100_novel" data-category-id="top100_novel"><i aria-hidden="true" class="fa-solid fa-crown" style="color: #c084fc;"></i> ${escapeHtml(tTop100Novel)}</li>`;
      }
      html += `<li class="menu-item ${state.currentLibraryId === 'plugins' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-plugins" data-id="plugins" data-category-id="plugins"><i aria-hidden="true" class="fa-solid fa-puzzle-piece" style="color: #38bdf8;"></i> ${tPlugins}</li>`;
      if (state.showSidebarCategoryAll !== false) {
        html += `<li class="menu-item ${state.currentLibraryId === 'all' ? 'active' : ''}" data-type="system" data-role="sidebar-category-dynamic" id="category-all" data-id="all" data-category-id="all"><i aria-hidden="true" class="fa-solid fa-layer-group"></i> ${tAll}</li>`;
      }
      
      if (data.libraries && data.libraries.length > 0) {
        const hasServerOrder = data.libraries.some((lib) => Number(lib.sort_order || 0) > 0);
        const savedOrderStr = localStorage.getItem(getLegacyCustomOrderStorageKey(state.currentLibraryType));
        if (!hasServerOrder && savedOrderStr) {
          try {
            const savedOrder = JSON.parse(savedOrderStr);
            data.libraries.sort((a, b) => {
              let idxA = savedOrder.indexOf(String(a.id));
              let idxB = savedOrder.indexOf(String(b.id));
              if (idxA === -1) idxA = 9999;
              if (idxB === -1) idxB = 9999;
              return idxA - idxB;
            });
          } catch(e) {
            console.error('Error parsing library order:', e);
          }
        }
      }

      const librariesByGroup = new Map();
      (data.libraries || []).forEach((lib) => {
        const groupKey = lib.group_id == null ? '' : String(lib.group_id);
        if (!librariesByGroup.has(groupKey)) librariesByGroup.set(groupKey, []);
        librariesByGroup.get(groupKey).push(lib);
      });

      // 동적 카테고리 레벨 플러그인 탭 - libraries와 이미 병렬로 요청해둔 결과를 여기서 받는다
      // (그룹 렌더링보다 먼저 수행해야 그룹 내부에 배치 가능)
      let categoryPlugins = [];
      if (catPluginData && catPluginData.success && Array.isArray(catPluginData.category_plugins)) {
        categoryPlugins = catPluginData.category_plugins;
      }

      const validGroupIds = new Set(state.libraryGroups.map((g) => String(g.id)));
      const pluginsByGroup = new Map();
      const ungroupedPlugins = [];
      categoryPlugins.forEach((cp) => {
        const groupKey = cp.group_id == null ? '' : String(cp.group_id);
        if (groupKey && validGroupIds.has(groupKey)) {
          if (!pluginsByGroup.has(groupKey)) pluginsByGroup.set(groupKey, []);
          pluginsByGroup.get(groupKey).push(cp);
        } else {
          ungroupedPlugins.push(cp);
        }
      });

      state.libraryGroups.forEach((group) => {
        const groupId = String(group.id);
        const groupLibraries = librariesByGroup.get(groupId) || [];
        const groupPlugins = pluginsByGroup.get(groupId) || [];
        if (!isAdmin && groupLibraries.length === 0 && groupPlugins.length === 0) return;
        const containsActive = groupLibraries.some((lib) => String(lib.id) === String(state.currentLibraryId))
          || groupPlugins.some((cp) => String(cp.category_id) === String(state.currentLibraryId));
        const isCollapsed = !containsActive && localStorage.getItem(getGroupCollapsedStorageKey(groupId)) === 'true';
        const safeGroupName = escapeHtml(group.name || '');
        const safeGroupIcon = escapeHtml(group.icon || 'fa-folder');
        const safeGroupColor = escapeHtml(group.color || 'var(--app-accent)');
        html += `<li class="sidebar-library-group${isCollapsed ? ' collapsed' : ''}" data-type="group-container" data-library-group-id="${groupId}">
          <button type="button" class="menu-item sidebar-group-header" data-type="group" data-role="sidebar-group-toggle" data-id="${groupId}" data-name="${safeGroupName}" aria-expanded="${isCollapsed ? 'false' : 'true'}">
            <span><i aria-hidden="true" class="fa-solid fa-chevron-down sidebar-group-chevron"></i><i aria-hidden="true" class="fa-solid ${safeGroupIcon}" style="color:${safeGroupColor};"></i>${safeGroupName}</span>
            <small>${groupLibraries.length + groupPlugins.length}</small>
          </button>
          <ul class="sidebar-library-group-items" data-group-id="${groupId}">${groupLibraries.map((lib) => renderLibraryItem(lib, isPinned)).join('')}${groupPlugins.map((cp) => renderPluginItem(cp)).join('')}</ul>
        </li>`;
        librariesByGroup.delete(groupId);
        pluginsByGroup.delete(groupId);
      });

      (librariesByGroup.get('') || []).forEach((lib) => {
        html += renderLibraryItem(lib, isPinned);
      });

      ungroupedPlugins.forEach((cp) => {
        html += renderPluginItem(cp);
      });

      // 이 요청이 대기하는 동안 더 최근 부문 전환이 시작됐다면, 지금 막 완성한 이
      // html은 이미 낡은 부문 것이므로 사이드바에 반영하지 않고 조용히 버린다.
      if (requestToken !== sidebarLoadToken || requestType !== state.currentLibraryType
          || requestSection !== state.currentLibrarySectionId) return;

      const focusedControl = describeSidebarFocus(sidebar);
      sidebar.innerHTML = html;
      shownLibraries = { type: requestType, sectionId: requestSection, token: requestToken, ids: new Set(receivedLibraries.map(lib => String(lib.id))) };
      sidebar.querySelectorAll('li[data-type="system"][data-category-id]:not(#category-home)').forEach(item => item.classList.add('sidebar-home-sub'));
      applyHomeSubCollapsed(sidebar);
      normalizeSidebarBareLabels(sidebar);
      applySavedMixedOrder(sidebar);
      const activeItem = Array.from(sidebar.querySelectorAll('.menu-item[data-category-id]'))
        .find((item) => String(item.getAttribute('data-category-id')) === String(state.currentLibraryId))
        || document.getElementById(`category-${state.currentLibraryId}`);
      state.currentLibraryHideCovers = !!(activeItem && activeItem.dataset && activeItem.dataset.type === 'custom' && activeItem.dataset.hideCover === '1');
      state.currentLibraryAspectRatio = resolveCoverAspectRatio(activeItem?.dataset, state.currentLibraryType);
      state.currentLibraryHideTitles = !!(activeItem && activeItem.dataset && activeItem.dataset.type === 'custom' && activeItem.dataset.hideTitle === '1');
      const detail = document.getElementById('book-detail-view');
      const showingDetail = detail && detail.getClientRects().length > 0 && state.detailLibraryId;
      updateCurrentCategoryIndicator(showingDetail ? state.detailLibraryId : state.currentLibraryId, showingDetail ? null : activeItem);
      bindSidebarContextMenu();
      bindDragAndDropEvents(!isPinned);
      // Sortable.js 초기화 이후에 "더 보기" 버튼 삽입해야 Sortable의 내부 상태와 충돌 없이 정상 동작함
      applySidebarShowMore(sidebar, state.currentLibraryId);
      renderLibrariesNotice(sidebar, data, receivedLibraries.length > 0);
      // 이벤트를 보내기 전에, 서랍의 포커스 감시(MutationObserver)보다 먼저 옮긴다.
      restoreSidebarFocus(sidebar, focusedControl);

      const orderedLibraries = Array.from(sidebar.querySelectorAll('li[data-type="custom"]'),
        item => ({ id: item.dataset.id, name: item.dataset.name }));
      window.dispatchEvent(new CustomEvent('kiwiki_libraries_loaded', {
        detail: {
          type: requestType,
          sectionId: requestSection,
          count: (!degraded || receivedLibraries.length) ? receivedLibraries.length : null,
          ...(degraded ? {} : { libraries: orderedLibraries }),
        },
      }));

      window.dispatchEvent(new CustomEvent('library:categories-rendered', {
        detail: {
          libraryType: state.currentLibraryType,
          currentLibraryId: state.currentLibraryId
        }
      }));
      // 수 없이 받은 목록이면 이제 수를 받는다. 기다리지 않는다(다음 사이드바 그리기나 종류 전환이 오면 그 응답은 버린다).
      if (countsMissing) {
        void refreshCountsAfterPaint(requestType);
      }
    } else {
      // 목록 요청이 실패했다(예: 503). 전에는 콘솔에만 남아 사이드바에 서재도 안내도 없었다.
      // 이미 보이는 이 종류의 서재는 그대로 두고, 이유·문의 번호·'다시 시도'를 띄운다.
      renderLibrariesNotice(sidebar, data, !!sidebar.querySelector('[data-type="custom"]'));
    }
  } catch (e) {
    console.error('라이브러리 목록 로드 실패:', e);
    // 연결이 끊긴 경우처럼 요청이 예외로 끝나도 같은 안내를 띄운다. 그 사이 다시 부른 요청이 있으면 그쪽에 맡긴다.
    // 이유 문구는 API 층이 번역해 준 실패(error_code가 있는 ApiRequestError)일 때만 보인다. 그리는 중에 난
    // 다른 예외의 원문(예: "Cannot read properties of null")은 콘솔에만 남긴다(detail/book_actions.js와 같은 규칙).
    if (e?.name !== 'AbortError' && requestToken === sidebarLoadToken && requestType === state.currentLibraryType) {
      renderLibrariesNotice(sidebar, { success: false, error: e?.error_code ? String(e.message || '') : '', error_id: e?.error_id || '' },
        !!sidebar.querySelector('[data-type="custom"]'));
    }
  }
}

export function toggleCategoryOrderPin() {
  const isPinned = localStorage.getItem('category_order_pinned') !== 'false';
  localStorage.setItem('category_order_pinned', isPinned ? 'false' : 'true');
  loadLibraries();
}

export function bindDragAndDropEvents(isEnabled) {
  const isAdmin = isCurrentUserAdmin();
  if (!isAdmin) {
    isEnabled = false;
  }
  const sidebar = document.getElementById('sidebar-categories');
  if (!sidebar) return;

  (sidebar._categorySortables || []).forEach((sortable) => sortable.destroy());
  sidebar._categorySortables = [];

  if (!isEnabled) return;

  if (typeof Sortable !== 'undefined') {
    const persistOnEnd = async (event) => {
      saveNewOrder();
      const draggedType = event.item?.dataset?.type;
      if (draggedType === 'custom') {
        await persistLibraryPositions(sidebar);
      } else if (draggedType === 'plugin') {
        await persistPluginGroupPositions(sidebar);
      } else if (draggedType === 'group-container') {
        await persistGroupPositions(sidebar);
      }
    };
    const allowCategoryMove = (event) => {
      const groupContainer = event.related?.closest?.('[data-library-group-id]');
      if (groupContainer?.classList.contains('collapsed')) {
        groupContainer.classList.remove('collapsed');
        const toggle = groupContainer.querySelector('[data-role="sidebar-group-toggle"]');
        toggle?.setAttribute('aria-expanded', 'true');
        localStorage.setItem(getGroupCollapsedStorageKey(groupContainer.dataset.libraryGroupId), 'false');
      }
      const targetIsGroup = event.to?.matches?.('.sidebar-library-group-items');
      const draggedType = event.dragged?.dataset?.type;
      if (draggedType === 'group-container') {
        // 그룹 자체는 다른 그룹 내부(하위 목록)로 들어갈 수 없음
        return !targetIsGroup;
      }
      return !(targetIsGroup && draggedType !== 'custom' && draggedType !== 'plugin');
    };

    sidebar._categorySortables.push(new Sortable(sidebar, {
      animation: 150,
      group: {name: 'library-categories', pull: true, put: true},
      draggable: 'li[data-type="custom"], li[data-type="plugin"], li[data-type="group-container"]',
      filter: 'li[data-type="system"]',
      preventOnFilter: false,
      onMove: allowCategoryMove,
      onEnd: persistOnEnd
    }));

    sidebar.querySelectorAll('.sidebar-library-group-items').forEach((groupList) => {
      sidebar._categorySortables.push(new Sortable(groupList, {
        animation: 150,
        group: {name: 'library-categories', pull: true, put: true},
        draggable: 'li[data-type="custom"], li[data-type="plugin"]',
        emptyInsertThreshold: 18,
        onMove: allowCategoryMove,
        onEnd: persistOnEnd
      }));
    });
  }
}

// 언어 팩 문구. 사전을 아직 못 읽었으면(키가 그대로 오면) 한국어 기본 문구를 쓴다.
function feedbackText(key, fallback, vars = {}) {
  const text = window.i18n?.t?.(key, vars);
  if (text && text !== key) return text;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? vars[name] : match));
}

// 서재·그룹·플러그인 위치를 저장하지 못했을 때의 알림 글: 무엇을 못 했는지, 서버가 준 까닭, 문의 번호.
function positionFailureText(error, key, fallback) {
  const failure = error?.failure;
  const reference = errorReference(failure);
  const reason = failure ? stripErrorReference(failure.error || '', reference) : (error?.error_code ? String(error.message || '') : '');
  const message = [feedbackText(key, fallback), reason.trim()].filter(Boolean).join(' ');
  return reference ? `${message}\n${feedbackText('common.error_reference_label', '문의 번호')}: ${reference}` : message;
}

async function persistLibraryPositions(sidebar) {
  const items = Array.from(sidebar.querySelectorAll('li[data-type="custom"]')).map((element) => {
    const groupContainer = element.closest('[data-library-group-id]');
    const groupId = groupContainer?.dataset?.libraryGroupId || null;
    element.dataset.groupId = groupId || '';
    return {id: element.dataset.id, group_id: groupId};
  });

  try {
    const result = await api.moveLibraries(items, state.currentLibraryType);
    if (!result.success) throw Object.assign(new Error('library positions not saved'), { failure: result });
    await loadLibraries();
  } catch (error) {
    alert(positionFailureText(error, 'category.library_position_failed', '서재 위치를 저장하지 못했습니다.'));
    await loadLibraries();
  }
}

async function persistGroupPositions(sidebar) {
  const items = Array.from(sidebar.querySelectorAll(':scope > li[data-type="group-container"]')).map((element) => ({
    id: element.dataset.libraryGroupId
  }));

  try {
    const result = await api.moveLibraryGroups(items, state.currentLibraryType);
    if (!result.success) throw Object.assign(new Error('group order not saved'), { failure: result });
    await loadLibraries();
  } catch (error) {
    alert(positionFailureText(error, 'category.group_order_failed', '그룹 순서를 저장하지 못했습니다.'));
    await loadLibraries();
  }
}

async function persistPluginGroupPositions(sidebar) {
  const items = Array.from(sidebar.querySelectorAll('li[data-type="plugin"]')).map((element) => {
    const groupContainer = element.closest('[data-library-group-id]');
    const groupId = groupContainer?.dataset?.libraryGroupId || null;
    return {plugin_id: element.dataset.pluginId, group_id: groupId};
  });

  try {
    const result = await api.assignPluginGroups(items, state.currentLibraryType);
    if (!result.success) throw Object.assign(new Error('plugin positions not saved'), { failure: result });
    await loadLibraries();
  } catch (error) {
    alert(positionFailureText(error, 'category.plugin_group_position_failed', '플러그인 위치를 저장하지 못했습니다.'));
    await loadLibraries();
  }
}

export function saveNewOrder() {
  const sidebar = document.getElementById('sidebar-categories');
  if (!sidebar) return;

  const customItems = Array.from(sidebar.children).filter((el) => el.matches('li[data-type="custom"]'));
  const legacyCustomOrder = Array.from(customItems).map(el => String(el.dataset.id));
  localStorage.setItem(getLegacyCustomOrderStorageKey(state.currentLibraryType), JSON.stringify(legacyCustomOrder));

  const movableItems = getMovableCategoryItems(sidebar);
  const mixedOrder = movableItems
    .map((el) => getMovableCategoryToken(el))
    .filter((token) => !!token);
  localStorage.setItem(getMixedOrderStorageKey(state.currentLibraryType), JSON.stringify(mixedOrder));
}
