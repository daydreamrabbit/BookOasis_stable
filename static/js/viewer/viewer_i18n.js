// viewer_i18n.js - 뷰어 도구 모음·설정·패널 문구를 고른 화면 언어로 보여 준다.
// 문구는 static/i18n의 viewer 아래 키에 둔다. 책 제목·본문·목차·메모 같은 책 데이터는 번역하지 않는다.

function interpolate(text, vars) {
  const source = String(text ?? '');
  if (!vars) return source;
  return source.replace(/\{([^{}]+)\}/g, (match, name) => (
    Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
  ));
}

// 사전이 아직 없거나 키가 없으면 한국어 기본 문구를 그대로 쓴다.
export function vt(key, fallback = '', vars = undefined) {
  const i18n = typeof window !== 'undefined' ? window.i18n : null;
  if (i18n && typeof i18n.t === 'function') {
    const value = i18n.t(key, vars || {}, null);
    if (typeof value === 'string' && value && value !== key) return value;
  }
  return interpolate(fallback, vars);
}

// i18n.translateDOM은 글자·placeholder·title만 바꾼다. 버튼 이름(aria-label)도 같은 키 규칙으로 바꾼다.
export function translateViewerChrome(root = document.getElementById('media-viewer-modal')) {
  if (!root) return;
  const i18n = window.i18n;
  if (i18n && typeof i18n.translateDOM === 'function' && i18n.dictionary && Object.keys(i18n.dictionary).length) {
    i18n.translateDOM(root);
  }
  const labelled = root.matches?.('[data-i18n-aria-label]') ? [root] : [];
  labelled.push(...root.querySelectorAll('[data-i18n-aria-label]'));
  labelled.forEach((element) => {
    const key = element.getAttribute('data-i18n-aria-label');
    const value = key ? vt(key, element.getAttribute('aria-label') || '') : '';
    if (value) element.setAttribute('aria-label', value);
  });
}

export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]
  ));
}

// 빈 챕터 자리에 넣는 안내 문단(책 본문이 아니라 뷰어 안내다).
export function emptyContentHtml() {
  return `<p>${escapeHtml(vt('viewer.chrome.empty_content', '내용이 없습니다.'))}</p>`;
}

// 예전 책갈피는 "12페이지" 같은 한국어 라벨로 저장돼 있다. 저장값은 그대로 두고 화면에서만 바꿔 보여 준다.
const LEGACY_PAGE_LABEL = /^(\d+)페이지$/;

export function pageLabel(num) {
  return vt('viewer.chrome.page_label', '{num}페이지', { num });
}

export function displayStoredLabel(label) {
  const match = String(label ?? '').trim().match(LEGACY_PAGE_LABEL);
  return match ? pageLabel(match[1]) : label;
}

// 사전이 준비됐을 때와 언어를 바꿨을 때 다시 그린다.
export function onViewerLanguageChange(callback) {
  if (typeof window === 'undefined' || typeof callback !== 'function') return;
  window.addEventListener('bookoasis_language_changed', callback);
  document.addEventListener('i18nReady', callback);
}
