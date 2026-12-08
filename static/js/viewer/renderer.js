// renderer.js — 이미지 삽입 및 렌더링 로직
import { state } from '../state.js';
import { showViewerLoading, hideViewerLoading, showViewerError } from '../view_manager.js';
import { saveProgress } from '../viewer_progress.js';
import * as Settings from './reader_settings.js';
import * as FileLoader from './fileloader.js';
import { getTxtViewportPageInfo } from './txt_page_utils.js';
import { getSpreadPageSlots } from './spread_layout.js';
import { seekbarVisualRatio } from './seekbar_direction.js';
import { vt } from './viewer_i18n.js';

export let comicCurrentPage = 0;
export let comicTotalPages = 0;
let comicLoadingTimer = null;
let comicLoadTraceSeq = 0;
let comicRenderSeq = 0;
let rendererSessionSeq = 0;
let observer = null;
let isScrollingToTarget = false;
let scrollProgressHandler = null;
let scrollTouchEndHandler = null;
let scrollEndCheckTimer = null;
let scrollPreloadTriggered = false;
let scrollNextEpisodeTriggered = false;
let imageWorker = null;
let _workerRequestId = 1;
const _workerPending = new Map();
let _workerCleanupAdded = false;
const activePreloadSet = new Set();
const blobCacheMap = new Map();
const splitCropCacheMap = new Map();
let currentPreloadQueue = [];
let isPreloading = false;
let preloadGeneration = 0;
let preloadAbortController = null;
let preloadWindowBookId = null;
let preloadThroughPhysical = -1;
// 직전 프리로드 기준 페이지. 뒤로 이동했는지 판단해 준비 구간을 새 위치에서 다시 잡는다.
let preloadBasePhysical = -1;
// 워커가 큐에서 꺼내 받는 중인 물리 페이지. 구간을 다시 잡을 때 같은 페이지를 두 번 요청하지 않는다.
const preloadInFlight = new Set();
let splitModeActive = false;

function createComicLoadTrace(details = {}) {
  const traceId = ++comicLoadTraceSeq;
  const startedAt = (typeof performance !== 'undefined' && typeof performance.now === 'function')
    ? performance.now()
    : Date.now();
  const prefix = `[Viewer-Comic][LoadTrace#${traceId}]`;

  console.log(`${prefix} start`, details);

  return {
    traceId,
    log(step, extra = {}) {
      const now = (typeof performance !== 'undefined' && typeof performance.now === 'function')
        ? performance.now()
        : Date.now();
      const elapsedMs = Math.round(now - startedAt);
      console.log(`${prefix} ${step} +${elapsedMs}ms`, extra);
    }
  };
}

function clearBlobCache() {
  preloadGeneration += 1;
  preloadAbortController?.abort();
  preloadAbortController = null;
  blobCacheMap.forEach((objectUrl) => {
    try {
      URL.revokeObjectURL(objectUrl);
    } catch (e) {}
  });
  blobCacheMap.clear();
  splitCropCacheMap.forEach((objectUrl) => {
    try {
      URL.revokeObjectURL(objectUrl);
    } catch (e) {}
  });
  splitCropCacheMap.clear();
  currentPreloadQueue = [];
  preloadInFlight.clear();
  preloadWindowBookId = null;
  preloadThroughPhysical = -1;
  preloadBasePhysical = -1;
}

// ──────────────────────────────────────────────────
// 페이지 좌/우 분할 보기 지원 헬퍼
// ──────────────────────────────────────────────────

// virtualIdx(가상 절반-페이지 인덱스) -> { physical(실제 이미지 인덱스), side('left'|'right') }
function splitVirtualIndex(virtualIdx) {
  const physical = Math.floor(virtualIdx / 2);
  const sub = virtualIdx % 2; // 0 = 읽기 순서상 첫번째 절반, 1 = 두번째 절반
  const firstSide = Settings.getComicReadingDirection() === 'rtl' ? 'right' : 'left';
  const side = sub === 0 ? firstSide : (firstSide === 'left' ? 'right' : 'left');
  return { physical, side };
}

// 분할 모드에서 comicTotalPages는 가상(절반) 페이지 수이므로, 실제 이미지 개수로 환산
function getPhysicalTotalPages() {
  return splitModeActive ? Math.max(1, Math.ceil(comicTotalPages / 2)) : comicTotalPages;
}

// 분할 설정 토글 시(또는 책 최초 로드 시) comicCurrentPage/comicTotalPages를
// 물리 페이지 공간 <-> 가상 절반-페이지 공간 사이에서 왕복 변환한다.
export function syncSplitSpreadMode() {
  const nowOn = Settings.getComicSplitSpread();
  if (nowOn === splitModeActive) return;
  if (nowOn) {
    comicTotalPages = comicTotalPages * 2;
    comicCurrentPage = comicCurrentPage * 2;
  } else {
    comicTotalPages = getPhysicalTotalPages();
    comicCurrentPage = Math.floor(comicCurrentPage / 2);
  }
  splitModeActive = nowOn;
}

// 스크롤 모드는 분할 보기를 지원하지 않는다(1차 범위 밖). 페이지 모드에서 분할 보기를 켠
// 채로 스크롤 모드로 전환하면 comicTotalPages/comicCurrentPage가 가상(절반-페이지) 값으로
// 남아있어, 스크롤 모드의 페이지 순회 루프와 진행률 저장이 모두 실제 페이지 수의 2배를
// 물리 인덱스인 것처럼 취급해버린다 — 저장된 분할 설정(Settings)은 건드리지 않고, 스크롤
// 모드에 있는 동안만 강제로 물리 공간으로 되돌린다. 페이지 모드로 복귀하면 다시 동기화한다.
export function syncSplitSpreadModeForScrollMode(isScrollMode) {
  if (isScrollMode) {
    if (splitModeActive) {
      comicTotalPages = getPhysicalTotalPages();
      comicCurrentPage = splitVirtualIndex(comicCurrentPage).physical;
      splitModeActive = false;
    }
  } else {
    syncSplitSpreadMode();
  }
}

// 서버로 보낼 진행률(항상 물리 페이지 기준 — books.total_pages 오염 방지)
export function getPhysicalProgress() {
  const page = splitModeActive ? splitVirtualIndex(comicCurrentPage).physical : comicCurrentPage;
  return { page, total: getPhysicalTotalPages() };
}

