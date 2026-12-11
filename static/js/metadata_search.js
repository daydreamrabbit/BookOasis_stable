// metadata_search.js – 통합 도서 메타데이터 검색 및 선택 적용 모듈
import { state } from './state.js';
import * as api from './api.js';
import { buildFallbackCoverUrl } from './cover_fallback.js';
import { bindImageFallback, safeImageUrl, truncateHtml } from './utils/safe_html.js';
import { createErrorReference, errorReference, stripErrorReference } from './app_state.js';

let currentTargetBookId = null;
let currentSeriesName = null;
let isSeriesMode = false;
let bulkSearchQueue = null;
let cachedPlugins = null; // 플러그인 캐시
// 검색 요청 번호. 새 검색, 다른 책으로 다시 열기, 창 닫기마다 올라간다.
// 늦게 도착한 예전 검색의 응답(성공이든 실패든)은 화면을 바꾸지 않는다.
let metadataSearchSerial = 0;
let metadataOpenSerial = 0;
// 번호 검사는 그대로 두고, 더는 필요 없는 읽기 요청(후보 검색, 공급원 목록)은 끊는다.
// 적용(서버에 쓰는 요청)은 끊지 않는다. 끊어도 서버 쓰기가 끝났는지 알 수 없기 때문이다.
let searchController = null;
let pluginsController = null;

function newController() {
  return typeof AbortController === 'function' ? new AbortController() : null;
}

function abortPendingSearch() {
  searchController?.abort();
  searchController = null;
}

function abortPendingPlugins() {
  pluginsController?.abort();
  pluginsController = null;
}
const DEFAULT_COVER = '/static/images/default_cover.jpg';
// api.js가 실패를 던지지 않고 돌려줄 때 붙이는 전송 계층 오류 코드. 던진 오류와 같은 안내를 보여 준다.
const TRANSPORT_FAILURES = new Set(['network_error', 'timeout', 'invalid_response']);
// 결과 카드의 기본 배경·테두리. 마우스가 떠나면 이 값으로 돌아간다(밝은 테마에서도 어두운 색으로 바뀌지 않게).
const CARD_BACKGROUND = 'rgba(var(--app-panel-rgb), 0.4)';
const CARD_BORDER = 'rgba(var(--app-panel-border-rgb), 0.06)';

function initMetadataSearchDelegation() {
  if (window.__metadataSearchDelegationBound) return;

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="metadata-modal-close"], [data-role="metadata-search-submit"]')
      : null;
    if (!target) return;

    event.preventDefault();
    const role = target.getAttribute('data-role');
    if (role === 'metadata-modal-close') return closeMetadataSearchModal();
    if (role === 'metadata-search-submit') return performMetadataSearch();
  }, true);

  window.__metadataSearchDelegationBound = true;
}
initMetadataSearchDelegation();

export function invalidateSearchModalPluginsCache() {
  cachedPlugins = null;
}
window.invalidateSearchModalPluginsCache = invalidateSearchModalPluginsCache;

/**
 * 메타데이터 검색 모달창을 오픈하고 검색 소스 목록을 동적으로 구성합니다.
 */
export async function openMetadataSearchModal(bookId, defaultQuery, seriesMode = false) {
  bulkSearchQueue = null;
  updateMetadataSearchTitle();
  return openMetadataSearchTarget(bookId, defaultQuery, seriesMode);
}

