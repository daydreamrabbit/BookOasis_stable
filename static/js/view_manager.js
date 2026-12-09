// view_manager.js – 화면(뷰) 상태 제어 및 렌더링 영역 전환 매니저
import { state } from './state.js';
import { clearViewerReportAction, showViewerReportAction } from './viewer/report_problem.js';
import { mountIndexScrollbar, unmountIndexScrollbar } from './index_scrollbar.js';
import { clearCoverTint } from './detail/cover_tint.js';
import { isTableModeActive, syncTableModeUi } from './table_view/mode.js';
import { createErrorReference, stripErrorReference } from './app_state.js';

/**
 * ────────────────────────────────────────────────────────
 * 📌 시스템 통합 뷰 매니저 (화면 전환 단일 통로)
 * ────────────────────────────────────────────────────────
 * @param {string} viewName - 활성화할 뷰 영역 ('dashboard' | 'grid' | 'detail')
 */
export function switchActiveView(viewName) {
  state.activeView = viewName;
  if (viewName !== 'detail') clearCoverTint();
  window.dispatchEvent(new CustomEvent('kiwiki:view-changing', { detail: { viewName } }));
  const dashboardView = document.getElementById('library-dashboard-view');
  const gridView = document.getElementById('books-grid-view');
  const detailView = document.getElementById('book-detail-view');
  const settingsView = document.getElementById('library-settings-view');
  const profileView = document.getElementById('user-profile-view');
  const pluginsView = document.getElementById('library-plugins-view');
  const customPluginView = document.getElementById('library-plugin-custom-view');
  const statsView = document.getElementById('library-stats-view');
  const top100View = document.getElementById('library-top100-view');
  const btnSort = document.getElementById('btn-lib-sort');
  const btnFilter = document.getElementById('btn-open-filter');
  const scanActivityWrap = document.querySelector('.scan-activity-wrap');

  console.log(`[View-Manager] Switching view to: ${viewName} (Current category: ${state.currentLibraryId})`);

  const libraryHeader = document.querySelector('.library-header');
  const searchCenter = document.querySelector('.library-search-center');
  const libraryControls = document.querySelector('.library-controls');
  const activeFilterBar = document.getElementById('active-filter-bar');
  // 검색창과 같은 줄에 있던 그룹모드가 별도 요소로 분리돼 있어 searchCenter와 함께 조율.
  // 세션탭(#library-type-toggle-group)은 "지금 어느 세션인지" 보여주는 유일한 지표라
  // 플러그인/설정 화면을 포함해 어떤 뷰에서도 숨기지 않는다 - 여기서 조율 대상에서 제외.
  const groupModeToggle = document.getElementById('group-mode-toggle-group');

  // 1. 모든 메인 뷰 컨테이너 숨김 초기화 (자식 뷰 겹침 방지 보장)
  const mainContent = document.querySelector('.library-main-content');
  if (mainContent) {
    Array.from(mainContent.children).forEach(child => {
      if (child.classList.contains('library-header') || child.id === 'active-filter-bar') return;
      child.style.display = 'none';
    });
  }

  if (dashboardView) dashboardView.style.display = 'none';
  if (gridView) gridView.style.display = 'none';
  if (detailView) detailView.style.display = 'none';
  if (settingsView) settingsView.style.display = 'none';
  if (profileView) profileView.style.display = 'none';
  if (pluginsView) pluginsView.style.display = 'none';
  if (customPluginView) customPluginView.style.display = 'none';
  if (statsView) statsView.style.display = 'none';
  if (top100View) top100View.style.display = 'none';
  
  unmountIndexScrollbar();

  // 설정/플러그인/개별 플러그인 화면에서도 전역 도서 검색을 사용할 수 있게 검색창은 유지한다.
  const hideLibrarySearch = false;
  const hideListOnlyControls = viewName === 'plugin_custom' || viewName === 'settings' || viewName === 'plugins' || viewName === 'profile' || viewName === 'stats' || viewName === 'top100';
  if (hideLibrarySearch) {
    if (searchCenter) searchCenter.style.display = 'none';
  } else if (searchCenter) {
    searchCenter.style.removeProperty('display');
  }

  // 설정·플러그인 화면에서는 목록 전용 필터/정렬만 감추고 스캔 현황은 유지한다.
  // 세 요소가 같은 .library-controls 안에 있으므로 부모 전체를 숨기면 스캔 현황도
  // 사라지는 문제가 생긴다.
  if (libraryControls) libraryControls.style.removeProperty('display');
  if (scanActivityWrap) scanActivityWrap.style.removeProperty('display');
  if (hideListOnlyControls) {
    if (btnFilter) btnFilter.style.display = 'none';
    if (btnSort) btnSort.style.display = 'none';
    if (groupModeToggle) groupModeToggle.style.display = 'none';
    if (activeFilterBar) activeFilterBar.style.display = 'none';
  } else {
    // display 값을 하드코딩하지 않고 인라인 override를 제거 - 데스크톱(flex)/모바일(grid) 미디어쿼리별
    // 실제 레이아웃이 다르므로, 특정 값을 강제하면 좁은 화면에서 레이아웃이 깨진다.
    if (libraryHeader) libraryHeader.style.removeProperty('display');
    if (btnFilter) btnFilter.style.display = 'flex';
    if (groupModeToggle) groupModeToggle.style.removeProperty('display');
    if (activeFilterBar) {
      const hasActiveFilters = (state.filterGenres || []).length > 0 || (state.filterTags || []).length > 0
        || (state.currentLibraryType !== 'video' && !!state.readFilter);
      activeFilterBar.style.display = hasActiveFilters ? 'flex' : 'none';
    }
  }

  // 2. 요청한 뷰 영역만 선택 활성화 및 정렬 버튼 조율
  switch (viewName) {
    case 'dashboard':
      syncTableModeUi();
      if (dashboardView) dashboardView.style.display = 'flex';
      if (btnSort) btnSort.style.display = 'none';
      if (groupModeToggle) groupModeToggle.style.display = 'none';
      break;

    case 'plugin_custom':
      if (customPluginView) {
        customPluginView.style.display = 'block';
        customPluginView.style.width = '100%';
      }
      if (btnSort) btnSort.style.display = 'none';
      break;
      
    case 'grid':
      syncTableModeUi();
      if (gridView) gridView.style.display = 'block';
      if (btnSort) {
        // 'history'(최근 읽은 도서), 'collection'(컬렉션), 'smart_rec'(스마트 추천) 카테고리에서는 정렬 버튼을 노출하지 않고 그 외 보관함에서는 노출
        btnSort.style.display = (['history', 'collection', 'smart_rec'].includes(state.currentLibraryId)) ? 'none' : 'inline-flex';
      }
      if (state.currentLibraryId === 'collection' || state.currentLibraryId === 'smart_rec') {
        const scrollSpinner = document.getElementById('infinite-scroll-spinner');
        if (scrollSpinner) scrollSpinner.style.display = 'none';
      }
      if (!isTableModeActive() && !['history', 'collection', 'smart_rec'].includes(state.currentLibraryId)) {
        mountIndexScrollbar();
      }
      break;
      
    case 'detail':
      if (detailView) detailView.style.display = 'block';
      break;
      
    case 'settings':
      if (settingsView) settingsView.style.display = 'flex';
      if (btnSort) btnSort.style.display = 'none';
      break;

    case 'profile':
      if (profileView) profileView.style.display = 'flex';
      if (btnSort) btnSort.style.display = 'none';
      break;

    case 'plugins':
      if (pluginsView) pluginsView.style.display = 'flex';
      if (btnSort) btnSort.style.display = 'none';
      break;

    case 'stats':
      if (statsView) statsView.style.display = 'flex';
      if (btnSort) btnSort.style.display = 'none';
      break;

    case 'top100':
      if (top100View) top100View.style.display = 'flex';
      if (btnSort) btnSort.style.display = 'none';
      break;
      
    default:
      console.warn(`[View-Manager] Unknown viewName requested: ${viewName}`);
  }
}

