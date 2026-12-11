// api.js – 서버와 통신하는 함수들
import { state } from './state.js';
import { filteredSearchUrl } from './search_filters.js';
import { isJsonResponse, isSessionChallenge, notifySessionExpired } from './utils/session_response.js';

function transportText(key, fallback, values = {}) {
  const translation = globalThis.window?.i18n?.t?.(key, values, fallback);
  return translation && translation !== key ? translation : fallback;
}

class ApiRequestError extends Error {
  constructor(message, { error_code, http_status, error_id = '', retry_after, cause } = {}) {
    super(message, { cause });
    this.name = 'ApiRequestError';
    this.error_code = error_code;
    this.http_status = http_status;
    this.error_id = error_id;
    this.retry_after = retry_after;
  }
}

function transportFailure(cause) {
  const timeout = cause?.name === 'TimeoutError';
  const code = timeout ? 'timeout' : 'network_error';
  const fallback = timeout ? '요청 시간이 초과되었습니다.' : '서버에 연결할 수 없습니다. 다시 시도해 주세요.';
  return new ApiRequestError(transportText(`api.transport.${code}`, fallback), {error_code: code, cause});
}

async function fetchApi(url, options = {}, { redirectOnUnauthorized = false } = {}) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (cause) {
    if (cause?.name === 'AbortError' ||
        (options.signal?.aborted && cause === options.signal.reason && cause?.name !== 'TimeoutError')) throw cause;
    throw transportFailure(cause);
  }
  if (await isSessionChallenge(response, url, {allowLegacy: true})) {
    notifySessionExpired(redirectOnUnauthorized);
    if (redirectOnUnauthorized) {
      throw new ApiRequestError(transportText('api.login_required', '로그인이 필요합니다.'), {
        http_status: 401, error_code: 'login_required',
      });
    }
  }
  return response;
}

function safeFetch(url, options) {
  return fetchApi(url, options, {redirectOnUnauthorized: true});
}

function requestReference(res, data) {
  if (data?.error_id) return String(data.error_id);
  return res.status >= 500 ? (res.headers?.get?.('X-Request-ID') || '') : '';
}

function failureData(res, data, includeHttpFallback) {
  const source = data && typeof data === 'object' && !Array.isArray(data) ? data : {};
  const reference = requestReference(res, source);
  const retryAfterHeader = res.headers?.get?.('Retry-After')?.trim();
  const retryAfter = /^\d+$/.test(retryAfterHeader || '') ? Number(retryAfterHeader) : NaN;
  let error = source.error || source.message;
  if (!error && res.status === 401) {
    error = transportText('api.login_required', '로그인이 필요합니다.');
  } else if (!error && includeHttpFallback) {
    error = transportText('api.transport.http_error', `요청을 완료하지 못했습니다. (HTTP ${res.status})`, {status: res.status});
  }
  return {
    ...source,
    success: false,
    http_status: res.status,
    error_code: source.error_code || (res.status === 401 ? 'login_required' : 'http_error'),
    ...(error ? {error} : {}),
    ...(reference ? {error_id: reference} : {}),
    ...(Number.isFinite(retryAfter) ? {retry_after: retryAfter} : {}),
  };
}

async function readJsonWithStatus(res, {includeHttpFallback = true} = {}) {
  let data;
  try {
    if (res.ok === false && !isJsonResponse(res)) return failureData(res, null, includeHttpFallback);
    data = await res.json();
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause;
    if (cause?.name === 'TimeoutError') throw transportFailure(cause);
    if (res.ok === false) return failureData(res, null, includeHttpFallback);
    throw new ApiRequestError(
      transportText('api.transport.invalid_response', '서버 응답을 읽을 수 없습니다.'),
      {error_code: 'invalid_response', http_status: res.status, error_id: requestReference(res, null), cause},
    );
  }
  return res.ok === false ? failureData(res, data, includeHttpFallback) : data;
}

// JSON callers receive the existing success value or a typed HTTP failure body.
// Network failures and caller cancellation propagate as exceptions.
export async function requestJson(url, options, policy) {
  return readJsonWithStatus(await fetchApi(url, options, policy), policy);
}

// 스캔 대기열 응답은 목록 화면과 상세 화면이 함께 새로고침될 수 있도록
// 공통으로 처리한다. 이 함수가 빠지면 스캔 요청 자체는 서버에 도달해도
// 응답 처리 단계에서 ReferenceError가 발생한다.
async function finishScanRequest(res, type = state.currentLibraryType || 'general') {
  const data = await readJsonWithStatus(res);
  if ((data?.success && data.scan_queued !== false) || data?.already_queued) {
    window.dispatchEvent(new CustomEvent('kiwiki:scan-queued', {
      detail: { type: String(type || 'general') }
    }));
  }
  return data;
}

// 서재 종류(일반/성인/오디오북/영상)마다 마지막으로 온전히 받은 작품 유형(kinds) 목록
const knownLibraryKinds = new Map();

// 일부만 받은 응답에서 유형 목록을 못 읽었고 전에 받은 목록도 없을 때: 서재들이 쓰는 유형 코드로
// 임시 목록을 만든다. 서재를 고칠 때 원래 유형을 그대로 저장할 수 있으면 된다.
function kindsUsedByLibraries(libraries) {
  const byCode = new Map();
  (Array.isArray(libraries) ? libraries : []).forEach((library) => {
    const code = String(library?.content_kind || '').trim().toLowerCase();
    if (!code || code === 'unspecified' || byCode.has(code)) return;
    byCode.set(code, { code, name: String(library.content_kind_name || '').trim() || code });
  });
  return [...byCode.values()];
}

