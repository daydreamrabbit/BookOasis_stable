// index.js – 상세 뷰 라이프사이클 관리 (오케스트레이터)
import { state } from '../state.js';
import { withPluginGlobals } from '../utils/script_loader.js';
import { applyCoverTint, clearCoverTint } from './cover_tint.js';
import { currentHistoryIndex, isDifferentDetail, matchesRetainedDetailHistory } from './history_navigation.js';
import { installDetailReturnFocus, rememberDetailOpener } from './return_focus.js';
import * as api from '../api.js';
import { switchActiveView } from '../view_manager.js';
import { lazyModule } from '../utils/lazy_module.js';
import { updateCurrentCategoryIndicator } from '../category_indicator.js';
import { detailVolumeViewState } from './volume_controller.js';
import { encodeDetailParams } from '../url_obfuscator.js';
import { bindDetailInteractions } from './interactions.js';
import { createBookCard } from '../ui.js';
import './volume_context_menu.js';
import { renderState, focusStateAction, isSessionEnded, sessionEndedState, errorReference, stripErrorReference } from '../app_state.js';
import { bindImageFallback, safeImageUrl, safeLinkUrl } from '../utils/safe_html.js';
import { scrollBehavior } from '../utils/motion.js';

const recentDetails = new Map();
const pendingDetails = new Map();
function getDetailData(key, load, reuse) {
  const cached = recentDetails.get(key);
  if (reuse && cached && Date.now() - cached.time < 15000) return Promise.resolve(structuredClone(cached.data));
  if (pendingDetails.has(key)) return pendingDetails.get(key).then(data => structuredClone(data));
  const request = Promise.resolve().then(load).then(data => {
    if (pendingDetails.get(key) === request && data?.success) {
      recentDetails.delete(key);
      recentDetails.set(key, {time: Date.now(), data: structuredClone(data)});
      if (recentDetails.size > 12) recentDetails.delete(recentDetails.keys().next().value);
    }
    return data;
  }).finally(() => {
    if (pendingDetails.get(key) === request) pendingDetails.delete(key);
  });
  pendingDetails.set(key, request);
  return request;
}
function invalidateDetailCache() {
  recentDetails.clear();
  pendingDetails.clear();
}
for (const event of ['kiwiki:books-changed', 'kiwiki:rating-changed', 'kiwiki:libraries-changed',
  'kiwiki:favorite-changed', 'kiwiki:reading-reset']) {
  window.addEventListener(event, invalidateDetailCache);
}
document.addEventListener('viewer-progress-flushed', invalidateDetailCache);

// 실패 알림(alert) 글: 번역된 안내에 서버가 준 까닭을 넣고, 문의 번호를 끝에 한 줄로 붙인다.
// 서버 500·503의 까닭은 끝에 같은 "[번호]"를 달고 오므로 그것을 떼어 번호가 한 번만 보이게 한다.
function failureAlertText(key, failure) {
  const reference = errorReference(failure);
  const message = i18n.t(key, {error: stripErrorReference(failure?.error, reference)});
  return reference ? `${message}\n${i18n.t('common.error_reference_label')}: ${reference}` : message;
}

function preloadCoreDetailDependencies() {
  if (typeof import.meta.resolve !== 'function') return;
  // 첫 상세 요청에서 정적 import 계층을 차례로 기다리지 않도록 화면 전용 파일을 함께 요청한다.
  for (const path of [
    './header_view.js', './remote_file.js', './volume_audiobook_view.js',
    './volume_video_view.js', './volume_grid_view.js', './volume_list_view.js',
  ]) {
    const hint = document.createElement('link');
    hint.rel = 'modulepreload';
    hint.href = import.meta.resolve(path);
    hint.setAttribute('fetchpriority', 'high');
    document.head.append(hint);
  }
}

let coreDetailAttempt = 0;
const loadCoreDetail = lazyModule(() => {
  const attempt = ++coreDetailAttempt;
  // 브라우저가 실패한 import URL을 기억하므로 진입 파일은 새 URL로 재시도한다.
  if (attempt === 1) {
    preloadCoreDetailDependencies();
    return import('../detail_render.js');
  }
  return import(`../detail_render.js?retry=${attempt}`);
}, { notifyFailure: false });

bindDetailInteractions();
installDetailReturnFocus();
let detailRequestSerial = 0;
let pendingDetailCard = null;

function clearPendingDetailCard() {
  if (!pendingDetailCard) return;
  pendingDetailCard.classList.remove('book-card--opening');
  pendingDetailCard.removeAttribute('aria-busy');
  pendingDetailCard = null;
}

function setDetailPluginLayout(detailView, enabled) {
  const mainContent = document.querySelector('.library-main-content');
  const elements = [
    detailView, mainContent, mainContent?.closest('.media-library-container'),
    mainContent?.closest('.main-wrapper'),
  ];
  for (const element of elements) element?.classList.toggle('detail-plugin-view', enabled);
}

