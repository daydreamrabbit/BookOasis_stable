import { state } from './state.js';
import * as api from './api.js';
import { renderHistoryGrid, renderBooksGrid, appendBooksGrid, prependBooksGrid, reconcileBooksGrid } from './ui.js';
import { seriesItemKey, uniqueSeries } from './grid_reconcile.js';
import { createRefreshCoalescer } from './refresh_coalescer.js';
import { openReader } from './reader_loader.js';
import { initInfiniteScrollObserver } from './infinite_scroll.js';
import { stripLeadingBracketTags } from './series_display.js';
import { mountIndexScrollbar, unmountIndexScrollbar } from './index_scrollbar.js';
import { BookListRefreshState, getLoadedPageRange } from './book_list_refresh_state.js';
import { resolveSearchNavigation } from './search_navigation.js';
import { toggleLibrarySortMenu } from './library_sort_menu.js';
import { lazyModule } from './utils/lazy_module.js';
import { scrollBehavior } from './utils/motion.js';
import { syncTableModeUi } from './table_view/mode.js';
import { renderState, focusStateAction, isSessionEnded, sessionEndedState, errorReference } from './app_state.js';
import { hasFilterConditions, listEmptyState, NO_LIBRARIES_CHANGED_EVENT, setListConditionClearer } from './list_empty_state.js';
import { keepInHistory } from './history_completion.js';
import { getPrunedCards } from './grid_pruning.js';

const loadTableView = lazyModule(() => import('./table_view/index.js'));

let filterDebounceTimer = null;
let totalsRequestSerial = 0;
// 전체 수 요청은 목록 요청과 따로 취소한다. 목록 요청은 다음 쪽을 이어 붙일 때마다 앞 요청을 끊는데,
// 같은 신호를 쓰면 큰 화면에서 첫 쪽 직후 다음 쪽을 미리 부르는 순간 전체 수 요청까지 끊겨
// 머리글의 수가 비고 '결과 수를 불러오지 못했습니다'가 떴다(백그라운드 갱신 뒤의 수도 옛 값으로 남았다).
// 새 전체 수가 필요해질 때(totalsRequestSerial이 바뀔 때)만 끊는다.
let totalsController = null;
const bookListRefreshState = new BookListRefreshState();
let refreshAfterCurrentLoad = false;
let activeListRequest = null;
let renderedListQueryKey = null;
// 서버가 첫 쪽과 함께 준 목록 순서 표(snapshot)의 토큰. 다음 쪽들을 같은 순서에서 잘라 받아
// 스캔 중에 목록이 바뀌어도 같은 시리즈가 두 번 나오거나 빠지지 않게 한다(services/series_list_snapshot.py).
let listSnapshot = null;

function currentListQueryKey() {
  return JSON.stringify([
    state.currentLibraryType,
    String(state.currentLibraryId || ''),
    state.searchQuery || '',
    state.advancedSearch || null,
    state.filterMode || 'and',
    state.readFilter || '',
    state.currentSortDirection || 'asc',
    state.groupMode,
    state.authorKeyFilter || '',
    state.filterGenres || [],
    state.filterTags || [],
    state.showMetadataConnectionStatus === true,
  ]);
}

export function hasRenderedCurrentBookList() {
  return renderedListQueryKey !== null && renderedListQueryKey === currentListQueryKey();
}

window.addEventListener('kiwiki:reading-reset', event => {
  if (event.detail?.type && event.detail.type !== state.currentLibraryType) return;
  for (const key of bookListRefreshState.versionsByList.keys()) bookListRefreshState.invalidate(key);
  window.invalidateDashboardData?.(event.detail?.type);
});
window.addEventListener('kiwiki:rating-changed', event => {
  if (event.detail?.type !== state.currentLibraryType) return;
  for (const key of bookListRefreshState.versionsByList.keys()) bookListRefreshState.invalidate(key);
  if (['rating_desc', 'rating_asc'].includes(state.currentSortDirection)) refreshBooksListIfStale();
});
// 목록이 고른 빈 안내에 표시를 남긴다. 다른 화면(최근 읽은 도서 등)이나 오류가 같은 자리를 그리면 표시가 사라진다.
function markListEmptyState() {
  const block = document.querySelector('#books-list-container > .app-state[data-state-kind="empty"]');
  if (block) block.dataset.emptySource = 'list';
}

// 목록이 서재 목록보다 먼저 비어서 그려졌다면, 서재가 하나도 없는지 알게 됐을 때 그 안내만 다시 고른다.
// 안내의 단추에 있던 키보드 초점은 새 단추로 옮긴다.
window.addEventListener(NO_LIBRARIES_CHANGED_EVENT, event => {
  if (event.detail?.type !== String(state.currentLibraryType || 'general')) return;
  const container = document.getElementById('books-list-container');
  const block = container?.querySelector(':scope > .app-state[data-empty-source="list"]');
  if (!block || state.isLoading || (state.currentBooksData || []).length) return;
  const hadFocus = block.contains(document.activeElement);
  renderBooksGrid([], { preserveSelection: true, emptyState: listEmptyState() });
  markListEmptyState();
  if (hadFocus) container.querySelector('.app-state__action')?.focus({ preventScroll: true });
});
document.addEventListener('viewer-progress-flushed', event => {
  if (!state.readFilter || event.detail?.type !== state.currentLibraryType) return;
  for (const key of bookListRefreshState.versionsByList.keys()) bookListRefreshState.invalidate(key);
  refreshBooksListIfStale();
});

// 카테고리·검색·정렬을 바꿀 때 이전 목록 요청이 모바일 화면을 다시 그리지 않도록 취소한다.
// Abort만으로 충분하지 않은 캐시 응답도 있으므로 현재 요청인지 함께 확인한다.
export function cancelPendingBookListRequests() {
  activeListRequest?.controller.abort();
  activeListRequest = null;
  totalsRequestSerial++;
  cancelTotalsRequest();
  state.isLoading = false;
  state.isLoadingPrevious = false;
  document.getElementById('infinite-scroll-spinner-top')?.classList.remove('is-loading');
  clearMoreLoadFailure();
}

function cancelTotalsRequest() {
  totalsController?.abort();
  totalsController = null;
}

function beginTotalsRequest() {
  cancelTotalsRequest();
  totalsController = new AbortController();
  return totalsController;
}

function beginListRequest() {
  activeListRequest?.controller.abort();
  const request = { controller: new AbortController(), key: currentListQueryKey() };
  activeListRequest = request;
  state.isLoading = false;
  state.isLoadingPrevious = false;
  document.getElementById('infinite-scroll-spinner-top')?.classList.remove('is-loading');
  return request;
}

function isCurrentListRequest(request) {
  return activeListRequest === request && request.key === currentListQueryKey();
}

function isBookListViewActive() {
  const currentId = String(state.currentLibraryId || '');
  return !(
    ['home', 'history', 'collection', 'smart_rec', 'settings', 'plugins', 'stats'].includes(currentId)
    || currentId.startsWith('plugin_')
  );
}