// 물리 페이지 전체 이미지를 fetch/blob 캐시하고 object URL을 반환 (기존 인라인 로직을 함수로 추출)
function getWholePageObjectUrl(bookId, physicalIndex) {
  const cacheKey = `${bookId}_${physicalIndex}`;
  if (blobCacheMap.has(cacheKey)) {
    return Promise.resolve(blobCacheMap.get(cacheKey));
  }
  const url = FileLoader.getPageStreamUrl(physicalIndex);
  // 지금 화면에 띄울 페이지라 최우선 — 동시에 출발하는 프리페치 워커들과 대역폭/커넥션을
  // 두고 경쟁하면 안 되므로 Fetch Priority Hints로 브라우저에 우선순위를 명시한다
  // (미지원 브라우저는 이 옵션을 그냥 무시하므로 별도 분기 불필요).
  return fetch(url, { priority: 'high' })
    .then((res) => {
      if (!res.ok) throw new Error('Fetch fail');
      return res.blob();
    })
    .then((blob) => {
      const activeBookId = state.activeBookId;
      if (activeBookId !== bookId) throw new Error('book switched');
      const objUrl = URL.createObjectURL(blob);
      blobCacheMap.set(cacheKey, objUrl);
      return objUrl;
    })
    .catch(() => url); // 폴백: 원본 스트림 URL 그대로 반환
}

// 분할 모드용: 물리 페이지를 잘라 절반 이미지의 object URL을 반환 (가상 인덱스 기준 캐시)
function getSplitCroppedImageUrl(bookId, virtualIndex, physicalIndex, side) {
  const cropKey = `${bookId}_${virtualIndex}`;
  if (splitCropCacheMap.has(cropKey)) {
    return Promise.resolve(splitCropCacheMap.get(cropKey));
  }
  return getWholePageObjectUrl(bookId, physicalIndex).then((wholeUrl) => new Promise((resolve, reject) => {
    const tempImg = new Image();
    tempImg.onload = () => {
      const halfW = Math.round(tempImg.naturalWidth / 2) || 1;
      const sx = side === 'left' ? 0 : (tempImg.naturalWidth - halfW);
      const canvas = document.createElement('canvas');
      canvas.width = halfW;
      canvas.height = tempImg.naturalHeight;
      canvas.getContext('2d').drawImage(tempImg, sx, 0, halfW, tempImg.naturalHeight, 0, 0, halfW, tempImg.naturalHeight);
      canvas.toBlob((blob) => {
        if (!blob) { reject(new Error('split crop failed')); return; }
        const croppedUrl = URL.createObjectURL(blob);
        splitCropCacheMap.set(cropKey, croppedUrl);
        resolve(croppedUrl);
      }, 'image/jpeg', 0.92);
    };
    tempImg.onerror = () => reject(new Error('split crop source load failed'));
    tempImg.src = wholeUrl;
  }));
}

function ensureImageWorker() {
  if (imageWorker) return;
  try {
    imageWorker = new Worker(new URL('./workers/image_worker.js', import.meta.url), { type: 'module' });
    imageWorker.onmessage = (ev) => {
      const msg = ev.data || {};
      const id = msg.id;
      const entry = _workerPending.get(id);
      if (!entry) return;
      _workerPending.delete(id);
      if (msg.success && msg.buffer) {
        try {
          const blob = new Blob([msg.buffer], { type: msg.contentType || 'image/jpeg' });
          const url = URL.createObjectURL(blob);
          entry.resolve({ objectUrl: url });
        } catch (e) {
          entry.reject(e);
        }
      } else {
        entry.reject(new Error(msg.error || 'worker fetch failed'));
      }
    };
  } catch (e) {
    imageWorker = null;
  }
  if (imageWorker && !_workerCleanupAdded) {
    _workerCleanupAdded = true;
    window.addEventListener('unload', () => {
      try { imageWorker && imageWorker.terminate(); } catch (e) { }
    });
  }
}

function fetchImageWithWorker(url) {
  const maxAttempts = 3; // initial try + 2 retries
  const baseTimeout = 10000; // ms
  let attempt = 0;

  return new Promise((resolve, reject) => {
    const tryOnce = () => {
      attempt += 1;
      if (typeof Worker === 'undefined') return reject(new Error('Worker unsupported'));
      ensureImageWorker();
      const reqId = _workerRequestId++;
      const timeout = setTimeout(() => {
        if (_workerPending.has(reqId)) {
          _workerPending.delete(reqId);
          const err = new Error('worker timeout');
          if (attempt < maxAttempts) {
            const backoff = 200 * Math.pow(2, attempt - 1);
            console.warn(`[viewer][worker] timeout, retrying #${attempt} after ${backoff}ms`, url);
            setTimeout(tryOnce, backoff);
          } else {
            reject(err);
          }
        }
      }, baseTimeout);

      _workerPending.set(reqId, {
        resolve: (res) => { clearTimeout(timeout); resolve(res); },
        reject: (err) => { clearTimeout(timeout); reject(err); }
      });

      try {
        imageWorker.postMessage({ action: 'fetch', url, id: reqId });
      } catch (e) {
        clearTimeout(timeout);
        _workerPending.delete(reqId);
        if (attempt < maxAttempts) {
          const backoff = 200 * Math.pow(2, attempt - 1);
          console.warn(`[viewer][worker] postMessage failed, retrying #${attempt} after ${backoff}ms`, e);
          setTimeout(tryOnce, backoff);
        } else {
          reject(e);
        }
      }
    };

    tryOnce();
  });
}

let isInitializingProgress = false;