/**
 * ────────────────────────────────────────────────────────
 * 📌 공통 뷰어 로딩 및 에러 처리기
 * ────────────────────────────────────────────────────────
 */

export function showViewerLoading(message = i18n.t("viewer.loading_title_default"), subMessage = i18n.t("viewer.loading_sub_default")) {
  clearViewerReportAction();
  if (document.getElementById('media-viewer-modal')?.style.display === 'none') return;
  const overlay = document.getElementById('viewer-common-overlay');
  const spinner = document.getElementById('viewer-common-spinner');
  const textEl = document.getElementById('viewer-common-text');
  const subEl = document.getElementById('viewer-common-sub');
  const closeBtn = document.getElementById('viewer-common-close-btn');

  if (overlay) {
    overlay.style.display = 'flex';
    if (spinner) spinner.style.display = 'block';
    if (textEl) textEl.innerHTML = message;
    if (textEl) textEl.removeAttribute('data-i18n');
    if (subEl) {
      subEl.style.display = 'block';
      subEl.innerHTML = subMessage;
      subEl.removeAttribute('data-i18n');
    }
    if (closeBtn) closeBtn.style.display = 'none'; // 로딩 중에는 닫기 버튼 가림
  }
}

export function hideViewerLoading() {
  clearViewerReportAction();
  const overlay = document.getElementById('viewer-common-overlay');
  if (overlay) {
    overlay.style.display = 'none';
  }
}

