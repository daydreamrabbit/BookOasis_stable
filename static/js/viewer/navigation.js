// navigation.js — 페이지 이동 관련 API
import * as Renderer from './renderer.js';
import * as Settings from './reader_settings.js';
import { saveProgress } from '../viewer_progress.js';
import { state } from '../state.js'; // window.state 대신 ES 모듈 import 사용
import { syncViewerFullscreenState, isMobileDevice } from './fullscreen_controller.js';
import { getViewerControlCapabilities, normalizeViewerOverlayTab } from './control_capabilities.js';
import { getAdjacentSpreadPage, getSpreadPageIndices } from './spread_layout.js';
import { showViewerBoundaryNotice } from '../view_manager.js';
import { focusViewerControl, focusViewerPanel, isViewerFocusLost } from './viewer_focus.js';
import { scrollBehavior } from '../utils/motion.js';

function isViewerDebugEnabled() {
  const v = String(localStorage.getItem('DEBUG_VIEWER') || '').toLowerCase();
  return v === '1' || v === 'true' || v === 'on';
}

function viewerDebugLog(...args) {
  if (!isViewerDebugEnabled()) return;
  console.log(...args);
}

let overlayReopenGuardUntil = 0;
const OVERLAY_REOPEN_GUARD_MS = 420;

export function suppressOverlayReopenFor(ms = OVERLAY_REOPEN_GUARD_MS) {
  const guardMs = Math.max(0, Number(ms) || 0);
  overlayReopenGuardUntil = Date.now() + guardMs;
}

export function comicSliderInput(slider, val) {
  if (!(Renderer.getComicTotalPages() > 0)) return;
  Renderer.showSeekbarTooltip(slider, val);
  const badge = document.getElementById('comic-overlay-page-info');
  if (badge) badge.textContent = `${val} / ${Renderer.comicTotalPages}`;
}

export function comicSliderChange(slider, val) {
  const total = Renderer.getComicTotalPages();
  const requestedPage = Number(val);
  if (!(total > 0) || !Number.isFinite(requestedPage)) return;
  Renderer.hideSeekbarTooltip();
  Renderer.setComicCurrentPage(Math.max(0, Math.min(total - 1, Math.trunc(requestedPage) - 1)));
  Renderer.loadComicPage();
}

export function switchViewerOverlayTab(tabName) {
  const allowedTabs = ['nav', 'layout', 'style', 'margin'];
  if (!allowedTabs.includes(tabName)) tabName = 'nav';

  allowedTabs.forEach(t => {
    const btn = document.getElementById(`tab-btn-${t}`);
    const content = document.getElementById(`overlay-tab-${t}`);
    if (btn) btn.classList.toggle('active', t === tabName);
    if (content) content.classList.toggle('active', t === tabName);
  });

  localStorage.setItem('viewer_active_overlay_tab', tabName);

  if (tabName === 'margin' && typeof window.initViewerPaddingPanel === 'function') {
    window.initViewerPaddingPanel();
  }
}

function setControlVisible(id, visible, display = '') {
  const element = document.getElementById(id);
  if (!element) return;
  element.style.display = visible ? display : 'none';
}

