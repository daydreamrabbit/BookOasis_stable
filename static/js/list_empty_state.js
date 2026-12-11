// list_empty_state.js – 목록에 보여 줄 작품이 하나도 없을 때, 왜 비었는지에 맞는 안내를 고른다.
// 작품 그리드(book_list.js), 관리자 표(table_view/index.js), 영상 강좌 그리드(video_library.js)가 함께 쓴다.
//
// - 검색 결과 없음: 입력한 검색어를 글자 그대로 보여 주고 '검색 지우기'를 준다.
// - 필터 결과 없음: '필터 모두 해제'를 준다. 검색과 필터가 함께 걸려 있으면 버튼 하나로 둘 다 지운다.
// - 즐겨찾기, 정말 빈 서재(관리자에게는 서재 설정으로 가는 버튼), 볼 수 있는 작품이 없는 일반 사용자.
// - 볼 수 있는 서재가 하나도 없음: 일반 사용자에게는 열람 권한을, 관리자에게는 서재 추가를 안내한다.
// 돌려주는 값은 app_state.js renderState()의 옵션이다. 비어 있음은 오류가 아니라서 role="status"로 알린다.
import { state } from './state.js';

// 검색·필터를 지우는 처리는 book_list.js가 등록한다. 이 파일이 book_list.js를 불러오면
// book_list.js와 서로 불러오는 순환이 생기므로, 시작할 때 넘겨받는다.
let registeredClearer = null;

export function setListConditionClearer(handler) {
  registeredClearer = typeof handler === 'function' ? handler : null;
}

export function clearListConditions(which) {
  registeredClearer?.(which);
}

// 상단 검색어나 고급 검색이 걸려 있는지
export function hasSearchConditions() {
  return !!(state.advancedSearch || String(state.searchQuery || '').trim());
}

// 장르·태그 필터나 읽음 상태 필터가 걸려 있는지. 영상 강좌는 읽음 상태 필터를 쓰지 않는다.
export function hasFilterConditions() {
  return (state.filterGenres || []).length > 0
    || (state.filterTags || []).length > 0
    || (state.currentLibraryType !== 'video' && !!state.readFilter);
}

// 보여 줄 검색어. 입력창의 글자가 지금 걸린 검색어와 같으면 사용자가 친 그대로(대소문자 포함) 쓴다.
export function currentSearchText() {
  const typed = String(document.getElementById('library-search')?.value || '').trim();
  const committed = String(state.searchQuery || '').trim();
  return typed && typed.toLowerCase() === committed.toLowerCase() ? typed : committed;
}

function isAdmin() {
  const user = state.currentUser?.role ? state.currentUser : (window.currentUser || {});
  return String(user.role || '').trim().toLowerCase() === 'admin';
}

// 볼 수 있는 서재 수. 사이드바(category/index.js)가 서재 목록을 받을 때마다 종류(일반·성인·오디오북·영상)별로 알린다.
// 두 파일이 서로 불러오지 않도록 창 이벤트로 받는다. 아직 못 받았거나 일부만 받아 모르는 종류는 값이 없다.
export const LIBRARIES_LOADED_EVENT = 'kiwiki_libraries_loaded';
// 서재가 하나도 없는지가 바뀌었을 때 낸다. 이미 그려 둔 빈 안내를 다시 고르라는 뜻이다
// (작품 목록 book_list.js, 영상 강좌 목록 video_library.js, 홈의 신규 추가 도서 줄 dashboard.js).
export const NO_LIBRARIES_CHANGED_EVENT = 'kiwiki_no_libraries_changed';
const visibleLibraryCounts = new Map();

function libraryTypeKey(type, sectionId) {
  return (type || 'general') + ':' + (sectionId ?? '');
}

export function setVisibleLibraryCount(type, count, sectionId = null) {
  const key = libraryTypeKey(type, sectionId);
  const before = visibleLibraryCounts.get(key) === 0;
  if (Number.isInteger(count) && count >= 0) visibleLibraryCounts.set(key, count);
  else visibleLibraryCounts.delete(key);
  if (before !== (visibleLibraryCounts.get(key) === 0)) {
    window.dispatchEvent(new CustomEvent(NO_LIBRARIES_CHANGED_EVENT, { detail: { type: type || 'general', sectionId } }));
  }
}

window.addEventListener(LIBRARIES_LOADED_EVENT, (event) => {
  setVisibleLibraryCount(event.detail?.type, event.detail?.count, event.detail?.sectionId);
});

