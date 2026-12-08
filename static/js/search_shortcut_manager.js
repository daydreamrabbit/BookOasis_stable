/* search_shortcut_manager.js – 검색 창 포커싱, 단축키(Alt+`) 및 미디어 타입 핫키 전담 모듈 */
import { filterBooks } from './book_list.js';
import { switchLibraryType } from './library_type_toggle.js';
import { closeLibrarySearchPreview } from './library_search_preview.js';
import { state } from './state.js';

import { isEditingKeyEvent, keyEventOrigin } from './utils/key_target.js';

const defaultSearchShortcut = { ctrlKey: false, altKey: true, shiftKey: false, metaKey: false, key: '`', code: 'Backquote', display: 'Alt + `' };

export function focusLibrarySearchInput() {
  const searchInput = document.getElementById('library-search');
  if (!searchInput) return;
  searchInput.focus();
  searchInput.select();
}

function readSearchShortcut() {
  try {
    const saved = JSON.parse(localStorage.getItem('settings_search_shortcut'));
    if ((typeof saved?.key === 'string' && saved.key) || (typeof saved?.code === 'string' && saved.code)) return saved;
  } catch { /* Use the default for unreadable or older malformed data. */ }
  return defaultSearchShortcut;
}

// 입력칸에서 쓴 글자는 단축키가 아니다. 플러그인 위젯처럼 Shadow DOM 안에 있는 칸도
// 실제로 키를 받은 요소로 판단한다(utils/key_target.js).
function ignoreLibraryShortcut(event) {
  return event.defaultPrevented || isEditingKeyEvent(event) ||
    document.getElementById('media-viewer-modal')?.style.display === 'flex' ||
    document.getElementById('audio-player-modal')?.style.display === 'block';
}

// 서버는 한국어 접두어(작가:, 그림작가:)와 영어 접두어(author:, cover_artist:)를 모두 받는다
// (repositories/series_search_query.py). 번역이 없을 때도 화면 언어에 맞는 접두어를 안내한다.
const SEARCH_HINT_FALLBACKS = {
  ko: {
    'header.search_placeholder': '제목·시리즈·별칭 / 작가:작가명 / 그림작가:작가명 (단축키: {shortcut})',
    'header.search_placeholder_plain': '제목·시리즈·별칭 / 작가:작가명 / 그림작가:작가명',
    'header.search_placeholder_short': '제목 / 작가:작가명 / 그림작가:작가명',
    'header.search_placeholder_prefixes': '작가: / 그림작가:',
    'header.search_placeholder_min': '작가: 그림작가:',
    'header.search_placeholder_tiny': '검색',
    'header.search_shortcut_title': '검색 단축키: {shortcut}',
  },
  en: {
    'header.search_placeholder': 'Title, series, alias / author:name / cover_artist:name (Shortcut: {shortcut})',
    'header.search_placeholder_plain': 'Title, series, alias / author:name / cover_artist:name',
    'header.search_placeholder_short': 'Title / author:name / cover_artist:name',
    'header.search_placeholder_prefixes': 'author: / cover_artist:',
    'header.search_placeholder_min': 'author: cover_artist:',
    'header.search_placeholder_tiny': 'Search',
    'header.search_shortcut_title': 'Search shortcut: {shortcut}',
  },
};
// 긴 것부터. 입력칸에 다 들어가는 첫 문구를 보여 준다. 하나도 안 들어가면 마지막('검색')을 보여 준다.
// 마지막 문구는 검색칸을 한 줄로 내려도 접두어 안내가 안 들어가는 아주 좁은 화면(200% 확대한 320px 휴대폰)용이다.
// 접두어 안내는 입력칸 이름(aria-label)에 그대로 있고, 같은 검색은 상세검색의 작가·그림작가 칸으로도 할 수 있다.
const SEARCH_HINT_ORDER = ['header.search_placeholder', 'header.search_placeholder_plain', 'header.search_placeholder_short',
  'header.search_placeholder_prefixes', 'header.search_placeholder_min', 'header.search_placeholder_tiny'];
const PREFIX_HINT_INDEX = SEARCH_HINT_ORDER.indexOf('header.search_placeholder_prefixes');
const SHORTEST_PREFIX_HINT_INDEX = SEARCH_HINT_ORDER.indexOf('header.search_placeholder_min');
let searchHints = null;
let searchHintObserver = null;
let measureContext = null;

function searchHintText(key, shortcut) {
  const lang = String(window.i18n?.currentLang || document.documentElement.lang || 'ko');
  const fallback = (lang.startsWith('ko') ? SEARCH_HINT_FALLBACKS.ko : SEARCH_HINT_FALLBACKS.en)[key].replace('{shortcut}', shortcut);
  const value = window.i18n?.t?.(key, { shortcut }, fallback);
  return value && value !== key ? value : fallback;
}