export async function initRenderer(bookId, pagesRead, totalPages) {
  clearComicViewer();
  const sessionSeq = ++rendererSessionSeq;
  const isCurrentSession = () => (
    sessionSeq === rendererSessionSeq
    && state.activeBookId === bookId
    && ['zip', 'cbz', 'imgdir'].includes(String(state.currentViewerFormat || '').toLowerCase())
  );
  isInitializingProgress = true;

  // 이전 도서 캐시 및 DOM 상태 완전 초기화 (도서간 이미지 교차 오염 방지)
  clearBlobCache();

  // 뷰어 초기화가 시작되는 즉시 로딩 오버레이를 화면에 노출합니다.
  showViewerLoading('Loading...', 'Preparing pages');

  document.getElementById('comic-viewer-container').style.display = 'flex';
  document.getElementById('comic-fit-controls').style.display = 'none';

  let initialPage = pagesRead > 0 ? pagesRead - 1 : 0;

  // 크로스 디바이스(모바일-PC) 동기화: 서버의 최신 진행도 상태(progress-state)를 비동기 조회하여 최신 위치 복원
  try {
    const res = await fetch(`/api/media/progress-state?db_type=${state.currentLibraryType}&book_id=${bookId}`);
    if (!isCurrentSession()) return;
    if (res.ok) {
      const data = await res.json();
      if (!isCurrentSession()) return;
      if (data.success && data.state && typeof data.state.pages_read === 'number' && data.state.pages_read > 0) {
        const serverPageIdx = data.state.pages_read - 1;
        console.log(`[Viewer-Comic] Server progress-state fetched: page ${data.state.pages_read} (local fallback: ${pagesRead})`);
        initialPage = serverPageIdx;
      }
    }
  } catch (err) {
    console.warn('[Viewer-Comic] Failed to fetch server progress-state, fallback to client params:', err);
  }

  if (!isCurrentSession()) return;
  comicCurrentPage = initialPage;
  const resolvedTotalPages = await FileLoader.fetchTotalPagesIfNeeded(bookId, totalPages);
  if (!isCurrentSession()) return;
  comicTotalPages = resolvedTotalPages;
  if (!(comicTotalPages > 0)) {
    isInitializingProgress = false;
    showViewerError(vt('viewer.chrome.page_info_failed', '페이지 정보를 불러오지 못했습니다.'), vt('viewer.chrome.check_file_and_reopen', '파일 연결 상태를 확인한 뒤 다시 열어 주세요.'));
    return;
  }
  comicCurrentPage = Math.max(0, Math.min(comicCurrentPage, comicTotalPages - 1));
  splitModeActive = false; // 책마다 항상 물리 페이지 공간에서 시작

  Settings.initReadingDirection();
  Settings.initPageStep();
  Settings.disableLegacySplitSpread();
  // 저장된 분할 설정이 켜져 있어도, 스크롤 모드가 기본값으로 저장돼 있으면 분할 보기는
  // 적용하지 않는다(스크롤 모드는 분할 보기 미지원) — 그렇지 않으면 스크롤 모드의 페이지
  // 순회 루프가 가상(절반-페이지) 총 페이지 수를 물리 인덱스로 오인해 범위를 벗어난다.
  const initialScrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  syncSplitSpreadModeForScrollMode(initialScrollMode === 'scroll');
  Settings.initScrollWidth(); // 저장된 스크롤 너비 복원
  applyComicFitMode();
  loadComicPage();

  isInitializingProgress = false;
}



// Accessors for module state to allow safe updates from other modules
export function getComicCurrentPage() { return comicCurrentPage; }
export function setComicCurrentPage(v) { comicCurrentPage = v; }
export function getComicTotalPages() { return comicTotalPages; }
export function setComicTotalPages(v) { comicTotalPages = v; }
export function setIsScrollingToTarget(v) { isScrollingToTarget = v; }
export function getIsScrollingToTarget() { return isScrollingToTarget; }

export function setComicFitMode(mode, options = {}) {
  Settings.setFitMode(mode, options);
  applyComicFitMode();
  if (String(state.currentViewerFormat || '').toLowerCase() === 'pdf') {
    window.applyPdfFitMode?.();
  }
}

export function applyComicFitMode() {
  const wrapper = document.querySelector('.comic-image-wrapper');
  if (!wrapper) return;

  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';

  wrapper.classList.remove('fit-original', 'fit-contain', 'fit-height', 'fit-width', 'scroll-mode');

  if (scrollMode === 'scroll') {
    wrapper.classList.add('scroll-mode');
  }
  wrapper.classList.add(`fit-${Settings.getFitMode()}`);
}

export function updatePageInfo() {
  const overlayInfoEl = document.getElementById('comic-overlay-page-info');

  if (state.currentViewerFormat === 'epub' || state.currentViewerFormat === 'txt') {
    const slider = document.getElementById('viewer-page-slider');
    if (slider && overlayInfoEl) {
      const maxVal = slider.max || '1';
      const curVal = slider.value || '1';
      const mode = localStorage.getItem('viewer_scroll_mode') || 'page';
      if (mode === 'page') {
        const inner = getTxtViewportPageInfo(document.getElementById('txt-scroll-wrapper'));
        overlayInfoEl.textContent = vt('viewer.chrome.screen_position', '{page} · 화면 {current} / {total}', { page: `${curVal} / ${maxVal}`, current: inner.current, total: inner.total });
      } else {
        overlayInfoEl.textContent = `${curVal} / ${maxVal}`;
      }
    }
    const overlayTitleEl = document.getElementById('overlay-title-text');
    if (overlayTitleEl) overlayTitleEl.textContent = document.getElementById('viewer-title-text').textContent;
    return;
  }

  if (state.currentViewerFormat === 'pdf') {
    const pdfInfo = document.getElementById('pdf-page-info');
    if (pdfInfo && overlayInfoEl) {
      overlayInfoEl.textContent = pdfInfo.textContent;
    }
    const overlayTitleEl = document.getElementById('overlay-title-text');
    if (overlayTitleEl) overlayTitleEl.textContent = document.getElementById('viewer-title-text').textContent;
    return;
  }

  const indices = getComicPageIndices();
  const totalPages = comicTotalPages || '?';
  const startPage = Math.min(...indices) + 1;
  const endPage = Math.max(...indices) + 1;
  const textInfo = indices.length === 2
    ? `${startPage}-${endPage} / ${totalPages}`
    : `${startPage} / ${totalPages}`;

  if (overlayInfoEl) overlayInfoEl.textContent = textInfo;

  const overlayTitleEl = document.getElementById('overlay-title-text');
  if (overlayTitleEl) overlayTitleEl.textContent = document.getElementById('viewer-title-text').textContent;

  syncSeekBar();
}