async function openMetadataSearchTarget(bookId, defaultQuery, seriesMode = false) {
  // 다른 책으로 다시 열면 앞 책을 위해 보낸 검색의 응답은 버린다.
  metadataSearchSerial += 1;
  abortPendingSearch();
  const openSerial = ++metadataOpenSerial;
  currentTargetBookId = bookId;
  isSeriesMode = seriesMode;
  currentSeriesName = seriesMode ? defaultQuery : null;
  const modal = document.getElementById('metadata-search-modal');
  const input = document.getElementById('metadata-search-input');
  const container = document.getElementById('metadata-results-container');
  const sourceSelect = document.getElementById('metadata-search-source');

  if (!modal || !input || !sourceSelect) return;

  // 1. 활성화된 플러그인 드롭다운 목록 동적 로드 (최초 1회 캐시)
  if (!cachedPlugins) {
    sourceSelect.innerHTML = `<option value="">${i18n.t('metadata_search.loading')}</option>`;
    abortPendingPlugins();
    const controller = newController();
    pluginsController = controller;
    try {
      const data = await api.fetchMetadataPlugins({ signal: controller?.signal });
      if (openSerial === metadataOpenSerial && data?.success) {
        if (data.supported === false) cachedPlugins = [];
        else if (Array.isArray(data.plugins) && data.plugins.length > 0) cachedPlugins = data.plugins;
      }
    } catch (err) {
      if (err?.name !== 'AbortError') console.error('메타데이터 플러그인 목록 로드 실패:', err);
    }
    if (pluginsController === controller) pluginsController = null;
    // 목록을 받는 사이 다른 책으로 다시 열었으면 그쪽이 화면을 채운다.
    if (openSerial !== metadataOpenSerial) return;
  }

  const unavailable = cachedPlugins?.length === 0;
  const submitSearch = modal.querySelector('[data-role="metadata-search-submit"]');
  input.disabled = unavailable;
  sourceSelect.disabled = unavailable;
  if (submitSearch) submitSearch.disabled = unavailable;
  if (unavailable) {
    const message = document.createElement('p');
    message.setAttribute('role', 'status');
    message.dataset.i18n = 'metadata_search.unavailable';
    message.textContent = i18n.t('metadata_search.unavailable');
    container.replaceChildren(message);
    sourceSelect.replaceChildren();
    input.value = defaultQuery || '';
    modal.style.display = 'flex';
    return;
  }

  // 드롭다운 채우기 (플러그인 이름과 id도 글자로만 넣는다)
  if (cachedPlugins && cachedPlugins.length > 0) {
    sourceSelect.innerHTML = cachedPlugins.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('');
  } else {
    sourceSelect.innerHTML = `<option value="aladin">${i18n.t('metadata_search.default_plugin')}</option>`;
  }
  
  // 2. 검색어 정제 (괄호나 대괄호에 든 불필요한 메타단어 제거로 검색 성공률 상승)
  let cleanQuery = defaultQuery || '';
  cleanQuery = cleanQuery.replace(/\[.*?\]|\(.*?\)/g, '').trim();
  
  input.value = cleanQuery;
  container.innerHTML = `<div style="text-align: center; padding: 2rem; color: var(--app-text-muted);">${i18n.t('metadata_search.init_message')}</div>`;
  
  modal.style.display = 'flex';
  
  // 기본 검색어가 있으면 즉시 검색 가동
  if (cleanQuery) {
    performMetadataSearch();
  }
}

export async function openMetadataSearchQueue(targets) {
  const books = (Array.isArray(targets) ? targets : [])
    .map(book => ({ id: Number.parseInt(book?.id, 10), title: String(book?.title || '').trim() }))
    .filter(book => Number.isFinite(book.id) && book.id > 0);
  if (!books.length) return;

  bulkSearchQueue = { books, index: 0 };
  const current = books[0];
  await openMetadataSearchTarget(current.id, current.title, false);
  updateMetadataSearchTitle();
}

function updateMetadataSearchTitle() {
  const title = document.getElementById('metadata-search-modal-title');
  if (!title) return;
  if (bulkSearchQueue) {
    const current = bulkSearchQueue.books[bulkSearchQueue.index];
    title.textContent = i18n.t('metadata_search.queue_title', {
      current: bulkSearchQueue.index + 1,
      total: bulkSearchQueue.books.length,
      title: current?.title || i18n.t('detail.untitled'),
    });
  } else {
    title.textContent = window.i18n?.t('modal.meta_search_title') || '도서 메타데이터 검색';
  }
}

// 언어를 바꾸면 언어 팩이 제목을 기본 문구(data-i18n)로 되돌리므로, 여러 작품을 차례로 검색하는 중이면 다시 쓴다.
window.addEventListener('kiwiki_language_changed', updateMetadataSearchTitle);