// aria-keyshortcuts 형식(Alt+`, Control+Shift+K). 글자 키는 대문자, 공백은 Space, +는 Plus로 쓴다.
function ariaKeyShortcut(shortcut) {
  let key = typeof shortcut.key === 'string' && shortcut.key ? shortcut.key : String(shortcut.code || '');
  if (!key) return '';
  if (key === ' ') key = 'Space';
  else if (key === '+') key = 'Plus';
  else if (key.length === 1) key = key.toUpperCase();
  const parts = [];
  if (shortcut.ctrlKey) parts.push('Control');
  if (shortcut.altKey) parts.push('Alt');
  if (shortcut.shiftKey) parts.push('Shift');
  if (shortcut.metaKey) parts.push('Meta');
  return [...parts, key].join('+');
}

function placeholderFont(input) {
  const base = getComputedStyle(input);
  let size = base.fontSize;
  try {
    size = getComputedStyle(input, '::placeholder').fontSize || size;
  } catch { /* 가상 요소 스타일을 못 읽는 브라우저는 입력칸 글꼴을 쓴다. */ }
  return `${base.fontStyle} ${base.fontWeight} ${size} ${base.fontFamily}`;
}

// 안내 문구가 들어갈 자리: 테두리와 좌우 여백(오른쪽은 상세검색·검색 버튼 자리)을 뺀 폭.
function searchTextWidth(input) {
  const cs = getComputedStyle(input);
  return input.getBoundingClientRect().width
    - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth)
    - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
}

// 입력칸 폭에 맞는 안내 문구를 고른다. 좁은 창(768px 등)에서는 단축키 안내를 빼고, 더 좁으면 짧은 문구로,
// 그래도 '작가:/그림작가:'가 안 들어가면 상세검색 버튼의 글자를 숨겨(아이콘만) 자리를 만든다.
// 휴대폰 폭(640px 이하)에서 가장 짧은 접두어 안내도 안 들어가면 헤더에 library-header--search-row를 붙여
// 검색칸을 메뉴·계정 줄 아래 한 줄 전체로 내린다(mobile.css).
export function fitSearchHint() {
  const input = document.getElementById('library-search');
  if (!input || !searchHints) return;
  const box = input.closest('.library-search-box');
  const header = input.closest('.library-header');
  // 화면에 없는 입력칸(다른 화면)은 잴 수 없다. 보이게 되면 ResizeObserver가 다시 부른다.
  measureContext ||= document.createElement('canvas').getContext?.('2d') || null;
  if (!input.getClientRects().length || !measureContext) {
    header?.classList.remove('library-header--search-row');
    input.setAttribute('placeholder', searchHints[0]);
    return;
  }
  // 입력칸은 여백도 0.3초 동안 바뀌므로(transition: all), 재는 동안에는 전환 없이 바로 적용한다.
  const transition = input.style.transition;
  input.style.transition = 'none';
  try {
    box?.classList.remove('search-compact');
    header?.classList.remove('library-header--search-row');
    const font = placeholderFont(input);
    const fitsIn = width => (text) => {
      measureContext.font = font;
      return measureContext.measureText(text).width <= width + 0.5;
    };
    let fits = fitsIn(searchTextWidth(input));
    if (box && !fits(searchHints[PREFIX_HINT_INDEX]) && window.matchMedia?.('(min-width: 641px)').matches) {
      box.classList.add('search-compact');
      fits = fitsIn(searchTextWidth(input));
    }
    if (header && !fits(searchHints[SHORTEST_PREFIX_HINT_INDEX]) && window.matchMedia?.('(max-width: 640px)').matches) {
      header.classList.add('library-header--search-row');
      fits = fitsIn(searchTextWidth(input));
    }
    const chosen = searchHints.find(fits) || searchHints[searchHints.length - 1];
    input.setAttribute('placeholder', chosen);
  } finally {
    void getComputedStyle(input).paddingRight; // 새 여백을 확정한 뒤에 전환을 되돌린다.
    input.style.transition = transition;
  }
}

function watchSearchHintFit(input) {
  if (searchHintObserver || typeof ResizeObserver === 'undefined') return;
  // 테두리 상자를 본다: 문구를 고르며 여백을 바꿔도 다시 불리지 않는다.
  searchHintObserver = new ResizeObserver(() => fitSearchHint());
  searchHintObserver.observe(input, { box: 'border-box' });
  // 상세검색 버튼에 조건 개수가 붙거나 글자가 바뀌면 오른쪽 여백이 달라진다.
  const advanced = document.getElementById('btn-advanced-search');
  if (advanced && typeof MutationObserver === 'function') {
    new MutationObserver(() => fitSearchHint()).observe(advanced, { attributes: true, attributeFilter: ['class'], childList: true });
  }
  document.fonts?.ready?.then(() => fitSearchHint());
}