function getComicPageIndices() {
  return getComicPageSlots().filter(index => index !== null);
}

function getComicPageSlots() {
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  return getSpreadPageSlots({
    page: comicCurrentPage,
    totalPages: comicTotalPages,
    twoPage: scrollMode !== 'scroll' && Settings.getComicPageStep() === 2,
    coverAlone: Settings.getSpreadShiftOffset() === 1,
    readingDirection: Settings.getComicReadingDirection(),
  });
}

export function loadComicPage() {
  if (!(comicTotalPages > 0)) return;
  const scrollMode = localStorage.getItem('viewer_scroll_mode') || 'page';
  const wrapper = document.querySelector('.comic-image-wrapper');
  if (!wrapper) return;
  const renderSeq = ++comicRenderSeq;
  const renderBookId = state.activeBookId;
  const isCurrentRender = () => renderSeq === comicRenderSeq && state.activeBookId === renderBookId;

  const loadTrace = createComicLoadTrace({
    activeBookId: state.activeBookId,
    currentPage: comicCurrentPage,
    totalPages: comicTotalPages,
    scrollMode
  });

  if (scrollProgressHandler) {
    wrapper.removeEventListener('scroll', scrollProgressHandler);
    scrollProgressHandler = null;
  }
  scrollPreloadTriggered = false;
  scrollNextEpisodeTriggered = false;

  if (observer) {
    observer.disconnect();
    observer = null;
  }

  if (scrollMode === 'scroll') {
    showViewerLoading('Loading...');
    loadTrace.log('scroll-mode loading overlay shown');

    wrapper.innerHTML = '';
    const fragment = document.createDocumentFragment();
    const imgElements = [];
    let firstLoaded = false;

    const loadScrollImage = (img) => {
      if (!img || img.dataset.loaded === '1' || !img.dataset.src) return;
      const url = img.dataset.src;
      const isActiveImage = () => isCurrentRender() && img.isConnected;
      let retries = 0;
      let retryTimer = null;
      img.dataset.loaded = '1';

      loadTrace.log('scroll image fetch start', { index: img.dataset.index, url });

      const handleImgLoad = () => {
        clearTimeout(retryTimer);
        if (!isActiveImage()) return;
        loadTrace.log('scroll image loaded', { index: img.dataset.index });
        img.style.opacity = '1';
        img.style.minHeight = '0';
        if (!firstLoaded) {
          firstLoaded = true;
          loadTrace.log('scroll initial image visible');
          hideViewerLoading();
        }
      };

      img.onload = handleImgLoad;
      img.onerror = () => {
        clearTimeout(retryTimer);
        if (!isActiveImage()) return;
        if (retries < 2) {
          const attempt = ++retries;
          retryTimer = setTimeout(() => {
            if (!isActiveImage()) return;
            const retryUrl = new URL(url, window.location.href);
            retryUrl.searchParams.set('_retry', String(attempt));
            img.src = retryUrl.href;
          }, attempt * 1000);
          return;
        }
        loadTrace.log('scroll image load failed', { index: img.dataset.index });
        console.error(`[Viewer-Comic] Scroll image load failed: page_idx=${img.dataset.index}`);
        img.style.opacity = '1';
        img.style.minHeight = '0';
        if (!firstLoaded) {
          firstLoaded = true;
          hideViewerLoading();
        }
        showViewerError(vt('viewer.chrome.image_failed', '이미지를 불러오지 못했습니다.'), vt('viewer.chrome.check_file_and_reopen', '파일 연결 상태를 확인한 뒤 다시 열어 주세요.'));
      };

      img.src = url;
    };

    const preloadScrollImagesAround = (baseIndex, leadCount = 20) => {
      for (let offset = 1; offset <= leadCount; offset++) {
        const nextImg = imgElements[baseIndex + offset];
        if (nextImg) {
          loadScrollImage(nextImg);
        }
      }
    };

    for (let i = 0; i < comicTotalPages; i++) {
      const img = document.createElement('img');
      img.className = 'comic-scroll-img';
      img.dataset.index = i;
      img.dataset.drawingPageKey = `${i}:full`;
      img.dataset.src = FileLoader.getPageStreamUrl(i);
      img.alt = `Page ${i + 1}`;
      img.dataset.loaded = '0';

      // 초기 로딩 시 깨진 이미지(엑박) 안 보이게 처리 (투명화 & 최소 높이)
      img.style.opacity = '0';
      img.style.transition = 'opacity 0.3s ease';
      img.style.minHeight = '60vh';

      fragment.appendChild(img);
      imgElements.push(img);
    }

    wrapper.appendChild(fragment);

    const observerOptions = {
      root: wrapper,
      rootMargin: '2000px',
      threshold: 0.1
    };

    observer = new IntersectionObserver((entries) => {
      if (!isCurrentRender()) return;
      entries.forEach(entry => {
        if (entry.isIntersecting) loadScrollImage(entry.target);
      });
    }, observerOptions);

    imgElements.forEach(img => {
      observer.observe(img);
    });

    // 화면 위쪽 1/4 지점에 걸친 이미지를 현재 페이지로 본다 (이어보기 때 그 이미지 머리로 돌아가므로
    // 가운데보다 위쪽 기준이 덜 건너뛴다). 바닥까지 내렸으면 마지막 페이지.
    const computeVisiblePage = () => {
      const maxScrollTop = wrapper.scrollHeight - wrapper.clientHeight;
      if (maxScrollTop > 0 && wrapper.scrollTop >= maxScrollTop - 16) return comicTotalPages - 1;

      const wrapperRect = wrapper.getBoundingClientRect();
      const probeY = wrapperRect.top + wrapper.clientHeight / 4;
      let lo = 0;
      let hi = imgElements.length - 1;
      let found = 0;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (imgElements[mid].getBoundingClientRect().top <= probeY) {
          found = mid;
          lo = mid + 1;
        } else {
          hi = mid - 1;
        }
      }
      return found;
    };

    let trackFrame = 0;
    const trackVisiblePage = () => {
      trackFrame = 0;
      if (!isCurrentRender() || isScrollingToTarget || !imgElements.length) return;
      const pageIdx = computeVisiblePage();
      if (pageIdx !== comicCurrentPage) {
        comicCurrentPage = pageIdx;
        updatePageInfo();
        saveProgress(state.activeBookId, comicCurrentPage, comicTotalPages);
        preloadScrollImagesAround(pageIdx, 15);
      }
    };

    const progressHandler = () => {
      if (!isCurrentRender() || isScrollingToTarget) return;
      if (!trackFrame) trackFrame = requestAnimationFrame(trackVisiblePage);
      if (scrollPreloadTriggered || !state.activeBookId || comicTotalPages <= 1) return;

      const maxScrollTop = Math.max(1, wrapper.scrollHeight - wrapper.clientHeight);
      const scrollRatio = wrapper.scrollTop / maxScrollTop;
      if (scrollRatio < 0.9) return;

      scrollPreloadTriggered = true;

      return;
    };

    // 스크롤 모드에서의 명시적인 최하단 오버 스크롤 감지 로직 (휠 & 드래그)
    let touchStartY = 0;
    let bottomReachedTime = 0;

    const handleScrollWheelNextEpisode = (e) => {
      if (!isCurrentRender()) return;
      if (scrollNextEpisodeTriggered || !state.activeBookId || comicTotalPages <= 0) return;
      if (comicCurrentPage < comicTotalPages - 1) return;

      const maxScrollTop = Math.max(1, wrapper.scrollHeight - wrapper.clientHeight);
      const isAtBottom = wrapper.scrollTop >= maxScrollTop - 16;

      if (!isAtBottom) {
        bottomReachedTime = 0;
        return;
      }

      // 최초 바닥 감지 시점 기록
      if (bottomReachedTime === 0) {
        bottomReachedTime = Date.now();
      }

      // 바닥 도달 후 최소 250ms가 경과하기 전에 연속으로 들어온 휠은 무시 (관성 휠 휩쓸림 방지)
      if (Date.now() - bottomReachedTime < 250) {
        return;
      }

      // 최하단이고, 휠을 아래로(deltaY > 0) 굴릴 때만
      if (e.deltaY > 0) {
        console.log("[Viewer-Comic] Bottom reached & wheel down. Triggering next episode modal.");
        scrollNextEpisodeTriggered = true;
        setTimeout(() => { scrollNextEpisodeTriggered = false; }, 2000);
        // 만화책 스크롤 모드에서는 휠 오버로 인한 불시 이동을 막기 위해 무조건 모달 확인을 거치도록 forceModal=true 인자를 지원하게끔 handleNextEpisodeDirect를 호출합니다.
        import('../viewer_next_episode.js').then(m => m.handleNextEpisodeDirect(state.activeBookId, true));
      }
    };

    const handleScrollTouchStart = (e) => {
      if (e.touches && e.touches[0]) {
        touchStartY = e.touches[0].clientY;
      }
    };

    const handleScrollTouchEnd = (e) => {
      if (!isCurrentRender()) return;
      if (scrollNextEpisodeTriggered || !state.activeBookId || comicTotalPages <= 0) return;
      if (comicCurrentPage < comicTotalPages - 1) return;
      if (!e.changedTouches || !e.changedTouches[0]) return;

      const touchEndY = e.changedTouches[0].clientY;
      const diffY = touchStartY - touchEndY; // 양수이면 화면을 위로 쓸어올림 (아래로 더 보려 함)

      const maxScrollTop = Math.max(1, wrapper.scrollHeight - wrapper.clientHeight);
      const isAtBottom = wrapper.scrollTop >= maxScrollTop - 25; // 터치는 오차범위 25px 확보

      if (!isAtBottom) {
        bottomReachedTime = 0;
        return;
      }

      // 최초 바닥 감지 시점 기록
      if (bottomReachedTime === 0) {
        bottomReachedTime = Date.now();
      }

      // 바닥 도달 후 최소 250ms가 경과하기 전에 연속으로 들어온 터치는 무시
      if (Date.now() - bottomReachedTime < 250) {
        return;
      }

      // 최하단이고, 드래그하여 올린 거리가 40px 이상일 때
      if (diffY > 40) {
        console.log("[Viewer-Comic] Bottom reached & touch drag up. Triggering next episode modal.");
        scrollNextEpisodeTriggered = true;
        setTimeout(() => { scrollNextEpisodeTriggered = false; }, 2000);
        import('../viewer_next_episode.js').then(m => m.handleNextEpisodeDirect(state.activeBookId, true));
      }
    };

    scrollProgressHandler = progressHandler;
    wrapper.addEventListener('scroll', scrollProgressHandler, { passive: true });
    wrapper.addEventListener('wheel', handleScrollWheelNextEpisode, { passive: true });

    wrapper.addEventListener('touchstart', handleScrollTouchStart, { passive: true });

    if (scrollTouchEndHandler) {
      wrapper.removeEventListener('touchend', scrollTouchEndHandler);
      wrapper.removeEventListener('touchcancel', scrollTouchEndHandler);
    }
    scrollTouchEndHandler = handleScrollTouchEnd;
    wrapper.addEventListener('touchend', scrollTouchEndHandler, { passive: true });
    wrapper.addEventListener('touchcancel', scrollTouchEndHandler, { passive: true });

    isScrollingToTarget = true;
    setTimeout(() => {
      if (!isCurrentRender()) return;
      const targetImg = imgElements[comicCurrentPage];
      if (targetImg) {
        loadScrollImage(targetImg);
        targetImg.scrollIntoView({ block: 'start' });
        preloadScrollImagesAround(comicCurrentPage, 15);
      }
      setTimeout(() => {
        isScrollingToTarget = false;
      }, 300);
    }, 100);

    updatePageInfo();

  } else {
    const pageSlots = getComicPageSlots();
    const pageIndices = pageSlots.filter(index => index !== null);
    loadTrace.log('page-mode render start', { pageIndices, pageSlots });

    // 새 페이지가 준비될 때까지 이전 펼침면을 계속 노출하면 스와이프 직후
    // 이전 페이지가 잔상처럼 한 번 더 보인다. 이전 DOM은 즉시 숨기고, 새 이미지가
    // 모두 로드된 뒤 아래의 더블 버퍼 커밋에서 다시 표시한다.
    const previousPair = wrapper.querySelector('.comic-page-pair');
    if (previousPair) {
      previousPair.style.visibility = 'hidden';
      previousPair.setAttribute('aria-hidden', 'true');
    }

    // 현재 페이지(들) 자체의 fetch를 기다리지 않고 다음 페이지 프리페치를 바로 같이 출발시킨다.
    // 예전엔 현재 페이지 이미지가 로드 완료된 뒤(onload)에야 preloadNextPages()가 시작돼서,
    // 프리페치 파이프라인이 항상 "현재 페이지 로딩 시간만큼" 늦게 출발했다 — 그래서 처음 펼친
    // 페이지(들) 다음 페이지부터는 프리페치가 못 따라잡고 매번 로딩이 뜨는 패턴이 반복됐다.
    // 지금은 현재 페이지 fetch와 다음 페이지 프리페치가 병렬로 같이 출발한다.
    loadTrace.log('page-mode preload started in parallel with current page fetch', { pageIndices });
    preloadNextPages();

    if (comicLoadingTimer) {
      clearTimeout(comicLoadingTimer);
      comicLoadingTimer = null;
    }

    const delayStr = localStorage.getItem('comic_loading_delay');
    const delay = (delayStr !== null) ? parseInt(delayStr, 10) : 700;

    let loadedCount = 0;
    const expectedLoads = pageIndices.length;
    const imageElements = new Map();

    // 기존 페이지 페어 요소가 이미 렌더링되어 떠 있는지 확인합니다.
    const hasExistingPair = !!wrapper.querySelector('.comic-page-pair');
    loadTrace.log('page-mode loading timer scheduled', {
      delay,
      hasExistingPair,
      pageIndices
    });
    if (!hasExistingPair) {
      // 최초 기동 시에는 즉시 로딩을 보여줍니다.
      comicLoadingTimer = setTimeout(() => {
        loadTrace.log('page-mode loading overlay shown');
        showViewerLoading('Loading...', 'Preparing pages');
      }, delay);
    } else {
      // 기존에 떠 있는 페이지가 있을 경우에는 백그라운드 다운로드가 지정 시간보다 지체될 때만 지연 노출되도록 타이머 마진을 늘려줍니다.
      comicLoadingTimer = setTimeout(() => {
        loadTrace.log('page-mode loading overlay shown (existing pair)');
        showViewerLoading('Loading...', 'Preparing pages');
      }, delay + 400);
    }

    pageIndices.forEach((pageIndex, index) => {
      const imgEl = document.createElement('img');
      imgEl.className = `comic-page-img ${expectedLoads === 2 ? (index === 0 ? 'comic-page-img-left' : 'comic-page-img-right') : ''}`.trim();
      imgEl.dataset.index = pageIndex;
      if (splitModeActive) {
        const drawingPage = splitVirtualIndex(pageIndex);
        imgEl.dataset.drawingPageKey = `${drawingPage.physical}:${drawingPage.side}`;
      } else {
        imgEl.dataset.drawingPageKey = `${pageIndex}:full`;
      }
      imgEl.alt = `Page ${pageIndex + 1}`;
      imgEl.loading = 'eager';
      imgEl.style.opacity = '0';

      // onerror 중복 트리거 방지 플래그
      let _errorFired = false;

      imgEl.onload = () => {
        if (!isCurrentRender()) return;
        loadedCount += 1;
        imageElements.set(pageIndex, imgEl);
        loadTrace.log('page image loaded', {
          pageIndex,
          loadedCount,
          expectedLoads
        });
        if (loadedCount === expectedLoads) {
          if (comicLoadingTimer) {
            clearTimeout(comicLoadingTimer);
            comicLoadingTimer = null;
          }

          // 이미지가 백그라운드 상에서 완전히 로드된 이 시점에만 기존 DOM을 밀고 새 페이지를 끼워넣습니다. (더블 버퍼링 기법)
          const removeCenterGap = (localStorage.getItem('remove_2page_center_gap') === '1');
          wrapper.innerHTML = `<div class="comic-page-pair ${removeCenterGap ? 'no-center-gap' : ''}" style="visibility: hidden;"></div>`;
          const pairContainer = wrapper.querySelector('.comic-page-pair');
          if (pageSlots.length === 1 && pairContainer) {
            pairContainer.classList.add('single-page');
          }

          pageSlots.forEach((slot) => {
            if (slot === null) {
              const blank = document.createElement('div');
              blank.className = 'comic-page-blank';
              blank.setAttribute('aria-hidden', 'true');
              pairContainer.appendChild(blank);
              return;
            }
            const loadedImg = imageElements.get(slot);
            if (loadedImg) {
              loadedImg.style.opacity = '1';
              pairContainer.appendChild(loadedImg);
            }
          });
          // Every newly committed paged image/spread starts at its top, even
          // when the reused wrapper retained the previous page's scroll offset.
          wrapper.scrollTo({ top: 0, left: 0, behavior: 'instant' });
          pairContainer.style.visibility = 'visible';
          loadTrace.log('page images committed to DOM', {
            pageIndices,
            expectedLoads
          });
          hideViewerLoading();
          loadTrace.log('page-mode loading overlay hidden');


          if (comicCurrentPage === 0 && expectedLoads === 1 && !Settings.hasStoredFitMode()) {
            const firstImage = imageElements.get(pageIndices[0]);
            const aspectRatio = firstImage.naturalWidth / firstImage.naturalHeight;
            if (aspectRatio < 0.7) {
              setComicFitMode('width', { persist: false });
            } else {
              setComicFitMode('height', { persist: false });
            }
          }
        }
      };

      imgEl.onerror = () => {
        if (!isCurrentRender()) return;
        if (_errorFired) return; // Worker fallback 재시도 시 중복 onerror 방지
        _errorFired = true;
        loadTrace.log('page image load failed', { pageIndex });
        console.error(`[Viewer-Comic] Image load failed: page_idx=${pageIndex}`);
        if (comicLoadingTimer) {
          clearTimeout(comicLoadingTimer);
          comicLoadingTimer = null;
        }
        // 세로 스크롤 보기와 같은 안내. 전에는 고정 영어('Error', 'Failed to load image')라 한국어 화면에도 영어가 보였다.
        showViewerError(vt('viewer.chrome.image_failed', '이미지를 불러오지 못했습니다.'), vt('viewer.chrome.check_file_and_reopen', '파일 연결 상태를 확인한 뒤 다시 열어 주세요.'));
      };

      // 🌟 Blob 캐시 맵에서 Object URL을 즉시 히트하여 브라우저 대기 및 지연 제거 (BookId 바인딩)
      const currentBookId = state.activeBookId;
      if (splitModeActive) {
        const { physical, side } = splitVirtualIndex(pageIndex);
        loadTrace.log('page image (split) fetch start', { pageIndex, physical, side });
          getSplitCroppedImageUrl(currentBookId, pageIndex, physical, side)
          .then((url) => {
            if (!isCurrentRender()) return;
            const activeBookId = state.activeBookId;
            if (activeBookId !== currentBookId) return;
            loadTrace.log('page image (split) crop ready', { pageIndex, physical, side });
            imgEl.src = url;
          })
          .catch((err) => {
            loadTrace.log('page image (split) crop failed', { pageIndex, error: String(err) });
            imgEl.onerror();
          });
      } else {
        const cacheKey = `${currentBookId}_${pageIndex}`;
        if (blobCacheMap.has(cacheKey)) {
          loadTrace.log('page image cache hit', { pageIndex, cacheKey });
          imgEl.src = blobCacheMap.get(cacheKey);
        } else {
          loadTrace.log('page image fetch start', { pageIndex, cacheKey });
          getWholePageObjectUrl(currentBookId, pageIndex).then((url) => {
            if (!isCurrentRender()) return;
            const activeBookId = state.activeBookId;
            if (activeBookId !== currentBookId) return;
            loadTrace.log('page image blob ready', { pageIndex });
            imgEl.src = url;
          });
        }
      }
    });

    if (isCurrentRender()) updatePageInfo();
    if (isCurrentRender() && !isInitializingProgress) {
      const { page: physicalPage, total: physicalTotal } = getPhysicalProgress();
      saveProgress(state.activeBookId, physicalPage, physicalTotal);
    }
    loadTrace.log('page-mode render setup complete');
  }
}

