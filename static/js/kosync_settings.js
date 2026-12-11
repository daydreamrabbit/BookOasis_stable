// kosync_settings.js – 계정 메뉴의 "KOReader 동기화" (동기화 비밀번호 설정)
//
// KOReader 진행 동기화(kosync)는 비밀번호의 MD5만 보내서 Kiwiki 로그인 비밀번호로는 확인할 수 없다.
// 그래서 계정마다 '동기화 비밀번호'를 따로 정한다(/api/kosync/settings). 서버 주소와 사용자명을 보여 주고,
// 사용자가 KOReader에 그대로 옮겨 적게 한다.
//
// 고정 문구는 템플릿의 data-i18n으로 번역되고, 여기서 정하는 문구(저장/변경, 안내 줄)는 언어를 바꾸면 다시 쓴다.
// 서버 안내(error)는 번역하지 않고 글자 그대로 보인다. 문의 번호(error_id)가 오면 따로 한 줄로 둔다.
import { createErrorReference, errorReference, stripErrorReference } from './app_state.js';

// services/kosync_service.py MIN_SYNC_PASSWORD_LENGTH
const MIN_PASSWORD_LENGTH = 4;

let enabledState = false;
let lastMessage = null; // { key, vars, fallback, reference, isError } | { text, lang, reference, isError }

function el(id) {
  return document.getElementById(id);
}

function tr(key, vars = {}, fallback = '') {
  const text = window.i18n?.t?.(key, vars, fallback);
  if (typeof text === 'string' && text && text !== key) return text;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match));
}

const currentLang = () => String(window.i18n?.currentLang || '');

function renderMessage() {
  const message = el('kosync-message');
  if (!message) return;
  const info = lastMessage;
  message.replaceChildren();
  message.classList.toggle('is-error', !!info?.isError);
  if (!info) return;
  // 서버 안내는 받았을 때의 화면 언어다. 그 뒤 언어를 바꿨으면 화면 언어의 일반 안내를 쓴다.
  const serverText = info.text && info.lang === currentLang() ? info.text : '';
  const text = info.key ? tr(info.key, info.vars, info.fallback)
    : serverText || tr('header.kosync_failed', {}, '요청을 처리하지 못했습니다. 잠시 후 다시 시도해 주세요.');
  message.append(document.createTextNode(text));
  const reference = createErrorReference(info.reference);
  if (reference) message.append(reference);
}

function showKeyMessage(key, fallback, { vars = {}, isError = false, reference = '' } = {}) {
  lastMessage = { key, vars, fallback, reference, isError };
  renderMessage();
}

function clearMessage() {
  lastMessage = null;
  renderMessage();
}

// 실패: 서버 안내가 있으면 그 글(끝의 문의 번호를 뗀 것)을, 없으면(연결 실패 등) 번역된 안내를 보인다.
function showFailure(failure) {
  const reference = errorReference(failure);
  const text = stripErrorReference(failure?.error, reference);
  if (text) {
    lastMessage = { text, lang: currentLang(), reference, isError: true };
    renderMessage();
    return;
  }
  showKeyMessage('header.kosync_failed', '요청을 처리하지 못했습니다. 잠시 후 다시 시도해 주세요.', { isError: true, reference });
}

function applyText() {
  const saveBtn = el('btn-kosync-save');
  if (saveBtn) saveBtn.textContent = enabledState ? tr('header.kosync_change', {}, '변경') : tr('header.kosync_save', {}, '저장');
  const input = el('kosync-password');
  if (input) input.setAttribute('aria-label', tr('header.kosync_password', {}, '동기화 비밀번호'));
}

function applyState(data) {
  enabledState = !!(data && data.enabled);
  const badge = el('kosync-status-badge');
  if (badge) badge.hidden = !enabledState;
  const clearBtn = el('btn-kosync-clear');
  if (clearBtn) clearBtn.hidden = !enabledState;
  applyText();
  if (data && data.server_url && el('kosync-server-url')) el('kosync-server-url').textContent = data.server_url;
  if (data && data.username && el('kosync-username')) el('kosync-username').textContent = data.username;
}