// 유형을 추가·변경·삭제한 직후 목록을 다시 받았는데 일부만 받은 응답이라 유형을 못 읽었을 때,
// 화면이 방금 바꾼 대로 고친 목록을 알려 준다(category/kind_manager.js). 다음 일부 응답도 이 목록으로 채운다.
export function rememberLibraryKinds(type, kinds) {
  if (Array.isArray(kinds)) knownLibraryKinds.set(String(type || 'general'), kinds);
}

// 서재 목록. DB가 잠시 바쁘면 서버는 200과 함께 degraded: true, 번역된 warning("<안내> [<번호>]"),
// error_id, 읽은 만큼의 libraries/groups와 빈 kinds를 돌려준다(api/routes/media_library_routes.py).
// 그때의 빈 kinds는 '유형이 하나도 없다'가 아니라 '이번에 못 읽었다'는 뜻이므로, 전에 받은 목록으로
// 채우고 kinds_kept: true를 붙인다. 그래야 사이드바·설정·서재 편집이 유형을 잃지 않고 편집도 막히지 않는다.
// 실패 응답에는 http_status와 문의 번호를 덧붙인다.
// counts: false면 서재별 작품·권수(book_count·series_count·trash_count) 없이 받는다. 수를 세는 쿼리는 볼 수 있는
// 책을 모두 훑으므로, 사이드바의 첫 그림은 이것으로 그리고 수는 refreshLibraryCounts()로 따로 채운다.
function librarySectionQuery() {
  const section = state.currentLibrarySectionId;
  return section == null ? '' : `&section_id=${encodeURIComponent(section)}`;
}

export async function fetchLibraries(type, {counts = true} = {}) {
  const res = await safeFetch(`/api/media/libraries?type=${type}${counts ? '' : '&counts=0'}${librarySectionQuery()}&_=${Date.now()}`, {cache: 'no-store'});
  const data = await readJsonWithStatus(res);
  if (data && typeof data === 'object' && data.success) {
    const key = String(type || 'general');
    const kinds = Array.isArray(data.kinds) ? data.kinds : null;
    if (data.degraded !== true) {
      if (kinds) knownLibraryKinds.set(key, kinds);
    } else if (!kinds || kinds.length === 0) {
      data.kinds = knownLibraryKinds.get(key) || kindsUsedByLibraries(data.libraries);
      data.kinds_kept = true;
    }
  }
  return data;
}

// redirectOnUnauthorized: false를 주면 401일 때 로그인 화면으로 바로 넘기지 않고 응답 본문
// (http_status, error_code 포함)을 돌려준다. 목록 화면이 그 자리에서 '다시 로그인' 안내를 띄울 때 쓴다.
// snapshot: 첫 쪽 응답의 순서 표 토큰. 다음 쪽을 같은 순서에서 받는다(서버가 지원하는 일반 목록에서만 붙는다).
export async function fetchBooksList({type, libraryId, page, limit, append, search, sort, genres = [], tags = [], groupBy, authorKey, includeHasMetadata = false, signal, advanced = null, filterMode = 'and', readFilter = state.readFilter || '', redirectOnUnauthorized = true, snapshot = null}) {
  const request = redirectOnUnauthorized ? safeFetch : fetchApi;
  const filtered = filteredSearchUrl('list', {type,libraryId,page,limit,search,sort,genres,tags,advanced,filterMode,includeHasMetadata,readFilter});
  if (filtered) return readJsonWithStatus(await request(filtered + librarySectionQuery(),{cache:'no-store',signal}));
  const searchQuery = search ? `&search=${encodeURIComponent(search)}` : '';
  const sortQuery = sort ? `&sort=${sort}` : '';
  const genresQuery = genres.length > 0 ? `&genres=${encodeURIComponent(genres.join(','))}` : '';
  const tagsQuery = tags.length > 0 ? `&tags=${encodeURIComponent(tags.join(','))}` : '';
  const groupByQuery = groupBy ? `&group_by=${encodeURIComponent(groupBy)}` : '';
  const authorKeyQuery = authorKey ? `&author_key=${encodeURIComponent(authorKey)}` : '';
  const metadataQuery = (includeHasMetadata ? '&include_has_metadata=1' : '') + `&read_filter=${encodeURIComponent(readFilter)}`;
  const snapshotQuery = snapshot ? `&snapshot=${encodeURIComponent(snapshot)}` : '';
  const url = `/api/media/list?type=${type}&library_id=${libraryId}&page=${page}&limit=${limit}${searchQuery}${sortQuery}${genresQuery}${tagsQuery}${groupByQuery}${authorKeyQuery}${metadataQuery}${snapshotQuery}${librarySectionQuery()}&_=${Date.now()}`;
  const res = await request(url, {cache: 'no-store', signal});
  return readJsonWithStatus(res);
}

export async function fetchJumpPosition({type, libraryId, search, sort, genres = [], tags = [], char, limit, advanced = null, filterMode = 'and', readFilter = state.readFilter || ''}) {
  const filtered = filteredSearchUrl('jump', {type,libraryId,search,sort,genres,tags,char,limit,advanced,filterMode,readFilter});
  if (filtered) return readJsonWithStatus(await safeFetch(filtered + librarySectionQuery(),{cache:'no-store'}));
  const searchQuery = search ? `&search=${encodeURIComponent(search)}` : '';
  const sortQuery = sort ? `&sort=${sort}` : '';
  const genresQuery = genres.length > 0 ? `&genres=${encodeURIComponent(genres.join(','))}` : '';
  const tagsQuery = tags.length > 0 ? `&tags=${encodeURIComponent(tags.join(','))}` : '';
  const url = `/api/media/list/jump?type=${type}&library_id=${libraryId}&limit=${limit}${searchQuery}${sortQuery}${genresQuery}${tagsQuery}&read_filter=${encodeURIComponent(readFilter)}&char=${encodeURIComponent(char)}&_=${Date.now()}`;
  const res = await safeFetch(url, {cache: 'no-store'});
  return readJsonWithStatus(res);
}