function syncSeekBar() {
  const slider = document.getElementById('viewer-page-slider');
  if (!slider) return;
  slider.max = comicTotalPages || 1;
  slider.disabled = !(comicTotalPages > 0);
  const visiblePages = getComicPageIndices();
  slider.value = visiblePages.length ? Math.max(...visiblePages) + 1 : comicCurrentPage + 1;
  const first = visiblePages.length ? Math.min(...visiblePages) + 1 : comicCurrentPage + 1;
  const last = visiblePages.length ? Math.max(...visiblePages) + 1 : first;
  const startLabel = document.getElementById('seekbar-start-label');
  if (startLabel) startLabel.textContent = `${first === last ? first : `${first}-${last}`} / ${comicTotalPages || 1}`;
  const ratio = (Number(slider.value) - Number(slider.min || 1)) / Math.max(1, Number(slider.max) - Number(slider.min || 1));
  slider.style.setProperty('--seek-progress', `${Math.max(0, Math.min(100, ratio * 100))}%`);
  slider.dispatchEvent(new CustomEvent('viewer-position-sync', { bubbles: true }));
}

export function showSeekbarTooltip(slider, page) {
  const tooltip = document.getElementById('seekbar-tooltip');
  if (!tooltip) return;

  const min = parseInt(slider.min, 10) || 1;
  const max = parseInt(slider.max, 10) || 1;
  const ratio = (page - min) / (max - min || 1);
  const trackWidth = slider.offsetWidth;
  const thumbHalf = 9;
  const leftPx = thumbHalf + seekbarVisualRatio(ratio) * (trackWidth - thumbHalf * 2);

  tooltip.textContent = page;
  tooltip.style.left = `${leftPx}px`;
  tooltip.classList.add('visible');
}

