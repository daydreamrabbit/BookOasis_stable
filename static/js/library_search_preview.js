// 전역 검색 미리보기: 입력 중인 초안은 현재 목록에 적용하지 않고 작은 결과 패널로만 보여준다.
import { state } from './state.js';
import * as api from './api.js';
import { getBookCoverSrc, handleCoverError } from './cover_fallback.js';
import { createErrorReference, errorReference } from './app_state.js';

let previewTimer = null;
let previewController = null;
let previewSerial = 0;
let previewKey = null;

function panel() {
  return document.getElementById('library-search-preview');
}

function escapeText(value) {
  return String(value ?? '').replace(/[&<>'"]/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'
  })[char]);
}

// 미리보기 문구는 search 번역 키로 둔다. 화면 언어로 바뀐 글도 innerHTML에 넣기 전에 이스케이프한다.
function translate(key, variables = {}) {
  return window.i18n?.t?.(key, variables) ?? key;
}

function syncPreviewLabel(target) {
  target?.setAttribute('aria-label', translate('search.preview_label'));
}

export function closeLibrarySearchPreview() {
  previewSerial += 1;
  previewKey = null;
  if (previewTimer) clearTimeout(previewTimer);
  previewTimer = null;
  previewController?.abort();
  previewController = null;
  const target = panel();
  if (target) {
    target.hidden = true;
    target.innerHTML = '';
  }
}

function renderPreview(query, rows) {
  const target = panel();
  if (!target) return;
  syncPreviewLabel(target);
  const heading = `<div class="library-search-preview-head">
    <i class="fa-solid fa-magnifying-glass" aria-hidden="true"></i><strong>${escapeText(query)}</strong>
  </div>`;
  if (!rows.length) {
    target.innerHTML = `${heading}<div class="library-search-preview-empty">${escapeText(translate('search.preview_empty'))}</div>`;
    target.hidden = false;
    return;
  }

  const items = rows.map(item => {
    const seriesName = item.series_name || item.title || '';
    const displayTitle = item.series_alias || item.title_alias || seriesName;
    const bookId = item.representative_book_id || item.id || '';
    const count = Number(item.book_count);
    const countText = count > 1 ? translate('search.preview_volume_count', { count }) : '';
    const metadata = [item.author, countText].filter(Boolean).join(' · ');
    const cover = getBookCoverSrc({
      coverImage: item.cover_image,
      title: displayTitle,
      format: item.file_format,
      seed: bookId,
    });
    return `
      <button type="button" class="library-search-preview-item" data-search-preview-result
          data-series-name="${escapeText(seriesName)}" data-display-title="${escapeText(displayTitle)}"
          data-library-id="${escapeText(item.library_id)}" data-book-id="${escapeText(bookId)}">
        <img class="library-search-preview-cover" src="${escapeText(cover)}" alt="" loading="lazy"
            data-format="${escapeText(item.file_format)}">
        <span class="library-search-preview-text">
          <span class="library-search-preview-title">${escapeText(displayTitle)}</span>
          <span class="library-search-preview-author">${escapeText(metadata)}</span>
        </span>
        <i class="fa-solid fa-chevron-right" aria-hidden="true"></i>
      </button>`;
  }).join('');

  target.innerHTML = `${heading}${items}<button type="button" class="library-search-preview-more" data-search-preview-more>${escapeText(translate('search.preview_more', { query }))}</button>`;
  for (const image of target.querySelectorAll('.library-search-preview-cover')) {
    const title = image.closest('[data-search-preview-result]').dataset.displayTitle;
    const showCoverFallback = () => handleCoverError(image, title, image.dataset.format);
    image.addEventListener('error', showCoverFallback, { once: true });
    if (image.complete && image.naturalWidth === 0) showCoverFallback();
  }
  target.hidden = false;
}

function renderPreviewFailure(target, failure) {
  previewKey = null;
  if (!target) return;
  syncPreviewLabel(target);
  const message = document.createElement('div');
  message.className = 'library-search-preview-empty';
  message.setAttribute('role', 'alert');
  message.textContent = translate('search.preview_failed');
  const reference = createErrorReference(errorReference(failure));
  if (reference) message.append(reference);
  target.replaceChildren(message);
  target.hidden = false;
}

