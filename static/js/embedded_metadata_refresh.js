// embedded_metadata_refresh.js – "EPUB 원본 메타데이터 갱신" 대화상자(관리자, 도서 메뉴에서 연다).
// 서버: POST /api/media/books/embedded-metadata-refresh
//   {type, book_ids, scope: 'book'|'series', fields, mode: 'replace'|'merge', action: 'preview'|'apply', approved}
// 미리보기로 바뀔 값을 보여 주고, 확인한 변경만 적용한다. 서버가 준 제목·값·오류 문구는 모두 글자로만 넣는다.
import { activateFocusTrap } from './utils/focus_trap.js';
import { createErrorReference, errorReference, stripErrorReference } from './app_state.js';

const FIELDS = [
  ['genre', '장르'], ['tags', '태그'], ['author', '작가'], ['translator', '번역가'],
  ['publisher', '출판사'], ['summary', '소개'], ['isbn', 'ISBN'],
];
// "누락 항목만 추가"는 목록 값인 장르·태그에만 쓸 수 있다(서버 validate_request와 같다).
const MERGE_FIELDS = new Set(['genre', 'tags']);
// 미리보기·적용 결과 항목에 error_code가 오면 이 문구를 번역해 보여 준다. 없으면 서버 문구를 그대로 쓴다.
const ENTRY_ERRORS = {
  locked: '메타데이터 잠금: 변경하지 않습니다.',
  not_epub: 'EPUB만 지원합니다.',
  unreadable: '등록된 원본 EPUB 파일을 읽을 수 없습니다. 원격 마운트와 경로를 확인해 주세요.',
  parse_failed: 'EPUB 메타데이터 읽기 실패 또는 시간 초과',
  stale: 'DB 또는 원본이 변경됐습니다. 다시 미리보기 해 주세요.',
};

function tr(key, vars = {}, fallback = '') {
  const full = `embedded_refresh.${key}`;
  const value = window.i18n?.t?.(full, vars, fallback);
  if (value && value !== full) return value;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match));
}

function closeLabel() {
  const value = window.i18n?.t?.('common.close', {}, '닫기');
  return value && value !== 'common.close' ? value : '닫기';
}

function node(tag, className = '', text = null) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== null) el.textContent = text;
  return el;
}

function fieldLabel(key) {
  const fallback = FIELDS.find(([name]) => name === key)?.[1] || key;
  return tr(`field_${key}`, {}, fallback);
}

function entryError(row) {
  const code = String(row?.error_code || '');
  if (code && ENTRY_ERRORS[code]) return tr(`error_${code}`, {}, ENTRY_ERRORS[code]);
  return String(row?.error || '');
}

// 고정 문구. 언어를 바꾸면 다시 부른다(i18n.translateDOM은 data-i18n이 없는 이 대화상자를 건드리지 않는다).
function applyStaticTexts(modal, { title, scope }) {
  const set = (selector, key, fallback) => {
    const el = modal.querySelector(selector);
    if (el) el.textContent = tr(key, {}, fallback);
  };
  set('#embedded-refresh-title', 'title', 'EPUB 원본 메타데이터 갱신');
  const target = modal.querySelector('#embedded-refresh-target');
  if (target) {
    target.textContent = !title ? '' : scope === 'series'
      ? tr('target_series', { title }, '대상: "{title}" 시리즈의 EPUB 권')
      : tr('target_book', { title }, '대상: "{title}" (이 권)');
    target.hidden = !title;
  }
  set('#embedded-refresh-intro', 'intro', '원본 EPUB에서 선택한 항목만 다시 읽습니다.');
  set('[data-text="hint-keep"]', 'hint_keep', '표지·독서 기록은 유지하고 잠긴 도서는 건너뜁니다.');
  set('[data-text="hint-missing"]', 'hint_missing', '원본에 없는 값은 지우지 않습니다.');
  set('[data-text="fields-legend"]', 'fields_legend', '갱신할 항목');
  set('[data-text="mode-legend"]', 'mode_legend', '갱신 방식');
  set('[data-text="mode-replace"]', 'mode_replace', '원본 값으로 교체');
  set('[data-text="mode-replace-desc"]', 'mode_replace_desc', '선택한 항목을 EPUB 원본과 동일하게 맞춥니다.');
  set('[data-text="mode-merge"]', 'mode_merge', '누락 항목만 추가');
  set('[data-text="mode-merge-desc"]', 'mode_merge_desc', '기존 장르·태그를 유지하고 원본 값을 추가합니다.');
  set('[data-refresh="preview"]', 'preview', '변경 전후 확인');
  set('[data-refresh="apply"]', 'apply', '확인한 변경 적용');
  modal.querySelectorAll('.embedded-refresh-field').forEach((label) => {
    const text = label.querySelector('span')?.lastChild;
    if (text) text.textContent = fieldLabel(label.querySelector('input').value);
  });
  modal.querySelector('[data-refresh="close"]')?.setAttribute('aria-label', closeLabel());
}