export function hideSeekbarTooltip() {
  const tooltip = document.getElementById('seekbar-tooltip');
  if (tooltip) tooltip.classList.remove('visible');
}

// 화면 이미지는 높은 우선순위로 요청하고, 캐시 요청은 낮은 우선순위로 제한 병렬 처리한다.
const PRELOAD_CONCURRENCY = 4;
const PRELOAD_WINDOW_SIZE = 16;
const PRELOAD_REFILL_REMAINING = 8;

async function _preloadWorker(currentBookId, generation, signal) {
  // 세대를 꺼내기 전에 확인한다. 닫힌 책의 워커가 새 책 큐의 페이지를 꺼내 버리지 않게 한다.
  while (generation === preloadGeneration && currentPreloadQueue.length > 0) {
    // shift()는 동기 호출이라 await 지점이 끼어들기 전에 각 워커가 서로 다른 인덱스를 가져가므로
    // 별도 락 없이도 워커 간 중복 소비가 발생하지 않는다.
    const nextIdx = currentPreloadQueue.shift();
    if (nextIdx === undefined) break;

    // 책이 닫혔거나 다른 책으로 전환되었다면 워커 즉시 탈출
    const activeBookId = String(state.activeBookId || '');
    if (generation !== preloadGeneration || activeBookId !== currentBookId) {
      break;
    }

    // 범위 검사 및 이미 캐싱된 것은 패스 (분할 모드에서도 프리로드 대상은 항상 물리 페이지 인덱스)
    const cacheKey = `${currentBookId}_${nextIdx}`;
    if (nextIdx >= getPhysicalTotalPages() || nextIdx < 0 || blobCacheMap.has(cacheKey)
        || preloadInFlight.has(nextIdx)) {
      continue;
    }

    preloadInFlight.add(nextIdx);
    try {
      const url = FileLoader.getPageStreamUrl(nextIdx);
      // 현재 페이지 fetch(priority: 'high')에 대역폭/커넥션 우선순위를 양보한다 —
      // 프리페치를 현재 페이지와 병렬로 미리 출발시키되, 초기 로딩 자체가 느려지지 않도록.
      const response = await fetch(url, { priority: 'low', signal });
      if (response.ok) {
        const blob = await response.blob();

        // 비동기 fetch가 완료된 시점에 다시 한 번 책 전환 여부 체크
        const postActiveBookId = String(state.activeBookId || '');
        if (generation !== preloadGeneration || postActiveBookId !== currentBookId) {
          break;
        }

        const objectUrl = URL.createObjectURL(blob);
        blobCacheMap.set(cacheKey, objectUrl);
      }
    } catch (e) {
      if (e?.name !== 'AbortError') {
        console.error(`[Preload-Blob Fail] Page ${nextIdx}:`, e);
      }
    } finally {
      // 책을 닫거나 바꾼 뒤 끝난 이전 세대 요청은 새 세대의 진행 표시를 지우지 않는다.
      if (generation === preloadGeneration) preloadInFlight.delete(nextIdx);
    }
  }
}