async function advanceMetadataSearchQueue() {
  if (!bulkSearchQueue || bulkSearchQueue.index + 1 >= bulkSearchQueue.books.length) return false;
  bulkSearchQueue.index += 1;
  const next = bulkSearchQueue.books[bulkSearchQueue.index];
  await openMetadataSearchTarget(next.id, next.title, false);
  updateMetadataSearchTitle();
  return true;
}

/**
 * 모달창을 닫고 상태를 초기화합니다.
 */
export function closeMetadataSearchModal() {
  metadataSearchSerial += 1;
  metadataOpenSerial += 1;
  abortPendingSearch();
  abortPendingPlugins();
  const modal = document.getElementById('metadata-search-modal');
  if (modal) modal.style.display = 'none';
  currentTargetBookId = null;
  currentSeriesName = null;
  isSeriesMode = false;
  bulkSearchQueue = null;
  updateMetadataSearchTitle();
}

/**
 * 백엔드 공통 API를 때려 선택된 검색 소스로 메타데이터를 검색합니다.
 */
export async function performMetadataSearch() {
  if (cachedPlugins?.length === 0) return;
  const input = document.getElementById('metadata-search-input');
  const container = document.getElementById('metadata-results-container');
  const sourceSelect = document.getElementById('metadata-search-source');
  if (!input || !container || !sourceSelect) return;
  
  const query = input.value.trim();
  const source = sourceSelect.value;
  
  if (!query) {
    alert(i18n.t('metadata_search.empty_query'));
    return;
  }
  
  const selectedSourceName = sourceSelect.options[sourceSelect.selectedIndex]?.text || i18n.t('metadata_search.default_source');
  // 이 검색을 보낸 순간의 대상. 결과 카드를 고르면 이 대상(책·시리즈·서재 종류)에 적용한다.
  const serial = ++metadataSearchSerial;
  // 앞서 보낸 검색은 이제 볼 일이 없으니 끊는다.
  abortPendingSearch();
  const controller = newController();
  searchController = controller;
  const target = {
    bookId: currentTargetBookId,
    seriesMode: isSeriesMode,
    seriesName: currentSeriesName,
    libraryType: state.currentLibraryType,
    bulk: bulkSearchQueue,
  };
  // "다시 시도" 버튼은 결과 영역과 함께 지워지므로, 거기에 있던 포커스는 검색 뒤에 되돌려 준다.
  const resultsHadFocus = container.contains(document.activeElement);
  container.innerHTML = `<div style="text-align: center; padding: 2rem; color: var(--app-accent);"><i aria-hidden="true" class="fa-solid fa-circle-notch fa-spin fa-2x"></i><br><br>${escapeHtml(i18n.t('metadata_search.searching', {source: selectedSourceName}))}</div>`;

  let failure = null;
  try {
    const data = await api.searchMetadata(target.libraryType, query, source, { signal: controller?.signal });
    // 그사이 새 검색을 보냈거나 창을 닫았거나 다른 책으로 바꿨으면 이 응답은 버린다.
    if (serial !== metadataSearchSerial) return;
    const results = data?.success && Array.isArray(data.results) ? data.results : [];
    const unavailable = !!data?.success && data.error_code === PROVIDER_UNAVAILABLE;
    const notice = unavailable ? providerUnavailableNotice(results.length > 0, data.retryable === true) : '';
    if (results.length > 0) {
      renderMetadataResults(results, source, notice, target);
    } else if (unavailable) {
      // 장애를 "검색 결과 없음"으로 보여 주지 않는다.
      container.innerHTML = notice;
    } else {
      failure = data || {};
    }
  } catch (err) {
    // 취소된 요청이나 이미 지난 검색의 실패는 알리지 않는다.
    if (serial !== metadataSearchSerial || err?.name === 'AbortError') return;
    console.error('메타데이터 검색 API 에러:', err);
    failure = { error_code: 'network_error' };
  } finally {
    // 끝난 검색은 끊을 대상에서 뺀다.
    if (searchController === controller) searchController = null;
  }
  if (failure) showSearchFailure(container, failure);

  if (resultsHadFocus) {
    (container.querySelector('[data-role="metadata-search-submit"]') || document.getElementById('metadata-search-btn'))?.focus();
  }
}

