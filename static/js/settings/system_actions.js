// system_actions.js - "일반 설정" 탭의 단발성 관리자 액션 버튼 (VAAPI 하드웨어 점검, Lazy 스캔 즉시 실행)
import * as api from '../api.js';
import { errorReference, stripErrorReference } from '../app_state.js';

// 서버 실패 응답(본문 또는 Error)을 한 줄 글로 바꾼다. 문의 번호는 이름표를 붙여 한 번만 넣는다.
// 일반 설정 탭의 다른 작업(표지 옮기기, 테마 다시 스캔)도 같이 쓴다.
export function failureText(failure) {
  const reference = errorReference(failure);
  const raw = failure instanceof Error ? failure.message : failure?.error;
  const message = stripErrorReference(raw, reference) || i18n.t('settings.general_server_error');
  return reference ? `${message} · ${i18n.t('common.error_reference_label')}: ${reference}` : message;
}

// VAAPI 점검 결과(api/routes/video_routes.py check_vaapi_support). 서버의 overall은 ok/partial/unavailable/error 넷이다.
// 아이콘 모양과 글이 같은 뜻을 말하게 한다: 사용 가능은 체크, 일부만 확인은 경고 삼각형, 사용 불가는 X,
// ffmpeg를 실행하지 못함은 느낌표. 색은 테마 글자색과 섞어 점검 결과 상자 바탕에서 3:1 이상이 되게 한다.
const VAAPI_RESULTS = {
  ok: { icon: 'fa-circle-check', hue: '#22c55e', key: 'settings.vaapi_ok' },
  partial: { icon: 'fa-triangle-exclamation', hue: '#f59e0b', key: 'settings.vaapi_partial' },
  unavailable: { icon: 'fa-circle-xmark', hue: '#ef4444', key: 'settings.vaapi_unavailable' },
  error: { icon: 'fa-circle-exclamation', hue: '#ef4444', key: 'settings.vaapi_no_ffmpeg' },
};
const VAAPI_FAILED = { icon: 'fa-circle-exclamation', hue: '#ef4444' };
const VAAPI_RUNNING = { icon: 'fa-spinner fa-spin', hue: '' };
const VAAPI_UNKNOWN = { icon: 'fa-circle-info', hue: '' };

// 마지막으로 보여 준 점검 상태. 화면 언어를 바꾸면 이 값으로 다시 그린다.
// 서버가 만든 상세 줄(detail)은 요청할 때의 언어(bookoasis_lang 쿠키)로 오므로 그 언어 표시(lang)를 달아 그대로 둔다.
let vaapiView = null;

function vaapiColor(hue) {
  return hue ? `color-mix(in srgb, ${hue} 60%, var(--app-text-primary))` : 'var(--app-text-secondary)';
}

function vaapiSummary(spec, text) {
  const line = document.createElement('p');
  line.dataset.vaapiSummary = '';
  line.style.cssText = 'display: flex; align-items: flex-start; gap: 0.5rem; margin: 0; font-weight: 700;';
  const icon = document.createElement('i');
  icon.className = `fa-solid ${spec.icon}`;
  icon.setAttribute('aria-hidden', 'true');
  icon.style.cssText = `flex: none; margin-top: 0.2rem; color: ${vaapiColor(spec.hue)};`;
  const label = document.createElement('span');
  label.textContent = text;
  line.append(icon, label);
  return line;
}

function vaapiLine(text, attrs = {}) {
  const line = document.createElement('p');
  line.style.cssText = 'margin: 0.5rem 0 0;';
  Object.entries(attrs).forEach(([name, value]) => line.setAttribute(name, value));
  line.textContent = text;
  return line;
}

// "문의 번호: <번호>" 한 줄. 번호는 번역·변환하지 않는다.
function vaapiReferenceLine(reference) {
  const line = vaapiLine(`${i18n.t('common.error_reference_label')}: `, { 'data-vaapi-reference': '' });
  const code = document.createElement('span');
  code.setAttribute('translate', 'no');
  code.style.fontFamily = 'ui-monospace, SFMono-Regular, Consolas, monospace';
  code.textContent = reference;
  line.appendChild(code);
  return line;
}

function renderVaapiView(resultEl, view) {
  if (!resultEl || !view) return;
  const nodes = [];
  let spec = VAAPI_UNKNOWN;
  if (view.state === 'running') {
    spec = VAAPI_RUNNING;
    nodes.push(vaapiSummary(spec, i18n.t('settings.vaapi_check_running')));
  } else if (view.state === 'failure') {
    spec = VAAPI_FAILED;
    const reason = view.reason || i18n.t(view.fallbackKey);
    nodes.push(vaapiSummary(spec, i18n.t('settings.vaapi_check_failed', { error: reason })));
    if (view.reference) nodes.push(vaapiReferenceLine(view.reference));
  } else {
    const { data } = view;
    spec = VAAPI_RESULTS[data.overall] || VAAPI_UNKNOWN;
    nodes.push(vaapiSummary(spec, spec.key ? i18n.t(spec.key) : String(data.overall ?? '')));
    if (view.detail.length) {
      const list = document.createElement('ul');
      list.dataset.vaapiDetail = '';
      if (view.lang) list.lang = view.lang;
      list.style.cssText = 'margin: 0.5rem 0 0; padding-left: 1.2rem; font-family: monospace; overflow-wrap: anywhere;';
      view.detail.forEach((text) => {
        const item = document.createElement('li');
        item.textContent = text;
        list.appendChild(item);
      });
      nodes.push(list);
    }
    if (typeof data.vainfo_output === 'string' && data.vainfo_output) {
      nodes.push(vaapiLine(i18n.t('settings.vaapi_output_label'), { 'data-vaapi-output-label': '' }));
      const output = document.createElement('pre');
      output.dataset.vaapiOutput = '';
      output.setAttribute('translate', 'no');
      output.style.cssText = 'margin: 0.25rem 0 0; white-space: pre-wrap; overflow-wrap: anywhere; font-family: monospace; font-size: inherit;';
      output.textContent = data.vainfo_output.split('\n').slice(0, 12).join('\n');
      nodes.push(output);
    }
    if (view.reference) nodes.push(vaapiReferenceLine(view.reference));
    if (view.saveFailure) {
      nodes.push(vaapiLine(i18n.t('settings.advanced_save_error', { error: failureText(view.saveFailure) }), { 'data-vaapi-save-error': '' }));
    }
  }
  resultEl.dataset.vaapiState = view.state === 'result' ? String(view.data.overall ?? '') : view.state;
  resultEl.style.display = 'block';
  resultEl.style.borderColor = spec.hue ? vaapiColor(spec.hue) : 'var(--app-border)';
  resultEl.replaceChildren(...nodes);
}