export async function fetchBooksTotals({type, libraryId, search, genres = [], tags = [], signal, advanced = null, filterMode = 'and', readFilter = state.readFilter || ''}) {
  const filtered = filteredSearchUrl('totals', {type,libraryId,search,genres,tags,advanced,filterMode,readFilter});
  if (filtered) return readJsonWithStatus(await safeFetch(filtered + librarySectionQuery(),{cache:'no-store',signal}));
  const searchQuery = search ? `&search=${encodeURIComponent(search)}` : '';
  const genresQuery = genres.length > 0 ? `&genres=${encodeURIComponent(genres.join(','))}` : '';
  const tagsQuery = tags.length > 0 ? `&tags=${encodeURIComponent(tags.join(','))}` : '';
  const url = `/api/media/list-totals?type=${type}&library_id=${libraryId}${searchQuery}${genresQuery}${tagsQuery}&read_filter=${encodeURIComponent(readFilter)}${librarySectionQuery()}&_=${Date.now()}`;
  const res = await safeFetch(url, {cache: 'no-store', signal});
  return readJsonWithStatus(res);
}

export async function fetchAllBooksList(type, libraryId) {
  const url = `/api/media/all-list?type=${type}&library_id=${libraryId}&_=${Date.now()}`;
  const res = await fetchApi(url, {cache: 'no-store'});
  return readJsonWithStatus(res);
}

export async function fetchReadingHistory(type, {signal} = {}) {
  const res = await fetchApi(`/api/media/history?type=${type}${librarySectionQuery()}&_=${Date.now()}`, {cache: 'no-store', signal});
  return readJsonWithStatus(res);
}

export async function fetchSmartRecommendations(type, seriesName, libraryId, {signal} = {}) {
  const libQuery = libraryId ? `&library_id=${encodeURIComponent(libraryId)}` : '';
  const res = await fetchApi(`/api/media/recommendations?type=${type}&series_name=${encodeURIComponent(seriesName)}${libQuery}&_=${Date.now()}`, {cache: 'no-store', signal});
  return readJsonWithStatus(res);
}

// 도서 상세 페이지 사이드바에 마운트할 활성화된 위젯(플러그인)의 데이터를 한 번에 조회
// (예전 "이 작가의 다른 도서"는 sample_plugins/metadata/author_other_books 플러그인으로 분리됨)
export async function fetchDetailSidebarWidgets(type, seriesName, libraryId) {
  const libQuery = libraryId ? `&library_id=${encodeURIComponent(libraryId)}` : '';
  const res = await fetchApi(`/api/media/detail-sidebar-widgets?type=${type}&series_name=${encodeURIComponent(seriesName)}${libQuery}&_=${Date.now()}`, {cache: 'no-store'});
  return readJsonWithStatus(res);
}

// 별점 응답 본문. 실패해도 던지지 않고 http_status를 붙여 돌려준다(404 = 별점을 매길 곳이 없음).
// 서버가 본문에 문의 번호를 넣지 않았으면 X-Request-ID를 error_id로 옮긴다. JSON이 아니면 번역된 안내를 넣는다.
async function readRatingResponse(res) {
  const reference = res.headers.get('X-Request-ID') || '';
  let data = null;
  if (res.headers.get('content-type')?.includes('application/json')) {
    try { data = await res.json(); } catch { data = null; }
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    const fallback = '별점 서버 응답을 확인할 수 없습니다. 현재 별점을 확인한 뒤 다시 시도해 주세요.';
    const message = window.i18n?.t?.('detail.rating_unreadable', {}, fallback);
    data = { success: false, error_code: 'invalid_response', error: message && message !== 'detail.rating_unreadable' ? message : fallback };
  }
  data.http_status = res.status;
  if (!data.success && !data.error_id && reference) data.error_id = reference;
  return data;
}

// 상세 페이지 헤더의 정적 점수 별을 대체할 별점(평균·인원·내 별점) 조회. 일반·성인 서재는 앱의 별점이 답하고,
// 오디오북·영상 강좌는 별점 플러그인이 있을 때만 답한다. 별점을 쓸 수 없으면(플러그인 없음, 관리자가 끔 ratings_disabled)
// 404(http_status 404)이고, 화면은 이 경우 정적 별을 그대로 둔다.
export async function fetchRatingWidget(type, context) {
  const params = new URLSearchParams({
    type,
    series_name: context.seriesName || '',
    library_id: context.libraryId || '',
    book_id: context.bookId || '',
    author: context.author || '',
    isbn: context.isbn || '',
  });
  const res = await fetchApi(`/api/media/rating-widget?${params.toString()}&_=${Date.now()}`, {cache: 'no-store'});
  return readRatingResponse(res);
}

export async function submitRating(type, context, rating) {
  const res = await fetchApi('/api/media/rating-widget/submit', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      type,
      series_name: context.seriesName || '',
      library_id: context.libraryId || '',
      book_id: context.bookId || '',
      author: context.author || '',
      isbn: context.isbn || '',
      rating,
    }),
  });
  const result = await readRatingResponse(res);
  if (res.ok && result.success) window.dispatchEvent(new CustomEvent('kiwiki:rating-changed', {detail: {type}}));
  return result;
}

export async function fetchMediaDetail(type, libraryId, series, representativeBookId = null) {
  let url = `/api/media/detail?type=${type}&library_id=${libraryId}&series=${encodeURIComponent(series)}${librarySectionQuery()}`;
  if (representativeBookId) {
    url += `&representative_book_id=${encodeURIComponent(representativeBookId)}`;
  }
  url += `&_=${Date.now()}`;
  const requestOptions = {cache: 'no-store'};
  let res = await fetchApi(url, requestOptions);
  if ([502, 503, 504].includes(res.status)) {
    await new Promise(resolve => setTimeout(resolve, 350));
    res = await fetchApi(url, requestOptions);
  }
  const data = await readJsonWithStatus(res);
  if (!res.ok) throw new ApiRequestError(data.error, data);
  return data;
}