export function showViewerError(message = i18n.t("viewer.error_title_default"), subMessage = i18n.t("viewer.error_sub_default")) {
  showViewerReportAction(message, subMessage);
  if (document.getElementById('media-viewer-modal')?.style.display === 'none') return;
  // 책을 여는 중에 실패하면 아래 쪽 표시줄에 여는 중의 문구('페이지 불러오는 중…', lifecycle_controller.js)가 남아
  // 오류 안내 밑에서 아직 불러오는 것처럼 보였다. 그 문구일 때만 비운다. 읽던 중의 오류는 쪽 번호를 그대로 둔다.
  // (여는 쪽은 viewer_i18n.vt라 사전이 없으면 한국어 기본 문구다.)
  const pageLabel = document.getElementById('seekbar-start-label');
  const openingText = [i18n.t('viewer.chrome.loading_pages', {}, null), '페이지 불러오는 중…'];
  if (pageLabel && openingText.includes(pageLabel.textContent)) pageLabel.textContent = '';
  const overlay = document.getElementById('viewer-common-overlay');
  const spinner = document.getElementById('viewer-common-spinner');
  const textEl = document.getElementById('viewer-common-text');
  const subEl = document.getElementById('viewer-common-sub');
  const closeBtn = document.getElementById('viewer-common-close-btn');

  if (overlay) {
    overlay.style.display = 'flex';
    if (spinner) spinner.style.display = 'none'; // 에러 시 스피너 숨김
    if (textEl) textEl.innerHTML = `<span style="color: #ef4444;">${message}</span>`;
    if (subEl) {
      subEl.style.display = 'block';
      subEl.innerHTML = subMessage;
    }
    if (closeBtn) closeBtn.style.display = 'block'; // 에러 시 닫기 버튼 활성화
  }
}

/**
 * ────────────────────────────────────────────────────────
 * 📌 공통 토스트 메시지 헬퍼 (Toast Message Alert)
 * ────────────────────────────────────────────────────────
 * - #toast-container 안에 알림 영역 두 개를 미리 만들어 둔다. 오류는 role="alert"(바로 끼어들어 읽음),
 *   나머지는 role="status"(하던 말을 마친 뒤 읽음)에 넣는다. 영역이 먼저 있어야 화면 낭독기가 바뀐 글을 읽는다.
 * - 같은 문구가 연달아 와도 다시 읽히도록 영역을 비운 뒤 잠시 뒤에 채운다.
 * - 초점은 옮기지 않는다(pointer-events: none). id는 focus_trap.js가 inert에서 빼는 데 쓰므로 바꾸지 않는다.
 * - 아이콘 색은 테마 글자색과 섞어 어느 테마의 토스트 바탕에서도 3:1 이상이 되게 한다.
 * - showModal()로 연 <dialog>는 맨 위 층(top layer)에 그려지고 그 밖의 문서는 inert가 된다. 그대로 두면 알림이
 *   대화상자 밑에 가려지고 화면 낭독기에도 읽히지 않으므로(popover로 띄워도 inert는 그대로다), 알림을 띄울 때마다
 *   알림 상자를 맨 위 모달 대화상자 안으로 옮기고, 그 대화상자가 닫히면 body로 되돌린다(placeToastContainer).
 */
const TOAST_TYPES = {
  success: { icon: 'fa-circle-check', hue: '#22c55e', live: 'polite' },
  info: { icon: 'fa-circle-info', hue: '#3b82f6', live: 'polite' },
  warning: { icon: 'fa-triangle-exclamation', hue: '#f59e0b', live: 'polite' },
  error: { icon: 'fa-circle-xmark', hue: '#ef4444', live: 'assertive' },
};
const TOAST_TYPE_ALIASES = { warn: 'warning', danger: 'error', fail: 'error', failed: 'error', failure: 'error' };
// 영역을 비운 뒤 다시 채우기까지의 간격. 같은 글을 바로 다시 넣으면 바뀐 것으로 보지 않는다.
const TOAST_ANNOUNCE_DELAY_MS = 100;
const TOAST_HIDE_TRANSITION_MS = 300;

function normalizeToastType(type) {
  const value = String(type ?? '').trim().toLowerCase();
  if (TOAST_TYPES[value]) return value;
  return TOAST_TYPE_ALIASES[value] || 'info';
}