// 플러그인 상세 번들(HTML·CSS와 약 290KB 스크립트)은 페이지가 열려 있는 동안 바뀌지 않는다.
// 앱과 함께 배포되는 내장 상세 화면의 번들은 처음 받은 것을 기억해, 다음 상세부터는 번들 요청을
// 다시 기다리지 않고 초기 데이터 요청을 상세 조회와 함께 바로 보낸다. 실패한 응답은 기억하지 않는다.
// 외장 플러그인의 번들은 같은 탭에서도 서버에서 갱신될 수 있으므로 상세를 열 때마다 새로 받는다.
const detailBundleCache = new Map();
// builtin_providers/__init__.py의 RABBIT_PROVIDER_ID. 앱이 이 id를 예약해 외장 플러그인은 쓸 수 없다.
const BUILTIN_DETAIL_PROVIDERS = new Set(['rabbit_plugins']);
function loadDetailBundle(pluginId) {
  if (pluginId === 'core') return Promise.resolve(null);
  const remember = BUILTIN_DETAIL_PROVIDERS.has(pluginId);
  let pending = remember ? detailBundleCache.get(pluginId) : null;
  if (!pending) {
    pending = api.fetchPluginDetailUiBundle(pluginId).then((result) => {
      const bundle = result?.success && result.bundle ? result.bundle : null;
      if (!bundle) detailBundleCache.delete(pluginId);
      return bundle;
    }).catch((err) => {
      detailBundleCache.delete(pluginId);
      console.error(`[Detail] 플러그인 상세뷰 번들 로드 실패 (${pluginId}):`, err);
      return null;
    });
    if (remember) detailBundleCache.set(pluginId, pending);
  }
  return pending;
}
// 별점 조작(utils/rating_control.js)은 처음 쓸 때 한 번 불러온다. 내장 상세 화면도 같은 모듈을 쓴다.
let ratingControlModule = null;
function loadRatingControl() {
  ratingControlModule ??= import('../utils/rating_control.js').catch((error) => {
    console.warn('[Detail] 별점 조작을 불러오지 못했습니다:', error);
    ratingControlModule = null;
    return null;
  });
  return ratingControlModule;
}
window.addEventListener('kiwiki:view-changing', event => {
  const detailView = document.getElementById('book-detail-view');
  if (event.detail?.viewName === 'detail') {
    setDetailPluginLayout(detailView, detailView?.dataset.pluginLayout === '1');
  } else {
    ++detailRequestSerial;
    clearPendingDetailCard();
    setDetailPluginLayout(detailView, false);
  }
  // 화면이 바뀌면 띄워 둔 상태를 치운다. 가려 둔 상세 내용은 그대로 남는다.
  clearDetailState(detailView);
});

// 상세 화면에는 돌아가기 단추가 없다. 목록·홈·검색 결과로는 브라우저 뒤로 가기(안드로이드 뒤로 제스처 포함)나
// 사이드바로 돌아가고, 목록 위치와 연 카드의 초점은 goBackToList와 return_focus.js가 되살린다.
//
// 카드를 눌러 상세를 열면 누른 카드가 가려져 키보드 초점이 BODY로 떨어지고, 다음 Tab은 페이지 처음부터
// 시작했다. 코어 상세가 보이면 작품 제목(머리의 h3, tabindex="-1")으로 옮긴다. 화면 낭독기는 연 작품의 이름을 읽고,
// 다음 Tab은 제목 줄의 단추부터 이어진다. 사용자가 그사이 다른 곳(검색창 등)에 초점을 두었으면 건드리지 않는다.
// 내장 상세 화면은 스스로 같은 일을 한다(builtin_providers/rabbit/detail/script.js focusTitleWhenLost).
function focusCoreDetailTitleWhenLost(detailView) {
  const title = detailView.querySelector('#detail-header-meta-view .book-detail-title');
  if (!title || !title.getClientRects().length) return;
  const active = document.activeElement;
  if (active && active !== document.body && active !== document.documentElement && active.getClientRects().length) return;
  title.focus({ preventScroll: true });
}