// 도서 상세페이지 본문을 대체하는 플러그인(detail_view)의 UI 번들 조회
export async function fetchPluginDetailUiBundle(pluginId) {
  const cache = pluginId === 'rabbit_plugins' ? 'no-cache' : 'no-store';
  const res = await fetchApi(`/api/media/plugins/${encodeURIComponent(pluginId)}/detail-ui`, { cache });
  return readJsonWithStatus(res);
}

// 그리드 카드 '...' 정보 팝업용: 제목/실제경로/도서 수/파일 크기 조회
export async function fetchBookCardInfo(type, { bookId, seriesName, libraryId } = {}) {
  const params = new URLSearchParams({ type });
  if (bookId) params.set('book_id', bookId);
  if (seriesName) params.set('series_name', seriesName);
  if (libraryId !== undefined && libraryId !== null && libraryId !== '') params.set('library_id', libraryId);
  const res = await fetchApi(`/api/media/card-info?${params.toString()}`, {cache: 'no-store'});
  return readJsonWithStatus(res);
}

export async function fetchMetaRecommend(type, series) {
  const res = await fetchApi(`/api/media/meta/recommend?type=${type}&series=${encodeURIComponent(series)}`);
  return readJsonWithStatus(res);
}

export async function copyMetadata(formData) {
  const res = await fetchApi('/api/media/meta/copy', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function fetchStream(params) {
  const url = `/api/media/stream?${new URLSearchParams(params).toString()}`;
  return fetchApi(url);
}

export async function addLibrary(formData) {
  const res = await safeFetch('/api/media/libraries/add', {
    method: 'POST',
    body: formData
  });
  return finishScanRequest(res, formData.get('type'));
}

export async function editLibrary(formData) {
  const res = await safeFetch('/api/media/libraries/edit', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function deleteLibrary(formData) {
  const res = await safeFetch('/api/media/libraries/delete', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

// Queues a move between the General and Adult collections (form: id, from_type, to_type).
export async function transferLibrary(formData) {
  const res = await safeFetch('/api/media/libraries/transfer', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function deleteSeriesData(type, bookId, libraryId) {
  const res = await safeFetch('/api/media/series/delete-data', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({type, book_id: bookId, library_id: libraryId})
  });
  return readJsonWithStatus(res);
}

export async function deleteSeriesDataBatch(type, targets) {
    const res = await safeFetch('/api/media/series/delete-data-batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ type, targets: targets.map(target => ({
            book_id: Number(target.id), library_id: Number(target.libraryId),
        })) }),
    });
    return readJsonWithStatus(res);
}

export async function moveLibraries(items, type) {
  const res = await safeFetch('/api/media/libraries/move', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({type, items, ...(state.currentLibrarySectionId == null ? {} : {section_id: state.currentLibrarySectionId})})
  });
  return readJsonWithStatus(res);
}

export async function moveLibraryGroups(items, type) {
  const res = await safeFetch('/api/media/library-groups/move', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({type, items})
  });
  return readJsonWithStatus(res);
}

export async function assignPluginGroups(items, type) {
  const res = await safeFetch('/api/media/plugin-groups/assign', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({type, items})
  });
  return readJsonWithStatus(res);
}

// 카테고리 속성(만화/소설/도서/웹툰 등) 종류 관리 (관리자 전용)
export async function addLibraryKind(formData) {
  const res = await safeFetch('/api/media/library-kinds/add', {method: 'POST', body: formData});
  return readJsonWithStatus(res);
}

export async function editLibraryKind(formData) {
  const res = await safeFetch('/api/media/library-kinds/edit', {method: 'POST', body: formData});
  return readJsonWithStatus(res);
}

export async function deleteLibraryKind(formData) {
  const res = await safeFetch('/api/media/library-kinds/delete', {method: 'POST', body: formData});
  return readJsonWithStatus(res);
}

export async function addLibraryGroup(formData) {
  const res = await safeFetch('/api/media/library-groups/add', {method: 'POST', body: formData});
  return readJsonWithStatus(res);
}

export async function editLibraryGroup(formData) {
  const res = await safeFetch('/api/media/library-groups/edit', {method: 'POST', body: formData});
  return readJsonWithStatus(res);
}

export async function deleteLibraryGroup(formData) {
  const res = await safeFetch('/api/media/library-groups/delete', {method: 'POST', body: formData});
  return readJsonWithStatus(res);
}