// 읽을 시간을 준다: 오류·경고는 더 오래, 긴 글은 글자 수만큼 더 둔다(최대 12초).
function toastDuration(kind, text) {
  const base = kind === 'error' || kind === 'warning' ? 6000 : 3000;
  return Math.min(12000, base + Math.max(0, text.length - 40) * 60);
}

function createToastRegion(live) {
  const region = document.createElement('div');
  region.dataset.toastRegion = live;
  region.setAttribute('role', live === 'assertive' ? 'alert' : 'status');
  region.setAttribute('aria-live', live);
  region.setAttribute('aria-atomic', 'true');
  region.style.cssText = 'display: flex; align-items: center; gap: 0.6rem; min-width: 0;';
  return region;
}

function ensureToastContainer() {
  if (typeof document === 'undefined' || !document.body) return null;
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    document.body.appendChild(container);
  }
  if (container.dataset.toastReady !== '1') {
    container.style.cssText = `
      position: fixed;
      bottom: 2rem;
      left: 50%;
      transform: translateX(-50%) translateY(20px);
      width: max-content;
      max-width: calc(100vw - 2rem);
      box-sizing: border-box;
      background: rgba(var(--app-panel-rgb), 0.95);
      border: 1px solid rgba(168, 85, 247, 0.5);
      color: var(--app-text-primary);
      padding: 0.75rem 1.5rem;
      border-radius: 1.4rem;
      font-size: 0.9rem;
      font-weight: 600;
      line-height: 1.4;
      overflow-wrap: anywhere;
      box-shadow: 0 10px 25px rgba(0, 0, 0, 0.5), 0 0 15px rgba(168, 85, 247, 0.25);
      z-index: 2147483000;
      opacity: 0;
      transition: opacity 0.3s ease-out, transform 0.3s ease-out;
      pointer-events: none;
      display: flex;
      align-items: center;
    `;
    container.replaceChildren(createToastRegion('polite'), createToastRegion('assertive'));
    container.dataset.toastReady = '1';
  }
  return container;
}

// 지금 맨 위에 있는 모달 대화상자. 초점이 든 모달을 먼저 보고, 없으면 문서 순서로 마지막 모달을 쓴다.
function topModalDialog() {
  const isModal = (dialog) => {
    try { return !!dialog?.open && dialog.matches(':modal'); } catch { return false; }
  };
  const focused = document.activeElement?.closest?.('dialog');
  if (isModal(focused)) return focused;
  const open = [...document.querySelectorAll('dialog[open]')].filter(isModal);
  return open.length ? open[open.length - 1] : null;
}

// 알림 상자를 맨 위 모달 대화상자 안(없으면 body)으로 옮긴다. 알림 영역은 비운 채로 옮기고 잠시 뒤에 채우므로
// (showToast의 TOAST_ANNOUNCE_DELAY_MS) 화면 낭독기는 옮긴 뒤의 영역에서 새 글로 읽는다.
function placeToastContainer(container) {
  const host = topModalDialog() || document.body;
  if (container.parentElement === host) return;
  host.appendChild(container);
  if (host === document.body) return;
  host.addEventListener('close', () => {
    if (container.parentElement === host && document.body) document.body.appendChild(container);
  }, { once: true });
}

function createToastIcon(kind) {
  const spec = TOAST_TYPES[kind];
  const icon = document.createElement('i');
  icon.className = `fa-solid ${spec.icon}`;
  icon.setAttribute('aria-hidden', 'true');
  icon.style.cssText = `flex: none; font-size: 1.05rem; color: color-mix(in srgb, ${spec.hue} 60%, var(--app-text-primary));`;
  return icon;
}

// 본문은 textContent로만 넣는다. 문의 번호는 공용 줄(app_state.js createErrorReference: 번호 모양만 통과,
// translate="no")로 따로 붙인다.
function createToastBody(text, reference) {
  const body = document.createElement('div');
  body.style.cssText = 'display: flex; flex-direction: column; gap: 0.15rem; min-width: 0;';
  const refLine = reference ? createErrorReference(reference) : null;
  const messageEl = document.createElement('span');
  messageEl.dataset.toastMessage = '';
  // 서버 500·503 안내는 끝에 같은 "[번호]"를 달고 온다. 번호를 아래 줄에 따로 보일 때는 그것을 떼어 한 번만 보인다.
  messageEl.textContent = refLine ? stripErrorReference(text, reference) : text;
  body.appendChild(messageEl);
  if (refLine) {
    refLine.dataset.toastReference = '';
    refLine.style.cssText = 'margin: 0; font-size: 0.8rem; font-weight: 500; color: var(--app-text-secondary);';
    body.appendChild(refLine);
  }
  return body;
}