export function syncViewerControlsForFormat(format = state.currentViewerFormat) {
  const normalizedFormat = String(format || '').toLowerCase();
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  const capabilities = getViewerControlCapabilities(normalizedFormat, scrollMode);

  // 메뉴는 닫혀 있는 동안에도 언어 변경/모드 전환의 영향을 받는다. 열 때마다
  // 저장값으로 버튼, 라벨, 아이콘과 실제 핫스팟 방향을 한 번에 맞춘다.
  Settings.syncReaderSettingsUI?.();

  setControlVisible('tab-btn-style', capabilities.styleTab, 'flex');
  setControlVisible('tab-btn-margin', capabilities.marginTab, 'flex');
  setControlVisible('overlay-comic-fit-group', capabilities.comicFit, 'flex');
  setControlVisible('btn-comic-page-step', capabilities.pageStep);
  const twoPageActive = (localStorage.getItem('comic_page_step') || '1') === '2' && scrollMode !== 'scroll';
  setControlVisible('btn-spread-shift', capabilities.spreadShift && twoPageActive);
  setControlVisible('btn-comic-split-spread', capabilities.splitSpread);
  // 중앙 여백은 실제 두 페이지가 나란히 표시될 때만 의미가 있다.
  setControlVisible('btn-comic-center-gap', capabilities.centerGap && twoPageActive);
  setControlVisible('btn-comic-reading-direction', capabilities.readingDirection);
  setControlVisible('btn-tap-zone-direction', capabilities.tapZoneDirection);
  setControlVisible('annotation-mode-toggle', capabilities.annotation);
  setControlVisible('btn-viewer-listen', ['txt', 'text', 'epub'].includes(normalizedFormat)
    && ['general', 'adult'].includes(String(state.currentLibraryType || '').toLowerCase()));
  setControlVisible('btn-viewer-tts-settings', ['txt', 'text', 'epub'].includes(normalizedFormat)
    && ['general', 'adult'].includes(String(state.currentLibraryType || '').toLowerCase()));
  document.querySelectorAll('.ridi-text-setting').forEach((element) => {
    element.hidden = !capabilities.styleTab;
  });
  const imageSettings = document.getElementById('ridi-image-settings');
  if (imageSettings) imageSettings.hidden = !capabilities.comicFit;
  const pageDirectionSettings = document.getElementById('ridi-page-direction-settings');
  if (pageDirectionSettings) pageDirectionSettings.hidden = !capabilities.tapZoneDirection;

  // TXT/EPUB 연속 스크롤의 공용 range는 실제 픽셀 스크롤이 아니라 내부 분할
  // 구간(EPUB spine) 이동기라 사용자가 페이지 스크롤바로 오해한다. 연속 스크롤은
  // 본문 자체와 목차로 이동하고, 이 footer는 페이지 모드에서만 노출한다.
  const overlayFooter = document.querySelector('.ridi-viewer-toolbar-bottom');
  const isTextScroll = (normalizedFormat === 'txt' || normalizedFormat === 'epub') && scrollMode === 'scroll';
  if (overlayFooter) {
    overlayFooter.style.display = 'flex';
    overlayFooter.classList.toggle('scroll-progress-mode', isTextScroll);
  }
  const tocButton = document.querySelector('[data-action="open-toc"]');
  const notesButton = document.querySelector('[data-action="open-reading-notes"]');
  const searchButton = document.querySelector('[data-action="open-viewer-search"]');
  const bookmarkButton = document.getElementById('btn-add-bookmark');
  if (tocButton) tocButton.style.display = capabilities.toc ? '' : 'none';
  if (notesButton) notesButton.style.display = capabilities.readingNotes ? '' : 'none';
  if (searchButton) searchButton.style.display = capabilities.search ? '' : 'none';
  if (bookmarkButton) bookmarkButton.style.display = capabilities.bookmark ? '' : 'none';

  const widthRow = document.getElementById('overlay-width-row');
  if (widthRow) widthRow.classList.toggle('visible', capabilities.widthRow);

  const activeTab = normalizeViewerOverlayTab(
    format,
    localStorage.getItem('viewer_active_overlay_tab') || 'nav'
  );
  return activeTab;
}

if (typeof window !== 'undefined') {
  window.switchViewerOverlayTab = switchViewerOverlayTab;
  window.syncViewerControlsForFormat = syncViewerControlsForFormat;
}