function getBookListKey(type = state.currentLibraryType, libraryId = state.currentLibraryId) {
  return `${String(type || 'general')}:${String(libraryId ?? '')}`;
}

function isDetailViewVisible() {
  const detailView = document.getElementById('book-detail-view');
  return !!detailView && detailView.style.display !== 'none';
}

// 목록을 불러오는 도중 들어온 갱신 요청은 버리지 않고, 로딩이 끝난 직후 한 번 다시 확인한다.
function flushQueuedBookListRefresh() {
  if (!refreshAfterCurrentLoad) return;
  refreshAfterCurrentLoad = false;
  setTimeout(() => refreshBooksListIfStale(), 0);
}

function captureBookListScrollPosition() {
  const mainContent = document.querySelector('.library-main-content');
  const mainTop = Number(mainContent?.scrollTop || 0);
  const documentTop = Number(window.pageYOffset || document.documentElement.scrollTop || document.body.scrollTop || 0);
  return {
    scrollTop: mainTop > 0 ? mainTop : documentTop,
    scrollUseDocument: !mainContent || (mainTop === 0 && documentTop > 0),
  };
}

function restoreBookListScrollPosition(position, type, libraryId, request = null) {
  const restore = () => {
    if (request && !isCurrentListRequest(request)) return;
    if (state.currentLibraryType !== type || String(state.currentLibraryId || '') !== libraryId) return;
    const top = Math.max(0, Number(position.scrollTop) || 0);
    const mainContent = document.querySelector('.library-main-content');
    if (position.scrollUseDocument) {
      window.scrollTo(0, top);
      document.documentElement.scrollTop = top;
      document.body.scrollTop = top;
    } else if (mainContent) {
      mainContent.scrollTop = top;
    }
  };
  requestAnimationFrame(restore);
  setTimeout(restore, 80);
}

// 스캔 전에 화면에 로드돼 있던 페이지 범위(firstPage..lastPage)를 다시 불러오고 스크롤을 복원한다.
async function loadBookListToPosition(type, libraryId, firstPage, lastPage, position) {
  let request = await loadBooksList(false, firstPage, { keepCurrentGrid: true });
  if (!request || !isCurrentListRequest(request)) return;
  while (
    isCurrentListRequest(request)
    &&
    state.currentLibraryType === type
    && String(state.currentLibraryId || '') === libraryId
    && state.hasMore
    && state.currentPage <= lastPage
  ) {
    const nextPage = state.currentPage;
    request = await loadBooksList(true);
    if (!request || !isCurrentListRequest(request)) return;
    if (state.currentPage === nextPage && state.hasMore) break;
  }
  restoreBookListScrollPosition(position, type, libraryId, request);
  return true;
}

// 스캔 완료(상태 폴링), 서버의 변경 알림, 스캔이 끝난 순간이 같은 변경을 겹쳐 알리므로
// 한 번의 백그라운드 갱신으로 모은다. 스캔 중에는 5초에 한 번, 끝나면 한 번 더 갱신한다(refresh_coalescer.js).
const backgroundListRefresh = createRefreshCoalescer({
  run: () => Promise.resolve(refreshBooksListIfStale()).then(result => result === true),
});

// 스캔·변경 알림이 부른다. 목록이 바뀌었다고 표시하고 갱신을 예약한다. 이미 목록 요청이 진행 중이면
// 그 요청이 끝난 뒤 최신 목록으로 다시 맞추므로(버리지 않고) 알림이 유실되지 않는다.
// urgent: 사용자가 방금 한 동작(메타데이터 적용, 삭제 등)의 결과라 스캔 중 간격을 기다리지 않는다.
// onStart: 목록을 실제로 다시 받기 시작할 때 부른다(refresh_coalescer.js).
// 목록 화면이 아니거나 상세가 열려 있으면 false를 돌려준다(목록으로 돌아올 때 갱신한다).
export function invalidateBookListAfterScan({ urgent = false, onStart = null } = {}) {
  bookListRefreshState.invalidate(getBookListKey());
  if (!isBookListViewActive() || isDetailViewVisible()) return false;
  return backgroundListRefresh.request({ urgent, onStart });
}

// 상세 화면이 열려 있는 동안에는 그 밑의 그리드가 그대로 남아 있으므로 네트워크 요청을 미루고,
// 목록으로 돌아올 때 그사이 무효화된 목록만 다시 불러온다.
export function refreshBooksListIfStale() {
  const listKey = getBookListKey();
  if (!bookListRefreshState.isStale(listKey) || !isBookListViewActive() || isDetailViewVisible()) return false;

  if (state.isLoading || state.isLoadingPrevious) {
    refreshAfterCurrentLoad = true;
    return false;
  }

  refreshAfterCurrentLoad = false;
  const { firstPage, lastPage } = getLoadedPageRange(
    state.firstLoadedPage,
    state.currentPage,
    state.hasMore,
  );
  return refreshBookListInPlace(
    state.currentLibraryType,
    String(state.currentLibraryId || ''),
    firstPage,
    lastPage,
  ).then(result => result === true).catch((error) => {
    console.warn('[Book-List] 스캔 후 목록 갱신 실패:', error);
    return false;
  });
}

function currentListRequestFilters() {
  return {
    advanced: state.advancedSearch,
    filterMode: state.filterMode,
    type: state.currentLibraryType,
    libraryId: state.currentLibraryId,
    search: state.searchQuery || '',
    genres: (state.filterGenres || []).map(normalizeMetadataToken).filter(Boolean),
    tags: (state.filterTags || []).map(normalizeMetadataToken).filter(Boolean),
  };
}

