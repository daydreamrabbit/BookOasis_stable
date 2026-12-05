// context_menu.js – 카테고리 사이드바 우클릭 및 모바일 롱터치 컨텍스트 메뉴
import { state } from '../state.js';
import {
  bindFloatingMenuOutsideClose,
  enableMenuKeyboard,
  hideAllContextMenus,
  keyboardMenuAnchor,
  positionMenuAtPoint,
  positionMenuBesideElement,
} from '../context_menu_manager.js';
import {
  triggerAddLibrary,
  triggerEditLibrary,
  triggerDeleteLibrary,
  triggerScanLibrary,
  triggerScanLibraryGroup,
  triggerScanLibraryCovers,
  triggerLazyScanLibrary,
  triggerCancelScanLibrary
} from './crud_controller.js';

export let currentTargetLibrary = null; // 우클릭 대상 저장
// 메뉴를 연 사이드바 항목. 마우스·터치로 고른 메뉴 항목은 누를 때 포커스를 받았다가 메뉴와 함께 숨으므로,
// 이어서 열리는 대화상자(편집·추가·삭제)가 닫힌 뒤 돌아갈 자리로 이 항목을 쓴다.
let contextMenuSource = null;
let suppressSidebarClickUntil = 0;
let cancelScanVisibilityRequestId = 0;

// 고른 메뉴 항목에 포커스가 남아 있거나(마우스·터치) 포커스를 잃었으면 메뉴를 연 서재 항목으로 먼저 돌려준다.
// 그러면 실행 결과로 열리는 대화상자가 그 항목을 열기 버튼으로 기억한다. 키보드로 고르면 이미 돌아가 있다.
function returnFocusToMenuSource(menuEl) {
  const source = contextMenuSource;
  if (!source?.isConnected || source.getClientRects().length === 0) return;
  const active = document.activeElement;
  const lost = !active || active === document.body || active === document.documentElement;
  if (lost || menuEl?.contains(active)) source.focus({ preventScroll: true });
}

function isCurrentUserAdmin() {
  const user = state.currentUser || window.currentUser || {};
  return String(user.role || '').trim().toLowerCase() === 'admin';
}

function updateCancelScanVisibility(type) {
  const cancelScanEl = document.getElementById('ctx-cancel-scan-category');
  if (!cancelScanEl) return;

  const requestId = ++cancelScanVisibilityRequestId;
  cancelScanEl.style.display = 'none';

  const target = currentTargetLibrary;
  if (type !== 'custom' || !target?.id) return;

  const libraryId = String(target.id);
  const dbType = String(state.currentLibraryType || 'general');
  fetch(`/api/system/status?type=${encodeURIComponent(dbType)}&_=${Date.now()}`, { cache: 'no-store' })
    .then((response) => response.ok ? response.json() : null)
    .then((data) => {
      if (requestId !== cancelScanVisibilityRequestId || !data?.success) return;

      const menu = document.getElementById('library-context-menu');
      const currentTarget = currentTargetLibrary;
      if (!menu || menu.style.display === 'none'
          || !currentTarget
          || String(currentTarget.id) !== libraryId
          || String(state.currentLibraryType || 'general') !== dbType) return;

      const running = data.raw_status?.running;
      const taskType = running?.type || running?.task_type;
      const kwargs = running?.kwargs || {};
      const isThisLibraryScanning = ['library_scan', 'cover_scan'].includes(taskType)
        && String(kwargs.db_type || 'general') === dbType
        && String(kwargs.library_id ?? '') === libraryId;

      cancelScanEl.style.display = isThisLibraryScanning ? 'block' : 'none';
    })
    .catch(() => {
      // 상태를 확인할 수 없을 때는 잘못된 중단 버튼을 노출하지 않는다.
    });
}

function configureCategoryContextMenu(type) {
  const isSystem = type === 'system';
  const isGroup = type === 'group';
  document.getElementById('ctx-edit-category').style.display = isSystem ? 'none' : 'block';
  document.getElementById('ctx-delete-category').style.display = isSystem ? 'none' : 'block';
  document.getElementById('ctx-scan-category').style.display = (isSystem || isGroup) ? 'none' : 'block';
  ['ctx-force-scan-category', 'ctx-scan-covers-category'].forEach((id) => {
    const element = document.getElementById(id);
    if (element) element.style.display = (isSystem || isGroup) ? 'none' : 'block';
  });
  const lazyScanEl = document.getElementById('ctx-lazy-scan-category');
  if (lazyScanEl) {
    const supportsLazyScan = ['general', 'adult', 'audiobook'].includes(String(state.currentLibraryType || '').toLowerCase());
    lazyScanEl.style.display = (isSystem || isGroup || !supportsLazyScan) ? 'none' : 'block';
  }
  const scanGroupEl = document.getElementById('ctx-scan-group');
  if (scanGroupEl) scanGroupEl.style.display = isGroup ? 'block' : 'none';
  updateCancelScanVisibility(type);
}