// 점검 요청. 실패해도 예외를 던지지 않는다. 문의 번호는 본문 error_id, 없으면 X-Request-ID 헤더에서 읽는다
// (서버는 장치 경로가 잘못된 400에도 번호를 헤더에 싣는다). 상세 줄 끝에 같은 번호가 붙어 오면 떼고 한 줄로 따로 보인다.
async function requestVaapiCheck(devicePath) {
  const lang = window.i18n?.currentLang || document.documentElement.lang || '';
  let res;
  try {
    res = await fetch(`/api/media/videos/check-vaapi?device=${encodeURIComponent(devicePath)}`, { cache: 'no-store' });
  } catch (error) {
    console.error('[Settings] VAAPI 점검 요청 실패:', error);
    return { state: 'failure', reason: '', fallbackKey: 'common.try_again_later', reference: '' };
  }
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    data = null;
  }
  const headerReference = res.headers.get('X-Request-ID') || '';
  if (!res.ok || !data || typeof data !== 'object' || data.success !== true) {
    const reference = errorReference(data) || errorReference({ error_id: headerReference });
    const reason = typeof data?.error === 'string' ? stripErrorReference(data.error, reference) : '';
    return { state: 'failure', reason, fallbackKey: 'settings.general_server_error', reference };
  }
  const reference = errorReference({ error_id: headerReference });
  let referenced = false;
  const detail = (Array.isArray(data.detail) ? data.detail : []).map((line) => {
    const text = String(line ?? '');
    const stripped = stripErrorReference(text, reference);
    if (stripped !== text.trim()) referenced = true;
    return stripped;
  });
  return { state: 'result', data, detail, lang, reference: referenced ? reference : '', saveFailure: null };
}

export async function runVaapiCheck() {
  const btn = document.getElementById('btn-check-vaapi');
  const resultEl = document.getElementById('vaapi-check-result');
  const devicePathEl = document.getElementById('setting-vaapi-device-path');
  if (!resultEl) return;

  const devicePath = devicePathEl?.value?.trim() || '/dev/dri/renderD128';

  // 점검이 끝나면 원래 아이콘과 번역되는 글자(span[data-i18n])를 그대로 되돌린다.
  const original = btn ? Array.from(btn.childNodes) : [];
  if (btn) {
    btn.disabled = true;
    const spinner = document.createElement('i');
    spinner.className = 'fa-solid fa-spinner fa-spin';
    spinner.setAttribute('aria-hidden', 'true');
    btn.replaceChildren(spinner, ` ${i18n.t('settings.vaapi_check_running')}`);
  }
  vaapiView = { state: 'running' };
  renderVaapiView(resultEl, vaapiView);

  try {
    vaapiView = await requestVaapiCheck(devicePath);
    renderVaapiView(resultEl, vaapiView);
    if (vaapiView.state !== 'result') return;

    // 점검한 디바이스 경로를 그대로 저장 - 실제 스트리밍 시(_detect_vaapi_available)도
    // 이 값을 참조하므로, 점검 결과와 실사용 판단 기준이 항상 같은 경로를 보게 만든다.
    const view = vaapiView;
    try {
      const saved = await api.updateSystemSetting('FFMPEG_VAAPI_DEVICE', devicePath);
      if (!saved?.success) throw Object.assign(new Error(saved?.error || ''), { data: saved });
      return devicePath;
    } catch (saveErr) {
      view.saveFailure = saveErr;
      if (vaapiView === view) renderVaapiView(resultEl, view);
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.replaceChildren(...original);
      // 점검 중에 언어를 바꿨으면 되돌린 글자도 지금 언어로 맞춘다.
      window.i18n?.translateDOM?.(btn);
    }
  }
}

window.runVaapiCheck = runVaapiCheck;

// 화면 언어를 바꾸면 점검 결과의 상태 문구·라벨도 새 언어로 다시 그린다.
window.addEventListener('bookoasis_language_changed', () => {
  const resultEl = document.getElementById('vaapi-check-result');
  if (vaapiView && resultEl && resultEl.style.display !== 'none') renderVaapiView(resultEl, vaapiView);
});

export async function triggerLazyScanNow() {
  try {
    if (typeof window.showToast === 'function') {
      window.showToast(i18n.t('settings.general_scanner_start'), 'info');
    }
    const res = await api.triggerLazyScan();
    if (res.success) {
      if (typeof window.showToast === 'function') {
        window.showToast(res.message, 'success');
      } else {
        alert(res.message);
      }
    } else {
      alert(i18n.t('settings.general_scanner_fail', {error: res.error}));
    }
  } catch (err) {
    console.error('Lazy 스캔 즉시 실행 중 에러:', err);
    alert(i18n.t('settings.general_server_error'));
  }
}

window.triggerLazyScanNow = triggerLazyScanNow;