// 이미 그린 목록의 백그라운드 갱신. 보이던 쪽 범위(firstPage..lastPage)를 화면을 건드리지 않고 받은 뒤
// 그리드를 제자리에서 맞춘다(ui.js reconcileBooksGrid): 그리드를 비우지 않고, 그대로인 카드와 표지,
// 스크롤 위치, 키보드 초점, 선택을 유지하고, 새 시리즈는 제자리에 끼우고 없어진 시리즈는 뺀다.
// 실패하면 지금 그리드를 그대로 두고 false를 돌려준다(목록은 바뀌었다는 표시가 남아 다음에 다시 맞춘다).
async function refreshBookListInPlace(type, libraryId, firstPage, lastPage) {
  const container = document.getElementById('books-list-container');
  if (!container || syncTableModeUi() || !hasRenderedCurrentBookList()) {
    return loadBookListToPosition(type, libraryId, firstPage, lastPage, captureBookListScrollPosition());
  }
  const request = beginListRequest();
  const listKey = getBookListKey(type, libraryId);
  const refreshVersion = bookListRefreshState.beginRequest(listKey);
  const filters = currentListRequestFilters();
  const limit = state.LIMIT || 60;
  const collected = [];
  let page = firstPage;
  let hasMore = true;
  let snapshot = null;
  state.isLoading = true;
  try {
    while (hasMore && page <= lastPage) {
      const data = await api.fetchBooksList({
        ...filters,
        page,
        limit,
        sort: state.currentSortDirection || 'asc',
        groupBy: state.groupMode === 'author' ? 'author' : '',
        authorKey: state.authorKeyFilter || '',
        includeHasMetadata: state.showMetadataConnectionStatus === true,
        snapshot,
        signal: request.controller.signal,
        redirectOnUnauthorized: false,
      });
      if (!isCurrentListRequest(request)) return false;
      if (!data.success) {
        console.warn('[Book-List] 백그라운드 갱신 실패:', data.error);
        return false;
      }
      if (page === firstPage) snapshot = typeof data.snapshot === 'string' ? data.snapshot : null;
      collected.push(...(Array.isArray(data.series) ? data.series : []));
      hasMore = !!data.has_more;
      page += 1;
    }
  } catch (error) {
    if (error.name !== 'AbortError') console.warn('[Book-List] 백그라운드 갱신 실패:', error);
    return false;
  } finally {
    if (activeListRequest === request) {
      state.isLoading = false;
      // 실패해서 일찍 끝나도 그사이 들어온 갱신 요청을 처리한다(성공하면 아래에서 그리드를 맞춘 뒤 실행된다).
      if (!request.controller.signal.aborted) flushQueuedBookListRefresh();
    }
  }
  if (!isCurrentListRequest(request)) return false;

  const series = uniqueSeries(collected);
  state.currentBooksData = series;
  state.filteredBooksData = series;
  state.hasMore = hasMore;
  state.currentPage = hasMore ? page : page - 1;
  listSnapshot = snapshot;
  reconcileBooksGrid(series, { emptyState: series.length ? null : listEmptyState() });
  if (!series.length) markListEmptyState();
  bookListRefreshState.markLoaded(listKey, refreshVersion);
  renderedListQueryKey = request.key;

  const spinner = document.getElementById('infinite-scroll-spinner');
  if (spinner) spinner.style.display = state.hasMore ? 'block' : 'none';
  // 새 시리즈가 들어오면 전체 수도 바뀐다. 숫자를 비우지 않고 받은 뒤 바꾼다.
  // 받는 사이 다음 쪽을 이어 붙여도(목록 요청) 끊기지 않는다.
  const totalsSerial = ++totalsRequestSerial;
  api.fetchBooksTotals({ ...filters, signal: beginTotalsRequest().signal })
    .then((totals) => {
      if (totals.success && totalsSerial === totalsRequestSerial && request.key === currentListQueryKey()) {
        updateLibraryTotalCount([], totals);
      }
    })
    .catch((error) => {
      if (error?.name !== 'AbortError') console.warn('[Book-List] 전체 수량 조회 실패:', error);
    });
  initInfiniteScrollObserver();
  return true;
}

export async function restoreBookListPosition(position = {}) {
  const type = String(state.currentLibraryType || 'general');
  const libraryId = String(state.currentLibraryId || '');
  const range = getLoadedPageRange(position.firstLoadedPage, position.lastLoadedPage, false);
  await loadBookListToPosition(type, libraryId, range.firstPage, range.lastPage, {
    scrollTop: position.scrollTop,
    scrollUseDocument: position.scrollUseDocument,
  });
}