// 지금 보는 종류에 볼 수 있는 서재가 하나도 없다고 서버가 알려 줬는지
export function hasNoVisibleLibraries() {
  return visibleLibraryCounts.get(libraryTypeKey(state.currentLibraryType, state.currentLibrarySectionId)) === 0;
}

function openLibrarySettingsAction() {
  return {
    id: 'open-settings',
    labelKey: 'book_list.open_library_settings',
    icon: 'fa-gear',
    onClick: () => window.selectCategory?.('settings', false, { settingsTab: 'libraries' }),
  };
}

/**
 * 볼 수 있는 서재가 하나도 없을 때의 안내(renderState 옵션). 서재가 있거나 아직 모르면 null.
 * '이 서재가 비었다'가 아니라 서재가 없다고 말한다. 일반 사용자는 관리자가 열람 권한을 줘야 하고,
 * 관리자는 서재를 추가해야 한다. 목록과 홈의 '신규 추가 도서' 줄(dashboard.js)이 함께 쓴다.
 */
export function noVisibleLibrariesState({ compact = false } = {}) {
  if (!hasNoVisibleLibraries()) return null;
  if (isAdmin()) {
    return {
      kind: 'empty', compact, icon: 'fa-folder-plus',
      titleKey: 'book_list.no_libraries_title', descKey: 'book_list.no_libraries_desc_admin',
      actions: [openLibrarySettingsAction()],
    };
  }
  return {
    kind: 'empty', compact, icon: 'fa-folder-open',
    titleKey: 'book_list.no_visible_libraries_title', descKey: 'book_list.no_visible_libraries_desc',
  };
}

/**
 * 빈 목록 안내(renderState 옵션)를 고른다.
 * @param {Object} [options]
 * @param {boolean} [options.search] - 검색이 걸려 있는지. 기본은 state에서 읽는다.
 * @param {boolean} [options.filters] - 필터가 걸려 있는지. 기본은 state에서 읽는다.
 * @param {string} [options.query] - 보여 줄 검색어
 * @param {'books'|'courses'} [options.content] - 빈 서재 문구를 고를 때 작품인지 영상 강좌인지
 * @param {Function} [options.onClear] - ({search, filters}) => void. 기본은 book_list.js가 등록한 처리
 * @param {boolean} [options.compact]
 */
export function listEmptyState({
  search = hasSearchConditions(),
  filters = hasFilterConditions(),
  query = currentSearchText(),
  content = 'books',
  onClear = null,
  compact = false,
} = {}) {
  const clear = which => () => (onClear || clearListConditions)(which);
  if (search) {
    return {
      kind: 'empty',
      compact,
      icon: 'fa-magnifying-glass',
      titleKey: 'book_list.no_search_results_title',
      detailText: query,
      detailLabelKey: 'book_list.search_query_label',
      descKey: filters ? 'book_list.no_results_both_desc' : 'book_list.no_search_results_desc',
      actions: [{
        id: filters ? 'clear-all' : 'clear-search',
        labelKey: filters ? 'book_list.clear_search_and_filters' : 'book_list.clear_search',
        icon: 'fa-xmark',
        primary: true,
        onClick: clear({ search: true, filters }),
      }],
    };
  }
  if (filters) {
    return {
      kind: 'empty',
      compact,
      icon: 'fa-filter',
      titleKey: 'book_list.no_filter_results_title',
      descKey: 'book_list.no_filter_results_desc',
      actions: [{
        id: 'clear-filters',
        labelKey: 'book_list.clear_filters',
        icon: 'fa-xmark',
        primary: true,
        onClick: clear({ search: false, filters: true }),
      }],
    };
  }
  if (String(state.currentLibraryId ?? '') === 'favorite') {
    return { kind: 'empty', compact, icon: 'fa-star', titleKey: 'book_list.no_favorites_title', descKey: 'book_list.no_favorites_desc' };
  }
  const noLibraries = noVisibleLibrariesState({ compact });
  if (noLibraries) return noLibraries;
  if (isAdmin()) {
    return {
      kind: 'empty',
      compact,
      titleKey: content === 'courses' ? 'book_list.no_courses_title' : 'book_list.empty_library_title',
      descKey: 'book_list.empty_library_desc_admin',
      actions: [openLibrarySettingsAction()],
    };
  }
  // 일반 사용자에게는 서재가 비었다고 단정하지 않는다. 관람 등급 때문에 안 보이는 작품이 있을 수 있다.
  return { kind: 'empty', compact, titleKey: 'book_list.empty_visible_title', descKey: 'book_list.empty_visible_desc' };
}
