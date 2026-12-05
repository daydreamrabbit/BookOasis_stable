import { state } from '../state.js';
import { vt } from './viewer_i18n.js';
import { readReaderNoteResponse, showReaderNoteFailure } from './reader_note_feedback.js';

let cachedBookId = null;
let bookmarks = [];
let bound = false;
// 목록 조회가 실패한 책과 시각. 쪽을 넘길 때마다(viewer-position-sync) 다시 묻지 않게 잠시 쉰다.
// 서버가 바쁠 때 요청이 쌓이지 않게 하려는 것이다. 단추를 누르거나 책을 새로 열면(force) 바로 다시 묻는다.
const LIST_RETRY_AFTER_FAILURE_MS = 30000;
let failedBookId = null;
let failedAt = 0;
// 저장·삭제가 진행 중인 누름. 끝나기 전에 다시 누르면(두 번 누르기, Enter 반복) 새 요청을 보내지 않고 같은 작업을 기다린다.
// 전에는 첫 저장이 끝나기 전의 두 번째 누름이 목록에서 아직 책갈피를 찾지 못해 같은 쪽 책갈피를 하나 더 만들었다(서버는 중복을 막지 않는다).
let toggleInFlight = null;

function currentPosition() {
  const slider = document.getElementById('viewer-page-slider');
  const format = String(state.currentViewerFormat || '').toLowerCase();
  if (!slider || !state.activeBookId || !format) return null;
  // EPUB/TXT의 하단 숫자는 현재 레이아웃에서 계산된 "전체 표시 페이지"다.
  // 이를 chapter_idx로 저장하면 10페이지를 10번째 spine으로 해석해 전혀 다른
  // 위치로 점프한다. 텍스트 뷰어가 range dataset에 기록한 canonical 위치를 쓴다.
  let chapterIdx = Math.max(0, Number.parseInt(slider.value || '1', 10) - 1);
  if (format === 'epub' || format === 'txt') {
    const canonicalChapter = Number.parseInt(slider.dataset.chapterIdx || '', 10);
    if (Number.isFinite(canonicalChapter)) chapterIdx = Math.max(0, canonicalChapter);
  }
  const max = Math.max(1, Number.parseInt(slider.max || '1', 10));
  const canonicalPercent = Number.parseInt(slider.dataset.chapterPercent || '', 10);
  const percent = (format === 'epub' || format === 'txt') && Number.isFinite(canonicalPercent)
    ? Math.max(0, Math.min(100, canonicalPercent))
    : slider.dataset.seekMode === 'scroll-progress'
      ? Math.max(0, Math.min(100, Number.parseInt(slider.value || '0', 10)))
      : Math.round(((chapterIdx + 1) / max) * 100);
  const visibleLabel = String(document.getElementById('seekbar-start-label')?.textContent || '').trim();
  const globalPage = Number.parseInt(visibleLabel.match(/^\d+/)?.[0] || '', 10);
  return { format, chapterIdx, percent, label: visibleLabel || `${chapterIdx + 1}페이지`, globalPage };
}

async function loadBookmarks(force = false) {
  const bookId = Number(state.activeBookId);
  if (!bookId) return [];
  if (!force && cachedBookId === bookId) return bookmarks;
  if (!force && failedBookId === bookId && Date.now() - failedAt < LIST_RETRY_AFTER_FAILURE_MS) return null;
  let result;
  try {
    const response = await fetch(`/api/v1/books/${bookId}/bookmarks?db_type=${encodeURIComponent(state.currentLibraryType || 'general')}`);
    result = await readReaderNoteResponse(response);
  } catch (error) {
    result = { ok: false, failure: {} };
  }
  // 조회 실패를 빈 목록으로 보면, 책갈피가 있는 쪽에서 '삭제'를 눌러도 같은 책갈피가 하나 더 생긴다.
  if (!result.ok || !Array.isArray(result.data?.bookmarks)) {
    failedBookId = bookId;
    failedAt = Date.now();
    throw Object.assign(new Error('bookmark list request failed'), { failure: result.failure || {} });
  }
  failedBookId = null;
  bookmarks = result.data.bookmarks;
  cachedBookId = bookId;
  return bookmarks;
}