export function applySearchShortcutSetting() {
  const shortcut = readSearchShortcut();
  const searchInput = document.getElementById('library-search');
  if (searchInput) {
    const displayShortcut = shortcut.display || shortcut.key || shortcut.code;
    searchHints = SEARCH_HINT_ORDER.map(key => searchHintText(key, displayShortcut));
    // 이름은 폭에 따라 바뀌지 않는 전체 안내, 단축키는 aria-keyshortcuts와 title로 알린다.
    searchInput.setAttribute('aria-label', searchHintText('header.search_placeholder_plain', displayShortcut));
    searchInput.setAttribute('title', searchHintText('header.search_shortcut_title', displayShortcut));
    const keys = ariaKeyShortcut(shortcut);
    if (keys) searchInput.setAttribute('aria-keyshortcuts', keys);
    else searchInput.removeAttribute('aria-keyshortcuts');
    fitSearchHint();
    watchSearchHintFit(searchInput);
  }
}

export function initLibrarySearchShortcut() {
  if (window.__librarySearchShortcutBound) return;

  applySearchShortcutSetting();

  window.addEventListener('kiwiki_language_changed', () => {
    applySearchShortcutSetting();
  });

  document.addEventListener('keydown', (e) => {
    if (ignoreLibraryShortcut(e)) return;
    // A saved Tab search shortcut must leave native focus navigation available
    // in the key editor itself, including while cancelling a recording.
    if (e.key === 'Tab' && !e.altKey && !e.ctrlKey && !e.metaKey
      && document.getElementById('settings-tab-keys')?.getClientRects().length) return;
    const cfg = readSearchShortcut();
    const matchCtrl = !!cfg.ctrlKey === !!e.ctrlKey;
    const matchAlt = !!cfg.altKey === !!e.altKey;
    const matchShift = !!cfg.shiftKey === !!e.shiftKey;
    const matchMeta = !!cfg.metaKey === !!e.metaKey;

    let matchKey = false;
    if (cfg.code && e.code) {
      matchKey = cfg.code === e.code;
    } else if (typeof cfg.key === 'string' && e.key) {
      matchKey = cfg.key.toLowerCase() === e.key.toLowerCase();
    }

    if (matchCtrl && matchAlt && matchShift && matchMeta && matchKey) {
      if (!document.getElementById('library-search')?.getClientRects().length) return;
      if ([' ', 'Enter'].includes(e.key) && keyEventOrigin(e)?.closest?.('button, a[href], summary, [role="button"]')) return;
      e.preventDefault();
      focusLibrarySearchInput();
    }
  });

  window.__librarySearchShortcutBound = true;
}

export function handleLibrarySearchAction() {
  const searchInput = document.getElementById('library-search');
  if (!searchInput) return;

  const rawQuery = String(searchInput.value || '').trim();
  const shouldClearCommittedQuery = !!state.searchQuery
    && (!rawQuery || rawQuery.toLowerCase() === String(state.searchQuery).toLowerCase());
  if (shouldClearCommittedQuery) {
    searchInput.value = '';
    closeLibrarySearchPreview();
    if (typeof window.filterBooks === 'function') window.filterBooks();
    else filterBooks();
    focusLibrarySearchInput();
    return;
  }

  if (rawQuery) {
    closeLibrarySearchPreview();
    if (typeof window.filterBooks === 'function') window.filterBooks();
    else filterBooks();
  } else if (document.activeElement !== searchInput) {
    focusLibrarySearchInput();
  }
}

// 상세에 저장하지 않은 편집이 있으면 상세를 떠나기 전에 묻는다(tab_media_library.js가 연결한다). 떠나도 되면 true.
const mayLeaveDetail = () => window.mayLeaveVisibleDetail?.() !== false;

export function handleLibrarySearchKeydown(event) {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'Enter') {
    event.preventDefault();
    // 검색 결과로 가면 상세를 떠난다.
    if (!mayLeaveDetail()) return;
    closeLibrarySearchPreview();
    if (typeof window.filterBooks === 'function') window.filterBooks();
    else filterBooks();
  } else if (event.key === 'Escape') {
    const searchInput = document.getElementById('library-search');
    if (searchInput) {
      searchInput.value = '';
      closeLibrarySearchPreview();
      if (typeof window.filterBooks === 'function') window.filterBooks();
      else filterBooks();
      searchInput.blur();
    }
  }
}

export function initLibraryTypeHotkeys() {
  if (window.__libraryTypeHotkeysBound) return;

  document.addEventListener('keydown', async (e) => {
    if (ignoreLibraryShortcut(e)) return;
    if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;

    const key = e.key;
    if (!['1', '2', '3', '4'].includes(key)) return;

    e.preventDefault();
    // 서재 종류를 바꾸면 상세를 떠난다.
    if (!mayLeaveDetail()) return;
    const switchFn = window.switchLibraryType || switchLibraryType;
    if (key === '1') {
      await switchFn('general');
    } else if (key === '2') {
      await switchFn('adult');
    } else if (key === '3') {
      await switchFn('audiobook');
    } else if (key === '4') {
      await switchFn('video');
    }
  });

  window.__libraryTypeHotkeysBound = true;
}

window.focusLibrarySearchInput = focusLibrarySearchInput;
window.applySearchShortcutSetting = applySearchShortcutSetting;
window.handleLibrarySearchAction = handleLibrarySearchAction;
window.handleLibrarySearchKeydown = handleLibrarySearchKeydown;