function startSequentialPreload(pageList = []) {
  if (pageList.length) currentPreloadQueue.push(...pageList);
  if (isPreloading || currentPreloadQueue.length === 0) return;

  isPreloading = true;
  const currentBookId = String(state.activeBookId || '');
  if (!currentBookId) {
    isPreloading = false;
    currentPreloadQueue = [];
    return;
  }
  const generation = preloadGeneration;
  const controller = new AbortController();
  preloadAbortController = controller;
  const drain = async () => {
    try {
      while (currentPreloadQueue.length > 0
          && generation === preloadGeneration
          && String(state.activeBookId || '') === currentBookId) {
        await Promise.all(Array.from(
          { length: PRELOAD_CONCURRENCY }, () => _preloadWorker(currentBookId, generation, controller.signal)
        ));
      }
    } finally {
      if (preloadAbortController === controller) preloadAbortController = null;
      isPreloading = false;
      if (currentPreloadQueue.length > 0 && state.activeBookId) startSequentialPreload();
    }
  };
  void drain();
}

function preloadNextPages() {
  // 이전 펜딩된 프리로드 이미지들의 다운로드를 강제 차단하여 브라우저 HTTP 커넥션 큐를 확보
  activePreloadSet.forEach(img => {
    img.onload = null;
    img.onerror = null;
    img.src = ""; 
  });
  activePreloadSet.clear();

  const currentBookId = String(state.activeBookId || '');
  if (!currentBookId) return;
  const visiblePages = getComicPageIndices();
  const basePage = visiblePages.length ? Math.max(...visiblePages) : comicCurrentPage;
  // 분할 모드에서는 양쪽 절반이 같은 물리 이미지를 공유하므로 물리 페이지 기준으로만 프리로드한다.
  const basePhysical = splitModeActive ? splitVirtualIndex(basePage).physical : basePage;
  const physicalTotal = getPhysicalTotalPages();
  if (preloadWindowBookId !== currentBookId) {
    preloadWindowBookId = currentBookId;
    preloadThroughPhysical = basePhysical;
  } else if (basePhysical < preloadBasePhysical) {
    // 뒤로 이동하면(탐색 막대·목차·이전 페이지) 예전 최고 지점은 새 위치 앞쪽이 준비됐다는 뜻이 아니다.
    // 그대로 두면 예전 구간을 다시 지날 때까지 아무것도 미리 받지 않으므로 새 위치에서 구간을 다시 잡는다.
    preloadThroughPhysical = basePhysical;
  }
  preloadBasePhysical = basePhysical;

  // 이미 지나친 페이지와 새 구간 밖의 대기 페이지는 받지 않는다.
  const windowEnd = basePhysical + PRELOAD_WINDOW_SIZE;
  currentPreloadQueue = currentPreloadQueue.filter(index => index > basePhysical && index <= windowEnd);
  // 버퍼보다 빠르게 앞으로 이동한 경우 준비 구간을 현재 위치부터 다시 센다.
  if (basePhysical > preloadThroughPhysical) preloadThroughPhysical = basePhysical;
  // 사용자가 준비된 구간의 절반가량을 소비하면 다음 구간을 미리 받기 시작한다.
  if (preloadThroughPhysical - basePhysical > PRELOAD_REFILL_REMAINING) return;

  const pagesToLoad = [];
  const start = Math.max(basePhysical + 1, preloadThroughPhysical + 1);
  const end = Math.min(physicalTotal - 1, windowEnd);
  if (end < start) return;
  const queued = new Set(currentPreloadQueue);
  for (let nextIdx = start; nextIdx <= end; nextIdx += 1) {
    if (blobCacheMap.has(`${currentBookId}_${nextIdx}`) || queued.has(nextIdx) || preloadInFlight.has(nextIdx)) continue;
    pagesToLoad.push(nextIdx);
  }
  preloadThroughPhysical = end;

  // 캐시가 바닥나기 전에 다음 구간을 공유 큐에 추가한다. 뒤로 이동한 뒤에도 가까운 페이지부터 받도록 정렬한다.
  currentPreloadQueue.push(...pagesToLoad);
  currentPreloadQueue.sort((a, b) => a - b);
  startSequentialPreload();
}