/**
 * @param {string} message - 토스트 노출 메시지(글자로만 넣는다)
 * @param {string} type - 'success' | 'error' | 'info' | 'warning' (모르는 값은 'info')
 * @param {{reference?: string}} [options] - reference: 서버 문의 번호. 있으면 아래 줄에 따로 보인다.
 */
export function showToast(message, type = 'success', options = {}) {
  const container = ensureToastContainer();
  if (!container) return;
  const kind = normalizeToastType(type);
  const text = String(message ?? '');
  const reference = String(options?.reference ?? '').trim();

  // 이전 타이머 및 스타일 즉시 리셋 (토스트 중복/재호출 시 고착 방지)
  if (window.toastTimer) {
    clearTimeout(window.toastTimer);
    window.toastTimer = null;
  }
  const generation = (window.__toastGeneration = (window.__toastGeneration || 0) + 1);

  container.querySelectorAll('[data-toast-region]').forEach(region => region.replaceChildren());
  container.dataset.toastType = kind;
  container.style.opacity = '0';
  container.style.transform = 'translateX(-50%) translateY(20px)';
  placeToastContainer(container);

  setTimeout(() => {
    if (generation !== window.__toastGeneration) return;
    // 기다리는 사이에 대화상자가 열렸으면(실패 알림 직후 확인 창 등) 그 위로 옮긴다.
    placeToastContainer(container);
    const region = container.querySelector(`[data-toast-region="${TOAST_TYPES[kind].live}"]`);
    if (!region) return;
    region.replaceChildren(createToastIcon(kind), createToastBody(text, reference));
    // A background tab pauses rAF: start the hide timer only after this toast is shown.
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        if (generation !== window.__toastGeneration) return;
        container.style.opacity = '1';
        container.style.transform = 'translateX(-50%) translateY(0)';
        if (window.toastTimer) clearTimeout(window.toastTimer);
        window.toastTimer = setTimeout(() => {
          if (generation !== window.__toastGeneration) return;
          container.style.opacity = '0';
          container.style.transform = 'translateX(-50%) translateY(20px)';
          // 사라진 뒤에는 글도 비워서, 낭독기로 화면을 훑을 때 지난 알림이 남아 있지 않게 한다.
          setTimeout(() => {
            if (generation === window.__toastGeneration) region.replaceChildren();
          }, TOAST_HIDE_TRANSITION_MS);
        }, toastDuration(kind, text));
      });
    });
  }, TOAST_ANNOUNCE_DELAY_MS);
}

// 첫 알림도 읽히도록 빈 알림 영역을 미리 만들어 둔다.
if (typeof document !== 'undefined') {
  if (document.body) ensureToastContainer();
  else document.addEventListener('DOMContentLoaded', ensureToastContainer, { once: true });
}

let viewerBoundaryTimer = null;

export function showViewerBoundaryNotice(boundary = 'start') {
  const host = document.getElementById('viewer-body-container');
  if (!host) return;

  let notice = document.getElementById('viewer-boundary-notice');
  if (!notice) {
    notice = document.createElement('div');
    notice.id = 'viewer-boundary-notice';
    notice.className = 'viewer-boundary-notice';
    host.appendChild(notice);
  }

  const vertical = String(localStorage.getItem('viewer_tap_zone_direction') || '').startsWith('vertical');
  const isStart = boundary !== 'end';
  const reverse = String(localStorage.getItem('viewer_tap_zone_direction') || '').endsWith('-reverse');
  const leadingSide = reverse ? !isStart : isStart;
  const iconClass = vertical
    ? (leadingSide ? 'fa-arrow-up' : 'fa-arrow-down')
    : (leadingSide ? 'fa-arrow-left' : 'fa-arrow-right');
  notice.innerHTML = `<i aria-hidden="true" class="fa-solid ${iconClass}"></i><span></span>`;
  notice.querySelector('span').textContent = isStart
    ? (window.i18n?.t?.('viewer.chrome.first_page_notice', '첫 페이지입니다') || '첫 페이지입니다')
    : (window.i18n?.t?.('viewer.chrome.last_page_notice', '마지막 페이지입니다') || '마지막 페이지입니다');
  notice.classList.remove('visible');
  void notice.offsetWidth;
  notice.classList.add('visible');

  if (viewerBoundaryTimer) clearTimeout(viewerBoundaryTimer);
  viewerBoundaryTimer = setTimeout(() => notice.classList.remove('visible'), 1400);
}

// 글로벌 노출
window.showToast = showToast;
window.showViewerBoundaryNotice = showViewerBoundaryNotice;