export function toggleComicOverlay(options = {}) {
  console.log('[Viewer-Nav] toggleComicOverlay() called');
  const menu = document.getElementById('comic-overlay-menu');
  if (!menu) return;
  const isOpening = (menu.style.display === 'none');
  const fmt = (state.currentViewerFormat || '').toLowerCase();

  if (isOpening && Date.now() < overlayReopenGuardUntil) {
    viewerDebugLog('[Viewer-Nav] open suppressed by reopen guard');
    return;
  }

  const pdfNavBar = document.querySelector('.pdf-nav-bar');
  const epubNavBar = document.querySelector('.epub-nav-bar');
  const floatingCloseBtn = document.querySelector('.floating-close-btn');

  if (isOpening) {
    window.syncViewerSettingsUI?.();
    window.syncViewerSpreadSettingsUI?.();
    syncViewerFullscreenState();
    if (typeof window.syncComicCenterGapButton === 'function') {
      window.syncComicCenterGapButton();
    }

    const activeTab = syncViewerControlsForFormat(fmt);
    switchViewerOverlayTab(activeTab);

    const viewerModal = document.getElementById('media-viewer-modal');
    const isScrollActive = viewerModal && viewerModal.classList.contains('scroll-mode-active');
    const offset = isScrollActive ? viewerModal.scrollTop : 0;

    menu.style.top = offset + 'px';

    if (floatingCloseBtn) {
      // PWA 환경의 Safe Area 및 추가 여백을 위해 CSS 커스텀 속성을 활용하거나,
      // CSS에서 계산하도록 top을 직접 주입하는 대신 CSS 변수 --scroll-offset을 설정하고 top은 CSS에서 처리하게 유도할 수 있습니다.
      // 여기서는 기존 호환성을 위해 offset + CSS 기준 탑 여백(기본 20px, PWA대응 40px 등)을 적용합니다.
      const baseTop = 40; // 닫기 버튼 기본 상단 여백 (PWA 대응값)
      floatingCloseBtn.style.top = `calc(${offset + baseTop}px + env(safe-area-inset-top, 0px))`;
    }

    const clientHeight = isScrollActive ? viewerModal.clientHeight : window.innerHeight;
    const bottomOffset = offset + clientHeight;

    if (pdfNavBar) {
      pdfNavBar.style.top = (bottomOffset - 60) + 'px';
      pdfNavBar.style.bottom = 'auto';
    }
    if (epubNavBar) {
      epubNavBar.style.top = (bottomOffset - 60) + 'px';
      epubNavBar.style.bottom = 'auto';
    }
  } else {
    if (options.suppressReopen !== false) suppressOverlayReopenFor();

    // 닫을 때 스타일 초기화 (다른 모드 전환 대비)
    menu.style.top = '';
    if (pdfNavBar) { pdfNavBar.style.top = ''; pdfNavBar.style.bottom = ''; }
    if (epubNavBar) { epubNavBar.style.top = ''; epubNavBar.style.bottom = ''; }
    if (floatingCloseBtn) { floatingCloseBtn.style.top = ''; }
    
    if (typeof window.commitViewerPadding === 'function' &&
        normalizeViewerOverlayTab(state.currentViewerFormat, localStorage.getItem('viewer_active_overlay_tab')) === 'margin') {
      window.commitViewerPadding();
    }
  }

  const openerButton = document.getElementById('btn-viewer-settings');
  const focusWasOnButton = Boolean(openerButton) && document.activeElement === openerButton;
  const focusWasInMenu = menu.contains(document.activeElement);
  menu.style.display = isOpening ? 'flex' : 'none';
  const settingsButton = document.querySelector('[data-action="toggle-overlay"]');
  if (settingsButton) {
    settingsButton.classList.toggle('is-active', isOpening);
    settingsButton.setAttribute('aria-pressed', String(isOpening));
  }
  // 설정 버튼으로 열면 초점을 설정 영역으로 옮긴다. 닫을 때 초점이 설정 안에 있었으면
  // 화면이 정리된 뒤 설정 버튼(숨었으면 뷰어)으로 돌려 초점이 body로 빠지지 않게 한다.
  if (isOpening && focusWasOnButton) {
    focusViewerPanel(menu.querySelector('.ridi-view-settings'));
  } else if (!isOpening && (focusWasInMenu || options.restoreFocus)) {
    requestAnimationFrame(() => {
      if (options.restoreFocus || isViewerFocusLost()) focusViewerControl(openerButton);
    });
  }
  if (pdfNavBar) pdfNavBar.style.display = isOpening ? 'flex' : 'none';
  if (epubNavBar) epubNavBar.style.display = isOpening ? 'flex' : 'none';
  if (floatingCloseBtn) floatingCloseBtn.style.display = 'none';

  document.dispatchEvent(new CustomEvent('viewer-overlay-visibility-changed', {
    detail: {
      isOpen: isOpening,
      format: state.currentViewerFormat || ''
    }
  }));

  // ── iOS Safari 스크롤 락 패턴 (조건부) ────────────────────────────────────
  // TXT/EPUB 스크롤 모드에서 실제 스크롤은 body가 아닌 내부 컨테이너
  // (#txt-scroll-wrapper 등)에서 발생하므로 window.scrollY = 0이 대부분.
  // body가 스크롤되지 않은 상태에서 body { position:fixed }를 적용하면
  // iOS Safari가 내부 컨테이너의 scrollTop을 리셋시키는 부작용이 생긴다.
  //
  // 규칙:
  //   window.scrollY > 0 → body가 실제로 스크롤됨 → iOS body-lock 적용
  //   window.scrollY = 0 → 내부 컨테이너가 스크롤됨 → body-lock 생략
  //                          내부 컨테이너 scrollTop은 별도로 보존
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  const isScrollMode = scrollMode === 'scroll';

  if (isOpening) {
    if (isScrollMode) {
      const bodyScrollY = window.scrollY || window.pageYOffset || 0;

      if (bodyScrollY > 0) {
        // body가 실제로 스크롤된 경우에만 iOS body-lock 적용
        document.body.style.overflow = 'hidden';
        document.body.style.position = 'fixed';
        document.body.style.top = `-${bodyScrollY}px`;
        document.body.style.width = '100%';
        menu.dataset.savedBodyScrollY = String(bodyScrollY);
        menu.dataset.iosBodyLock = 'true';
        viewerDebugLog(`[Viewer-Nav] iOS body-lock applied. bodyScrollY=${bodyScrollY}`);
      } else {
        // 내부 컨테이너가 스크롤된 경우 — scrollTop만 기록해둠 (body-lock 없음)
        menu.dataset.iosBodyLock = 'false';
        // EPUB은 슬라이더/CFI 이동 이후 위치 관리를 런타임이 담당하므로
        // 오버레이 닫힘 시 과거 scrollTop 복원을 적용하지 않습니다.
        const isEpub = (state.currentViewerFormat || '').toLowerCase() === 'epub';
        const innerScrollers = isEpub
          ? ['txt-scroll-wrapper', 'comic-scroll-container']
          : ['txt-scroll-wrapper', 'comic-scroll-container', 'epub-viewer-container'];
        const scrollData = {};
        innerScrollers.forEach(id => {
          const el = document.getElementById(id);
          if (el && el.scrollTop > 0) scrollData[id] = el.scrollTop;
        });
        menu.dataset.savedInnerScroll = JSON.stringify(scrollData);
        viewerDebugLog(`[Viewer-Nav] Inner scroll saved:`, scrollData);
      }
    }

    Renderer.updatePageInfo();
    // 현재 스크롤 모드에 따라 너비 슬라이더 행 가시성 동기화
    syncViewerControlsForFormat(fmt);

  } else {
    if (isScrollMode) {
      if (menu.dataset.iosBodyLock === 'true') {
        // body-lock 해제 및 body 스크롤 위치 복원
        const savedScrollY = parseInt(menu.dataset.savedBodyScrollY || '0', 10);
        document.body.style.overflow = 'auto';
        document.body.style.position = '';
        document.body.style.top = '';
        document.body.style.width = '';
        window.scrollTo(0, savedScrollY);
        viewerDebugLog(`[Viewer-Nav] iOS body-lock released. bodyScrollY restored=${savedScrollY}`);
      } else {
        const skipInnerRestore = menu.dataset.skipInnerScrollRestore === 'true';
        if (skipInnerRestore) {
          viewerDebugLog('[Viewer-Nav] skipInnerScrollRestore=true, stale inner scroll restore skipped once');
        }
        // 내부 컨테이너 scrollTop 복원
        if (!skipInnerRestore) {
          try {
            const scrollData = JSON.parse(menu.dataset.savedInnerScroll || '{}');
            Object.entries(scrollData).forEach(([id, top]) => {
              if ((state.currentViewerFormat || '').toLowerCase() === 'epub' && id === 'epub-viewer-container') {
                return;
              }
              const el = document.getElementById(id);
              if (!el) return;

              const savedTop = Number(top) || 0;
              const currentTop = Number(el.scrollTop) || 0;
              // If position already changed while overlay was open (TOC jump, slider jump, first/last),
              // do not overwrite with stale pre-open value.
              if (Math.abs(currentTop - savedTop) > 3) {
                viewerDebugLog(`[Viewer-Nav] inner restore skipped for ${id} (current=${currentTop}, saved=${savedTop})`);
                return;
              }

              el.scrollTop = savedTop;
            });
          } catch (e) { /* ignore */ }
        }
      }
      delete menu.dataset.savedBodyScrollY;
      delete menu.dataset.savedInnerScroll;
      delete menu.dataset.iosBodyLock;
      delete menu.dataset.skipInnerScrollRestore;
    }
  }

  // ────────────────────────────────────────────────────────────────────────
}