export function clearComicViewer() {
  rendererSessionSeq += 1;
  isInitializingProgress = false;
  comicCurrentPage = 0;
  comicTotalPages = 0;
  // 이전 이미지 요청의 onload가 늦게 도착해 새 책/새 페이지 DOM을 덮어쓰지 못하게 한다.
  comicRenderSeq += 1;
  const wrapper = document.querySelector('.comic-image-wrapper');
  if (wrapper) {
    if (scrollProgressHandler) {
      wrapper.removeEventListener('scroll', scrollProgressHandler);
      scrollProgressHandler = null;
    }
    if (scrollTouchEndHandler) {
      wrapper.removeEventListener('touchend', scrollTouchEndHandler);
      wrapper.removeEventListener('touchcancel', scrollTouchEndHandler);
      scrollTouchEndHandler = null;
    }
    wrapper.innerHTML = '';
  }
  if (scrollEndCheckTimer) {
    clearTimeout(scrollEndCheckTimer);
    scrollEndCheckTimer = null;
  }
  scrollPreloadTriggered = false;
  scrollNextEpisodeTriggered = false;
  if (observer) {
    observer.disconnect();
    observer = null;
  }
  if (comicLoadingTimer) {
    clearTimeout(comicLoadingTimer);
    comicLoadingTimer = null;
  }
  activePreloadSet.clear();
  clearBlobCache();
}
