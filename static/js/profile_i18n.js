// profile_i18n.js – 프로필 화면(user_profile.js, profile_library.js, profile_messages.js, profile_guestbook.js,
// profile_bio.js)이 함께 쓰는 화면 언어 도우미.
//
// - 문구는 번역 키로 고르고, 사전이 없거나 키가 빠졌으면(노드 테스트, 언어팩 준비 전) 한국어 기본 문구를 쓴다.
// - 기본 문구에도 {이름} 자리가 있으면 같은 값으로 채운다.
// - 번역문이 빈 문자열이어도(영어에서 단위를 쓰지 않는 경우) 그대로 쓴다.
// - 개수(count 또는 n)가 1이면 '<키>_one' 문구를 먼저 찾는다(영어 단수형 "1 title"). 없으면 기본 키를 쓴다.

function translated(key, values) {
  const value = window.i18n?.t?.(key, values, null);
  return typeof value === 'string' && value !== key ? value : null;
}

export function pt(key, fallback = '', values = {}) {
  if (Number(values?.count ?? values?.n) === 1) {
    const one = translated(`${key}_one`, values);
    if (one !== null) return one;
  }
  const value = translated(key, values);
  if (value !== null) return value;
  return String(fallback).replace(/\{([^{}]+)\}/g, (match, name) => (
    Object.prototype.hasOwnProperty.call(values, name) ? String(values[name]) : match
  ));
}

// 날짜·숫자 형식에 쓸 지역 코드. 한국어는 ko-KR, 그 밖에는 화면 언어 코드(en 등)를 쓴다.
export function profileLocale() {
  const lang = String(window.i18n?.currentLang || document.documentElement.lang || 'ko');
  return lang.startsWith('ko') ? 'ko-KR' : lang;
}

export function formatProfileNumber(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toLocaleString(profileLocale()) : String(value ?? '');
}

// i18n.translateDOM은 글자·placeholder·title만 바꾼다. 버튼 이름(aria-label)은
// data-i18n-aria-label에 적은 키로 여기서 바꾼다(viewer_i18n.js와 같은 규칙).
// 소개 편집 칸의 안내 문구(data-placeholder, CSS가 보여 준다)는 data-i18n-data-placeholder로 바꾼다.
const PROFILE_LABEL_ATTRIBUTES = [
  ['data-i18n-aria-label', 'aria-label'],
  ['data-i18n-data-placeholder', 'data-placeholder'],
];

export function translateProfileLabels(root) {
  if (!root) return;
  for (const [source, target] of PROFILE_LABEL_ATTRIBUTES) {
    root.querySelectorAll(`[${source}]`).forEach((element) => {
      const key = element.getAttribute(source);
      const value = key ? pt(key, element.getAttribute(target) || '') : '';
      if (value) element.setAttribute(target, value);
    });
  }
}

// 언어를 바꾸면(설정 화면의 언어 선택) 프로필 화면이 다시 그려지도록 알려 준다.
export function onProfileLanguageChange(callback) {
  if (typeof window === 'undefined') return;
  window.addEventListener('bookoasis_language_changed', callback);
  document.addEventListener('i18nReady', callback);
}