export async function updateBookCoverAlign(bookId, type, align) {
  console.log(`[CoverAlign-API] updateBookCoverAlign 호출: bookId=${bookId}, type=${type}, align=${align}`);
  const formData = new FormData();
  formData.append('type', type);
  formData.append('align', align);
  const res = await fetchApi(`/api/media/books/${bookId}/cover-align`, {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

// 즐겨찾기 요청 셋(도서·시리즈·작가)이 같이 쓴다. 실패해도 예외를 던지지 않고 {success: false, ...}를 돌려준다.
// - 서버가 거절하면(400 잘못된 상태, 401, 403, 500 저장 실패, 503 DB 잠김) 본문의 번역된 error, error_code,
//   error_id에 http_status를 붙인다. 503이면 Retry-After(초)를 retry_after로 싣는다(api/routes/book_routes.py).
// - 서버에 닿지 못하면(fetch가 던짐) error_code 'network_error', 응답을 읽지 못하면 'invalid_response'.
async function sendFavoriteRequest(url, formData) {
  try {
    const data = await requestJson(url, { method: 'POST', body: formData }, {includeHttpFallback: false});
    if (data && typeof data === 'object' && !Array.isArray(data)) {
      if (data.success) window.dispatchEvent(new Event('kiwiki:favorite-changed'));
      return data;
    }
    return { success: false, error_code: 'invalid_response' };
  } catch (error) {
    return { success: false, error_code: error.error_code || 'network_error',
      ...(error.http_status ? {http_status: error.http_status} : {}),
      ...(error.error_id ? {error_id: error.error_id} : {}) };
  }
}

export async function toggleFavorite(type, bookId, isFavorite) {
  console.log(`[Favorite-API] toggleFavorite 호출: type=${type}, bookId=${bookId}, isFavorite=${isFavorite}`);
  const formData = new FormData();
  formData.append('type', type);
  formData.append('is_favorite', isFavorite ? 1 : 0);
  const data = await sendFavoriteRequest(`/api/media/books/${bookId}/favorite`, formData);
  console.log(`[Favorite-API] toggleFavorite 서버 응답:`, data);
  return data;
}

export async function toggleSeriesFavorite(type, seriesName, isFavorite) {
  console.log(`[Favorite-API] toggleSeriesFavorite 호출: type=${type}, seriesName="${seriesName}", isFavorite=${isFavorite}`);
  const formData = new FormData();
  formData.append('type', type);
  formData.append('series_name', seriesName);
  formData.append('is_favorite', isFavorite ? 1 : 0);
  const data = await sendFavoriteRequest(`/api/media/series/favorite`, formData);
  console.log(`[Favorite-API] toggleSeriesFavorite 서버 응답:`, data);
  return data;
}

window.toggleFavoriteAction = async function (bookId, isFavorite) {
  return toggleFavorite(state.currentLibraryType || 'general', bookId, isFavorite);
};

window.toggleSeriesFavoriteAction = async function (seriesName, isFavorite) {
  return toggleSeriesFavorite(state.currentLibraryType || 'general', seriesName, isFavorite);
};

export async function toggleAuthorFavorite(type, authorKey, isFavorite) {
  console.log(`[Favorite-API] toggleAuthorFavorite 호출: type=${type}, authorKey="${authorKey}", isFavorite=${isFavorite}`);
  const formData = new FormData();
  formData.append('type', type);
  formData.append('author_key', authorKey);
  formData.append('is_favorite', isFavorite ? 1 : 0);
  const data = await sendFavoriteRequest(`/api/media/author/favorite`, formData);
  console.log(`[Favorite-API] toggleAuthorFavorite 서버 응답:`, data);
  return data;
}

window.toggleAuthorFavoriteAction = async function (authorKey, isFavorite) {
  return toggleAuthorFavorite(state.currentLibraryType || 'general', authorKey, isFavorite);
};

export async function scanSingleBook(type, bookId) {
  const formData = new FormData();
  formData.append('type', type);
  const res = await fetchApi(`/api/media/books/${bookId}/scan`, {
    method: 'POST',
    body: formData
  });
  return finishScanRequest(res, type);
}

// scope: 'book'(넘긴 ID 그대로) | 'series'(각 ID가 속한 시리즈의 모든 권으로 서버가 확장)
export async function enqueueBatchBookScan(type, bookIds, { scope = 'book', force = false } = {}) {
  const res = await fetchApi('/api/media/books/scan-batch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type, book_ids: bookIds, scope, force })
  });
  return finishScanRequest(res, type);
}

export async function unlockMetadata(type, seriesName, libraryId, bookId) {
  const formData = new FormData();
  formData.append('type', type || 'general');
  if (seriesName) formData.append('series_name', seriesName);
  if (libraryId) formData.append('library_id', libraryId);
  if (bookId) formData.append('book_id', bookId);
  const res = await fetchApi('/api/media/unlock-metadata', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function markBookAsUnread(type, bookId, options = {}) {
  const res = await fetchApi('/api/media/unread', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      db_type: type,
      book_id: bookId,
      scope: options.scope || 'book',
      series_name: options.seriesName || '',
      library_id: options.libraryId ?? null,
    })
  });
  const result = await readJsonWithStatus(res);
  if (!res.ok) throw new ApiRequestError(result.error, result);
  // TXT/EPUB keep a local resume position per book. Audiobook and video ids live in other DBs, so their
  // numbers must not clear a book's saved position.
  if (result.success && (type === 'general' || type === 'adult')) {
    const affectedIds = new Set([bookId, ...(Array.isArray(result.affected_book_ids) ? result.affected_book_ids : [])]
      .map(value => String(value ?? '').trim()).filter(Boolean));
    try {
      for (const affectedId of affectedIds) {
        window.localStorage.removeItem(`viewer_last_pos_${affectedId}`);
      }
    } catch (error) {
      console.warn('[API] Could not clear local reader positions after marking unread:', error);
    }
  }
  return result;
}

export async function markBookAsRead(type, bookId, options = {}) {
  const res = await fetchApi('/api/media/read', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      db_type: type,
      book_id: bookId,
      scope: options.scope || 'book',
      series_name: options.seriesName || '',
      library_id: options.libraryId ?? null,
    })
  });
  const result = await readJsonWithStatus(res);
  if (!res.ok) throw new ApiRequestError(result.error, result);
  if (result.success) {
    document.dispatchEvent(new CustomEvent('book-reading-updated', { detail: {
      id: bookId, type, scope: options.scope || 'book',
      seriesName: options.seriesName || '', libraryId: options.libraryId ?? null,
      is_completed: 1,
    } }));
  }
  return result;
}

export async function markSeriesAsCompleted(type, bookIds, options = {}) {
  const payload = {
    db_type: type,
    book_ids: Array.isArray(bookIds) ? bookIds : [],
  };

  if (options && options.audiobook_id != null) {
    payload.audiobook_id = options.audiobook_id;
  }
  if (options && Array.isArray(options.track_ids)) {
    payload.track_ids = options.track_ids;
  }

  const res = await fetchApi('/api/media/series/complete', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify(payload)
  });
  return readJsonWithStatus(res);
}