export function comicJumpToFirstPage() {
  Renderer.setComicCurrentPage(0);
  Renderer.loadComicPage();
}

export function comicJumpToLastPage() {
  Renderer.setComicCurrentPage(Math.max(0, Renderer.getComicTotalPages() - 1));
  Renderer.loadComicPage();
}

export function markAsCompleted() {
  if (Renderer.comicTotalPages > 0) {
    Renderer.setComicCurrentPage(Renderer.getComicTotalPages() - 1);
    Renderer.loadComicPage();

    const { page: physicalPage, total: physicalTotal } = Renderer.getPhysicalProgress();
    saveProgress(state.activeBookId, physicalPage, physicalTotal);
    import('../viewer_progress.js').then(m => m.flushProgress());

    alert(window.i18n.t('viewer.read_completed'));
    toggleComicOverlay();
  }
}


export function nextComicPage() {
  // 로딩 중이거나 이미 닫힌 뷰어의 0페이지를 마지막 페이지로 판단하지 않는다.
  if (!(Renderer.getComicTotalPages() > 0)) return;
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  if (scrollMode === 'scroll') {
    const wrapper = document.querySelector('.comic-image-wrapper');
    if (!wrapper) return;
    const atBottom = wrapper.scrollTop + wrapper.clientHeight >= wrapper.scrollHeight - 2;
    if (atBottom) {
      import('../viewer_next_episode.js').then(m => m.handleNextEpisode(state.activeBookId));
    } else {
      wrapper.scrollBy({ top: wrapper.clientHeight * 0.85, behavior: scrollBehavior() });
    }
  } else {
    const step = Settings.getComicPageStep ? Settings.getComicPageStep() : 1;
    const totalPages = Renderer.getComicTotalPages();
    const currentPage = Renderer.getComicCurrentPage();
    const coverAlone = step === 2 && Settings.getSpreadShiftOffset?.() === 1;
    const visiblePages = getSpreadPageIndices({ page: currentPage, totalPages, twoPage: step === 2, coverAlone });
    const displayEndPage = visiblePages.length ? Math.max(...visiblePages) : currentPage;

    // 이미 마지막 페이지까지 노출 중인 경우 다음 권 불러오기 발동
    if (displayEndPage >= totalPages - 1) {
      import('../viewer_next_episode.js').then(m => m.handleNextEpisode(state.activeBookId));
      return;
    }

    const nextPage = step === 2
      ? getAdjacentSpreadPage({ page: currentPage, totalPages, direction: 'next', coverAlone })
      : Math.min(currentPage + 1, totalPages - 1);
    if (nextPage !== null && nextPage !== currentPage) {
      Renderer.setComicCurrentPage(nextPage);
      Renderer.loadComicPage();
    } else {
      import('../viewer_next_episode.js').then(m => m.handleNextEpisode(state.activeBookId));
    }
  }
}