async function loadPreview(query, serial) {
  previewController?.abort();
  const controller = new AbortController();
  previewController = controller;
  const target = panel();
  if (target && (target.hidden || !target.innerHTML)) {
    syncPreviewLabel(target);
    target.innerHTML = `<div class="library-search-preview-status"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${escapeText(translate('search.preview_loading'))}</div>`;
    target.hidden = false;
  }

  try {
    const data = await api.fetchBooksList({
      type: state.currentLibraryType,
      libraryId: 'all',
      page: 1,
      limit: 8,
      append: false,
      search: query,
      sort: 'asc',
      genres: [],
      tags: [],
      groupBy: 'default',
      signal: controller.signal,
    });
    if (serial !== previewSerial || controller.signal.aborted) return;
    if (data.success) renderPreview(query, data.series || []);
    else renderPreviewFailure(target, data);
  } catch (error) {
    if (error.name === 'AbortError' || serial !== previewSerial) return;
    renderPreviewFailure(target, error);
  }
}

export function handleLibrarySearchDraft(value) {
  const query = String(value || '').trim();
  const action = document.getElementById('btn-library-search-action');
  if (action) {
    const isCommitted = !!state.searchQuery && (!query || query.toLowerCase() === String(state.searchQuery).toLowerCase());
    // book_list.js의 updateSearchActionButtonUI와 같은 이름을 써서, 어느 쪽이 그려도 버튼 이름이 같다.
    const actionKey = isCommitted ? 'common.reset' : 'common.search';
    const actionLabel = escapeText(translate(actionKey));
    action.innerHTML = isCommitted
      ? `<i class="fa-solid fa-xmark" aria-hidden="true"></i><span class="sr-only" data-i18n="${actionKey}">${actionLabel}</span>`
      : `<i class="fa-solid fa-magnifying-glass" aria-hidden="true"></i><span class="sr-only" data-i18n="${actionKey}">${actionLabel}</span>`;
    action.title = translate(actionKey);
    action.dataset.i18nTitle = actionKey;
  }
  const key = JSON.stringify([state.currentLibraryType, query]);
  if (query && key === previewKey) return;
  previewKey = key;
  previewSerial += 1;
  const serial = previewSerial;
  if (previewTimer) clearTimeout(previewTimer);
  previewController?.abort();
  if (!query) {
    closeLibrarySearchPreview();
    return;
  }
  previewTimer = setTimeout(() => loadPreview(query, serial), 240);
}

export function initLibrarySearchPreview(onCommit) {
  if (window.__librarySearchPreviewBound) return;
  document.addEventListener('click', event => {
    const result = event.target.closest?.('[data-search-preview-result]');
    if (result) {
      event.preventDefault();
      closeLibrarySearchPreview();
      const input = document.getElementById('library-search');
      if (input) input.value = result.dataset.displayTitle || result.dataset.seriesName || '';
      if (typeof window.openBookDetail === 'function') {
        window.openBookDetail(
          null,
          result.dataset.seriesName || '',
          result.dataset.libraryId || 'all',
          result.dataset.bookId || null,
          result.dataset.displayTitle || ''
        );
      }
      return;
    }

    if (event.target.closest?.('[data-search-preview-more]')) {
      event.preventDefault();
      closeLibrarySearchPreview();
      onCommit?.();
      return;
    }

    const target = panel();
    if (target && !target.hidden && !event.target.closest?.('.library-search-center')) {
      closeLibrarySearchPreview();
    }
  }, true);
  document.addEventListener('keydown', event => {
    const target = panel();
    if (!target || target.hidden || event.isComposing) return;
    const input = document.getElementById('library-search');
    const controls = Array.from(target.querySelectorAll('button'));
    if (event.target !== input && !controls.includes(event.target)) return;
    if (event.key === 'Escape' && event.target !== input) {
      event.preventDefault();
      closeLibrarySearchPreview();
      input?.focus();
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const offset = event.key === 'ArrowDown' ? 1 : -1;
    const index = event.target === input && offset === -1 ? controls.length : controls.indexOf(event.target);
    const next = controls[index + offset] || input;
    if (!next || next === event.target) return;
    event.preventDefault();
    next.focus();
    if (next !== input) next.scrollIntoView({ block: 'nearest' });
  });
  window.__librarySearchPreviewBound = true;
}