export async function fetchLibrarySchedules(type) {
  let res;
  try {
    res = await safeFetch(`/api/media/libraries/schedules?type=${encodeURIComponent(type)}`, {
      cache: 'no-store', headers: { Accept: 'application/json' }
    });
  } catch (error) {
    return { success: false, error_code: error.error_code === 'login_required' ? 'unauthorized' : error.error_code || 'network_error' };
  }
  const failure = { ...failureData(res, null), error_code: 'invalid_response',
    error: transportText('api.transport.invalid_response', '서버 응답을 읽을 수 없습니다.') };
  // Periodic refresh keeps the last valid schedule when a proxy returns HTML.
  if (!res.ok) return readJsonWithStatus(res);
  if (!isJsonResponse(res)) return failure;
  let data;
  try { data = await res.json(); }
  catch { return failure; }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return failure;
  if (typeof data.success !== 'boolean') return failure;
  if (data.success && !Array.isArray(data.libraries)) return failure;
  return data;
}

export async function triggerLibraryScan(type, libraryId, force = false) {
  const formData = new FormData();
  formData.append('type', type);
  formData.append('force', force ? 'true' : 'false');
  const res = await fetchApi(`/api/media/libraries/${libraryId}/scan`, {
    method: 'POST',
    body: formData
  });
  return finishScanRequest(res, type);
}

export async function triggerAllLibrariesScan(type, force = false, groupId = null) {
  const formData = new FormData();
  formData.append('type', type);
  formData.append('force', force ? 'true' : 'false');
  if (groupId !== null && groupId !== undefined && groupId !== '') {
    formData.append('group_id', groupId);
  }
  const res = await fetchApi(`/api/media/libraries/scan-all`, {
    method: 'POST',
    body: formData
  });
  return finishScanRequest(res, type);
}

export async function triggerLibraryCoversScan(type, libraryId) {
  const formData = new FormData();
  formData.append('type', type);
  const res = await fetchApi(`/api/media/libraries/${libraryId}/scan-covers`, {
    method: 'POST',
    body: formData
  });
  return finishScanRequest(res, type);
}

export async function triggerLibraryLazyScan(type, libraryId) {
  const formData = new FormData();
  formData.append('type', type);
  const res = await fetchApi(`/api/media/libraries/${libraryId}/lazy-scan`, {
    method: 'POST',
    body: formData
  });
  return finishScanRequest(res, type);
}

export async function triggerBooksLazyScan(type, bookIds) {
  const res = await fetchApi('/api/media/books/lazy-scan', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type, book_ids: bookIds })
  });
  return finishScanRequest(res, type);
}

const pendingSeriesLazyRequests = new Map();
export async function triggerSeriesLazyScan(type, libraryId, seriesName, autoFollowup = false) {
  const key = JSON.stringify([type, libraryId, seriesName, autoFollowup]);
  if (pendingSeriesLazyRequests.has(key)) return pendingSeriesLazyRequests.get(key);
  const request = (async () => {
    const res = await fetchApi('/api/media/books/lazy-scan', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type, library_id: libraryId, series_name: seriesName, auto_followup: autoFollowup })
  });
    return finishScanRequest(res, type);
  })();
  pendingSeriesLazyRequests.set(key, request);
  try {
    const result = await request;
    if (result?.success) {
      setTimeout(() => pendingSeriesLazyRequests.delete(key), 30000);
    } else pendingSeriesLazyRequests.delete(key);
    return result;
  } catch (error) {
    pendingSeriesLazyRequests.delete(key);
    throw error;
  }
}