export function setCurrentTargetLibrary(val) {
  currentTargetLibrary = val;
}

export function bindSidebarContextMenu() {
  const sidebar = document.querySelector('.library-sidebar');
  const contextMenu = document.getElementById('library-context-menu');

  if (!sidebar || sidebar.dataset.sidebarContextBound === '1') {
    return;
  }
  sidebar.dataset.sidebarContextBound = '1';
  // 서재 항목에 초점을 두고 메뉴 키나 Shift+F10을 누르면 메뉴가 열리고, 방향키·Enter·Esc로 고를 수 있다.
  // 고른 뒤나 Esc로 닫으면 초점이 그 서재 항목으로 돌아간다(context_menu_manager.js).
  if (contextMenu) enableMenuKeyboard(contextMenu);

  if (sidebar) {
    // 우클릭 직후 발생하는 click/onClick 전파로 카테고리 전환이 일어나는 것을 차단
    // 단, "더 보기 / 접기" 버튼은 차단 대상에서 제외
    sidebar.addEventListener('click', (e) => {
      if (Date.now() < suppressSidebarClickUntil) {
        if (e.target && typeof e.target.closest === 'function') {
          const moreBtn = e.target.closest('[data-role="sidebar-show-more"]');
          if (moreBtn) return; // 더 보기 버튼은 차단하지 않음
        }
        e.preventDefault();
        e.stopPropagation();
        if (typeof e.stopImmediatePropagation === 'function') {
          e.stopImmediatePropagation();
        }
      }
    }, true);

    sidebar.addEventListener('contextmenu', (e) => {
      const isAdmin = isCurrentUserAdmin();
      const menuItem = e.target.closest('.menu-item');
      if (!isAdmin) {
        return;
      }
      if (menuItem && menuItem.dataset.type === 'plugin') {
        // 플러그인 카테고리는 실제 카테고리가 아니므로 컨텍스트 메뉴를 띄우지 않음
        e.preventDefault();
        return;
      }
      if (menuItem && menuItem.dataset.role === 'sidebar-category-static') {
        // 전체보기/환경설정 같은 고정 메뉴는 실제 카테고리가 아니므로 컨텍스트 메뉴를 띄우지 않음
        e.preventDefault();
        return;
      }
      if (e.target.closest('.user-profile-widget')) {
        // 계정(사용자 프로필) 위젯은 카테고리가 아니므로 컨텍스트 메뉴를 띄우지 않음
        e.preventDefault();
        return;
      }

      suppressSidebarClickUntil = Date.now() + 700;
      e.preventDefault();
      e.stopPropagation();
      if (typeof e.stopImmediatePropagation === 'function') {
        e.stopImmediatePropagation();
      }

      if (menuItem) {
        const type = menuItem.dataset.type;
        const id = menuItem.dataset.id;
        const name = menuItem.dataset.name;
        const libraryType = menuItem.dataset.libraryType || state.currentLibraryType;
        
        currentTargetLibrary = { id, name, type, libraryType };
        contextMenuSource = menuItem;

        configureCategoryContextMenu(type);
      } else {
        currentTargetLibrary = null;
        contextMenuSource = null;
        updateCancelScanVisibility('system');
        document.getElementById('ctx-edit-category').style.display = 'none';
        document.getElementById('ctx-delete-category').style.display = 'none';
        document.getElementById('ctx-scan-category').style.display = 'none';
        if (document.getElementById('ctx-force-scan-category')) {
          document.getElementById('ctx-force-scan-category').style.display = 'none';
        }
        if (document.getElementById('ctx-scan-covers-category')) {
          document.getElementById('ctx-scan-covers-category').style.display = 'none';
        }
        if (document.getElementById('ctx-lazy-scan-category')) {
          document.getElementById('ctx-lazy-scan-category').style.display = 'none';
        }
        if (document.getElementById('ctx-scan-group')) {
          document.getElementById('ctx-scan-group').style.display = 'none';
        }
      }

      // 키보드로 열었으면 누른 자리 대신 서재 항목 옆에 붙인다.
      const anchor = keyboardMenuAnchor(e, '.menu-item, .sidebar-group-header');
      if (!anchor || !positionMenuBesideElement('library-context-menu', anchor, { zIndex: 20050 })) {
        showContextMenu(e.clientX, e.clientY);
      }
    });

    sidebar.addEventListener('touchstart', (e) => {
      const isAdmin = isCurrentUserAdmin();
      if (!isAdmin) return;

      const menuItem = e.target.closest('.menu-item');
      if (menuItem && menuItem.dataset.type !== 'plugin' && menuItem.dataset.role !== 'sidebar-category-static') {
        const type = menuItem.dataset.type;
        const id = menuItem.dataset.id;
        const name = menuItem.dataset.name;
        const libraryType = menuItem.dataset.libraryType || state.currentLibraryType;

        if (typeof window.handleLongPressTouchStart === 'function') {
          window.handleLongPressTouchStart(e, (x, y) => {
            if (!menuItem.isConnected || state.currentLibraryType !== libraryType) return;
            suppressSidebarClickUntil = Date.now() + 900;
            currentTargetLibrary = { id, name, type, libraryType };
            contextMenuSource = menuItem;

            configureCategoryContextMenu(type);
            showContextMenu(x, y);
          });
        }
      }
    }, { passive: true });

    sidebar.addEventListener('touchmove', (e) => {
      if (typeof window.handleLongPressTouchMove === 'function') {
        window.handleLongPressTouchMove(e);
      }
    }, { passive: true });

    sidebar.addEventListener('touchend', (e) => {
      if (typeof window.handleLongPressTouchEnd === 'function') {
        window.handleLongPressTouchEnd(e);
      }
    });

    sidebar.addEventListener('touchcancel', (e) => {
      if (typeof window.handleLongPressTouchEnd === 'function') {
        window.handleLongPressTouchEnd(e);
      }
    });
  }

  // 문서 클릭 시 컨텍스트 메뉴 닫기 (중복 바인딩 방지)
  bindFloatingMenuOutsideClose(contextMenu, {
    eventTypes: ['click'],
    capture: true,
    shouldIgnoreEvent: () => Date.now() < suppressSidebarClickUntil,
  });

  if (!window.__libraryContextActionBound) {
    document.addEventListener('click', (event) => {
      const actionEl = event && event.target && typeof event.target.closest === 'function'
        ? event.target.closest('[data-role="library-context-action"]')
        : null;
      if (!actionEl) return;

      event.preventDefault();
      returnFocusToMenuSource(actionEl.closest('#library-context-menu'));
      hideAllContextMenus();
      const action = actionEl.getAttribute('data-action');
      if (action === 'scan') return triggerScanLibrary ? triggerScanLibrary(false) : window.triggerScanLibrary?.(false);
      if (action === 'force-scan') return triggerScanLibrary ? triggerScanLibrary(true) : window.triggerScanLibrary?.(true);
      if (action === 'scan-group') return triggerScanLibraryGroup ? triggerScanLibraryGroup() : window.triggerScanLibraryGroup?.();
      if (action === 'scan-covers') return triggerScanLibraryCovers ? triggerScanLibraryCovers() : window.triggerScanLibraryCovers?.();
      if (action === 'lazy-scan-library') return triggerLazyScanLibrary ? triggerLazyScanLibrary() : window.triggerLazyScanLibrary?.();
      if (action === 'cancel-scan') return triggerCancelScanLibrary ? triggerCancelScanLibrary() : window.triggerCancelScanLibrary?.();
      if (action === 'add') return triggerAddLibrary ? triggerAddLibrary() : window.triggerAddLibrary?.();
      if (action === 'edit') return triggerEditLibrary ? triggerEditLibrary() : window.triggerEditLibrary?.();
      if (action === 'delete') return triggerDeleteLibrary ? triggerDeleteLibrary() : window.triggerDeleteLibrary?.();
    }, true);
    window.__libraryContextActionBound = true;
  }
}

export function showContextMenu(x, y) {
  positionMenuAtPoint('library-context-menu', x, y, { zIndex: 20050 });
}
