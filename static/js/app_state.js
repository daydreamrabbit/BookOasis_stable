// app_state.js – 불러오는 중 / 불러오지 못함 같은 화면 상태를 한 가지 모양으로 그리는 공용 블록
//
// 규칙
// - 문구는 번역 키로만 받는다. 서버가 돌려준 오류 문자열(원문)은 여기서 만드는 DOM에 넣지 않는다.
// - 글자는 모두 span[data-i18n]에 textContent로 넣는다. 언어를 바꾸면 i18n.translateDOM()이
//   그 span만 다시 번역하므로 아이콘이 지워지지 않는다.
// - 동작은 실제 <button>이고, 오류는 role="alert", 불러오는 중은 role="status" + aria-busy로 알린다.
//   비어 있음(empty)과 일부만 받음(warning)은 오류가 아니므로 role="status"로 조용히 알린다.
// - 로그인이 풀려서 실패한 경우에는 '다시 시도' 대신 로그인 화면으로 가는 버튼을 준다(sessionEndedState).
// - 서버의 문의 번호(error_id)는 예외로 그대로 보여 준다. 번호 모양(영문·숫자·하이픈)만 통과시키고
//   textContent로 넣으며, 번역하지 않도록 translate="no"를 단다(errorReference, reference 옵션).
// - 사용자가 입력한 검색어, 서버가 공개용으로 번역해 보낸 안내(번호를 뗀 것)처럼 번역 키가 아닌 글은
//   detailText로 받아 textContent로만 넣는다. data-i18n을 달지 않으므로 언어를 바꿔도 키 이름으로 바뀌지 않는다.

const STATE_ICONS = {
  loading: 'fa-circle-notch fa-spin',
  error: 'fa-triangle-exclamation',
  empty: 'fa-inbox',
  warning: 'fa-circle-exclamation',
};

// 화면 낭독기에 알리는 방식. 오류만 바로 끼어들어 알리고, 나머지는 하던 말을 마친 뒤 알린다.
const STATE_ROLES = {
  loading: 'status',
  error: 'alert',
  empty: 'status',
  warning: 'status',
};

let stateSerial = 0;