export function prevComicPage() {
  if (!(Renderer.getComicTotalPages() > 0)) return;
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  if (scrollMode === 'scroll') {
    const wrapper = document.querySelector('.comic-image-wrapper');
    if (!wrapper) return;
    if (wrapper.scrollTop <= 2) {
      showViewerBoundaryNotice('start');
      return;
    }
    wrapper.scrollBy({ top: -wrapper.clientHeight * 0.85, behavior: scrollBehavior() });
  } else {
    const step = Settings.getComicPageStep ? Settings.getComicPageStep() : 1;
    const currentPage = Renderer.getComicCurrentPage();
    const totalPages = Renderer.getComicTotalPages();
    const coverAlone = step === 2 && Settings.getSpreadShiftOffset?.() === 1;
    const prevPage = step === 2
      ? getAdjacentSpreadPage({ page: currentPage, totalPages, direction: 'prev', coverAlone })
      : Math.max(currentPage - 1, 0);
    if (prevPage !== null && prevPage !== currentPage) {
      Renderer.setComicCurrentPage(prevPage);
      Renderer.loadComicPage();
    } else {
      showViewerBoundaryNotice('start');
    }
  }
}

// 모바일 제스처는 2쪽 보기에서도 한 번에 물리 페이지 한 장만 이동한다.
// 펼침면 기준을 홀/짝에 맞춰 바꾸면 (1,2) -> (2,3)처럼 한 장씩 겹쳐 넘길 수 있다.
export function moveComicPageByOne(direction) {
  if (!(Renderer.getComicTotalPages() > 0)) return;
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  if (scrollMode !== 'page') {
    return direction === 'prev' ? prevComicPage() : nextComicPage();
  }
  const totalPages = Renderer.getComicTotalPages();
  const currentPage = Renderer.getComicCurrentPage();
  const step = Settings.getComicPageStep ? Settings.getComicPageStep() : 1;
  const coverAlone = step === 2 && Settings.getSpreadShiftOffset?.() === 1;
  const visible = getSpreadPageIndices({ page: currentPage, totalPages, twoPage: step === 2, coverAlone });
  const anchor = visible.length ? Math.min(...visible) : currentPage;
  const target = anchor + (direction === 'prev' ? -1 : 1);
  if (target < 0) return showViewerBoundaryNotice('start');
  if (target >= totalPages) {
    import('../viewer_next_episode.js').then(m => m.handleNextEpisode(state.activeBookId));
    return;
  }
  if (step === 2) Settings.setSpreadShiftOffset?.(target % 2 === 1 ? 1 : 0);
  Renderer.setComicCurrentPage(target);
  Renderer.loadComicPage();
}