// 서버는 일시적인 실제 공급원 오류일 때만 success:true 응답에 이 표시를 얹는다.
// 정상 0건·기능 꺼짐·키 없음 응답에는 없으므로, 이 값이 있을 때만 장애로 안내한다.
const PROVIDER_UNAVAILABLE = 'metadata_provider_unavailable';

/**
 * 공급원 일시 장애 안내. partial이면 일부 결과 위에 붙는 짧은 안내다.
 * "다시 시도"는 검색 버튼과 같은 data-role이라 문서 위임 처리기가 같은 검색을 다시 실행한다.
 */
function providerUnavailableNotice(partial, retryable) {
  const message = partial
    ? i18n.t('metadata_search.provider_unavailable_partial', {}, '검색 소스 일부가 일시적으로 응답하지 않아 빠진 결과가 있을 수 있습니다.')
    : i18n.t('metadata_search.provider_unavailable', {}, '검색 소스가 일시적으로 응답하지 않아 검색을 마치지 못했습니다. 검색 결과가 없다는 뜻은 아닙니다. 잠시 후 다시 시도해 주세요.');
  const retry = retryable
    ? `<button type="button" class="btn-submit" data-role="metadata-search-submit" style="margin-left: 0.6rem; padding: 0.4rem 1rem;">${escapeHtml(i18n.t('metadata_search.retry', {}, '다시 시도'))}</button>`
    : '';
  return `<div data-role="metadata-provider-unavailable" role="alert" style="text-align: center; padding: ${partial ? '0.8rem 1rem' : '2rem'}; color: var(--app-text-primary); border: 1px solid rgba(245, 158, 11, 0.45); border-radius: 8px; background: rgba(245, 158, 11, 0.08);"><i class="fa-solid fa-triangle-exclamation" aria-hidden="true" style="color: #f59e0b; margin-right: 0.4rem;"></i>${escapeHtml(message)}${retry}</div>`;
}

/**
 * 검색 실패 안내. api.js가 오류를 던졌을 때와 {success:false, error, error_code, error_id}를 돌려줬을 때를
 * 같은 모양으로 보여 준다. 서버 문구는 글자로만 넣고, 문구 끝의 문의 번호는 떼어 따로 한 줄로 보여 준다.
 */
function showSearchFailure(container, failure) {
  const reference = errorReference(failure);
  const serverText = stripErrorReference(failure.error, reference);
  const message = TRANSPORT_FAILURES.has(failure.error_code)
    ? i18n.t('metadata_search.server_error')
    : i18n.t('metadata_search.search_fail', {error: serverText || i18n.t('metadata_search.no_result')});
  container.innerHTML = `<div data-role="metadata-search-failure" role="alert" style="text-align: center; padding: 2rem; color: #f43f5e;">${escapeHtml(message)}</div>`;
  const line = reference ? createErrorReference(reference) : null;
  if (line) container.firstElementChild?.append(line);
}

/**
 * 검색 결과를 모달 내 결과 영역에 렌더링합니다.
 */
