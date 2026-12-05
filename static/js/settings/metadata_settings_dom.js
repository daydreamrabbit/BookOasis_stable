// metadata_settings_dom.js - 메타데이터 설정 탭들이 함께 쓰는 문구·DOM 도우미
import { toDate } from './metadata_settings_model.js';

const TYPE_LABEL_KEYS = {
  general: 'header.general_books', adult: 'header.adult_books',
  audiobook: 'header.audiobooks', video: 'header.videos',
};

// 점이 없는 키는 metadata_settings 묶음에서 찾는다.
export function t(key, values = {}) {
  return window.i18n.t(key.includes('.') ? key : `metadata_settings.${key}`, values);
}

export function typeLabel(type) {
  return t(TYPE_LABEL_KEYS[type] || TYPE_LABEL_KEYS.general);
}

// 문의 번호(error_id) 도우미. app_state.js와 같은 규칙이지만, 메타데이터 설정 모듈은 자기 모듈과
// state.js만 불러오도록 정해져 있어(test_metadata_settings_model.mjs) 여기에 따로 둔다.
// - 번호 모양(영문·숫자·하이픈)만 통과시키고 textContent로 넣으며, 번역하지 않도록 translate="no"를 단다.
// - 줄 모양은 app_state.css의 .app-state__ref를 그대로 쓴다.
const REFERENCE_PATTERN = /^[A-Za-z0-9-]{6,64}$/;

function errorReference(failure) {
  if (!failure || typeof failure !== 'object') return '';
  const value = String(failure.error_id ?? failure.data?.error_id ?? '').trim();
  return REFERENCE_PATTERN.test(value) ? value : '';
}

// 서버 문구 끝의 같은 " [번호]"를 떼어 한 화면에 번호가 두 번 나오지 않게 한다.
function stripErrorReference(message, reference) {
  const text = String(message ?? '').trim();
  if (!reference) return text;
  const suffix = `[${reference}]`;
  return text.endsWith(suffix) ? text.slice(0, -suffix.length).trimEnd() : text;
}

// "문의 번호: 0123abcd4567" 한 줄. 이름표만 번역(span[data-i18n])하고 번호는 그대로 둔다.
export function createErrorReference(reference) {
  const value = REFERENCE_PATTERN.test(String(reference ?? '')) ? String(reference) : '';
  if (!value) return null;
  const line = document.createElement('p');
  line.className = 'app-state__ref';
  const label = document.createElement('span');
  label.setAttribute('data-i18n', 'common.error_reference_label');
  label.textContent = t('common.error_reference_label');
  const code = document.createElement('span');
  code.className = 'app-state__ref-id';
  code.setAttribute('translate', 'no');
  code.textContent = value;
  line.append(label, ': ', code);
  return line;
}

// 실패를 화면 문구와 문의 번호로 나눈다. 서버 문구 끝의 " [번호]"는 떼고 번호는 따로 돌려준다.
// - 연결 실패: 연결 안내. 서버가 사유를 주지 않으면 HTTP 상태로 설명한다.
// - 5xx인데 error_code가 없고 문의 번호나 서버 문구가 없으면 번역되지 않은 예전 형식 안내(또는 프록시 문구,
//   헤더에만 번호가 온 HTML 502)이므로 이 화면의 번역 문구를 쓴다. 새 형식 실패는 서버가 언어에 맞춰 번역해 보낸다.
export function describeFailure(error) {
  if (!error || error.status === undefined) return { message: t('err_network'), reference: '' };
  const reference = errorReference(error);
  let message = stripErrorReference(error.message, reference);
  if (error.status >= 500 && !error.data?.error_code && (!reference || !message)) message = t('err_unavailable');
  return { message: message || t('err_http', { status: error.status }), reference };
}

// 한 줄 글로만 보여 줄 곳(알림, 여러 건을 묶은 요약)에 쓴다. 문의 번호는 이름표를 붙여 한 번만 넣는다.
export function describeError(error) {
  const { message, reference } = describeFailure(error);
  return reference ? `${message} · ${t('common.error_reference_label')}: ${reference}` : message;
}

// reference(문의 번호)가 있으면 문구 아래에 "문의 번호: …" 한 줄(createErrorReference)을 붙인다.
// 같은 내용이면 다시 쓰지 않는다(폴링 때 화면 낭독기가 같은 알림을 반복하지 않게).
export function setStatus(node, text, kind = '', reference = '') {
  if (!node) return;
  const line = reference ? createErrorReference(reference) : null;
  if (line) {
    const same = node.childElementCount === 1 && node.firstChild?.nodeValue === text
      && node.lastElementChild.textContent === line.textContent;
    if (!same) node.replaceChildren(text, line);
  } else if (node.textContent !== text || node.childElementCount) node.textContent = text;
  if (kind) node.dataset.state = kind;
  else delete node.dataset.state;
}

export function isAdmin() {
  return window.currentUser?.role === 'admin';
}

export function view() {
  return document.getElementById('library-settings-view') || document;
}

export function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text ?? '');
  return node;
}

// 언어를 바꾸면 i18n이 다시 번역하도록 키를 남긴다.
export function translated(node, key) {
  node.dataset.i18n = key.includes('.') ? key : `metadata_settings.${key}`;
  node.textContent = t(key);
  return node;
}

export function iconButton(className, icon, label) {
  const button = element('button', className);
  button.type = 'button';
  button.setAttribute('aria-label', label);
  button.title = label;
  const glyph = element('i', `fa-solid ${icon}`);
  glyph.setAttribute('aria-hidden', 'true');
  button.append(glyph);
  return button;
}

export function textButton(className, key, values) {
  const button = element('button', className, t(key, values));
  button.type = 'button';
  return button;
}

// 서버가 준 주소는 http(s)일 때만 링크로 만든다.
export function externalLink(value, text) {
  let url;
  try {
    url = new URL(String(value || ''));
  } catch (_) {
    return null;
  }
  if (!['http:', 'https:'].includes(url.protocol)) return null;
  const link = element('a', 'meta-link', text);
  link.href = url.href;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

export function formatDate(value) {
  const date = toDate(value);
  if (!date) return '';
  try {
    return date.toLocaleString(window.i18n?.currentLang || undefined);
  } catch (_) {
    return date.toLocaleString();
  }
}

export function confirmAction(message) {
  return window.confirm(message);
}

export function toast(message, kind = 'success') {
  if (typeof window.showToast === 'function') window.showToast(message, kind);
}