// 성공이면 { data }, 실패면 { failure }. 연결이 끊기면 예외 글 대신 빈 실패로 돌려준다.
async function request(method, body) {
  let res;
  try {
    res = await fetch(new URL('../../api/kosync/settings', import.meta.url), {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (error) {
    if (error?.name === 'AbortError') return { aborted: true };
    return { failure: {} };
  }
  const parsed = await res.json().catch(() => null);
  const data = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  if (!res.ok || data.success === false) {
    const headerId = res.status >= 500 ? res.headers?.get?.('X-Request-ID') : '';
    return { failure: { error: data.error, error_id: data.error_id || headerId || '' } };
  }
  return { data };
}

async function loadState() {
  const result = await request('GET');
  if (result.failure) showFailure(result.failure);
  else if (result.data) applyState(result.data);
}

export function initKosyncSettings() {
  const toggle = el('btn-kosync-settings');
  const panel = el('kosync-settings-panel');
  if (!toggle || !panel || toggle.dataset.bound === '1') return;
  toggle.dataset.bound = '1';
  const supported = toggle.dataset.kosyncSupported !== 'false';
  const rerender = () => {
    applyText();
    renderMessage();
  };
  document.addEventListener('i18nReady', rerender);
  window.addEventListener('kiwiki_language_changed', rerender);
  applyText();

  toggle.addEventListener('click', () => {
    panel.hidden = !panel.hidden;
    toggle.setAttribute('aria-expanded', panel.hidden ? 'false' : 'true');
    if (panel.hidden) return;
    if (supported) {
      clearMessage();
      loadState();
    } else {
      showKeyMessage('header.kosync_unavailable', '현재 서버에서는 KOReader 동기화를 사용할 수 없습니다.');
    }
  });

  if (!supported) {
    for (const id of ['kosync-password', 'btn-kosync-save', 'btn-kosync-clear']) {
      const control = el(id);
      if (control) control.disabled = true;
    }
    const hint = el('kosync-hint');
    if (hint) hint.hidden = true;
    return;
  }

  el('btn-kosync-save')?.addEventListener('click', async () => {
    const input = el('kosync-password');
    const password = input ? input.value : '';
    // 서버도 같은 길이를 검사하지만 그 안내는 한국어만 있어, 보내기 전에 화면 언어로 알린다.
    if (password.length < MIN_PASSWORD_LENGTH) {
      showKeyMessage('header.kosync_password_short', '동기화 비밀번호는 {min}자 이상이어야 합니다.',
        { vars: { min: MIN_PASSWORD_LENGTH }, isError: true });
      input?.focus();
      return;
    }
    const result = await request('POST', { password });
    if (result.failure) {
      showFailure(result.failure);
      return;
    }
    if (!result.data) return;
    applyState(result.data);
    if (input) input.value = '';
    showKeyMessage('header.kosync_saved', '저장했습니다. KOReader에서 이 비밀번호로 로그인하세요.');
    loadState();
  });

  el('btn-kosync-clear')?.addEventListener('click', async () => {
    if (!window.confirm(tr('header.kosync_clear_confirm', {}, 'KOReader 동기화를 해제할까요? KOReader에서 다시 로그인해야 합니다.'))) return;
    const result = await request('DELETE');
    if (result.failure) {
      showFailure(result.failure);
      return;
    }
    if (!result.data) return;
    applyState(result.data);
    showKeyMessage('header.kosync_cleared', '해제했습니다.');
    // 해제 버튼이 숨겨지므로 초점을 패널을 여는 버튼으로 옮긴다.
    toggle.focus();
  });

  // 처음 화면에서도 "켜짐" 배지를 보이도록 상태만 한 번 읽는다
  loadState();
}