function renderMetadataResults(books, source, noticeHtml = '', target = {}) {
  const container = document.getElementById('metadata-results-container');
  if (!container) return;

  let html = '';
  books.forEach((book, idx) => {
    // description: 플러그인이 HTML을 포함할 수 있으므로 허용 목록으로 거른 뒤, 보이는 글자 150자로 자른다
    // (태그 중간을 자르지 않으므로 뒤의 카드 마크업이 망가지지 않는다).
    const desc = truncateHtml(book.description || i18n.t('metadata_search.no_description'), 150);
    // title/author/publisher: 고유명사이므로 완전 이스케이프 유지
    const safeTitle = escapeHtml(book.title || '');
    const safeAuthor = escapeHtml(book.author || '');
    const safePublisher = escapeHtml(book.publisher || '');
    const safePubDate = escapeHtml(book.pubDate || '');
    const fallbackCoverSrc = buildFallbackCoverUrl({
      title: book.title || target.seriesName || 'Untitled',
      format: 'text',
      seed: `${source || 'meta'}:${book.title || ''}:${book.author || ''}`
    });
    // 표지 주소도 공급원이 준 문자열이다. 이미지 주소로 안전할 때만 쓰고, 받지 못하면 대체 표지로 바꾼다.
    const coverSrc = escapeHtml(safeImageUrl(book.cover) || fallbackCoverSrc);

    html += `
      <div class="metadata-result-card" role="button" tabindex="0" style="display: flex; gap: 1rem; background: ${CARD_BACKGROUND}; border: 1px solid ${CARD_BORDER}; border-radius: 8px; padding: 1rem; cursor: pointer; transition: all 0.2s;" data-index="${idx}">
        <div style="flex-shrink: 0; width: 80px; height: 110px; background: rgba(var(--app-panel-rgb), 0.5); border-radius: 4px; overflow: hidden; display: flex; align-items: center; justify-content: center;">
          <img src="${coverSrc}" alt="" data-fallback-src="${escapeHtml(fallbackCoverSrc)}" style="width: 100%; height: 100%; object-fit: cover;">
        </div>
        <div style="flex: 1; display: flex; flex-direction: column; gap: 0.3rem;">
          <h4 style="margin: 0; color: var(--app-text-primary); font-size: 0.95rem; font-weight: 700;">${safeTitle}</h4>
          <div style="font-size: 0.8rem; color: var(--app-text-muted);">
            <span>${i18n.t('metadata_search.book_meta', {author: safeAuthor, publisher: safePublisher, pubDate: safePubDate})}</span>
          </div>
          <p style="margin: 0.3rem 0 0 0; font-size: 0.78rem; color: var(--app-text-muted); line-height: 1.4;">${desc}</p>
        </div>
      </div>
    `;
  });
  
  container.innerHTML = noticeHtml + html;

  // 공급원 표지 → 제목으로 만든 대체 표지 → 앱 기본 표지 순서로 시도한다.
  container.querySelectorAll('img[data-fallback-src]').forEach(img => {
    bindImageFallback(img, img.dataset.fallbackSrc, DEFAULT_COVER);
  });

  const cards = container.querySelectorAll('.metadata-result-card');
  cards.forEach(card => {
    card.addEventListener('mouseenter', () => {
      card.style.background = 'rgba(168, 85, 247, 0.1)';
      card.style.borderColor = 'var(--app-accent)';
    });
    card.addEventListener('mouseleave', () => {
      card.style.background = CARD_BACKGROUND;
      card.style.borderColor = CARD_BORDER;
    });

    // 지금 화면에 있는 후보와, 그 후보를 찾은 검색의 대상 책에 적용한다.
    const choose = () => selectMetadataBook(books[Number.parseInt(card.dataset.index, 10)], source, target);
    // 설명 안의 링크를 누르면 링크만 연다(이 후보를 적용할지 묻지 않는다).
    card.addEventListener('click', (event) => {
      if (event.target?.closest?.('a[href]')) return;
      choose();
    });
    card.addEventListener('keydown', (event) => {
      if (event.target !== card || (event.key !== 'Enter' && event.key !== ' ')) return;
      event.preventDefault();
      choose();
    });
  });
}


/**
 * 사용자가 특정 책 메타데이터를 선택했을 때 DB에 최종 매핑 적용합니다.
 * target: 이 후보를 찾은 검색을 보낼 때의 대상(책 id, 시리즈 모드·이름, 서재 종류, 일괄 검색 대기열).
 */