function buildModal() {
  const modal = node('div', 'diagnose-modal');
  modal.id = 'embedded-refresh-modal';
  const check = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m3 8 3 3 7-7"/></svg>';
  const fields = FIELDS.map(([key]) => `<label class="embedded-refresh-field"><input type="checkbox" value="${key}"${key === 'genre' ? ' checked' : ''}><span>${check}<!----></span></label>`).join('');
  modal.innerHTML = `<section class="diagnose-dialog" role="dialog" aria-modal="true" aria-labelledby="embedded-refresh-title" aria-describedby="embedded-refresh-target embedded-refresh-intro" tabindex="-1">
<header class="diagnose-header"><strong id="embedded-refresh-title"></strong><button type="button" class="diagnose-close" data-refresh="close"><span aria-hidden="true">×</span></button></header>
<div class="diagnose-body">
<p class="embedded-refresh-target" id="embedded-refresh-target"></p>
<p class="embedded-refresh-intro" id="embedded-refresh-intro"></p>
<p class="embedded-refresh-hint"><span data-text="hint-keep"></span><br><span data-text="hint-missing"></span></p>
<fieldset class="embedded-refresh-group"><legend data-text="fields-legend"></legend><div class="embedded-refresh-fields">${fields}</div></fieldset>
<fieldset class="embedded-refresh-group"><legend data-text="mode-legend"></legend><div class="embedded-refresh-modes">
<label class="embedded-refresh-mode"><input type="radio" name="embedded-refresh-mode" data-refresh-mode value="replace" checked><span><strong data-text="mode-replace"></strong><small data-text="mode-replace-desc"></small></span></label>
<label class="embedded-refresh-mode"><input type="radio" name="embedded-refresh-mode" data-refresh-mode value="merge"><span><strong data-text="mode-merge"></strong><small data-text="mode-merge-desc"></small></span></label>
</div></fieldset>
<div class="embedded-refresh-results" data-refresh-results role="status" aria-live="polite"></div>
</div>
<footer class="diagnose-footer"><button type="button" class="embedded-refresh-button" data-refresh="preview"></button><button type="button" class="embedded-refresh-button is-primary" data-refresh="apply" disabled></button></footer>
</section>`;
  // 체크 표시 뒤의 빈 주석 자리를 항목 이름 글자로 바꾼다(언어를 바꿀 때 이 글자만 고친다).
  modal.querySelectorAll('.embedded-refresh-field > span').forEach(span => span.lastChild.replaceWith(document.createTextNode('')));
  return modal;
}

/**
 * @param {string} type 'general' | 'adult'
 * @param {number[]} bookIds 대상 권(시리즈면 대표 권 하나)
 * @param {'book'|'series'} scope
 * @param {Function} onUpdated 적용한 뒤 목록·상세를 다시 그리는 함수
 * @param {Object} [options]
 * @param {string} [options.title] 대상 제목("대상" 줄에 글자로 넣는다)
 * @param {HTMLElement|null} [options.returnFocus] 닫은 뒤 포커스를 돌려줄 요소(도서 메뉴를 연 카드)
 * @param {Function} [options.returnFocusFallback] 그 요소가 다시 그려져 사라졌을 때 새 요소를 찾는 함수
 */