export function normalizeMetadataToken(token) {
  if (!token) return '';
  return String(token)
    .replace(/^[\s'"\[\],]+|[\s'"\[\],]+$/g, '')
    .replace(/\s{2,}/g, ' ')
    .trim();
}


function setLibraryCountText(text, filterText = text) {
  const countSpan = document.getElementById('library-total-count');
  if (countSpan) countSpan.innerText = text;
  const filterCount = document.getElementById('active-filter-result-count');
  if (filterCount) filterCount.innerText = filterText;
}

export function updateLibraryTotalCount(items, totals = null) {
  const serverSeriesCount = Number(totals?.total_series_count);
  const serverBookCount = Number(totals?.total_book_count);
  const hasServerTotals = Number.isFinite(serverSeriesCount) && Number.isFinite(serverBookCount);
  const seriesCount = hasServerTotals ? serverSeriesCount : items.length;
  const bookCount = hasServerTotals
    ? serverBookCount
    : items.reduce((sum, item) => sum + (parseInt(item.book_count) || 1), 0);

  // 미디어 타입별로 "권" 단위가 어울리지 않는 경우(오디오북=트랙, 영상=편)를 위한 라벨 분기.
  const i18nKey = state.currentLibraryType === 'audiobook'
    ? 'book_list.total_count_audiobook'
    : state.currentLibraryType === 'video'
      ? 'book_list.total_count_video'
      : 'book_list.total_count';

  setLibraryCountText(i18n.t(i18nKey, {seriesCount: seriesCount.toLocaleString(), bookCount: bookCount.toLocaleString()}));
}

// 목록을 불러오지 못했을 때의 화면. 서버가 돌려준 오류 문구는 콘솔에만 남기고,
// 화면에는 번역된 안내와 '다시 시도', '홈으로' 버튼을 보여 준다.
// failure(응답 본문 또는 오류)가 로그인이 풀렸다는 뜻이면 '다시 로그인' 안내로 바꾼다.
function showListLoadFailure(container, retry, failure = null) {
  setLibraryCountText('');
  const block = renderState(container, isSessionEnded(failure) ? sessionEndedState() : {
    kind: 'error',
    titleKey: 'book_list.load_failed_title',
    descKey: 'common.try_again_later',
    // 관리자에게 알릴 때 쓸 서버 문의 번호(로그의 번호와 같다). 번호가 없는 실패에는 줄이 생기지 않는다.
    reference: errorReference(failure),
    actions: [
      { id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true, onClick: () => retryKeepingFocus(container, retry) },
      { id: 'home', labelKey: 'common.go_home', icon: 'fa-house', onClick: () => window.selectCategory?.('home') },
    ],
  });
  // '다시 시도'를 눌렀는데 또 실패하면 누른 버튼이 사라진다. 초점이 갈 곳을 잃었으면 새 버튼으로 옮긴다.
  focusStateAction(block);
}

// '다시 시도'로 목록을 다시 그리면 누른 버튼이 사라진다. 그 사이 초점을 잃었으면 첫 카드로,
// 카드가 없으면(빈 목록 안내) 그 안내의 버튼으로 옮긴다. 다시 실패한 경우는 위에서 새 버튼으로 옮긴다.
async function retryKeepingFocus(container, retry) {
  await retry();
  const active = document.activeElement;
  if ((active && active !== document.body && active.isConnected) || history.state?.view === 'viewer') return;
  (container.querySelector('.book-card') || container.querySelector('.app-state__action'))?.focus({ preventScroll: true });
}

// 다음 쪽(next)이나 이전 쪽(previous)을 더 불러오지 못했을 때, 이미 불러온 카드는 그대로 두고
// 목록 끝에 안내 한 줄과 '다시 시도'를 끼워 넣는다. 그 쪽의 스피너를 숨겨 두므로
// 스크롤만으로는 실패하는 요청을 되풀이하지 않는다.
const MORE_LOAD_EDGES = {
  next: { rowId: 'infinite-scroll-error', spinnerId: 'infinite-scroll-spinner' },
  previous: { rowId: 'infinite-scroll-error-top', spinnerId: 'infinite-scroll-spinner-top' },
};

function clearMoreLoadFailure(edge = null) {
  (edge ? [edge] : Object.keys(MORE_LOAD_EDGES)).forEach((name) => {
    document.getElementById(MORE_LOAD_EDGES[name].rowId)?.remove();
  });
}

function showMoreLoadFailure(edge, retry, failure = null) {
  const { rowId, spinnerId } = MORE_LOAD_EDGES[edge];
  const spinner = document.getElementById(spinnerId);
  if (!spinner) return;
  spinner.style.display = 'none';
  let row = document.getElementById(rowId);
  if (!row) {
    row = document.createElement('div');
    row.id = rowId;
    row.className = 'list-more-state';
    spinner.after(row);
  }
  const block = renderState(row, isSessionEnded(failure) ? sessionEndedState({ compact: true }) : {
    kind: 'error',
    compact: true,
    titleKey: 'book_list.more_failed_title',
    reference: errorReference(failure),
    actions: [{
      id: 'retry',
      labelKey: 'common.retry',
      icon: 'fa-rotate-right',
      primary: true,
      onClick: async () => {
        const container = document.getElementById('books-list-container');
        // 화면 위쪽에서 떼어 둔 카드(grid_pruning.js)도 이미 있던 카드다. 기다리는 사이 위로 스크롤하면 돌아온다.
        const shown = new Set([...getPrunedCards(), ...(container ? container.querySelectorAll('.book-card') : [])]);
        const hadFocus = row.contains(document.activeElement);
        clearMoreLoadFailure(edge);
        spinner.style.display = 'block';
        await retry();
        if (hadFocus) focusMoreLoaded(container, shown, edge);
      },
    }],
  });
  focusStateAction(block);
}

// '다시 시도'를 누른 줄이 사라지면 초점이 문서 처음으로 간다. 새로 붙은 카드 중 이어서 볼 카드로 옮긴다.
// 다음 쪽은 원래 있던 마지막 카드 바로 뒤, 이전 쪽은 원래 있던 첫 카드 바로 앞의 카드다. 경계로 고르므로
// 기다리는 사이 위로 스크롤해 되돌아온 카드나 반대쪽 끝에 붙은 다른 쪽 카드를 고르지 않는다.
// 또 실패했으면 새 '다시 시도'가 이미 초점을 받았다.
function focusMoreLoaded(container, shown, edge) {
  const active = document.activeElement;
  if ((active && active !== document.body && active.isConnected) || history.state?.view === 'viewer' || !container?.isConnected) return;
  const cards = Array.from(container.querySelectorAll('.book-card'));
  let target;
  if (edge === 'previous') {
    const firstOld = cards.findIndex(card => shown.has(card));
    target = cards[(firstOld < 0 ? cards.length : firstOld) - 1];
  } else {
    target = cards[cards.findLastIndex(card => shown.has(card)) + 1];
  }
  target?.focus({ preventScroll: true });
}

// 1. 도서 시리즈 목록 로드
export async function loadBooksList(isAppend = false, startPage = null, options = {}) {
  const currentId = state.currentLibraryId || '';
  if (['home', 'collection', 'settings', 'plugins', 'stats'].includes(currentId) || currentId.startsWith('plugin_')) {
    console.warn(`[Book-List] loadBooksList skipped: currentLibraryId=${currentId} is not a book list category.`);
    return;
  }

  // 새로 불러오는 목록에는 앞 목록의 '더 불러오지 못함' 안내를 남기지 않는다.
  if (!isAppend) clearMoreLoadFailure();

  // 표 모드는 관리자 도서 목록에서만 켜지며, 표 자체가 페이지를 추가로 불러온다.
  if (syncTableModeUi()) {
    if (isAppend) return;
    renderedListQueryKey = null;
    state.hasMore = false;
    state.hasPrevious = false;
    unmountIndexScrollbar();
    const loaded = await (await loadTableView()).reloadSeriesTable();
    return loaded ? { table: true } : null;
  }

  if (isAppend && (state.isLoading || state.isLoadingPrevious)) {
    console.warn('[Book-List] append skipped: already loading');
    return;
  }
  
  const container = document.getElementById('books-list-container');
  if (!container) {
    console.warn('[Book-List] loadBooksList skipped: #books-list-container missing');
    return;
  }
  const spinner = document.getElementById('infinite-scroll-spinner');
  // '다시 시도'는 같은 목록을 서버에서 새로 불러온다(미리 받아 둔 응답은 다시 쓰지 않는다).
  const retryLoad = () => loadBooksList(false, startPage, { ...options, preloadedData: null, keepCurrentGrid: false });
  // 다음 쪽만 다시 요청한다. 실패한 쪽은 state.currentPage에 그대로 남아 있어 카드가 겹치지 않는다.
  const retryMore = () => loadBooksList(true);
  const request = beginListRequest();
  spinner?.classList.toggle('is-loading', isAppend);
  if (isAppend) clearMoreLoadFailure('next');
  else document.getElementById('infinite-scroll-spinner-top')?.classList.remove('is-loading');
  let loaded = false;
  let orderChanged = false;
  // 요청 시점의 목록/무효화 버전을 기억해 두었다가, 응답이 오래된 것이면 최신 무효화를 지우지 않게 한다.
  const requestType = state.currentLibraryType;
  const requestLibraryId = String(state.currentLibraryId || '');
  const requestListKey = getBookListKey(requestType, requestLibraryId);
  const requestRefreshVersion = bookListRefreshState.beginRequest(requestListKey);
  container.classList.toggle('author-drilldown-active', !!state.authorKeyFilter);

  state.isLoading = true;
  console.log(`[Book-List] loadBooksList 시작 - type=${state.currentLibraryType}, libraryId=${state.currentLibraryId}, isAppend=${isAppend}`);
  
  try {
    const limit = state.LIMIT || 60;
    const targetPage = isAppend ? state.currentPage : (startPage || 1);
    const requestFilters = {
      advanced: state.advancedSearch,
      filterMode: state.filterMode,
      type: state.currentLibraryType,
      libraryId: state.currentLibraryId,
      search: state.searchQuery || '',
      genres: (state.filterGenres || []).map(normalizeMetadataToken).filter(Boolean),
      tags: (state.filterTags || []).map(normalizeMetadataToken).filter(Boolean),
    };
    const totalsSerial = isAppend ? totalsRequestSerial : ++totalsRequestSerial;
    if (!isAppend) cancelTotalsRequest();

    if (!isAppend) {
      state.currentPage = targetPage;
      state.hasMore = true;
      state.firstLoadedPage = targetPage;
      state.hasPrevious = targetPage > 1;
      // 스캔 후 자동 갱신(keepCurrentGrid)은 기존 그리드를 유지한 채 교체해 깜빡임을 줄인다.
      if (!options.keepCurrentGrid) {
        renderedListQueryKey = null;
        renderState(container, { kind: 'loading', titleKey: 'book_list.loading' });
        setLibraryCountText('', i18n.t('book_list.result_count_loading'));
      }
    }

    const data = options.preloadedData || await api.fetchBooksList({
      advanced: requestFilters.advanced,
      filterMode: requestFilters.filterMode,
      type: requestFilters.type,
      libraryId: requestFilters.libraryId,
      page: targetPage,
      limit,
      search: requestFilters.search,
      sort: state.currentSortDirection || 'asc',
      genres: requestFilters.genres,
      tags: requestFilters.tags,
      groupBy: state.groupMode === 'author' ? 'author' : '',
      authorKey: state.authorKeyFilter || '',
      includeHasMetadata: state.showMetadataConnectionStatus === true,
      // 다음 쪽은 첫 쪽과 같은 순서 표에서 받는다. 새로 여는 목록은 최신 순서로 시작한다.
      snapshot: isAppend ? listSnapshot : null,
      signal: request.controller.signal,
      redirectOnUnauthorized: false,
    });

    if (!isCurrentListRequest(request)) return;

    if (!data.success) {
      console.warn('[Book-List] 목록 조회 실패:', data.error);
      if (spinner) spinner.style.display = 'none';
      if (isAppend) showMoreLoadFailure('next', retryMore, data);
      else showListLoadFailure(container, retryLoad, data);
      return;
    }

    const isSameList = state.currentLibraryType === requestType
      && String(state.currentLibraryId || '') === requestLibraryId;

    const incomingSeries = Array.isArray(data.series) ? data.series : [];
    const responseSnapshot = typeof data.snapshot === 'string' ? data.snapshot : null;

    if (isAppend) {
      // 목록이 바뀌는 사이 쪽 경계가 밀려 이미 그린 시리즈가 다시 오면 건너뛴다.
      const fresh = uniqueSeries(incomingSeries, new Set(state.currentBooksData.map(seriesItemKey)));
      state.currentBooksData = state.currentBooksData.concat(fresh);
      appendBooksGrid(fresh);
      // 서버가 첫 쪽의 순서 표를 더는 갖고 있지 않아 새 순서로 잘랐다면, 그사이 빠진 시리즈가 있을 수 있어
      // 화면을 비우지 않는 백그라운드 갱신으로 다시 맞춘다.
      if (listSnapshot && responseSnapshot && responseSnapshot !== listSnapshot) orderChanged = true;
      if (responseSnapshot) listSnapshot = responseSnapshot;
    } else {
      state.currentBooksData = uniqueSeries(incomingSeries);
      listSnapshot = responseSnapshot;
      renderBooksGrid(state.currentBooksData, {
        preserveSelection: options.preserveSelection,
        // 비었으면 검색·필터·즐겨찾기·빈 서재 중 어느 경우인지에 맞춰 안내한다.
        emptyState: incomingSeries.length ? null : listEmptyState(),
      });
      if (!incomingSeries.length) markListEmptyState();
    }

    if (!isAppend && isSameList) {
      bookListRefreshState.markLoaded(requestListKey, requestRefreshVersion);
    }

    state.filteredBooksData = state.currentBooksData;
    renderedListQueryKey = request.key;
    loaded = true;
    if (!isAppend && !options.skipTotals) {
      // 다음 쪽을 이어 붙이는 목록 요청이 끊지 않도록 전체 수는 따로 취소한다(totalsController).
      api.fetchBooksTotals({...requestFilters, signal: beginTotalsRequest().signal})
        .then((totals) => {
          const isSameList = request.key === currentListQueryKey();
          if (totalsSerial === totalsRequestSerial && isSameList) {
            if (totals.success) updateLibraryTotalCount([], totals);
            else setLibraryCountText('', i18n.t('book_list.result_count_failed'));
          }
        })
        .catch((error) => {
          // 더 새 목록이 끊은 요청은 실패가 아니다.
          if (error?.name === 'AbortError') return;
          if (totalsSerial === totalsRequestSerial && request.key === currentListQueryKey()) setLibraryCountText('', i18n.t('book_list.result_count_failed'));
          console.warn('[Book-List] 전체 수량 조회 실패:', error);
        });
    }

    state.hasMore = !!data.has_more;
    state.currentPage = state.hasMore ? (targetPage + 1) : targetPage;

  if (spinner) {
    spinner.style.display = state.hasMore ? 'block' : 'none';
  }
  if (!isAppend) {
    const spinnerTop = document.getElementById('infinite-scroll-spinner-top');
    if (spinnerTop) spinnerTop.style.display = state.hasPrevious ? 'block' : 'none';
  }

  const gridView = document.getElementById('books-grid-view');
  const isGridActive = !!(gridView && gridView.style.display !== 'none');
  const sortDir = state.currentSortDirection || 'asc';
  // 가나다 오름/내림차순일 때는 아직 전체 목록을 다 불러오지 못한 상태(hasMore=true)여도
  // 초성 바로가기 바를 표시한다. handleIndexClick이 필요 시 추가 페이지를 더 불러온다.
  if (isGridActive && (sortDir === 'asc' || sortDir === 'desc')) {
    mountIndexScrollbar();
  } else {
    unmountIndexScrollbar();
  }
  } catch (error) {
    if (error.name !== 'AbortError' && isCurrentListRequest(request)) {
      console.warn('[Book-List] 목록 조회 실패:', error);
      if (spinner) spinner.style.display = 'none';
      if (isAppend) showMoreLoadFailure('next', retryMore, error);
      else showListLoadFailure(container, retryLoad, error);
    }
  } finally {
    if (activeListRequest === request) {
      spinner?.classList.remove('is-loading');
      state.isLoading = false;
      flushQueuedBookListRefresh();
    }
  }

  // 렌더링 및 스피너 상태 결정 완료 후 무한 스크롤 옵저버 재바인딩
  if (isCurrentListRequest(request)) initInfiniteScrollObserver();
  if (orderChanged && isCurrentListRequest(request)) invalidateBookListAfterScan();
  return loaded && isCurrentListRequest(request) ? request : null;
}

// 초성 바로가기 등으로 중간 페이지부터 로드된 경우, 위로 스크롤 시 이전 페이지를 앞에 이어붙인다.
export async function loadPreviousBooksPage() {
  if (!isBookListViewActive() || state.isLoading || state.isLoadingPrevious || !state.hasPrevious) return;

  const container = document.getElementById('books-list-container');
  const mainContent = document.querySelector('.library-main-content');
  if (!container || !mainContent) return;

  const targetPage = state.firstLoadedPage - 1;
  if (targetPage < 1) {
    state.hasPrevious = false;
    return;
  }

  const request = beginListRequest();
  clearMoreLoadFailure('previous');
  state.isLoadingPrevious = true;
  let orderChanged = false;
  const spinnerTop = document.getElementById('infinite-scroll-spinner-top');
  if (spinnerTop) spinnerTop.classList.add('is-loading');

  try {
    const limit = state.LIMIT || 60;
    const data = await api.fetchBooksList({
      advanced: state.advancedSearch,
      filterMode: state.filterMode,
      type: state.currentLibraryType,
      libraryId: state.currentLibraryId,
      page: targetPage,
      limit,
      search: state.searchQuery || '',
      sort: state.currentSortDirection || 'asc',
      genres: (state.filterGenres || []).map(normalizeMetadataToken).filter(Boolean),
      tags: (state.filterTags || []).map(normalizeMetadataToken).filter(Boolean),
      groupBy: state.groupMode === 'author' ? 'author' : '',
      authorKey: state.authorKeyFilter || '',
      includeHasMetadata: state.showMetadataConnectionStatus === true,
      snapshot: listSnapshot,
      signal: request.controller.signal,
      redirectOnUnauthorized: false,
    });

    if (!isCurrentListRequest(request)) return;
    if (!data.success) {
      console.warn('[Book-List] 이전 페이지 조회 실패:', data.error);
      showMoreLoadFailure('previous', loadPreviousBooksPage, data);
      return;
    }

    // 서버가 첫 쪽의 순서 표를 더는 갖고 있지 않아 바뀐 새 순서로 잘랐다면 뒤에서 다시 맞춘다(loadBooksList와 같다).
    const responseSnapshot = typeof data.snapshot === 'string' ? data.snapshot : null;
    if (listSnapshot && responseSnapshot && responseSnapshot !== listSnapshot) orderChanged = true;
    if (responseSnapshot) listSnapshot = responseSnapshot;
    const received = Array.isArray(data.series) ? data.series : [];
    if (received.length === 0) {
      state.hasPrevious = false;
      return;
    }
    const incomingSeries = uniqueSeries(received, new Set(state.currentBooksData.map(seriesItemKey)));

    // 콘텐츠를 그리드 위쪽에 끼워넣으면 스크롤 위치가 밀려 보이므로,
    // 삽입 전후 높이 차이만큼 scrollTop을 보정해 사용자 시점을 그대로 유지한다.
    const heightBefore = container.scrollHeight;
    state.currentBooksData = incomingSeries.concat(state.currentBooksData);
    prependBooksGrid(incomingSeries);
    const heightAfter = container.scrollHeight;
    mainContent.scrollTop += (heightAfter - heightBefore);

    state.filteredBooksData = state.currentBooksData;
    state.firstLoadedPage = targetPage;
    state.hasPrevious = targetPage > 1;

    if (spinnerTop) spinnerTop.style.display = state.hasPrevious ? 'block' : 'none';
  } catch (e) {
    if (e.name !== 'AbortError') {
      console.error('[Book-List] 이전 페이지 로드 실패:', e);
      if (isCurrentListRequest(request)) showMoreLoadFailure('previous', loadPreviousBooksPage, e);
    }
  } finally {
    if (activeListRequest === request) {
      state.isLoadingPrevious = false;
      if (spinnerTop) spinnerTop.classList.remove('is-loading');
      flushQueuedBookListRefresh();
    }
  }
  if (orderChanged && isCurrentListRequest(request)) invalidateBookListAfterScan();
}

// 최근 읽은 도서 히스토리 목록 로드
export async function loadReadingHistory() {
  const request = beginListRequest();
  clearMoreLoadFailure();
  state.isLoading = true;
  state.hasMore = false;
  state.hasPrevious = false;
  const spinner = document.getElementById('infinite-scroll-spinner');
  if (spinner) spinner.style.display = 'none';
  const spinnerTop = document.getElementById('infinite-scroll-spinner-top');
  if (spinnerTop) spinnerTop.style.display = 'none';
  const container = document.getElementById('books-list-container');
  if (!container) { state.isLoading = false; return; }
  // 앞 서재의 '(전체: n 시리즈 / n 권)'이 최근 읽은 도서 목록에 남지 않게 비운다.
  setLibraryCountText('');
  renderState(container, { kind: 'loading', titleKey: 'book_list.history_loading' });
  try {
    const data = await api.fetchReadingHistory(state.currentLibraryType, {signal: request.controller.signal});
    if (!isCurrentListRequest(request)) return;
    if (data.success) {
      let books = data.books || [];
      // 완료 판정은 홈 이력 줄과 같은 규칙이다(history_completion.js: 오디오북·영상은 완료 상태만 본다).
      if (state.hideCompletedInHistory) books = books.filter(keepInHistory);
      renderHistoryGrid(books);
    } else {
      console.error('히스토리 로드 실패:', data.error);
      showListLoadFailure(container, loadReadingHistory, data);
    }
  } catch (e) {
    if (e.name === 'AbortError' || !isCurrentListRequest(request)) return;
    showListLoadFailure(container, loadReadingHistory, e);
    console.error('히스토리 로드 오류:', e);
  } finally {
    if (activeListRequest === request) state.isLoading = false;
  }
}

// 3. 도서 검색 필터링 (클라이언트 사이드 메모리 내 즉시 필터링)
export function filterBooks() {
  if (state.advancedSearch) {
    state.advancedSearch = {...state.advancedSearch, series: String(document.getElementById('library-search')?.value || '').trim()};
    state.searchQuery = state.advancedSearch.series.toLowerCase();
    history.replaceState({...history.state, searchQuery:state.advancedSearch.series, advancedSearch: state.advancedSearch}, '', location.href);
    window.dispatchEvent(new Event('kiwiki:advanced-search-changed'));
    updateSearchActionButtonUI(state.searchQuery);
    if (filterDebounceTimer) clearTimeout(filterDebounceTimer);
    filterDebounceTimer = setTimeout(() => {
      filterDebounceTimer = null;
      state.currentPage = 1;
      state.hasMore = true;
      loadBooksList(false, null, { keepCurrentGrid: true });
    }, 220);
    return;
  }
  const searchInput = document.getElementById('library-search');
  const rawQuery = String(searchInput?.value || '').trim();
  const query = rawQuery.toLowerCase();
  state.searchQuery = query;
  updateSearchActionButtonUI(query);

  const activeHistoryState = window.history?.state;
  if (activeHistoryState?.view === 'search') {
    try {
      window.history.replaceState(
        { ...activeHistoryState, searchQuery: rawQuery },
        '',
        window.location.href
      );
    } catch (e) {}
  }

  // 영상 강좌 세션은 개별 라이브러리 보기에서만 별도의 클라이언트 필터러(video_library.js)를 쓴다.
  // "전체보기"(all)/즐겨찾기/히스토리는 tab_media_library.js::selectCategory()가 video여도
  // loadVideoCourseGrid가 아니라 이 공용 파이프라인(loadBooksList)으로 그리드를 채우므로,
  // 여기서도 똑같이 일반 파이프라인을 타야 한다 - 안 그러면 filterVideoCourses가 채워진 적
  // 없는 lastLoadedVideos(빈 배열)를 대상으로 필터링해서 검색 결과가 항상 0건으로 나온다.
  if (state.currentLibraryType === 'video' && !['all', 'history', 'favorite'].includes(state.currentLibraryId)) {
    if (typeof window.filterVideoCourses === 'function') window.filterVideoCourses();
    return;
  }

  // 상단 자료 검색은 어느 카테고리에서 시작해도 전체보기로 이동한다. 검색 진입점은
  // history에 남겨 브라우저 뒤로가기/앞으로가기가 원래 화면과 검색 결과를 복원하게 한다.
  const searchNavigation = resolveSearchNavigation({
    query,
    rawQuery,
    libraryId: state.currentLibraryId,
    detailVisible: isDetailViewVisible(),
  });
  if (searchNavigation && typeof window.selectCategory === 'function') {
    window.selectCategory(searchNavigation.categoryId, false, searchNavigation.options);
    return;
  }

  if (filterDebounceTimer) {
    clearTimeout(filterDebounceTimer);
  }
  filterDebounceTimer = setTimeout(() => {
    state.currentPage = 1;
    state.hasMore = true;
    loadBooksList(false);
  }, 220);
}

// 아이콘 전용 압축 버튼이라 라벨 텍스트를 innerText로 넣으면 34px 정사각 버튼 안에서
// 글자가 세로로 줄바꿈되며 깨져 보인다 - updateSortButtonUI와 동일하게 아이콘+sr-only로 표시한다.
export function updateSearchActionButtonUI(query) {
  const btn = document.getElementById('btn-library-search-action');
  if (!btn) return;
  // 키를 함께 적어 두어 언어를 바꾸면 translateDOM이 이름과 도움말을 다시 번역한다.
  const key = query ? 'common.reset' : 'common.search';
  const icon = query ? 'fa-xmark' : 'fa-magnifying-glass';
  btn.innerHTML = `<i class="fa-solid ${icon}" aria-hidden="true"></i> <span class="sr-only" data-i18n="${key}">${i18n.t(key)}</span>`;
  btn.title = i18n.t(key);
  btn.dataset.i18nTitle = key;
}

export function clearLibrarySearchQuery() {
  state.advancedSearch = null;
  window.dispatchEvent(new Event('kiwiki:advanced-search-changed'));
  if (filterDebounceTimer) {
    clearTimeout(filterDebounceTimer);
    filterDebounceTimer = null;
  }
  const searchInput = document.getElementById('library-search');
  if (searchInput) searchInput.value = '';
  state.searchQuery = '';
  updateSearchActionButtonUI('');
}

// 빈 목록 안내의 '검색 지우기', '필터 모두 해제', '검색과 필터 지우기'(list_empty_state.js).
// 목록은 한 번만 다시 불러온다: resetAllFilters()도 filterBooks()를 부르므로 둘 다 부르지 않는다.
function clearListConditionsFromEmptyState({ search = false, filters = false } = {}) {
  const resetFilters = filters && hasFilterConditions() && typeof window.resetAllFilters === 'function';
  if (search) clearLibrarySearchQuery();
  if (resetFilters) window.resetAllFilters();
  else if (typeof window.filterBooks === 'function') window.filterBooks();
  else filterBooks();
  // 누른 버튼은 목록을 다시 그리며 사라진다. 다음에 쓸 자리(검색창, 없으면 필터 버튼)로 초점을 옮긴다.
  const target = [search ? 'library-search' : 'btn-open-filter', 'library-search', 'btn-open-filter']
    .map(id => document.getElementById(id))
    .find(element => element && !element.disabled && element.getClientRects().length > 0);
  target?.focus({ preventScroll: true });
}
setListConditionClearer(clearListConditionsFromEmptyState);

export function restoreLibrarySearchQuery(query = '') {
  const rawQuery = String(query || '').trim();
  const searchInput = document.getElementById('library-search');
  if (searchInput) searchInput.value = rawQuery;
  state.searchQuery = rawQuery.toLowerCase();
  updateSearchActionButtonUI(state.searchQuery);
}

export function updateSortButtonUI() {
  const btn = document.getElementById('btn-lib-sort');
  if (!btn) return;
  const currentSort = state.currentSortDirection || 'asc';
  // 아이콘 전용 압축 버튼이라 라벨 텍스트는 항상 sr-only로 감싼다 - 그냥 텍스트 노드로
  // 넣으면 34px 정사각 버튼 안에서 글자가 줄바꿈되며 깨져 보인다(title 툴팁으로 접근성 유지).
  // title에는 다음 상태 안내가 아니라 "현재 정렬 상태"를 넣는다 - 아이콘만 봐서는
  // 지금 어떤 정렬인지 구분이 안 된다는 사용자 혼란 피드백 반영.
  let currentLabelKey = 'book_list.sort_asc';
  if (currentSort === 'asc') {
    currentLabelKey = 'book_list.sort_asc';
    btn.innerHTML = `<i aria-hidden="true" class="fa-solid fa-sort-alpha-down"></i> <span class="sr-only">${i18n.t('book_list.sort_asc')}</span>`;
  } else if (currentSort === 'desc') {
    currentLabelKey = 'book_list.sort_desc';
    btn.innerHTML = `<i aria-hidden="true" class="fa-solid fa-sort-alpha-up"></i> <span class="sr-only">${i18n.t('book_list.sort_desc')}</span>`;
  } else if (currentSort === 'date_desc') {
    currentLabelKey = 'book_list.sort_date_desc';
    btn.innerHTML = `<i aria-hidden="true" class="fa-solid fa-sort-numeric-down-alt"></i> <span class="sr-only">${i18n.t('book_list.sort_date_desc')}</span>`;
  } else if (currentSort === 'date_asc') {
    currentLabelKey = 'book_list.sort_date_asc';
    btn.innerHTML = `<i aria-hidden="true" class="fa-solid fa-sort-numeric-up"></i> <span class="sr-only">${i18n.t('book_list.sort_date_asc')}</span>`;
  } else if (currentSort === 'rating_desc' || currentSort === 'rating_asc') {
    const label = i18n.t(currentSort === 'rating_desc' ? 'book_list.sort_rating_desc' : 'book_list.sort_rating_asc');
    btn.innerHTML = `<i aria-hidden="true" class="fa-solid fa-star"></i><span class="sr-only">${label}</span>`;
    btn.title = `${i18n.t('header.sort_title')}: ${label}`;
    return;
  }
  btn.title = `${i18n.t('header.sort_title')}: ${i18n.t(currentLabelKey)}`;
}

export function toggleLibrarySort() {
  const btn = document.getElementById('btn-lib-sort');
  if (!btn) return;
  toggleLibrarySortMenu(btn, { current: state.currentSortDirection, onSelect: applyLibrarySort });
}

function applyLibrarySort(newSort) {
  state.currentSortDirection = newSort;
  localStorage.setItem('library_sort_direction', newSort);

  updateSortButtonUI();

  state.currentPage = 1;
  state.hasMore = true;

  // 영상 강좌는 전용 그리드(loadVideoCourseGrid/renderVideoCourseCards)로 렌더링되는데,
  // 여기서 무조건 loadBooksList()를 타면 일반 도서용 공용 카드 렌더러(createBookCard)로
  // 전환되어 재생시간/분석전 배지가 오디오북 스타일(헤드폰 아이콘) 배지로 바뀌어 버린다.
  // filterBooks()와 동일하게, 특정 영상 라이브러리를 보는 중이면 영상 전용 정렬 경로로 위임한다.
  if (state.currentLibraryType === 'video' && !['all', 'history', 'favorite'].includes(state.currentLibraryId)) {
    if (typeof window.sortVideoCourses === 'function') window.sortVideoCourses();
    return;
  }

  loadBooksList(false);
}

// 시리즈 이어보기 로직
export async function resumeSeries(e, seriesName, libraryId, representativeBookId = null) {
  if (e) {
    e.stopPropagation();
    e.preventDefault();
  }
  console.log(`[Resume-Series] 시리즈 이어보기 요청: ${seriesName} (카테고리: ${libraryId})`);
  
  const activeLibId = libraryId || state.currentLibraryId || 'all';

  try {
    const data = await api.fetchMediaDetail(state.currentLibraryType, activeLibId, seriesName, representativeBookId);
    if (data.success && data.books && data.books.length > 0) {
      // 이어보기 우선순위 선정:
      // 1. 읽는 중인 도서 (0 < pages_read < total_pages 이며 미완료인 것)
      let targetBook = data.books.find(b => b.pages_read > 0 && b.pages_read < b.total_pages && !b.is_completed);
      
      // 2. 만약 없다면 아직 읽지 않은 첫 번째 도서
      if (!targetBook) {
        targetBook = data.books.find(b => !b.is_completed);
      }
      
      // 3. 만약 모든 책을 다 완독했거나 없다면 시리즈 내의 첫 번째 도서
      if (!targetBook) {
        targetBook = data.books[0];
      }

      // 오디오북은 상세 API가 트랙 목록을 반환하므로,
      // 트랙 ID와 작품 ID를 분리해서 플레이어를 직접 연다.
      if (state.currentLibraryType === 'audiobook' && typeof window.openAudioPlayer === 'function') {
        const resolvedAudiobookId = (data.meta && data.meta.id) ? data.meta.id : (targetBook.audiobook_id || representativeBookId || targetBook.id);
        const resumeTrackId = (data.meta && data.meta.current_track_id) ? data.meta.current_track_id : targetBook.id;
        const startTime = (data.meta && Number(data.meta.current_time) > 0)
          ? Number(data.meta.current_time)
          : (Number(targetBook.pages_read) || 0);
        window.openAudioPlayer(resolvedAudiobookId, resumeTrackId, startTime);
        return;
      }

      // 영상강좌는 도서용 openReader로 열 수 없으므로(txt/epub/pdf 리더는 강좌 id를 해석 못함),
      // 상세 화면에서 에피소드를 고르도록 유도한다.
      if (state.currentLibraryType === 'video' && typeof window.openBookDetail === 'function') {
        window.openBookDetail(e, seriesName, activeLibId, representativeBookId, seriesName);
        return;
      }

      console.log(`[Resume-Series] 이어보기 도서 선정 성공: ${targetBook.title} (ID: ${targetBook.id}, p.${targetBook.pages_read})`);
      openReader(targetBook.id, targetBook.file_format, targetBook.title, targetBook.pages_read, targetBook.total_pages);
    } else {
      alert(i18n.t('book_list.resume_fail_list'));
    }
  } catch (err) {
    console.error('[Resume-Series] 이어보기 로직 에러:', err);
    alert(i18n.t('book_list.resume_fail_error'));
  }
}

/**
 * 특정 데이터 인덱스(순서)가 렌더링되도록 페이지를 강제 확장하고 해당 엘리먼트로 스크롤합니다.
 * @param {number} targetIndex - state.filteredBooksData 기준의 인덱스
 */
export function jumpToIndex(targetIndex) {
  if (targetIndex < 0 || targetIndex >= state.filteredBooksData.length) return;

  const targetPage = Math.floor(targetIndex / state.LIMIT) + 1;

  // 만약 대상 인덱스가 현재 렌더링된 페이지 범위를 벗어난 경우 (스크롤을 안 내린 상태)
  // 해당 페이지까지 한 번에 렌더링하도록 갱신합니다.
  if (targetPage > state.currentPage - 1) {
    state.currentPage = targetPage + 1; // hasMore를 위해 +1
    const limit = targetPage * state.LIMIT;
    const pageItems = state.filteredBooksData.slice(0, limit);
    state.hasMore = limit < state.filteredBooksData.length;
    
    state.currentBooksData = pageItems;
    renderBooksGrid(pageItems);

    const spinner = document.getElementById('infinite-scroll-spinner');
    if (spinner) {
      spinner.style.display = state.hasMore ? 'block' : 'none';
    }
    
    // 무한 스크롤 옵저버 재바인딩
    initInfiniteScrollObserver();
  }

  // 렌더링이 완료된 후 약간의 지연을 주고 DOM을 찾아 스크롤 이동
  setTimeout(() => {
    const cards = document.querySelectorAll('#books-list-container .book-card');
    if (cards[targetIndex]) {
      // 실제 스크롤 컨테이너(.library-main-content) 기준으로 이동
      // 레이아웃이 바뀌어도 동작하도록 window 스크롤은 fallback으로만 사용
      const mainContent = document.querySelector('.library-main-content');
      if (mainContent && mainContent.scrollHeight > mainContent.clientHeight) {
        const cardRect = cards[targetIndex].getBoundingClientRect();
        const mainRect = mainContent.getBoundingClientRect();
        const relativeTop = cardRect.top - mainRect.top;
        const y = Math.max(0, mainContent.scrollTop + relativeTop - 80);
        mainContent.scrollTo({ top: y, behavior: scrollBehavior() });
      } else {
        const y = cards[targetIndex].getBoundingClientRect().top + window.scrollY - 80;
        window.scrollTo({ top: y, behavior: scrollBehavior() });
      }
      
      // 사용자에게 시각적 피드백 제공 (깜빡임 효과)
      cards[targetIndex].style.transition = 'box-shadow 0.3s ease';
      cards[targetIndex].style.boxShadow = '0 0 15px rgba(168, 85, 247, 0.8)';
      setTimeout(() => {
        cards[targetIndex].style.boxShadow = '';
      }, 1500);
    }
  }, 50);
}