async function selectMetadataBook(book, source, target) {
  if (!book || !target?.bookId) return;
  const isBulkSearch = !!target.bulk;

  const confirmMsg = target.seriesMode
    ? i18n.t('metadata_search.confirm_series', {title: book.title, author: book.author, publisher: book.publisher})
    : i18n.t('metadata_search.confirm_single', {title: book.title, author: book.author, publisher: book.publisher});
    
  const confirmApply = confirm(confirmMsg);
  if (!confirmApply) return;
  
  import('./view_manager.js').then(async (vm) => {
    vm.showToast(i18n.t('metadata_search.applying'), 'info');
    console.log('[MetadataApply-DEBUG] 1단계 시작: applyMetadata 호출 준비', {
      libraryType: target.libraryType,
      bookId: target.bookId,
      source: source,
      bookData: book
    });
    try {
      // 1단계: 첫 번째 책에 플러그인 메타데이터 적용
      const res = await api.applyMetadata(target.libraryType, target.bookId, book, source);
      console.log('[MetadataApply-DEBUG] 1단계 결과 (applyMetadata):', res);
      
      if (res?.success) {
        if (target.seriesMode && target.seriesName) {
          console.log('[MetadataApply-DEBUG] 2단계 시작: 시리즈 전파 모드 활성화됨 (isSeriesMode: true)', {
            currentSeriesName: target.seriesName,
            libraryIdState: state.currentLibraryId
          });
          
          let targetBook = null;
          
          // 다운로드 완료된 표지 파일명을 획득하기 위해 우선 타겟 도서 상세 재조회
          console.log('[MetadataApply-DEBUG] 2.1단계: fetchMediaDetail 호출', {
            libraryId: state.currentLibraryId,
            seriesName: target.seriesName
          });
          const detailRes = await api.fetchMediaDetail(target.libraryType, state.currentLibraryId, target.seriesName);
          console.log('[MetadataApply-DEBUG] 2.1단계 결과 (fetchMediaDetail):', detailRes);
          
          if (detailRes?.success) {
            console.log('[MetadataApply-DEBUG] 2.2단계: books 리스트에서 targetBook 탐색 시작', {
              targetId: target.bookId,
              booksCount: detailRes.books ? detailRes.books.length : 0
            });
            targetBook = detailRes.books ? detailRes.books.find(b => b.id === target.bookId) : null;
            console.log('[MetadataApply-DEBUG] 2.2단계 targetBook 탐색 완료:', targetBook);
            
            // 플러그인에 의해 도서 메타데이터가 적용되었으므로, 해당 책의 정보를 기반으로 시리즈 내 모든 도서에 텍스트 메타를 복사 전파합니다.
            if (targetBook) {
              const actualLibraryId = targetBook.library_id || state.currentLibraryId;
              console.log('[MetadataApply-DEBUG] 2.3단계: copyMetadata 호출 준비', {
                targetSeriesName: target.seriesName,
                actualLibraryId: actualLibraryId,
                sourceBookId: target.bookId
              });
              
              const copyFormData = new FormData();
              copyFormData.append('type', target.libraryType);
              copyFormData.append('target_series', target.seriesName);
              copyFormData.append('target_library_id', actualLibraryId);
              copyFormData.append('source_book_id', target.bookId);
              
              const copyRes = await api.copyMetadata(copyFormData);
              console.log('[MetadataApply-DEBUG] 2.3단계 결과 (copyMetadata):', copyRes);
            } else {
              console.warn('[MetadataApply-DEBUG] [경고] targetBook을 찾지 못해 copyMetadata를 호출하지 못했습니다. targetId:', target.bookId);
            }
          } else {
            console.error('[MetadataApply-DEBUG] [에러] fetchMediaDetail 실패. 전파 실패.');
          }
          
          // 검색할 때 기억한 시리즈 이름으로 상세를 다시 연다(창을 닫으면 전역 대상 값은 비워진다).
          const seriesNameToRefresh = target.seriesName;
          
          vm.showToast(i18n.t('metadata_search.apply_series_success'), 'success');
          closeMetadataSearchModal();
          
          const activeLibId = (targetBook && targetBook.library_id) ? targetBook.library_id : state.currentLibraryId;
          console.log('[MetadataApply-DEBUG] 3단계: openBookDetail 호출하여 화면 갱신 시도', {
            currentSeriesName: seriesNameToRefresh,
            activeLibId: activeLibId
          });
          if (typeof window.openBookDetail === 'function') {
            window.openBookDetail(null, seriesNameToRefresh, activeLibId);
          } else {
            console.error('[MetadataApply-DEBUG] [에러] window.openBookDetail 함수가 정의되어 있지 않습니다.');
          }
        } else {
          console.log('[MetadataApply-DEBUG] 단권/그리드 모드로 완료 처리');
          vm.showToast(res.message, 'success');

          if (isBulkSearch) {
            if (await advanceMetadataSearchQueue()) {
              vm.showToast(i18n.t('metadata_search.queue_applied_next'), 'success');
              return;
            }

            bulkSearchQueue = null;
            closeMetadataSearchModal();
            refreshListKeepingScroll();
            return;
          }

          closeMetadataSearchModal();
          
          // 현재 상세 보기(Detail View)가 활성화되어 있는 경우, 리스트로 돌아가지 않고 상세 화면만 갱신
          const isDetailActive = history.state && history.state.view === 'detail';
          const activeSeries = history.state ? history.state.series : null;
          const activeLibId = (history.state && history.state.libraryId) ? history.state.libraryId : state.currentLibraryId;
          
          console.log('[MetadataApply-DEBUG] 단권 갱신 openBookDetail 호출 정보', {
            isDetailActive: isDetailActive,
            activeSeries: activeSeries,
            activeLibId: activeLibId
          });
          
          if (isDetailActive && activeSeries && typeof window.openBookDetail === 'function') {
            window.openBookDetail(null, activeSeries, activeLibId);
          } else {
            refreshListKeepingScroll();
          }
        }
      } else {
        console.error('[MetadataApply-DEBUG] [에러] res.success가 false입니다.', res?.error);
        showApplyFailure(vm, res || {});
      }
    } catch (err) {
      if (err?.name === 'AbortError') return;
      console.error('[MetadataApply-DEBUG] [예외 발생] 메타데이터 적용 API 에러:', err);
      showApplyFailure(vm, { error_code: 'network_error' });
    }
  });
}