export function openEmbeddedMetadataRefresh(type, bookIds, scope = 'book', onUpdated = () => {}, options = {}) {
  const existing = document.getElementById('embedded-refresh-modal');
  if (existing) { existing.querySelector('[data-refresh="preview"]')?.focus(); return; }
  const { title = '', returnFocus = null, returnFocusFallback = null } = options || {};
  const modal = buildModal();
  document.body.appendChild(modal);
  const dialog = modal.querySelector('.diagnose-dialog');
  const previewButton = modal.querySelector('[data-refresh="preview"]');
  const applyButton = modal.querySelector('[data-refresh="apply"]');
  const body = modal.querySelector('[data-refresh-results]');
  applyStaticTexts(modal, { title, scope });

  let preview = null, requestController = null, busy = false, closed = false;
  let render = () => {};   // 결과 영역을 지금 언어로 다시 그린다.
  const show = (draw) => { render = draw; draw(); };
  const showText = text => show(() => body.replaceChildren(node('p', 'embedded-refresh-message', text())));

  const onLanguage = () => { applyStaticTexts(modal, { title, scope }); render(); };
  window.addEventListener('bookoasis_language_changed', onLanguage);

  // Tab은 대화상자 안에서만 돌고, 뒤 화면은 inert가 되며, Escape와 닫기는 열었던 카드로 포커스를 돌려준다.
  const release = activateFocusTrap(modal, {
    container: dialog,
    initialFocus: previewButton,
    returnFocus: returnFocus?.isConnected ? returnFocus : null,
    onEscape: () => close(),
  });

  function close() {
    if (busy || closed) return;
    closed = true;
    requestController?.abort();
    window.removeEventListener('bookoasis_language_changed', onLanguage);
    release();
    modal.remove();
    // 적용 뒤 목록이 다시 그려져 카드가 바뀌었으면 같은 책의 새 카드로 간다.
    const active = document.activeElement;
    if (!active || active === document.body) {
      const fallback = typeof returnFocusFallback === 'function' ? returnFocusFallback() : null;
      fallback?.focus?.();
    }
  }

  // 요청 중에는 입력을 잠근다. 누른 버튼은 disabled로 바꾸면 포커스가 BODY로 빠지므로 aria-disabled로만 막는다.
  function setBusy(value) {
    busy = value;
    dialog.setAttribute('aria-busy', value ? 'true' : 'false');
    modal.querySelectorAll('input').forEach((input) => { input.disabled = value; });
    modal.querySelectorAll('button').forEach((button) => {
      if (value) button.setAttribute('aria-disabled', 'true');
      else button.removeAttribute('aria-disabled');
    });
  }

  const canApply = () => !!preview?.entries?.some(row => !row.error && Object.keys(row.changes || {}).length);

  modal.addEventListener('change', () => {
    preview = null;
    applyButton.disabled = true;
    showText(() => tr('changed_since_preview', {}, '항목이 변경됐습니다. 다시 확인해 주세요.'));
  });

  const titleOf = (id, name) => String(name || '') || tr('book_id', { id }, '도서 ID {id}');

  function renderPreview(entries) {
    show(() => {
      const changed = entries.filter(row => !row.error && Object.keys(row.changes || {}).length).length;
      const items = [node('p', 'embedded-refresh-summary', tr('preview_summary', { total: entries.length, changed }, '{total}권 중 {changed}권이 바뀝니다.'))];
      for (const row of entries) {
        const article = node('article', 'embedded-refresh-result');
        article.append(node('strong', '', titleOf(row.id, row.title)));
        const changes = Object.entries(row.changes || {});
        if (row.error) {
          article.append(node('p', 'embedded-refresh-entry-error', entryError(row)));
        } else if (!changes.length) {
          article.append(node('p', '', tr('no_changes', {}, '변경 없음 (원본에 없는 항목은 유지)')));
        } else {
          for (const [key, value] of changes) {
            const before = String(value?.before || '') || tr('empty_value', {}, '(비어 있음)');
            article.append(node('p', '', `${fieldLabel(key)}: ${before} → ${String(value?.after ?? '')}`));
          }
        }
        items.push(article);
      }
      body.replaceChildren(...items);
    });
  }

  function renderApplied(data, titles) {
    show(() => {
      const lines = [node('p', 'embedded-refresh-summary', tr('apply_done', { count: Number(data.updated) || 0 }, '{count}권을 갱신했습니다.'))];
      for (const row of (Array.isArray(data.results) ? data.results : []).filter(item => item.status === 'skipped')) {
        const reason = entryError(row) || tr('skipped_default', {}, '잠금 또는 동시 변경으로 건너뛰었습니다.');
        lines.push(node('p', 'embedded-refresh-entry-error', tr('skipped_entry', { title: titleOf(row.id, titles.get(row.id)), reason }, '건너뜀 · {title}: {reason}')));
      }
      body.replaceChildren(...lines);
    });
  }

  function renderFailure({ serverText = '', status = 0, reference = '' }) {
    show(() => {
      const text = serverText || (status
        ? tr('failed_status', { status }, '원본 갱신에 실패했습니다 (HTTP {status}).')
        : tr('failed', {}, '원본 갱신에 실패했습니다.'));
      const items = [node('p', 'embedded-refresh-entry-error', text)];
      const line = createErrorReference(reference);
      if (line) items.push(line);
      body.replaceChildren(...items);
    });
  }

  modal.addEventListener('click', async (event) => {
    event.stopPropagation();
    if (event.target === modal) { close(); return; }
    const action = event.target.closest('[data-refresh]')?.dataset.refresh;
    if (!action || busy) return;
    if (action === 'close') { close(); return; }
    const trigger = action === 'apply' ? applyButton : previewButton;
    if (trigger.disabled) return;
    const fields = [...modal.querySelectorAll('input[type="checkbox"]:checked')].map(input => input.value);
    const mode = modal.querySelector('[data-refresh-mode]:checked').value;
    if (!fields.length) { showText(() => tr('select_field', {}, '갱신할 항목을 하나 이상 선택해 주세요.')); return; }
    if (mode === 'merge' && fields.some(field => !MERGE_FIELDS.has(field))) {
      showText(() => tr('merge_fields_only', {}, '"누락 항목만 추가"는 장르와 태그에만 쓸 수 있습니다. 다른 항목의 선택을 풀어 주세요.'));
      return;
    }
    if (action === 'apply' && !preview) return;

    setBusy(true);
    showText(() => (action === 'apply'
      ? tr('loading_apply', {}, '변경을 적용하는 중…')
      : tr('loading_preview', {}, '원본 메타데이터를 읽는 중…')));
    requestController = new AbortController();
    const titles = new Map((preview?.entries || []).map(row => [row.id, String(row.title || '')]));
    let updated = false;
    try {
      const response = await fetch('/api/media/books/embedded-metadata-refresh', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          type, book_ids: bookIds, scope, fields, mode, action,
          approved: action === 'apply' ? preview.entries.filter(row => !row.error) : undefined,
        }),
        signal: requestController.signal,
      });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data?.success) {
        const reference = errorReference(data) || errorReference({ error_id: response.headers.get('X-Request-ID') });
        throw { refreshFailure: true, reference, serverText: stripErrorReference(data?.error, reference), status: response.ok ? 0 : response.status };
      }
      if (action === 'preview') {
        preview = data;
        renderPreview(Array.isArray(data.entries) ? data.entries : []);
      } else {
        preview = null;
        renderApplied(data, titles);
        updated = true;
      }
    } catch (error) {
      preview = null;
      if (!closed && error?.name !== 'AbortError') renderFailure(error?.refreshFailure ? error : {});
    } finally {
      if (!closed) {
        setBusy(false);
        applyButton.disabled = !canApply();
        // 누른 버튼이 다시 잠기면(적용을 마친 적용 버튼) 미리보기 버튼으로 옮긴다. 포커스가 BODY로 빠지지 않게 한다.
        const active = document.activeElement;
        if (!active || active === document.body || dialog.contains(active)) (trigger.disabled ? previewButton : trigger).focus();
      }
    }
    if (updated) {
      try { await onUpdated(); } catch (error) { console.warn('[EmbeddedRefresh] list refresh failed', error); }
    }
  });
}
