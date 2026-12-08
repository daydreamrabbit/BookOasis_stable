// rating_control.js – 상세 화면 두 곳(내장 상세 화면, 기본 상세 화면)이 함께 쓰는 0.5점 단위 별점 조작
//
// 별 다섯 개를 하나의 조작(role="slider")으로 만든다.
//   - 누르거나 끌어서 고른다. 별 하나의 왼쪽 절반은 x.5점, 오른쪽 절반은 x점이다. 손을 뗄 때 한 번 저장한다.
//   - 키보드: 왼쪽·오른쪽(위·아래) 화살표는 0.5점씩, Home은 0점(평점 취소), End는 5점, PageUp/PageDown은 1점씩.
//     Enter·Space는 바로 저장하고, 화살표만 누른 경우에는 잠시 뒤 한 번 저장한다(화면 낭독기의 위아래 쓸기도 같다).
//     Escape는 저장하기 전의 미리보기를 되돌린다.
//   - 저장 중에도 disabled를 쓰지 않는다. 초점은 저장 전후 내내 이 조작에 남는다.
//   - 실패하면 이전 값으로 되돌리고, 서버가 보낸 번역된 문구와 문의 번호를 조작 바로 아래에 한 번만 보여 준다.
//     다시 시도 버튼이 같은 값을 다시 보낸다. 안내는 저절로 사라지지 않는다.
//   - 별점을 매길 곳이 없으면(조회 404) 별을 정적인 그림으로만 둔다. 조작도, 서버의 원문 오류도 보이지 않는다.
//     관리자가 별점 기능을 끄면(ratings_disabled) 조회도 404다. 열어 둔 화면에서 저장하면 꺼졌다고 알린다.
//   - 평점 취소 버튼 자리는 늘 비워 두어, 저장 뒤에도 별의 위치가 바뀌지 않는다.
//   - 조작이 열리면 별은 내 평점만 칠한다. 작품 정보(메타데이터)의 점수는 별 아래 요약 줄에 '작품 정보 점수'로 남는다.
// 저장하는 값은 0.5~5(0.5 단위), 0은 평점 취소다(POST /api/media/rating-widget/submit).
//
// 서버 응답 본문은 api.js의 fetchRatingWidget/submitRating 결과다. http_status와 error_id(또는 X-Request-ID)를 담는다.
// 화면에 넣는 서버 문구는 모두 textContent로 넣는다.

import { errorReference, stripErrorReference, createErrorReference } from '../app_state.js';

const MAX_RATING = 5;
const STEP = 0.5;
// 화살표만으로 값을 바꿀 때 마지막 입력 뒤 이만큼 기다렸다가 한 번 저장한다.
export const KEY_COMMIT_DELAY_MS = 900;
const SVG_NS = 'http://www.w3.org/2000/svg';
const STAR_PATH = 'M12 2 15 8.5 22 9.3 17 14.2 18.3 21 12 17.6 5.7 21 7 14.2 2 9.3 9 8.5Z';
// 서버가 아직 보내지 않는 오류 코드도 미리 받아 둔다. 지금은 HTTP 상태로 판단한다.
const UNAVAILABLE_CODES = new Set(['rating_provider_unavailable', 'rating_widget_unavailable', 'ratings_disabled']);

// 언어팩에 키가 없을 때 쓰는 한국어 문구. 언어팩(static/i18n/*.json)의 detail.* 키와 같다.
const FALLBACK = {
  'detail.rating_control': '내 평점',
  'detail.rating_value': '{value}점 / 5점',
  'detail.rating_none': '평점 없음',
  'detail.rating_cancel': '평점 취소',
  'detail.rating_summary': '{count}명 · 평균 {average}',
  'detail.rating_reference': '작품 정보 점수 {score} / 5',
  'detail.rating_saved': '별점을 저장했습니다.',
  'detail.rating_removed': '평점을 취소했습니다.',
  'detail.rating_save_failed': '별점을 저장하지 못했습니다. 다시 시도해 주세요.',
  'detail.rating_load_failed': '내 별점을 불러오지 못했습니다.',
  'detail.rating_unreadable': '별점 서버 응답을 확인할 수 없습니다. 현재 별점을 확인한 뒤 다시 시도해 주세요.',
  'detail.rating_unavailable': '이 서재에서는 별점을 남길 수 없습니다.',
  'detail.rating_disabled': '관리자가 별점 기능을 꺼 두었습니다.',
  'common.retry': '다시 시도',
};