// 적용 실패 안내. 던진 오류와 {success:false, error, error_code, error_id} 응답을 같은 모양으로 보여 준다.
function showApplyFailure(vm, failure) {
  const reference = errorReference(failure);
  const serverText = TRANSPORT_FAILURES.has(failure.error_code) ? '' : stripErrorReference(failure.error, reference);
  const message = serverText
    ? i18n.t('metadata_search.apply_fail', {error: serverText})
    : i18n.t('metadata_search.server_error');
  vm.showToast(message, 'error', {reference});
}

// 메타데이터 적용 후 목록 전체를 다시 열어 맨 위로 튀는 일을 막는다.
// 스캔 완료와 동일한 무효화 경로가 현재 로드 범위와 스크롤 위치를 복원한다.
function refreshListKeepingScroll() {
  // 사용자가 방금 적용한 결과라 스캔 중 갱신 간격(refresh_coalescer.js)을 기다리지 않는다.
  if (typeof window.invalidateBookListAfterScan === 'function' && window.invalidateBookListAfterScan({ urgent: true })) return;
  if (state.isLoading || state.isLoadingPrevious) return;
  if (typeof window.selectCategory === 'function') {
    window.selectCategory(state.currentLibraryId);
  }
}

// 글로벌 윈도우 스코프 바인딩 (인라인 HTML 핸들러 대응)
window.openMetadataSearchModal = openMetadataSearchModal;
window.openMetadataSearchQueue = openMetadataSearchQueue;
window.closeMetadataSearchModal = closeMetadataSearchModal;
window.performMetadataSearch = performMetadataSearch;

// ── XSS 방지 유틸 ────────────────────────────────────────────

/**
 * escapeHtml – 문자열을 HTML 엔티티로 완전 이스케이프 (title/author 등 고유명사용)
 */
function escapeHtml(value) {
  return String(value || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