// 그리드 뷰 → 상세 뷰 전환
export async function openBookDetail(event, seriesName, libraryId, representativeBookId = null, displayTitle = '', options = {}) {
  const detailView = document.getElementById('book-detail-view');
  if (!detailView) return;
  const openingCard = event?.target?.closest?.('.book-card') || null;
  if (openingCard && openingCard === pendingDetailCard) return;
  clearPendingDetailCard();
  const requestSerial = ++detailRequestSerial;
  // 같은 요청을 그대로 다시 보낸다. 실패 화면의 '다시 시도'가 쓴다.
  const retry = () => openBookDetail(null, seriesName, libraryId, representativeBookId, displayTitle, { showLoading: true });

  // 현재 탭에서의 상세 뷰 활성 세션 기록 (새 탭 진입 보안 구분을 위함)
  try {
    sessionStorage.setItem('kiwiki_tab_session', 'active');
  } catch (e) {}

  const safeSeriesName = seriesName || '';
  const safeDisplayTitle = String(displayTitle || '').trim() || safeSeriesName;
  // 전달된 libraryId가 없으면 현재 상태값을 사용하되, 대시보드 시스템성 값이면 'all'로 대체 처리
  const activeLibId = libraryId || state.currentLibraryId || 'all';

  // 현재 화면의 스크롤 위치 저장 (목록/대시보드에서 상세 뷰로 최초 진입하는 경우에만 저장)
  const isAlreadyOpen = detailView && detailView.style.display !== 'none';
  if (!isAlreadyOpen) {
    // 상세를 닫으면 키보드 초점을 이 카드(또는 초점이 있던 요소)로 돌려놓는다(return_focus.js).
    rememberDetailOpener(openingCard, safeSeriesName, representativeBookId);
    state.scrollPositions = state.scrollPositions || {};
    const mainContent = document.querySelector('.library-main-content');
    const currentScrollY = (mainContent && mainContent.scrollTop > 0)
      ? mainContent.scrollTop
      : (window.pageYOffset || document.documentElement.scrollTop || 0);

    state.scrollPositions['last_pos'] = currentScrollY;
    state.scrollPositions[state.currentLibraryId] = currentScrollY;
    state.scrollPositions[activeLibId] = currentScrollY;

    console.log(`[Scroll-Debug] SAVED scroll position: ${currentScrollY}px (Current lib: ${state.currentLibraryId}, Active lib: ${activeLibId})`);
  } else {
    console.log(`[Scroll-Debug] PRESERVED existing scroll position: ${state.scrollPositions ? state.scrollPositions['last_pos'] : 0}px (Detail view already open)`);
  }

  // 응답을 기다리는 동안 눌렸다는 것을 알린다. 목록에서 연 경우에는 화면을 미리 바꾸지 않고
  // 누른 카드에만 표시하고, 뒤에 보여 줄 화면이 없는 경우(주소로 바로 진입, 다시 시도)에만
  // 상세 화면 자리에 '불러오는 중'을 띄운다.
  if (options.showLoading) {
    if (!isAlreadyOpen) switchActiveView('detail');
    showDetailState(detailView, { kind: 'loading', titleKey: 'detail.loading' });
  } else if (openingCard) {
    pendingDetailCard = openingCard;
    openingCard.classList.add('book-card--opening');
    openingCard.setAttribute('aria-busy', 'true');
  }

  try {
    // Load the renderer in parallel with the book query, not one network
    // round-trip later. Handle rejection immediately on abandoned navigation.
    const requestType = state.currentLibraryType || 'general';
    const requestSectionId = state.librarySectionsEnabled ? (state.currentLibrarySectionId ?? null) : null;
    const detailViewPluginId = state.detailViewProviders?.[requestType] || 'core';
    const builtinDetail = BUILTIN_DETAIL_PROVIDERS.has(detailViewPluginId);
    const bookLibrary = requestType === 'general' || requestType === 'adult';
    const loadInitialData = async (bundle, bookId, expectedSeries, expectedLibrary) => {
      const params = new URLSearchParams({type: requestType, book_id: String(bookId), mode: bundle.initial_data_mode, limit: '18'});
      if (builtinDetail) {
        const library = Number(expectedLibrary);
        if (Number.isSafeInteger(library) && library > 0) params.set('expected_library_id', String(library));
        if (bookLibrary && expectedSeries) params.set('expected_series_name', expectedSeries);
      }
      const url = `/api/media/dashboard/widgets/${encodeURIComponent(detailViewPluginId)}/data?${params}`;
      return getDetailData(url, async () => {
        const response = await fetch(url, {
          cache: 'no-store', signal: AbortSignal.timeout(60000),
        });
        const result = await response.json();
        if (!response.ok || !result.success) throw new Error('상세정보 준비에 실패했습니다.');
        return result;
      }, options.restoreHistory === true);
    };
    const bundlePromise = loadDetailBundle(detailViewPluginId);
    // 코어 상세의 HTML은 작품 API와 함께 준비한다. 플러그인 상세는 필요할 때만 코어 모듈을 읽는다.
    const rendererPromise = bundlePromise.then(bundle => bundle ? null : loadCoreDetail());
    // 작품이 없거나 이미 이동했으면 아래에서 이 Promise를 기다리지 않을 수 있다.
    rendererPromise.catch(() => {});
    // Cards normally supply the representative ID. Its metadata can be
    // prepared without waiting for the core series query to finish.
    const preparedPromise = bundlePromise.then(async bundle => {
      if (!bundle?.initial_data_mode || !representativeBookId || requestSerial !== detailRequestSerial) return null;
      if (builtinDetail && !(Number(activeLibId) > 0)) return null;
      try {
        return {bookId: String(representativeBookId), data: await loadInitialData(
          bundle, representativeBookId, safeSeriesName, activeLibId,
        )};
      } catch (error) { return {bookId: String(representativeBookId), error}; }
    });
    const detailKey = JSON.stringify([requestType, String(activeLibId), safeSeriesName, String(representativeBookId ?? '')]);
    const restoreData = options.restoreHistory === true;
    const data = await getDetailData(detailKey,
      () => api.fetchMediaDetail(requestType, activeLibId, safeSeriesName, representativeBookId), restoreData);
    if (requestSerial !== detailRequestSerial) return;

    if (data.success && !isMissingDetail(data)) {
      const meta = data.meta;
      const books = data.books || [];
      const actualLibraryId = (books.length > 0 && books[0].library_id) ? books[0].library_id : activeLibId;
      // 오디오북·영상의 books는 트랙·에피소드이고 작품(부모) id는 meta.id다. 카드도 부모 id를 넘기고, 상세 번들도
      // 부모 id로 자료를 묻는다(script.js apiUrl: media ? meta.id : books[0].id). 트랙 id로 물으면 서버가 400을 준다.
      const usesParentMediaId = requestType === 'audiobook' || requestType === 'video';
      const initialDetailBookId = usesParentMediaId
        ? (meta.id || representativeBookId || null)
        : (books[0]?.id || meta.id || null);
      // 상세페이지 본문 렌더러 결정: 이 세션에 코어가 아닌 플러그인이 지정돼 있으면
      // 그 플러그인의 detail_view UI 번들로 header+volumes 영역을 통째로 대체한다.
      // 실패/미지정 시 항상 기존 코어 렌더링으로 폴백한다 (기본값 100% 유지).
      const pluginDetailBundle = await bundlePromise;
      if (requestSerial !== detailRequestSerial) return;

      // Opt-in providers can prepare their authoritative metadata before the
      // detail DOM is replaced, so exclusions and dates never flash old values.
      let initialDetailData = null;
      let initialDetailDataPromise = null;
      if (pluginDetailBundle?.initial_data_mode) {
        const bookId = String(initialDetailBookId || '');
        const seriesIdentity = meta.series_name || safeSeriesName;
        const sameIdentity = !builtinDetail || (
          Number(activeLibId) === Number(actualLibraryId) && (!bookLibrary || seriesIdentity === safeSeriesName)
        );
        // A different volume within this verified edition can supply the same integrated payload.
        // If the speculative request is for another edition, start the correct request immediately.
        const clickedBookId = String(representativeBookId || '');
        const canReusePrepared = sameIdentity && (
          clickedBookId === bookId || (builtinDetail && bookLibrary &&
            books.some(book => String(book.id) === clickedBookId))
        );
        const loadVerifiedData = async () => {
          const prepared = canReusePrepared ? await preparedPromise : null;
          if (requestSerial !== detailRequestSerial) return null;
          if (prepared?.data) return prepared.data;
          if (prepared?.error) throw prepared.error;
          return loadInitialData(pluginDetailBundle, bookId, seriesIdentity, actualLibraryId);
        };
        if (detailViewPluginId === 'rabbit_plugins') {
          initialDetailDataPromise = loadVerifiedData().catch(() => null);
          initialDetailData = await Promise.race([
            initialDetailDataPromise, new Promise(resolve => setTimeout(() => resolve(null), 120)),
          ]);
        } else {
          initialDetailData = await loadVerifiedData();
        }
        if (requestSerial !== detailRequestSerial) return;
      }

      let renderer;
      try {
        renderer = await rendererPromise;
      } catch (error) {
        if (requestSerial === detailRequestSerial) {
          showDetailLoadFailure(detailView, false, retry, error, { componentFailed: true });
        }
        return;
      }
      if (requestSerial !== detailRequestSerial) return;

      state.detailSeriesName = safeSeriesName;
      state.detailLibraryId = actualLibraryId;
      state.detailRepresentativeBookId = usesParentMediaId
        ? initialDetailBookId
        : (representativeBookId || (books.length > 0 ? books[0].id : null));
      state.detailBookIds = books.map(book => Number(book.id)).filter(Number.isFinite);
      state.detailDisplayTitle = safeDisplayTitle;
      state.detailMeta = meta;
      const detailViewKey = `${requestType}:${actualLibraryId}:${safeSeriesName}`;
      if (detailVolumeViewState.key !== detailViewKey) {
        detailVolumeViewState.key = detailViewKey;
        detailVolumeViewState.unreadOnly = false;
        detailVolumeViewState.sortOrder = 'oldest';
      }

      detailView.dataset.pluginLayout = pluginDetailBundle ? '1' : '';
      setDetailPluginLayout(detailView, Boolean(pluginDetailBundle));

      let mainContentHtml;
      if (pluginDetailBundle) {
        mainContentHtml = (pluginDetailBundle.css ? `<style id="plugin-detail-view-style-${detailViewPluginId}">${pluginDetailBundle.css}</style>` : '')
          + (pluginDetailBundle.html || '');
      } else {
        // 컴포넌트 렌더러 모듈 호출 (기본 코어 렌더링)
        const headerHtml = renderer.renderDetailHeader(meta, books, safeSeriesName, actualLibraryId, safeDisplayTitle);
        const volumesSectionHtml = renderer.renderVolumesList(
          books,
          safeSeriesName,
          actualLibraryId,
          requestType,
          detailVolumeViewState
        );
        mainContentHtml = headerHtml + volumesSectionHtml;
      }

      const pendingStateHost = detailView.querySelector(':scope > .detail-state-host');
      detailView.innerHTML = `
        <div class="detail-page-layout">
          <div class="detail-page-main" id="detail-page-main-content">
            ${mainContentHtml}
          </div>
          <aside class="detail-page-sidebar" id="detail-widget-sidebar" style="display:none;"></aside>
        </div>
      `;
      // '불러오는 중'을 띄워 둔 경우, 아래에서 화면을 전환할 때까지 새 내용 대신 그 표시를 보여 준다.
      if (pendingStateHost) detailView.prepend(pendingStateHost);

      if (pluginDetailBundle) clearCoverTint();
      else applyCoverTint(document.getElementById('detail-cover-img-preview'));

      // Suppress native image/link drag ghosts without blocking text selection.
      detailView.ondragstart = (event) => {
        if (event.target.closest?.('img') || event.target.querySelector?.('img')) event.preventDefault();
      };

      if (pluginDetailBundle && pluginDetailBundle.js) {
        try {
          const mainEl = document.getElementById('detail-page-main-content');
          const scriptFn = new Function('pluginId', 'container', 'context', pluginDetailBundle.js);
          await withPluginGlobals(pluginDetailBundle.js, () => requestSerial === detailRequestSerial && mainEl.isConnected && scriptFn(detailViewPluginId, mainEl, {
            meta,
            books,
            initialDetailData,
            initialDetailDataPromise,
            seriesName: safeSeriesName,
            libraryId: actualLibraryId,
            type: requestType,
          }));
        } catch (err) {
          console.error(`[Detail] 플러그인 상세뷰 스크립트 실행 오류 (${detailViewPluginId}):`, err);
        }
      }

      // 플러그인 의존성을 기다리는 사이 다른 화면이나 작품으로 이동할 수 있다.
      if (requestSerial !== detailRequestSerial) return;

      // 데이터와 상세 번들을 모두 준비한 뒤 화면을 전환한다. 클릭 직후
      // 코어의 로딩 버튼이나 플러그인의 빈 프레임이 잠깐 보이지 않는다.
      switchActiveView('detail');
      if (!pluginDetailBundle) focusCoreDetailTitleWhenLost(detailView);
      updateCurrentCategoryIndicator(actualLibraryId);
      if (bookLibrary && initialDetailBookId) {
        import('./series_comments.js').then(module => {
          if (requestSerial === detailRequestSerial) {
            module.mountSeriesComments(detailView, requestType, actualLibraryId, initialDetailBookId);
          }
        }).catch(() => {});
      }
      if (data.detail_author_key && state.bookRecommendEnabled !== false) {
        mountAuthorBooks(detailView, requestType, data.detail_author_key, actualLibraryId, safeSeriesName);
      }

      // 도서 상세 사이드바 위젯(플러그인) 로드 - 본문 렌더링을 막지 않도록 논블로킹으로 로드.
      // 예전엔 "이 작가의 다른 도서"가 코어에 하드코딩돼 있었으나, 플러그인 개발자들이
      // "관련도서"/"유사한 태그 도서" 등 다른 알고리즘이나 아예 다른 성격의 위젯(예: 이 책에
      // 어울리는 음악 추천)으로 자유롭게 교체하고 싶다는 요청이 많아 detail_sidebar_widget
      // 플러그인 계약으로 완전히 분리했다 - 코어 기본값은 sample_plugins/metadata/
      // author_other_books 참조 구현이며, 설치 여부는 관리자의 선택이다.
      // 사이드바는 폭 고정(336px, 카드 2열)이고 본문은 flex:1이라, 사이드바가 없거나
      // 숨겨져도 본문이 자동으로 남는 공간을 채운다 - 별도 폭 조정 클래스가 필요 없다.
      (async () => {
        if (state.bookRecommendEnabled === false) return; // 설정 > 내 설정의 "도서 추천기능" 해제 시 요청 자체를 안 보냄
        const sidebar = document.getElementById('detail-widget-sidebar');
        if (!sidebar) return;
        try {
          // 목록 조회 + 위젯별 데이터 조회 2회 왕복이던 것을 서버에서 한 번에 묶어 반환하도록
          // 통합 - 위젯이 1개뿐인 기본 설치 상태에서도 상세 페이지를 열 때마다 불필요한
          // 네트워크 왕복이 추가되는 걸 막는다.
          const res = await api.fetchDetailSidebarWidgets(requestType, safeSeriesName, actualLibraryId);
          if (requestSerial !== detailRequestSerial || !sidebar.isConnected) return;
          if (!res.success || !Array.isArray(res.widgets) || res.widgets.length === 0) return;

          let sectionsRendered = 0;
          res.widgets.forEach((widget) => {
            if (widget.id === 'author_other_books' || !Array.isArray(widget.items) || widget.items.length === 0) return;

            const section = document.createElement('div');
            section.className = 'detail-sidebar-widget-section';
            section.dataset.pluginId = widget.id;
            section.innerHTML = `<h3 class="detail-sidebar-title">${escapeHtml(widget.title)}</h3><div class="detail-sidebar-grid"></div>`;
            const grid = section.querySelector('.detail-sidebar-grid');

            widget.items.forEach((item) => {
              grid.appendChild(renderDetailSidebarWidgetItem(item, actualLibraryId));
            });

            sidebar.appendChild(section);
            sectionsRendered += 1;
          });

          if (sectionsRendered > 0) sidebar.style.display = '';
        } catch (err) {
          console.error('[Detail] 사이드바 위젯 로드 실패:', err);
        }
      })();

      // 헤더의 별점(.detail-score)을 0.5점 단위 별점 조작으로 바꾼다(utils/rating_control.js).
      // 별점 위젯이 없으면(조회 404) 메타데이터 점수를 정적인 별로만 둔다. detail_view 플러그인이
      // 본문을 통째로 대체한 경우는 이 자리 자체가 없으므로 건너뛴다.
      if (!pluginDetailBundle) {
        const scoreRoot = document.getElementById('detail-score-root');
        if (scoreRoot) {
          const libType = requestType;
          const ratingContext = {
            seriesName: safeSeriesName,
            libraryId: actualLibraryId,
            bookId: state.detailRepresentativeBookId,
            author: meta.author || '',
            isbn: meta.isbn || '',
          };
          // 모듈을 불러오는 동안에는 머리가 그린 정적인 별이 같은 높이(.detail-score min-height)로 자리를 지킨다.
          Promise.all([loadRatingControl(), api.refreshRatingsEnabled()]).then(([control, ratingsOn]) => {
            if (requestSerial !== detailRequestSerial || !control || !scoreRoot.isConnected) return;
            control.mountRatingControl(scoreRoot, {
              prefix: 'detail-score',
              initial: (Number(meta.score) || 0) / 20,
              // 관리자가 별점을 껐으면 조회하지 않는다(서버도 404로 거절한다). 작품 정보 점수만 정적인 별로 남는다.
              // 꺼진 줄 안 지 1분이 지났으면 refreshRatingsEnabled가 공개 설정을 다시 읽어 확인한다.
              load: ratingsOn ? () => api.fetchRatingWidget(libType, ratingContext) : null,
              submit: rating => api.submitRating(libType, ratingContext, rating),
              // 조작이 화면 낭독기에 알리므로 토스트는 눈으로 보는 확인만 맡는다.
              onSaved: (kind) => {
                const message = control.translateRating(kind === 'removed' ? 'detail.rating_removed' : 'detail.rating_saved');
                import('../view_manager.js').then(view => view.showToast?.(message)).catch(() => {});
              },
            });
          });
        }
      }

      // 메타데이터 비동기 로드 추천 후보군 검색
      const triggerRecommendSearch = () => {
        const recSection = document.getElementById('meta-recommend-section');
        const recList = document.getElementById('recommend-candidates-list');
        if (recSection && recList) {
          recSection.style.display = 'block';
          recList.innerHTML = `<div style="font-size:0.75rem; color: var(--app-text-muted);"><i class="fa-solid fa-circle-notch fa-spin"></i> ${escapeHtml(i18n.t('detail.loading_recommend'))}</div>`;
          Promise.all([api.fetchMetaRecommend(requestType, seriesName), loadCoreDetail()]).then(([res, coreRenderer]) => {
            if (requestSerial !== detailRequestSerial || !recList.isConnected) return;
            if (res.success && res.recommends && res.recommends.length > 0) {
              recList.innerHTML = coreRenderer.renderRecommendList(res.recommends, seriesName);

              // 적용 버튼 클릭 이벤트 바인딩
              recList.querySelectorAll('.btn-apply-meta').forEach(btn => {
                btn.addEventListener('click', async (e) => {
                  const sourceBookId = e.target.dataset.sourceId;
                  const confirmApply = confirm(i18n.t('modal.copy_confirm', {seriesName: seriesName}));
                  if (!confirmApply) return;

                  e.target.disabled = true;
                  e.target.innerText = i18n.t('modal.applying');

                  const formData = new FormData();
                  formData.append('type', requestType);
                  formData.append('target_series', safeSeriesName);
                  formData.append('target_library_id', actualLibraryId);
                  formData.append('source_book_id', sourceBookId);

                  try {
                    const copyRes = await api.copyMetadata(formData);
                    if (requestSerial !== detailRequestSerial) return;
                    if (copyRes.success) {
                      alert(copyRes.message);
                      openBookDetail(null, safeSeriesName, actualLibraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
                    } else {
                      alert(failureAlertText('modal.apply_fail', copyRes));
                      e.target.disabled = false;
                      e.target.innerText = i18n.t('detail.btn_apply_meta');
                    }
                  } catch (err) {
                    if (requestSerial !== detailRequestSerial) return;
                    console.error('메타데이터 복사 오류:', err);
                    alert(i18n.t('modal.server_error'));
                    e.target.disabled = false;
                    e.target.innerText = i18n.t('detail.btn_apply_meta');
                  }
                });
              });
            } else {
              recList.innerHTML = `<div style="font-size:0.75rem; color: var(--app-text-muted);">${i18n.t('modal.no_recommend')}</div>`;
            }
          }).catch(err => {
            if (requestSerial !== detailRequestSerial || !recList.isConnected) return;
            console.error('추천 데이터 로드 실패:', err);
            recList.innerHTML = `<div style="font-size:0.75rem; color:#ef4444;">${i18n.t('modal.recommend_fail')}</div>`;
          });
        }
      };

      // 메타데이터가 공란이거나 기본 설명일 때 자동 트리거 분기
      // (영상 강좌는 show.yaml 스캔 메타 전용이라 도서용 메타 추천 검색 대상이 아님)
      const isMetaEmpty = (requestType !== 'video') && !meta.is_music && (!meta.summary || meta.summary === '등록된 설명이 없습니다.');
      if (isMetaEmpty) {
        triggerRecommendSearch();
      } else {
        const btnManual = document.getElementById('btn-manual-meta-search');
        if (btnManual) {
          btnManual.style.display = 'inline-block';
          btnManual.addEventListener('click', () => {
            btnManual.style.display = 'none';
            triggerRecommendSearch();
          });
        }
      }

      const repIdForHistory = state.detailRepresentativeBookId || '';
      const displayTitleForHistory = state.detailDisplayTitle || '';
      const currentType = requestType;
      const obfuscatedQuery = encodeDetailParams({
        series: safeSeriesName,
        libraryId: actualLibraryId,
        repBookId: repIdForHistory || null,
        displayTitle: displayTitleForHistory || null,
        type: currentType
      });
      const sectionQuery = requestSectionId == null ? '' : `&section=${encodeURIComponent(requestSectionId)}`;
      const detailHash = `#detail?${obfuscatedQuery}${sectionQuery}`;
      const previousHistoryState = history.state;
      const previousReturnState = previousHistoryState?.view === 'detail'
        ? (previousHistoryState.returnState || null)
        : (previousHistoryState && typeof previousHistoryState === 'object' ? previousHistoryState : null);
      const returnLibraryId = previousReturnState?.libraryId ?? state.currentLibraryId;
      const savedReturnScroll = state.scrollPositions?.[String(returnLibraryId)]
        ?? state.scrollPositions?.last_pos
        ?? 0;
      const returnState = previousReturnState
        ? {
          ...previousReturnState,
          scrollTop: previousReturnState.scrollTop ?? Number(savedReturnScroll),
        }
        : null;
      const detailHistoryState = {
        view: 'detail',
        type: currentType,
        ...(state.librarySectionsEnabled ? { sectionId: requestSectionId } : {}),
        series: safeSeriesName,
        libraryId: actualLibraryId,
        sourceLibraryId: state.currentLibraryId || actualLibraryId,
        repBookId: repIdForHistory || null,
        displayTitle: displayTitleForHistory || null,
        returnState,
      };

      const relatedNavigation = isDifferentDetail(previousHistoryState, detailHistoryState);
      detailHistoryState.hasPreviousDetail = relatedNavigation
        || !!previousHistoryState?.hasPreviousDetail;
      if (history.state?.view === 'viewer') {
        // A delayed detail refresh must not append a route above an open reader.
      } else if (relatedNavigation || !window.location.hash.startsWith('#detail')) {
        history.pushState(detailHistoryState, '', detailHash);
        // 저장하지 않은 편집이 있을 때 브라우저 뒤로 가기를 취소하면 이 기록으로 되돌아온다(history_navigation.js).
        state.detailHistoryEntry = { state: detailHistoryState, index: currentHistoryIndex() };
      } else {
        history.replaceState(detailHistoryState, '', detailHash);
        state.detailHistoryEntry = { state: detailHistoryState, index: currentHistoryIndex() };
      }

      // 처음 열 때와 상세 안에서 다른 작품을 열 때는 새 작품의 맨 위부터 보여 준다. 같은 작품을 다시 그릴 때는
      // (메타데이터 적용 등) 보던 위치를 지킨다.
      if (!isAlreadyOpen || relatedNavigation) {
        window.scrollTo({ top: 0, behavior: scrollBehavior() });
        // 좁은 화면(1200px 이하)에서는 문서가 아니라 목록 영역이 스크롤된다. 목록을 내려 둔 채 카드를 열면
        // 상세도 그 위치에서 시작해 제목·읽기 단추가 화면 밖에 있었다. 목록 위치는 위에서 저장했고
        // 돌아갈 때 goBackToList가 되살린다.
        const scrolledMain = document.querySelector('.library-main-content');
        if (scrolledMain && scrolledMain.scrollTop > 0) scrolledMain.scrollTop = 0;
      }
    } else {
      // 서버가 돌려준 오류 문구는 화면에 넣지 않고 콘솔에만 남긴다.
      if (!data.success) console.error('[detail] 상세 정보 요청 실패:', data.error);
      showDetailLoadFailure(detailView, data.success, retry, data);
    }
  } catch (e) {
    if (requestSerial !== detailRequestSerial) return;
    console.error('[detail] openBookDetail 에러:', e);
    showDetailLoadFailure(detailView, false, retry, e);
  } finally {
    if (requestSerial === detailRequestSerial) clearPendingDetailCard();
  }
}

// 없는 작품이나 볼 수 없는 작품을 요청하면 서버는 success:true에 error_code "series_not_found"를
// 붙여 돌려준다(services/book_detail_service.py). 코드를 보내지 않는 응답에 대비해 예전 판단도 남겨 둔다:
// 권/트랙이 하나도 없고 작품 id도 없으면(오디오북·영상은 실제 항목이면 meta.id가 있다) 찾을 수 없는 작품으로 본다.
function isMissingDetail(data) {
  if (data.error_code === 'series_not_found') return true;
  const books = Array.isArray(data.books) ? data.books : [];
  return books.length === 0 && !data.meta?.id;
}

const DETAIL_STATE_CLASS = 'detail-view--state';

// 상세 화면의 내용을 지우지 않고 그 위에 상태 블록을 띄운다(나머지는 CSS로 가린다).
// 직전에 보던 작품이 그대로 남아 있어 '뒤로'로 바로 돌아갈 수 있다.
function showDetailState(detailView, options) {
  let host = detailView.querySelector(':scope > .detail-state-host');
  if (!host) {
    host = document.createElement('div');
    host.className = 'detail-state-host';
    detailView.prepend(host);
  }
  detailView.classList.add(DETAIL_STATE_CLASS);
  return renderState(host, options);
}

function clearDetailState(detailView) {
  if (!detailView) return;
  detailView.classList.remove(DETAIL_STATE_CLASS);
  detailView.querySelector(':scope > .detail-state-host')?.remove();
}

// 실패 화면에서 돌아갈 곳: 직전에 보던 작품('detail'), 브라우저 기록의 이전 화면('history'),
// 지금 그려져 있는 목록·홈('list'), 뒤에 아무 화면도 없는 주소 진입('home').
function getDetailReturnTarget(detailView) {
  const current = history.state;
  if (current?.view !== 'detail') return current?.view ? 'list' : 'home';
  const retained = matchesRetainedDetailHistory({
    hasContent: !!detailView.querySelector(':scope > .detail-page-layout'),
    series: state.detailSeriesName,
    libraryId: state.detailLibraryId,
    representativeBookId: state.detailRepresentativeBookId,
    libraryType: state.currentLibraryType || 'general',
  }, current);
  if (retained) return 'detail';
  return (current.returnState || current.hasPreviousDetail) ? 'history' : 'home';
}

function leaveDetailState(detailView) {
  const target = getDetailReturnTarget(detailView);
  if (target === 'detail') {
    clearDetailState(detailView);
    return;
  }
  if (target === 'home' && typeof window.selectCategory === 'function') {
    window.selectCategory('home', true);
    return;
  }
  goBackToList();
}

// 작품을 불러오지 못했을 때: 무슨 일인지 쉬운 말로 알리고, 다시 시도와 돌아가기를 준다.
// failure(응답 본문 또는 오류)가 로그인이 풀렸다는 뜻이면 '다시 로그인' 안내로 바꾼다.
function showDetailLoadFailure(detailView, isMissing, retry, failure = null, { componentFailed = false } = {}) {
  switchActiveView('detail');
  const goesHome = getDetailReturnTarget(detailView) === 'home';
  const block = showDetailState(detailView, isSessionEnded(failure) ? sessionEndedState() : {
    kind: 'error',
    titleKey: isMissing ? 'detail.missing_title' : 'detail.load_failed_title',
    descKey: componentFailed ? 'common.component_load_failed' : (isMissing ? 'detail.missing_desc' : 'common.try_again_later'),
    // 서버 오류로 불러오지 못했을 때만 문의 번호를 보여 준다. '찾을 수 없음'은 서버 오류가 아니다.
    reference: isMissing ? '' : errorReference(failure),
    actions: [
      { id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true, onClick: retry },
      // 별도 의존 파일이 실패한 경우 브라우저 모듈 캐시를 비우려면 페이지를 다시 열어야 한다.
      ...(componentFailed ? [{ id: 'reload', labelKey: 'common.reload_page', onClick: () => window.location.reload() }] : []),
      {
        id: 'back',
        labelKey: goesHome ? 'common.go_home' : 'common.back',
        icon: goesHome ? 'fa-house' : 'fa-arrow-left',
        onClick: () => leaveDetailState(detailView),
      },
    ],
  });
  // 누른 카드는 화면에서 사라졌으므로, 다른 곳에 입력 중이 아니면 키보드 초점을 첫 버튼으로 옮긴다.
  focusStateAction(block);
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

// 도서 상세 사이드바 위젯 아이템 1개 렌더링.
// 대시보드 위젯(dashboard_widget)과 동일한 아이템 스키마를 공유한다:
// - item_type: 'metric' -> 도서와 무관한 자유 형식 카드 (예: "이 도서 무드 음악")
// - link(외부 URL) -> 새 탭으로 여는 단순 링크 카드
// - book_id/series_name -> 코어 도서로 연결되는 카드(클릭 시 상세 이동, "이어읽기" 지원)
function mountAuthorBooks(detailView, type, authorKey, libraryId, series) {
  const anchor = detailView.querySelector('[data-recommendation-section], #meta-recommend-section');
  if (!anchor) return;
  const section = document.createElement('section');
  section.className = 'ds-recommendations detail-author-books';
  section.hidden = true;
  const title = document.createElement('h2');
  title.textContent = i18n.t('detail.more_by_author');
  const cards = document.createElement('div');
  cards.className = detailView.querySelector('.ds') ? 'ds-books' : 'detail-author-books-grid';
  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'btn-toggle';
  more.textContent = i18n.t('detail.summary_more');
  const heading = document.createElement('div');
  heading.className = 'ds-section-heading';
  heading.append(title);
  section.append(heading, cards, more);
  anchor.after(section);
  let page = 1;
  let busy = false;
  async function load() {
    if (busy) return;
    busy = true;
    more.disabled = true;
    try {
      const result = await api.fetchBooksList({type, libraryId: 'all', page, limit: 30,
        sort: 'asc', authorKey, readFilter: '', redirectOnUnauthorized: false});
      if (!section.isConnected || !result.success) return;
      const items = (result.series || [])
        .filter(item => String(item.library_id) !== String(libraryId) || item.series_name !== series)
        .map(item => ({...item, display_name: item.series_alias || item.series_name,
          book_id: item.representative_book_id || item.id, cover: item.cover_image}));
      const renderer = detailView.querySelector('.ds')?.renderLinkedBooks;
      cards.append(...(renderer
        ? renderer(items, cards.childElementCount)
        : items.map(item => renderDetailSidebarWidgetItem(item, libraryId))));
      more.hidden = !result.has_more;
      section.hidden = !cards.childElementCount && !result.has_more;
      page++;
    } catch (error) {
      console.debug('[Detail] 작가 도서 조회 실패', error);
    } finally {
      busy = false;
      more.disabled = false;
    }
  }
  more.addEventListener('click', load);
  void load();
}

function renderDetailSidebarWidgetItem(item, fallbackLibraryId) {
  if (item && (item.item_type === 'metric' || item.metric)) {
    const el = document.createElement('div');
    el.className = 'dashboard-metric-card';
    const metric = escapeHtml(item.metric || item.title || '');
    const value = escapeHtml(item.value || '');
    const desc = item.description ? `<span class="dashboard-metric-desc">${escapeHtml(item.description)}</span>` : '';
    el.innerHTML = `<span class="dashboard-metric-label">${metric}</span><strong class="dashboard-metric-value">${value}</strong>${desc}`;
    return el;
  }

  const rawLink = item && item.link;
  if (rawLink && rawLink !== '#') {
    // 플러그인이 준 링크는 http(s)·같은 사이트 주소일 때만 링크로 만든다. javascript:/data: 등이면 이동하지 않는 카드로 보여 준다.
    const link = safeLinkUrl(rawLink);
    const el = document.createElement(link ? 'a' : 'div');
    el.className = 'detail-sidebar-link-card';
    if (link) {
      el.href = link;
      el.target = '_blank';
      el.rel = 'noopener noreferrer';
    }
    // 표지도 이미지 주소로 쓸 수 있을 때만 쓰고, 쓸 수 없거나 받지 못하면 앱 기본 표지로 바꾼다.
    const cover = item.cover ? (safeImageUrl(item.cover) || '/static/images/default_cover.jpg') : '';
    el.innerHTML = `
      ${cover ? `<img class="detail-sidebar-link-card-cover" src="${escapeHtml(cover)}" alt="">` : ''}
      <span class="detail-sidebar-link-card-title">${escapeHtml(item.title || link)}</span>
    `;
    bindImageFallback(el.querySelector('img'), '/static/images/default_cover.jpg');
    return el;
  }

  const seriesName = item && item.series_name;
  const libraryId = (item && item.library_id != null) ? item.library_id : fallbackLibraryId;
  const bookId = item && item.book_id;
  return createBookCard({
    id: bookId,
    representative_book_id: bookId,
    series_name: seriesName || item.title || '',
    cover_image: item.cover,
    file_format: item.file_format,
    library_id: libraryId,
  }, {
    actionTitle: i18n.t('detail.continue_reading'),
    onPrimaryClick: (e) => openBookDetail(e, seriesName || item.title, libraryId, bookId, seriesName || item.title),
    onActionClick: (e) => {
      if (typeof window.resumeSeries === 'function') {
        window.resumeSeries(e, seriesName, libraryId, bookId);
      }
    },
  });
}

// 상세 뷰 → 그리드 뷰/대시보드(또는 상세를 열었던 화면) 복귀
export function goBackToList(triggerBack = true) {
  ++detailRequestSerial;
  clearPendingDetailCard();
  if (triggerBack && history.state?.view === 'detail' && (history.state.returnState || history.state.hasPreviousDetail)) {
    history.back();
    return;
  }
  updateCurrentCategoryIndicator(state.currentLibraryId);

  const isMobileLayout = window.matchMedia('(max-width: 1200px)').matches;
  const avoidDocumentScrollRestore = isMobileLayout;

  const targetScroll = (state.scrollPositions && (
    state.scrollPositions['last_pos'] ?? 
    state.scrollPositions[state.currentLibraryId]
  )) || 0;

  console.log(`[Scroll-Debug] RESTORING scroll position to: ${targetScroll}px (Current lib: ${state.currentLibraryId})`);

  const returnView = getReturnViewName(state.currentLibraryId);
  switchActiveView(returnView);
  if (returnView === 'dashboard') {
    // Initial home requests may have completed while detail was active and
    // deliberately skipped rendering. Returning must resume that work too.
    // 홈 데이터는 여기서 한 번만 요청한다. 상세를 보는 동안 스캔이 끝나 캐시가 비워진 경우도
    // 이 호출이 다시 읽는다(loadDashboardData는 쓸 수 있는 캐시가 없으면 새로 요청한다).
    window.loadDashboardData?.();
  }

  // 상세에서 돌아올 때 저장된 스크롤 위치가 있으면 즉시 및 렌더 후 다중 복원
  const returnSerial = detailRequestSerial;
  const doScroll = (pos) => {
    if (returnSerial !== detailRequestSerial) return;
    if (avoidDocumentScrollRestore) {
      // 모바일 OS back(popstate) 경로에서는 문서 스크롤을 올리지 않고,
      // 실제 리스트 컨테이너만 복원해 상단 카테고리 UI 이탈을 방지한다.
      window.scrollTo(0, 0);
      document.documentElement.scrollTop = 0;
      document.body.scrollTop = 0;
    } else {
      window.scrollTo(0, pos);
      document.documentElement.scrollTop = pos;
      document.body.scrollTop = pos;
    }
    const mainContent = document.querySelector('.library-main-content');
    if (mainContent) mainContent.scrollTop = pos;
    const gridView = document.getElementById('books-grid-view');
    const dashView = document.getElementById('library-dashboard-view');
    if (gridView) gridView.scrollTop = mainContent ? 0 : pos;
    if (dashView) dashView.scrollTop = mainContent ? 0 : pos;
  };

  if (targetScroll >= 0) {
    try {
      doScroll(targetScroll);
      requestAnimationFrame(() => doScroll(targetScroll));
      setTimeout(() => doScroll(targetScroll), 50);
      setTimeout(() => doScroll(targetScroll), 150);
    } catch (e) {
      console.warn('[goBackToList] failed to restore scroll', e);
    }
  }

  // 상세를 보는 동안 스캔이 끝났다면 그사이 무효화된 목록만 지금 다시 불러온다.
  // 홈은 위에서 이미 요청했고, 설정·프로필·플러그인 화면에는 다시 불러올 목록이 없다.
  if (returnView === 'grid' && typeof window.refreshBooksListIfStale === 'function') {
    window.refreshBooksListIfStale();
  }

  // 상세 뷰 해시(#detail)가 남아있는 경우 브라우저 외부/홈으로 튕김(history.back) 없이 해시만 안전하게 제거
  if (window.location.hash.startsWith('#detail')) {
    try {
      const listState = { view: 'list', libraryId: state.currentLibraryId };
      const baseUrl = window.location.pathname + window.location.search;
      if (state.librarySectionsEnabled) {
        listState.type = state.currentLibraryType || 'general';
        listState.sectionId = state.currentLibrarySectionId ?? null;
        const params = new URLSearchParams({ library: listState.libraryId, type: listState.type });
        if (listState.sectionId != null) params.set('section', String(listState.sectionId));
        history.replaceState(listState, '', `${baseUrl}#${params}`);
      } else {
        history.replaceState(listState, '', baseUrl);
      }
    } catch (e) {}
  }
}

// 상세를 닫으면 돌아갈 화면. 설정·프로필·플러그인 화면에서 검색 등으로 상세를 열었다면
// 목록이 아니라 그 화면으로 돌아간다(그 화면의 내용은 가려져 있었을 뿐 그대로 남아 있다).
function getReturnViewName(libraryId) {
  const id = String(libraryId || '');
  if (id === 'home') return 'dashboard';
  if (id === 'top100_comics' || id === 'top100_novel') return 'top100';
  if (id === 'settings' || id === 'profile' || id === 'plugins' || id === 'stats') return id;
  if (id.startsWith('plugin_')) return 'plugin_custom';
  return 'grid';
}