let controlSerial = 0;
// 언어를 바꾸면 화면에 붙어 있는 조작의 이름표만 다시 번역한다. 상세 화면을 다시 그리면 떨어진 조작은 여기서 빠진다.
const mountedControls = new Set();

function refreshMountedControls() {
  mountedControls.forEach((refresh) => {
    if (!refresh()) mountedControls.delete(refresh);
  });
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('kiwiki_language_changed', refreshMountedControls);
}

function interpolate(text, vars = {}) {
  return Object.entries(vars).reduce((result, [name, value]) => result.split(`{${name}}`).join(String(value)), String(text ?? ''));
}

export function translateRating(key, vars = {}) {
  const i18n = typeof window !== 'undefined' ? window.i18n : null;
  if (i18n && typeof i18n.t === 'function') {
    const value = i18n.t(key, vars, '');
    if (value && value !== key) return value;
  }
  return interpolate(FALLBACK[key] ?? key, vars);
}

export function normalizeRating(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.max(0, Math.min(MAX_RATING, Math.round(number * 2) / 2));
}

// 조작 왼쪽 끝에서 offset만큼 떨어진 곳을 눌렀을 때의 값(0.5~5). 별 하나의 칸 폭은 width / 5다.
export function ratingFromOffset(offset, width) {
  if (!(width > 0)) return STEP;
  const steps = Math.ceil((Number(offset) / width) * (MAX_RATING / STEP));
  return Math.max(STEP, Math.min(MAX_RATING, steps * STEP));
}

function formatScore(value) {
  return String(normalizeRating(value));
}

export function ratingValueText(value) {
  const rating = normalizeRating(value);
  return rating > 0 ? translateRating('detail.rating_value', { value: formatScore(rating) }) : translateRating('detail.rating_none');
}

// 응답 본문(또는 던진 오류)을 화면이 다룰 경우로 나눈다.
//   ok: 저장·조회 성공 / unavailable: 별점을 매길 곳이 없음(404) / denied: 그 밖의 4xx(권한·도서 범위)
//   failed: 5xx, 읽을 수 없는 응답, 연결 실패 — 다시 시도할 수 있다.
export function classifyRatingResponse(body) {
  if (body && typeof body === 'object' && body.success) return 'ok';
  const status = Number(body?.http_status) || 0;
  if (UNAVAILABLE_CODES.has(String(body?.error_code || '')) || status === 404) return 'unavailable';
  if (status >= 400 && status < 500) return 'denied';
  return 'failed';
}

function createStar() {
  const star = document.createElement('span');
  const outline = document.createElementNS(SVG_NS, 'svg');
  const fill = document.createElementNS(SVG_NS, 'svg');
  [outline, fill].forEach((svg, index) => {
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    svg.setAttribute('data-layer', index ? 'fill' : 'outline');
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', STAR_PATH);
    svg.append(path);
    star.append(svg);
  });
  return star;
}