export async function cancelLibraryScan(type, libraryId) {
  const formData = new FormData();
  formData.append('type', type);
  const res = await fetchApi(`/api/media/libraries/${libraryId}/cancel-scan`, {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function updateLibrarySchedule(type, libraryId, cronSchedule, vfsRefresh = 'false', rcloneRcUrl = '') {
  const formData = new FormData();
  formData.append('type', type);
  formData.append('cron_schedule', cronSchedule);
  formData.append('vfs_refresh_before_scan', vfsRefresh);
  formData.append('rclone_rc_url', rcloneRcUrl);
  const res = await fetchApi(`/api/media/libraries/${libraryId}/schedule`, {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function updateLibraryScheduleEnabled(type, libraryId, enabled) {
  const formData = new FormData();
  formData.append('type', type);
  formData.append('enabled', enabled ? '1' : '0');
  const res = await fetchApi(`/api/media/libraries/${libraryId}/schedule-enabled`, {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function fetchSystemSettings() {
  const res = await fetchApi('/api/media/settings');
  return readJsonWithStatus(res);
}

// 관리자 여부와 무관하게 모든 로그인 사용자가 조회 가능한 공개 UI 설정값
// (사이드바 표시, 스마트 추천 사용 여부 등 화면 동작에 필요한 값만 포함)
// 첫 화면은 언어팩을 받는 동안 공개 설정도 받기 시작한다(tab_media_library.js). 다음 fetchPublicUiSettings() 한 번이
// 그 응답을 쓴다. 실패도 그 호출이 받는다.
let publicUiSettingsPrefetch = null;
export function prefetchPublicUiSettings() {
  if (!publicUiSettingsPrefetch) {
    publicUiSettingsPrefetch = fetchApi('/api/media/settings/public').then((res) => readJsonWithStatus(res));
    publicUiSettingsPrefetch.catch(() => {});
  }
  return publicUiSettingsPrefetch;
}

export async function fetchPublicUiSettings() {
  const early = publicUiSettingsPrefetch;
  if (early) {
    publicUiSettingsPrefetch = null;
    return early;
  }
  const res = await fetchApi('/api/media/settings/public');
  return readJsonWithStatus(res);
}

// 상세 화면(코어, 내장 Rabbit)이 별점을 조회할지 정한다. 별점이 꺼진 줄 아는 탭은 조회하지 않는다(서버도 404로
// 거절하고 콘솔 오류가 남는다). 그 사이 관리자가 다시 켰을 수 있으므로, 공개 설정을 마지막으로 읽은 지
// (state.publicSettingsReadAt, settings/general.js가 적는다) 1분이 지났으면 공개 설정을 한 번 다시 읽고 그 값을 쓴다.
// 켜진 줄 알면 묻지 않는다(그때는 별점 조회의 답이 서버의 결정이다). 다시 읽기가 실패하면 지금 값을 쓰고 1분 동안 묻지 않는다.
const RATINGS_SETTING_MAX_AGE_MS = 60 * 1000;
let ratingsSettingRead = null;
let ratingsSettingAskedAt = 0;

export function refreshRatingsEnabled() {
  if (state.ratingsEnabled !== false) return Promise.resolve(true);
  if (!ratingsSettingRead) {
    const now = Date.now();
    const lastRead = Math.max(Number(state.publicSettingsReadAt) || 0, ratingsSettingAskedAt);
    if (now - lastRead < RATINGS_SETTING_MAX_AGE_MS) return Promise.resolve(false);
    ratingsSettingAskedAt = now;
    ratingsSettingRead = fetchPublicUiSettings().then((res) => {
      if (!res?.success || !res.settings) return;
      // 값이 없으면 서버 기본값(켜짐)이다(services/rating_service.py enabled()).
      const value = String(res.settings.RATINGS_ENABLED ?? '1');
      state.publicSettingsReadAt = Date.now();
      // 뷰어를 닫을 때 state.systemSettings를 다시 적용하므로(viewer/lifecycle_controller.js) 그 값도 맞춘다.
      if (state.systemSettings) state.systemSettings.RATINGS_ENABLED = value;
      state.ratingsEnabled = value !== '0';
    }).catch(() => {}).finally(() => { ratingsSettingRead = null; });
  }
  return ratingsSettingRead.then(() => state.ratingsEnabled !== false);
}

// 호출한 사용자 본인의 설정 오버라이드 + 전역 기본값을 병합한 유효값 조회
let userSettingsRequest = null;
let userSettingsSnapshot = null;
let userSettingsExpiresAt = 0;
let userSettingsGeneration = 0;

export function invalidateUserSettingsCache() {
  userSettingsGeneration++;
  userSettingsRequest = null;
  userSettingsSnapshot = null;
  userSettingsExpiresAt = 0;
}

export async function fetchUserSettings({ fresh = false } = {}) {
  if (!fresh && userSettingsSnapshot && Date.now() < userSettingsExpiresAt) {
    return JSON.parse(JSON.stringify(userSettingsSnapshot));
  }
  if (!userSettingsRequest) {
    const generation = userSettingsGeneration;
    const request = requestJson('/api/media/settings/user').then(data => {
      if (data?.success && generation === userSettingsGeneration) {
        userSettingsSnapshot = data;
        userSettingsExpiresAt = Date.now() + 1000;
      }
      return data;
    });
    const tracked = request.finally(() => {
      if (userSettingsRequest === tracked) userSettingsRequest = null;
    });
    userSettingsRequest = tracked;
  }
  return JSON.parse(JSON.stringify(await userSettingsRequest));
}

// Fonts in static/fonts/custom (any signed-in user); no-store so a newly added font shows on reopen.
export async function fetchCustomFonts() {
  return requestJson('/api/media/fonts', { cache: 'no-store' });
}

// 호출한 사용자 본인의 설정 오버라이드 저장 (허용 목록 내 키만 서버에서 수락)
export async function updateUserSetting(key, value, { migrateFor } = {}) {
  invalidateUserSettingsCache();
  const formData = new FormData();
  formData.append('key', key);
  formData.append('value', value);
  if (migrateFor) formData.append('migrate_for', migrateFor);
  const data = await requestJson('/api/media/settings/user', {
    method: 'POST',
    body: formData
  });
  invalidateUserSettingsCache();
  return data;
}

// 홈 화면 플러그인 배치 모드일 때의 위젯 순서/숨김 상태 조회 (꺼져 있으면 mode:'classic')
export async function fetchHomeLayout(dbType) {
  const res = await fetchApi(`/api/media/home-layout?type=${dbType}`);
  return readJsonWithStatus(res);
}

// themes/*.yaml 검증 통과분의 id/label 목록 (테마 선택 드롭다운 동적 렌더링용)
export async function fetchCustomThemes() {
  const res = await fetchApi('/api/media/settings/custom-themes');
  return readJsonWithStatus(res);
}

// themes/ 디렉토리 다시 스캔 (관리자 전용)
export async function rescanCustomThemes() {
  const res = await fetchApi('/api/media/settings/custom-themes/rescan', { method: 'POST' });
  return readJsonWithStatus(res);
}

// 기본 커버 경로(./covers)에 남은 파일을 현재 설정된 커버 저장 루트로 이관 시작 (관리자 전용)
export async function migrateCoverStorage() {
  const res = await fetchApi('/api/media/settings/cover-storage/migrate', { method: 'POST' });
  return readJsonWithStatus(res);
}

// 커버 이관 진행상황 조회 (관리자 전용)
export async function fetchCoverStorageMigrateStatus() {
  const res = await fetchApi('/api/media/settings/cover-storage/migrate/status');
  return readJsonWithStatus(res);
}

export async function fetchMetadataPlugins({signal} = {}) {
  const res = await fetchApi('/api/media/metadata/plugins', {signal});
  return readJsonWithStatus(res);
}

export async function fetchMetadataPluginsForManagement() {
  const res = await fetchApi('/api/media/metadata/plugins/manage');
  return readJsonWithStatus(res);
}

export async function searchMetadata(type, query, source, {signal} = {}) {
  const sourceParam = source ? `&source=${encodeURIComponent(source)}` : '';
  const res = await fetchApi(`/api/media/books/search-metadata?type=${type}&query=${encodeURIComponent(query)}${sourceParam}`, {signal});
  return readJsonWithStatus(res);
}

export async function applyMetadata(type, bookId, itemData, source, {signal} = {}) {
  const res = await fetchApi(`/api/media/books/${bookId}/apply-metadata`, {
    method: 'POST',
    signal,
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      type: type,
      source: source,
      item_data: itemData
    })
  });
  return readJsonWithStatus(res);
}

export async function searchAladinMetadata(type, query) {
  return searchMetadata(type, query, 'aladin');
}

export async function applyAladinMetadata(type, bookId, aladinItem) {
  return applyMetadata(type, bookId, aladinItem, 'aladin');
}

export async function updateSystemSetting(key, value) {
  const formData = new FormData();
  formData.append('key', key);
  formData.append('value', value);
  const res = await fetchApi('/api/media/settings', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function toggleMetadataPlugin(type, pluginId, enabled) {
  const formData = new FormData();
  formData.append('type', type);
  formData.append('plugin_id', pluginId);
  formData.append('enabled', enabled ? '1' : '0');
  const res = await fetchApi('/api/media/metadata/plugins/toggle', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function saveMetadataPluginConfig(type, pluginId, configData) {
  const res = await fetchApi('/api/media/metadata/plugins/save-config', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      type: type,
      plugin_id: pluginId,
      config: configData
    })
  });
  return readJsonWithStatus(res);
}

export async function sampleUpdateMetadataPlugin(pluginId) {
  const res = await fetchApi('/api/media/metadata/plugins/sample-update', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      plugin_id: pluginId
    })
  });
  return readJsonWithStatus(res);
}

export async function fetchSamplePlugins() {
  const res = await fetchApi('/api/media/metadata/plugins/samples');
  return readJsonWithStatus(res);
}

export async function installSamplePlugin(pluginId) {
  const res = await fetchApi('/api/media/metadata/plugins/install-from-sample', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      plugin_id: pluginId
    })
  });
  return readJsonWithStatus(res);
}

export async function editMediaDetail(formData) {
  const res = await fetchApi('/api/media/detail/edit', {
    method: 'POST',
    body: formData
  });
  return readJsonWithStatus(res);
}

export async function fetchScanReports(libraryId, type = 'general') {
    const res = await fetchApi(`/api/media/libraries/${libraryId}/reports?type=${encodeURIComponent(type)}`);
  return readJsonWithStatus(res);
}

export async function fetchReportDetail(filename) {
  const res = await fetchApi(`/api/media/libraries/reports/view?file=${encodeURIComponent(filename)}`);
  return readJsonWithStatus(res);
}

export async function triggerLazyScan() {
  const res = await fetchApi('/api/media/settings/trigger-lazy-scan', {
    method: 'POST'
  });
  return finishScanRequest(res, state.currentLibraryType || 'general');
}

// "스마트 추천" 화면에 플러그인이 덧붙이는 섹션 데이터 조회 (smart_recommend_widget 계약).
// get_detail_sidebar_data와 동일한 items 스키마(book_id/cover/series_name/library_id/file_format)를 공유한다.
export async function fetchSmartRecommendWidgets(type, seriesName, libraryId, {signal} = {}) {
  const libQuery = libraryId ? `&library_id=${encodeURIComponent(libraryId)}` : '';
  const res = await fetchApi(`/api/media/smart-recommend-widgets?type=${type}&series_name=${encodeURIComponent(seriesName)}${libQuery}`, { cache: 'no-store', signal });
  return readJsonWithStatus(res);
}

export async function checkVaapiSupport(devicePath) {
  const query = devicePath ? `?device=${encodeURIComponent(devicePath)}` : '';
  const res = await fetchApi(`/api/media/videos/check-vaapi${query}`, { cache: 'no-store' });
  return readJsonWithStatus(res);
}

export async function fetchTags(type, libraryId) {
  const libQuery = libraryId ? `&library_id=${libraryId}` : '';
  const res = await fetchApi(`/api/media/tags?type=${type}${libQuery}${librarySectionQuery()}`);
  return readJsonWithStatus(res);
}

export async function fetchGenres(type, libraryId) {
  const libQuery = libraryId ? `&library_id=${libraryId}` : '';
  const res = await fetchApi(`/api/media/genres?type=${type}${libQuery}${librarySectionQuery()}`);
  return readJsonWithStatus(res);
}

export async function fetchBookContextMenuPluginItems(type, context) {
  const res = await fetchApi('/api/media/context-menu/book/plugins', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      type,
      context: context || {}
    })
  });
  return readJsonWithStatus(res);
}

export async function runBookContextMenuPluginAction(type, pluginId, actionId, context) {
  const res = await fetchApi('/api/media/context-menu/book/plugins/action', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      type,
      plugin_id: pluginId,
      action_id: actionId,
      context: context || {}
    })
  });
  return readJsonWithStatus(res);
}

export async function fetchAnnotationContextMenuPluginItems(type, context) {
  const res = await fetchApi('/api/media/context-menu/annotation/plugins', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      type,
      context: context || {}
    })
  });
  return readJsonWithStatus(res);
}

export async function runAnnotationContextMenuPluginAction(type, pluginId, actionId, context) {
  const res = await fetchApi('/api/media/context-menu/annotation/plugins/action', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json'
    },
    body: JSON.stringify({
      type,
      plugin_id: pluginId,
      action_id: actionId,
      context: context || {}
    })
  });
  return readJsonWithStatus(res);
}