// innerHTML 템플릿에 서버 문자열(제목, 별칭, 작가, 경로 등)을 끼워 넣을 때 쓰는 공용 이스케이프.
// 글자 위치와 따옴표로 감싼 속성 값 양쪽에서 안전하다.
export function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// style 속성에 넣는 색 값. CSS 색으로 읽히는 모양(#hex, 색 이름, rgb()/hsl())만 통과시키고,
// 그 밖의 값은 기본색으로 바꿔서 다른 CSS 선언이나 마크업이 끼어들지 못하게 한다.
const SAFE_CSS_COLOR = /^(?:#[0-9a-f]{3,8}|[a-z]+|(?:rgb|hsl)a?\([0-9.,%\s/]+\))$/i;

export function safeCssColor(value, fallback = '#7c3aed') {
  const color = String(value ?? '').trim();
  return SAFE_CSS_COLOR.test(color) ? color : fallback;
}

function translate(key) {
  const i18n = typeof window !== 'undefined' ? window.i18n : null;
  return i18n && typeof i18n.t === 'function' ? i18n.t(key) : key;
}

function createIcon(className) {
  const icon = document.createElement('i');
  icon.className = `fa-solid ${className}`;
  icon.setAttribute('aria-hidden', 'true');
  return icon;
}

function createText(key) {
  const span = document.createElement('span');
  span.setAttribute('data-i18n', key);
  span.textContent = translate(key);
  return span;
}

function createLine(className, key, id) {
  const line = document.createElement('p');
  line.className = className;
  line.id = id;
  line.appendChild(createText(key));
  return line;
}

// 서버 오류 응답의 문의 번호. utils/http_errors.py가 error_id와 X-Request-ID에 같은 12자리 값을 넣는다.
// failure: api.js가 돌려준 응답 본문 또는 던진 오류. 번호 모양이 아니면 빈 문자열을 돌려준다.
const ERROR_REFERENCE_PATTERN = /^[A-Za-z0-9-]{6,64}$/;

export function errorReference(failure) {
  if (!failure || typeof failure !== 'object') return '';
  const value = String(failure.error_id ?? failure.data?.error_id ?? '').trim();
  return ERROR_REFERENCE_PATTERN.test(value) ? value : '';
}

// 서버 오류 문구는 "<번역된 안내> [<문의 번호>]" 모양이다. 번호를 따로 한 줄로 보여 줄 때는
// 문구 끝의 같은 번호를 떼어 한 화면에 번호가 두 번 나오지 않게 한다.
export function stripErrorReference(message, reference) {
  const text = String(message ?? '').trim();
  if (!reference) return text;
  const suffix = `[${reference}]`;
  return text.endsWith(suffix) ? text.slice(0, -suffix.length).trimEnd() : text;
}

// "문의 번호: 0123abcd4567" 한 줄. 라벨만 번역하고 번호는 번역·변환하지 않는다.
export function createErrorReference(reference, id = '') {
  const value = ERROR_REFERENCE_PATTERN.test(String(reference ?? '')) ? String(reference) : '';
  if (!value) return null;
  const line = document.createElement('p');
  line.className = 'app-state__ref';
  if (id) line.id = id;
  line.appendChild(createText('common.error_reference_label'));
  line.appendChild(document.createTextNode(': '));
  const code = document.createElement('span');
  code.className = 'app-state__ref-id';
  code.setAttribute('translate', 'no');
  code.textContent = value;
  line.appendChild(code);
  return line;
}

// 서버는 로그인이 풀린 요청에 HTTP 401과 error_code "login_required"를 돌려준다(api/auth.py).
// failure: api.js가 돌려준 응답 본문 또는 던진 오류. 코드가 없는 401도 같은 뜻으로 본다.
export function isSessionEnded(failure) {
  if (!failure || typeof failure !== 'object') return false;
  if (failure.error_code) return failure.error_code === 'login_required';
  return failure.http_status === 401;
}

// 로그인이 풀렸을 때 보여 줄 상태. 다시 시도해도 소용없으므로 로그인 화면으로 가는 버튼만 준다.
export function sessionEndedState(options = {}) {
  return {
    ...options,
    kind: 'error',
    titleKey: 'common.session_ended_title',
    descKey: 'common.session_ended_desc',
    actions: [{
      id: 'login',
      labelKey: 'common.sign_in_again',
      icon: 'fa-right-to-bracket',
      primary: true,
      onClick: () => window.location.assign('/login'),
    }],
  };
}

// 상태 블록으로 바뀌면서 초점이 있던 요소가 사라졌거나 초점이 어디에도 없으면, 첫 버튼으로 옮긴다.
// 다른 곳에 입력 중이거나 뷰어가 열려 있으면 건드리지 않는다.
export function focusStateAction(block) {
  const active = document.activeElement;
  const focusIsFree = !active || active === document.body || active.getClientRects().length === 0;
  if (focusIsFree && history.state?.view !== 'viewer') {
    block?.querySelector('.app-state__action')?.focus({ preventScroll: true });
  }
}

// 번역 키가 아닌 글 한 줄. 라벨(번역 키)이 있으면 "라벨: 글" 모양이고, 글은 textContent로만 넣는다.
function createDetailLine(text, labelKey, id) {
  const value = String(text ?? '').trim();
  if (!value) return null;
  const line = document.createElement('p');
  line.className = 'app-state__detail';
  line.id = id;
  if (labelKey) {
    line.appendChild(createText(labelKey));
    line.appendChild(document.createTextNode(': '));
  }
  const content = document.createElement('span');
  content.className = 'app-state__detail-text';
  content.textContent = value;
  line.appendChild(content);
  return line;
}

// 아이콘 이름만 통과시킨다(예: 'fa-star', 'fa-circle-notch fa-spin').
const ICON_CLASS_PATTERN = /^[a-z0-9 -]+$/i;

/**
 * container 안을 상태 블록 하나로 바꾼다.
 * @param {HTMLElement} container
 * @param {Object} options
 * @param {'loading'|'error'|'empty'|'warning'} options.kind
 * @param {string} options.titleKey - 무슨 일이 있었는지 말하는 번역 키
 * @param {string} [options.descKey] - 다음에 할 일을 말하는 번역 키
 * @param {boolean} [options.compact] - 목록 아래에 끼워 넣는 한 줄짜리 작은 모양
 * @param {string} [options.reference] - 서버 문의 번호(errorReference 결과). 있으면 설명 아래에 한 줄로 보인다.
 * @param {string} [options.icon] - 기본 아이콘 대신 쓸 Font Awesome 클래스(예: 'fa-star')
 * @param {string} [options.detailText] - 번역하지 않는 글(입력한 검색어, 번호를 뗀 서버 안내). 제목 아래 한 줄로 보인다.
 * @param {string} [options.detailLabelKey] - detailText 앞에 붙일 라벨의 번역 키(예: '검색어')
 * @param {Array<{id: string, labelKey: string, icon?: string, primary?: boolean, onClick: Function}>} [options.actions]
 * @returns {HTMLElement|null} 만든 상태 블록
 */
export function renderState(container, {
  kind = 'error', titleKey, descKey = '', compact = false, actions = [], reference = '',
  icon: iconClass = '', detailText = '', detailLabelKey = '',
} = {}) {
  if (!container) return null;
  const stateKind = STATE_ICONS[kind] ? kind : 'error';
  const idBase = `app-state-${++stateSerial}`;

  const root = document.createElement('div');
  root.className = `app-state app-state--${stateKind}${compact ? ' app-state--compact' : ''}`;
  root.dataset.stateKind = stateKind;
  const role = STATE_ROLES[stateKind];
  root.setAttribute('role', role);
  if (role === 'status') root.setAttribute('aria-live', 'polite');
  if (stateKind === 'loading') root.setAttribute('aria-busy', 'true');

  const customIcon = ICON_CLASS_PATTERN.test(String(iconClass || '')) ? String(iconClass).trim() : '';
  const icon = createIcon(customIcon || STATE_ICONS[stateKind]);
  icon.classList.add('app-state__icon');
  root.appendChild(icon);

  const describedBy = [];
  if (titleKey) {
    root.appendChild(createLine('app-state__title', titleKey, `${idBase}-title`));
    describedBy.push(`${idBase}-title`);
  }
  const detailLine = createDetailLine(detailText, detailLabelKey, `${idBase}-detail`);
  if (detailLine) {
    root.appendChild(detailLine);
    describedBy.push(`${idBase}-detail`);
  }
  if (descKey) {
    root.appendChild(createLine('app-state__desc', descKey, `${idBase}-desc`));
    describedBy.push(`${idBase}-desc`);
  }
  const referenceLine = stateKind === 'loading' ? null : createErrorReference(reference, `${idBase}-ref`);
  if (referenceLine) {
    root.appendChild(referenceLine);
    describedBy.push(`${idBase}-ref`);
  }

  const usableActions = (Array.isArray(actions) ? actions : []).filter(action => action && action.labelKey);
  if (usableActions.length > 0) {
    const group = document.createElement('div');
    group.className = 'app-state__actions';
    usableActions.forEach((action) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = `app-state__action${action.primary ? ' app-state__action--primary' : ''}`;
      if (action.id) button.dataset.stateAction = action.id;
      // 버튼에 초점이 가면 화면 낭독기가 버튼 이름 뒤에 상태 문구도 읽어 준다.
      if (describedBy.length > 0) button.setAttribute('aria-describedby', describedBy.join(' '));
      if (action.icon) button.appendChild(createIcon(action.icon));
      button.appendChild(createText(action.labelKey));
      if (typeof action.onClick === 'function') {
        button.addEventListener('click', (event) => {
          event.preventDefault();
          action.onClick(event);
        });
      }
      group.appendChild(button);
    });
    root.appendChild(group);
  }

  container.replaceChildren(root);
  return root;
}