/**
 * host 안에 별점 조작을 만든다. 처음에는 initial 값을 정적인 별로 보이고, load가 성공하면 조작을 연다.
 *
 * @param {HTMLElement} host - 별점이 들어갈 자리. 안의 내용은 이 함수가 바꾼다.
 * @param {object} options
 * @param {string} options.prefix - 클래스 이름 접두사(예: 'ds-rating', 'detail-score'). 모양은 각 화면의 CSS가 정한다.
 * @param {number} [options.initial=0] - 작품 정보(메타데이터)의 점수(0~5). 조회 전·조회할 수 없을 때는 별로 보이고,
 *   조작이 열린 뒤에는 요약 줄에 '작품 정보 점수'로 보인다(별은 내 평점만 칠한다).
 * @param {Function} [options.load] - async () => 응답 본문. 없으면 정적인 별로만 둔다.
 * @param {Function} [options.submit] - async (rating) => 응답 본문.
 * @param {Function} [options.onSaved] - (kind: 'saved'|'removed', body) => void. 눈에 보이는 확인을 따로 띄울 때.
 * @param {boolean} [options.announce=true] - 저장 결과를 이 조작의 알림 영역으로 화면 낭독기에 알린다.
 * @param {string} [options.labelledBy] - 보이는 이름표의 id. 없으면 "내 평점"을 aria-label로 쓴다.
 */
