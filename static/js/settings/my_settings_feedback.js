// my_settings_feedback.js - 설정 > 내 설정의 저장 결과 표시와 초점 복귀
//
// general.js의 savePersonalFields가 저장 한 번마다 beginPersonalSave()를 부른다.
// - 결과는 alert 대신 폼 안의 상태 줄(role="status")에 쓴다. 바로 저장되는 컨트롤(홈 독서 통계)은
//   그 컨트롤 아래 [data-status-for="<설정 이름>"]에, '설정 저장' 버튼은 그 옆 #my-settings-save-status에 쓴다.
//   화면 테마는 미리보기 뒤 '적용'으로 따로 저장하고 결과도 따로 쓴다(theme_settings.js).
// - 서버 오류는 "<번역된 안내> [<문의 번호>]" 모양이다. 안내에서 번호를 떼고 번호는 따로 한 줄로 한 번만 보인다.
//   서버 글자는 textContent로만 넣는다.
// - 저장하는 동안 fieldset이 잠기면 누른 컨트롤의 초점이 body로 빠진다. 끝나면 그 컨트롤로 돌려준다.
import { errorReference, stripErrorReference, createErrorReference } from '../app_state.js';

function translate(key, vars) {
  const i18n = window.i18n;
  return i18n && typeof i18n.t === 'function' ? i18n.t(key, vars || {}) : key;
}

// 라벨에서 회색 보충 설명(괄호 안 힌트)과 아이콘을 뺀 이름.
export function fieldName(field) {
  const label = field?.labels?.[0];
  if (!label) return field?.name || '';
  const copy = label.cloneNode(true);
  copy.querySelectorAll('input, .settings-checkbox-hint, [aria-hidden="true"]').forEach((node) => node.remove());
  return copy.textContent.replace(/\s+/g, ' ').trim() || field.name;
}

function statusFor(form, onlyKey) {
  if (onlyKey) {
    const own = Array.from(form.querySelectorAll('[data-status-for]')).find((node) => node.dataset.statusFor === onlyKey);
    if (own) return own;
  }
  return document.getElementById('my-settings-save-status');
}

function line(text) {
  const p = document.createElement('p');
  p.className = 'my-settings-save-status__line';
  p.textContent = text;
  return p;
}

/**
 * 내 설정 저장 한 번을 시작한다.
 * @param {HTMLFormElement} form - #settings-my-form
 * @param {string} [onlyKey] - 바로 저장되는 컨트롤 하나만 저장할 때 그 설정 이름
 * @returns {{failure: Function, cancel: Function, finish: Function}}
 */
export function beginPersonalSave(form, onlyKey) {
  const active = document.activeElement;
  const focused = active && active !== document.body && form.contains(active) ? active : null;
  const status = statusFor(form, onlyKey);
  const references = new Map();

  if (status) {
    status.replaceChildren();
    delete status.dataset.state;
    if (!onlyKey) status.textContent = translate('settings.advanced_saving');
  }

  function restoreFocus() {
    const now = document.activeElement;
    if (!focused || !focused.isConnected || focused.disabled) return;
    if (now && now !== document.body && now !== document.documentElement) return;
    focused.focus({ preventScroll: true });
  }

  return {
    // 저장 요청이 실패했을 때 던질 오류. response가 없으면(연결 오류, JSON 아님) 공용 안내를 쓴다.
    failure(key, response) {
      const reference = errorReference(response);
      if (reference) references.set(key, reference);
      const message = stripErrorReference(response?.error, reference) || translate('settings.general_server_error');
      return new Error(message);
    },
    // 저장하지 않고 끝났을 때(입력값 확인 실패, 이미 저장 중).
    cancel() {
      if (status && !onlyKey) status.replaceChildren();
      restoreFocus();
    },
    // saveSection 결과 {saved, failed}를 상태 줄에 쓰고 초점을 돌려준다.
    finish({ saved = [], failed = [] } = {}) {
      // 앞서 바로 저장에 실패했던 컨트롤을 '설정 저장'으로 다시 저장했으면 그 아래의 실패 안내를 지운다.
      for (const node of form.querySelectorAll('[data-status-for]')) {
        if (node !== status && saved.includes(node.dataset.statusFor)) {
          node.replaceChildren();
          delete node.dataset.state;
        }
      }
      if (status) {
        status.replaceChildren();
        if (failed.length) {
          status.dataset.state = 'error';
          const detail = failed.map(({ field, error }) => [fieldName(field), error].filter(Boolean).join(' · ')).join(' / ');
          status.appendChild(line(translate('settings.general_save_fail', { error: detail })));
          const shown = new Set();
          for (const { field } of failed) {
            const reference = references.get(field?.name);
            if (!reference || shown.has(reference)) continue;
            shown.add(reference);
            const ref = createErrorReference(reference);
            if (ref) status.appendChild(ref);
          }
        } else if (!onlyKey) {
          status.dataset.state = 'ok';
          status.appendChild(line(translate(saved.length ? 'settings.advanced_saved' : 'settings.advanced_no_changes')));
        } else {
          delete status.dataset.state;
        }
      }
      restoreFocus();
    },
  };
}