function matchingBookmark(position) {
  return bookmarks.find((item) => String(item.format).toLowerCase() === position.format
    && (Number(item.chapter_idx) === position.chapterIdx
      || (Number.isFinite(position.globalPage)
        && String(item.label || '').trim() === `${position.globalPage}페이지`)));
}

export async function syncCurrentBookmarkButton({ force = false } = {}) {
  const button = document.getElementById('btn-add-bookmark');
  const position = currentPosition();
  if (!button || !position) return;
  try {
    // null: 조회가 막 실패해 쉬는 중이다. 단추는 마지막으로 확인한 상태로 둔다.
    if (await loadBookmarks(force) === null) return;
    const active = Boolean(matchingBookmark(position));
    button.classList.toggle('is-active', active);
    button.setAttribute('aria-pressed', String(active));
    button.title = active
      ? vt('viewer.chrome.bookmark_remove', '현재 페이지 책갈피 삭제')
      : vt('viewer.chrome.bookmark_add', '현재 페이지 책갈피 추가');
    const icon = button.querySelector('i');
    if (icon) icon.className = active ? 'fa-solid fa-bookmark' : 'fa-regular fa-bookmark';
  } catch (error) {
    console.warn('[Viewer-Bookmark] 상태 확인 실패:', error);
  }
}

function showToggleFailure(failure, removing) {
  if (removing) showReaderNoteFailure(failure, 'viewer.chrome.bookmark_remove_failed', '책갈피를 삭제하지 못했습니다.');
  else showReaderNoteFailure(failure, 'viewer.chrome.bookmark_save_failed', '책갈피를 저장하지 못했습니다.');
}

// 진행 중에는 단추에 aria-busy="true"를 둔다. disabled로 막지 않아 키보드 초점이 단추에 남는다.
export function toggleCurrentPageBookmark() {
  if (toggleInFlight) return toggleInFlight;
  const button = document.getElementById('btn-add-bookmark');
  button?.setAttribute('aria-busy', 'true');
  toggleInFlight = toggleOnce().finally(() => {
    toggleInFlight = null;
    button?.removeAttribute('aria-busy');
  });
  return toggleInFlight;
}

async function toggleOnce() {
  const position = currentPosition();
  if (!position) return;
  // 목록을 받기 전에는 단추가 마지막으로 보여 준 상태로 무엇을 하려던 것인지 정한다.
  let removing = document.getElementById('btn-add-bookmark')?.getAttribute('aria-pressed') === 'true';
  let result;
  try {
    await loadBookmarks(true);
    const current = matchingBookmark(position);
    removing = Boolean(current);
    const dbType = encodeURIComponent(state.currentLibraryType || 'general');
    let response;
    if (current) {
      response = await fetch(`/api/v1/bookmarks/${current.id}?db_type=${dbType}`, { method: 'DELETE' });
    } else {
      response = await fetch(`/api/v1/books/${state.activeBookId}/bookmarks?db_type=${dbType}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          format: position.format,
          chapter_idx: position.chapterIdx,
          percent: position.percent,
          label: position.label,
        }),
      });
    }
    result = await readReaderNoteResponse(response);
  } catch (error) {
    // 목록 조회 실패는 서버 안내를 싣고 온다. 연결이 끊긴 경우는 번역된 안내만 보인다.
    showToggleFailure(error?.failure || {}, removing);
    return;
  }
  if (!result.ok) {
    showToggleFailure(result.failure, removing);
    return;
  }
  await syncCurrentBookmarkButton({ force: true });
  window.showToast?.(removing
    ? vt('viewer.chrome.bookmark_removed', '책갈피를 삭제했습니다.')
    : vt('viewer.chrome.bookmark_saved', '책갈피를 저장했습니다.'), 'success');
  document.dispatchEvent(new CustomEvent('viewer-bookmarks-changed'));
}

export function initViewerBookmarkController() {
  if (bound) return;
  bound = true;
  document.addEventListener('viewer-position-sync', () => syncCurrentBookmarkButton());
  document.addEventListener('viewer-book-opened', () => {
    cachedBookId = null;
    bookmarks = [];
    failedBookId = null;
    syncCurrentBookmarkButton({ force: true });
  });
}