export function mountRatingControl(host, {
  prefix = 'rating-control',
  initial = 0,
  load = null,
  submit = null,
  onSaved = null,
  announce = true,
  labelledBy = '',
} = {}) {
  if (!host) return null;
  const id = `${prefix}-${++controlSerial}`;
  const cls = name => `${prefix}-${name}`;

  let value = normalizeRating(initial);
  const reference = Math.max(0, Math.min(MAX_RATING, Number(initial) || 0));
  let pending = null;          // 저장하지 않은 미리보기 값
  let hover = null;            // 마우스를 올렸을 때만 칠하는 값(값·낭독은 바꾸지 않는다)
  let editable = false;
  let unavailable = false;
  let saving = false;
  let queued = null;           // 저장 중에 새로 고른 값
  let summary = { count: 0, average: 0 };
  let keyTimer = null;
  let drag = null;
  let messageKey = '';         // 다시 번역할 수 있는 안내(언어팩 키)

  const slider = document.createElement('div');
  slider.className = cls('slider');
  slider.id = `${id}-slider`;
  const stars = Array.from({ length: MAX_RATING }, () => {
    const star = createStar();
    star.className = cls('star');
    slider.append(star);
    return star;
  });

  const meta = document.createElement('div');
  meta.className = cls('meta');
  const summaryLine = document.createElement('small');
  summaryLine.className = cls('summary');
  summaryLine.id = `${id}-summary`;
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.className = cls('cancel');
  meta.append(summaryLine, cancel);

  // 알림 영역은 늘 DOM에 두고(비어 있으면 높이 0) 내용만 바꾼다. 그래야 화면 낭독기가 바뀐 내용을 읽는다.
  const message = document.createElement('div');
  message.className = cls('message');
  message.id = `${id}-message`;
  message.setAttribute('aria-live', 'polite');

  host.replaceChildren(slider, meta, message);
  host.dataset.ratingState = 'static';

  const shownValue = () => (pending ?? value);

  function paint() {
    const shown = hover ?? shownValue();
    stars.forEach((star, index) => {
      const position = index + 1;
      star.dataset.fill = shown >= position ? 'full' : shown >= position - STEP ? 'half' : 'empty';
    });
  }

  function describe() {
    const ids = [];
    if (summaryLine.textContent) ids.push(summaryLine.id);
    if (message.querySelector(`.${cls('error')}, .${cls('notice')}`)) ids.push(message.id);
    if (ids.length) slider.setAttribute('aria-describedby', ids.join(' '));
    else slider.removeAttribute('aria-describedby');
  }

  function syncAria() {
    const text = ratingValueText(shownValue());
    if (editable) {
      slider.setAttribute('role', 'slider');
      slider.tabIndex = 0;
      if (labelledBy) {
        slider.setAttribute('aria-labelledby', labelledBy);
        slider.removeAttribute('aria-label');
      } else {
        slider.setAttribute('aria-label', translateRating('detail.rating_control'));
      }
      slider.setAttribute('aria-valuemin', '0');
      slider.setAttribute('aria-valuemax', String(MAX_RATING));
      slider.setAttribute('aria-valuenow', formatScore(shownValue()));
      slider.setAttribute('aria-valuetext', text);
      if (unavailable) slider.setAttribute('aria-disabled', 'true');
      else slider.removeAttribute('aria-disabled');
    } else {
      // 고칠 수 없는 별은 그림 하나로 읽힌다. 초점을 받지 않는다.
      slider.setAttribute('role', 'img');
      slider.removeAttribute('tabindex');
      ['aria-labelledby', 'aria-valuemin', 'aria-valuemax', 'aria-valuenow', 'aria-valuetext', 'aria-disabled', 'aria-busy']
        .forEach(name => slider.removeAttribute(name));
      slider.setAttribute('aria-label', text);
    }
    if (saving) slider.setAttribute('aria-busy', 'true');
    else slider.removeAttribute('aria-busy');
    describe();
  }

  function renderMeta() {
    const count = Number(summary.count) || 0;
    const parts = [];
    if (editable && count > 0) {
      parts.push(translateRating('detail.rating_summary', { count, average: (Number(summary.average) || 0).toFixed(1) }));
    }
    // 아직 별점을 남기지 않아 별이 비어 있어도 작품 정보의 점수는 사라지지 않는다.
    if (editable && reference > 0) parts.push(translateRating('detail.rating_reference', { score: reference.toFixed(1) }));
    summaryLine.textContent = parts.join(' · ');
    cancel.textContent = translateRating('detail.rating_cancel');
    // 버튼 자리는 늘 남겨 둔다(visibility). 보이지 않을 때는 초점도 받지 않는다.
    const showCancel = editable && !unavailable && value > 0;
    cancel.style.visibility = showCancel ? '' : 'hidden';
    cancel.tabIndex = showCancel ? 0 : -1;
    meta.dataset.empty = String(!editable);
    host.dataset.ratingState = !editable ? 'static' : unavailable ? 'unavailable' : saving ? 'saving' : 'editable';
  }

  function render() {
    paint();
    renderMeta();
    syncAria();
  }

  function clearMessage() {
    messageKey = '';
    message.replaceChildren();
    describe();
  }

  // 화면 낭독기에만 들리는 짧은 알림. 같은 문구가 이어져도 다시 읽히도록 비운 뒤 넣는다.
  function announceOnly(key) {
    clearMessage();
    setTimeout(() => {
      if (!host.isConnected || message.childElementCount) return;
      const line = document.createElement('span');
      line.className = 'sr-only';
      line.textContent = translateRating(key);
      line.dataset.key = key;
      message.append(line);
    }, 60);
  }

  function showNotice(key) {
    clearMessage();
    messageKey = key;
    const line = document.createElement('p');
    line.className = cls('notice');
    line.textContent = translateRating(key);
    message.append(line);
    describe();
  }

  function showError(body, fallbackKey, retry) {
    clearMessage();
    const reference = errorReference(body);
    const serverText = typeof body?.error === 'string' ? stripErrorReference(body.error, reference) : '';
    const line = document.createElement('p');
    line.className = cls('error');
    if (serverText) line.textContent = serverText;
    else {
      messageKey = fallbackKey;
      line.textContent = translateRating(fallbackKey);
    }
    message.append(line);
    const referenceLine = createErrorReference(reference);
    if (referenceLine) message.append(referenceLine);
    if (retry) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = cls('retry');
      button.dataset.i18n = 'common.retry';
      button.textContent = translateRating('common.retry');
      button.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        // 안내(와 이 버튼)는 곧 사라진다. 초점은 별점 조작으로 먼저 옮긴다.
        if (editable) slider.focus({ preventScroll: true });
        retry();
      });
      message.append(button);
    }
    describe();
  }

  function clearKeyTimer() {
    if (keyTimer) clearTimeout(keyTimer);
    keyTimer = null;
  }

  function setPreview(rating) {
    pending = normalizeRating(rating);
    hover = null;
    paint();
    syncAria();
  }

  function dropPreview() {
    clearKeyTimer();
    pending = null;
    hover = null;
    paint();
    syncAria();
  }

  async function commit(rating) {
    clearKeyTimer();
    if (!editable || unavailable || typeof submit !== 'function') return;
    const next = normalizeRating(rating);
    if (saving) {
      queued = next;
      return;
    }
    if (next === value) {
      dropPreview();
      return;
    }
    saving = true;
    pending = next;
    clearMessage();
    render();
    let body;
    try {
      body = await submit(next);
    } catch (error) {
      console.warn('[rating] 별점 저장 요청 실패:', error);
      body = { success: false, http_status: 0 };
    }
    saving = false;
    if (!host.isConnected) return;
    const outcome = classifyRatingResponse(body);
    const waiting = queued;
    queued = null;
    pending = null;
    if (outcome === 'ok') {
      value = next === 0 ? 0 : normalizeRating(body.my_rating ?? next);
      summary = { count: body.count ?? summary.count, average: body.average ?? summary.average };
      render();
      const kind = next === 0 ? 'removed' : 'saved';
      if (announce) announceOnly(kind === 'removed' ? 'detail.rating_removed' : 'detail.rating_saved');
      if (typeof onSaved === 'function') onSaved(kind, body);
      if (waiting != null && waiting !== value) commit(waiting);
      return;
    }
    render();
    if (outcome === 'unavailable') {
      unavailable = true;
      render();
      showNotice(body?.error_code === 'ratings_disabled' ? 'detail.rating_disabled' : 'detail.rating_unavailable');
      return;
    }
    const fallbackKey = Number(body?.http_status) === 200 || body?.error_code === 'invalid_response'
      ? 'detail.rating_unreadable' : 'detail.rating_save_failed';
    showError(body, fallbackKey, () => commit(next));
  }

  function scheduleCommit() {
    clearKeyTimer();
    keyTimer = setTimeout(() => {
      keyTimer = null;
      if (pending != null) commit(pending);
    }, KEY_COMMIT_DELAY_MS);
  }

  function valueAt(clientX) {
    const box = slider.getBoundingClientRect();
    return ratingFromOffset(clientX - box.left, box.width);
  }

  const canEdit = () => editable && !unavailable;

  slider.addEventListener('keydown', (event) => {
    if (!canEdit() || event.altKey || event.ctrlKey || event.metaKey) return;
    const current = shownValue();
    let next = null;
    switch (event.key) {
      case 'ArrowRight': case 'ArrowUp': next = current + STEP; break;
      case 'ArrowLeft': case 'ArrowDown': next = current - STEP; break;
      case 'PageUp': next = current + 1; break;
      case 'PageDown': next = current - 1; break;
      case 'Home': next = 0; break;
      case 'End': next = MAX_RATING; break;
      case 'Enter': case ' ':
        event.preventDefault();
        if (pending != null) commit(pending);
        return;
      case 'Escape':
        if (pending == null || saving) return;
        event.preventDefault();
        event.stopPropagation();
        dropPreview();
        return;
      default:
        return;
    }
    event.preventDefault();
    setPreview(next);
    scheduleCommit();
  });

  // 초점이 떠나면 아직 저장하지 않은 키보드 선택을 바로 저장한다.
  slider.addEventListener('blur', () => {
    if (keyTimer && pending != null) commit(pending);
  });

  slider.addEventListener('pointerdown', (event) => {
    if (!canEdit() || (event.pointerType === 'mouse' && event.button !== 0)) return;
    event.preventDefault();
    clearKeyTimer();
    drag = { id: event.pointerId };
    try { slider.setPointerCapture(event.pointerId); } catch {}
    slider.focus({ preventScroll: true });
    setPreview(valueAt(event.clientX));
  });

  slider.addEventListener('pointermove', (event) => {
    if (!canEdit()) return;
    if (drag && event.pointerId === drag.id) {
      setPreview(valueAt(event.clientX));
      return;
    }
    if (!drag && event.pointerType === 'mouse' && pending == null) {
      hover = valueAt(event.clientX);
      paint();
    }
  });

  slider.addEventListener('pointerup', (event) => {
    if (!drag || event.pointerId !== drag.id) return;
    drag = null;
    try { slider.releasePointerCapture(event.pointerId); } catch {}
    commit(valueAt(event.clientX));
  });

  const abandonDrag = (event) => {
    if (!drag || (event.pointerId != null && event.pointerId !== drag.id)) return;
    drag = null;
    if (!saving) dropPreview();
  };
  slider.addEventListener('pointercancel', abandonDrag);
  slider.addEventListener('lostpointercapture', abandonDrag);
  slider.addEventListener('pointerleave', () => {
    if (hover == null) return;
    hover = null;
    paint();
  });
  // 화면 낭독기의 "활성화"는 가운데를 누른 click으로 온다. 위치로 값을 고르는 일은 pointer 이벤트만 한다.
  slider.addEventListener('click', (event) => event.preventDefault());

  cancel.addEventListener('click', (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (!canEdit() || value <= 0) return;
    // 취소가 끝나면 이 버튼은 보이지 않게 된다. 초점은 별점 조작에 둔다.
    slider.focus({ preventScroll: true });
    commit(0);
  });

  function refreshLanguage() {
    if (!host.isConnected) return false;
    render();
    if (messageKey) {
      const line = message.querySelector(`.${cls('error')}, .${cls('notice')}`);
      if (line) line.textContent = translateRating(messageKey);
    }
    const retryButton = message.querySelector(`.${cls('retry')}`);
    if (retryButton) retryButton.textContent = translateRating('common.retry');
    message.querySelectorAll('.app-state__ref [data-i18n]').forEach((label) => {
      label.textContent = translateRating(label.dataset.i18n);
    });
    return true;
  }

  mountedControls.forEach((refresh) => {
    if (!refresh.isMounted()) mountedControls.delete(refresh);
  });
  refreshLanguage.isMounted = () => host.isConnected;
  mountedControls.add(refreshLanguage);

  async function open() {
    if (typeof load !== 'function') return;
    let body;
    try {
      body = await load();
    } catch (error) {
      console.warn('[rating] 별점 조회 요청 실패:', error);
      body = { success: false, http_status: 0 };
    }
    if (!host.isConnected) return;
    const outcome = classifyRatingResponse(body);
    if (outcome === 'ok') {
      const hadFocus = message.contains(document.activeElement);
      editable = true;
      unavailable = false;
      value = normalizeRating(body.my_rating);
      summary = { count: body.count ?? 0, average: body.average ?? 0 };
      clearMessage();
      render();
      if (hadFocus) slider.focus({ preventScroll: true });
      return;
    }
    // 별점을 매길 곳이 없거나(404) 이 도서에 매길 수 없으면(그 밖의 4xx) 정적인 별로 둔다.
    if (outcome === 'unavailable' || outcome === 'denied') {
      if (outcome === 'denied') console.warn('[rating] 별점 조회 거절:', body?.http_status);
      return;
    }
    const retryFocus = message.contains(document.activeElement);
    showError(body, 'detail.rating_load_failed', () => open());
    if (retryFocus) message.querySelector(`.${cls('retry')}`)?.focus({ preventScroll: true });
  }

  render();
  open();

  return {
    element: slider,
    get value() { return value; },
    get editable() { return editable; },
    reload: open,
    refreshLanguage,
  };
}
