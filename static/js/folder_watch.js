// folder_watch.js – 서재별 폴더 감시 상태 요약과 설정 대화상자.
// 문구는 화면 언어(scheduler.watch_*)로 적는다. 감시 상태는 서버의 status_code로 번역하고, 코드가 없거나
// 모르는 값(unknown)이면 서버가 만든 상태 문장(status)을 그대로 보여 준다. 오류(error)는 서버 문장 그대로다.
import { createErrorReference, errorReference, stripErrorReference } from './app_state.js';

function escape(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

// 번역이 없으면(키를 그대로 돌려주는 경우 포함) 기본 문구를 쓴다.
function watchText(key, fallback, values = {}) {
  const text = window.i18n?.t(key, values, fallback);
  return text && text !== key ? text : fallback;
}

function lastCheckText(lastCheck) {
  if (!lastCheck) return watchText('scheduler.watch_never', '아직 확인 전');
  const time = new Date(lastCheck * 1000).toLocaleString(window.i18n?.currentLang || undefined);
  return watchText('scheduler.watch_last_check', `최근 확인: ${time}`, { time });
}

const WATCH_STATUS_CODES = new Set([
  'disabled', 'waiting_for_first_check', 'baseline_saved', 'watching', 'settling', 'waiting_to_retry',
  'scan_scheduled', 'scan_pending_or_running', 'deletions_ignored', 'needs_configuration', 'watch_error',
]);

// 감시 상태 한 낱말. 꺼져 있으면 '꺼짐', 아는 코드면 화면 언어로, 아니면 서버 문장 그대로.
export function watchStatusText(watch) {
  if (!watch?.config?.enabled) return watchText('scheduler.watch_off', '꺼짐');
  const code = String(watch.status_code || '');
  if (WATCH_STATUS_CODES.has(code)) return watchText(`scheduler.watch_state_${code}`, watch.status || code);
  return watch.status || '';
}

export function watchSummary(watch) {
  if (!watch) return '';
  const enabled = watch.config?.enabled;
  const status = watchStatusText(watch);
  const title = watch.error || lastCheckText(watch.last_check);
  const warning = watch.error && enabled ? ' <span aria-hidden="true">⚠</span>' : '';
  return `<small class="folder-watch-summary" title="${escape(title)}">${escape(watchText('scheduler.watch_status', `폴더 감시: ${status}`, { status }))}${warning}</small>`;
}

const MODES = [
  ['auto', 'scheduler.watch_mode_auto', '자동 (로컬 이벤트 / NAS·Drive 목록 비교)'],
  ['local', 'scheduler.watch_mode_local', '로컬 이벤트 + 주기적 재확인'],
  ['poll', 'scheduler.watch_mode_poll', 'NAS / 마운트 목록 비교'],
  ['rclone', 'scheduler.watch_mode_rclone', 'rclone 원격 목록 비교'],
];

// 화면 언어가 바뀌면 전역 translateDOM이 data-i18n 문구를 바꾼다. 입력 중인 값은 그대로 남는다.
function label(key, fallback) {
  return `<span data-i18n="${key}">${escape(watchText(key, fallback))}</span>`;
}

function formMarkup(c, availableModes) {
  const modes = availableModes ? MODES.filter(([value]) => availableModes.includes(value)) : MODES;
  const remoteFields = modes.some(([value]) => value === 'rclone');
  return `<form class="folder-watch-form" novalidate>
      <h3 id="folder-watch-title" data-i18n="scheduler.watch_title">${escape(watchText('scheduler.watch_title', '폴더 감시'))}</h3>
      <label class="folder-watch-check"><input name="enabled" type="checkbox" ${c.enabled ? 'checked' : ''}> ${label('scheduler.watch_enabled', '이 서재 감시')}</label>
      <label>${label('scheduler.watch_mode', '감지 방식')} <select name="mode">
        ${modes.map(([value, key, fallback]) => {
          const textKey = availableModes && value === 'auto' ? 'scheduler.watch_postgresql_auto' : key;
          return `<option value="${value}" data-i18n="${textKey}">${escape(watchText(textKey, fallback))}</option>`;
        }).join('')}
      </select></label>
      <label>${label('scheduler.watch_interval', '확인 주기(초)')} <input name="interval" type="number" inputmode="numeric" min="10" max="86400" required value="${Number(c.interval)}"></label>
      <label>${label('scheduler.watch_settle', '변경 후 안정화 대기(초)')} <input name="settle" type="number" inputmode="numeric" min="10" max="3600" required value="${Number(c.settle)}"></label>
      ${remoteFields ? `<label>${label('scheduler.watch_remote', 'rclone 원격 경로')} <textarea name="rclone_remote" rows="2" placeholder="remote:books" aria-describedby="folder-watch-remote-help" translate="no">${escape(c.rclone_remote)}</textarea></label>
      <small id="folder-watch-remote-help" data-i18n="scheduler.watch_remote_help">${escape(watchText('scheduler.watch_remote_help', '자동 방식은 rclone 마운트의 여러 경로도 자동으로 연결합니다. 수동 rclone 방식은 서재 경로 순서대로 원격 경로를 한 줄에 하나씩 입력하세요. 공개 Drive 폴더는 서버의 API 키를 사용합니다.'))}</small>` : ''}
      <label class="folder-watch-check"><input name="reflect_deletions" type="checkbox" aria-describedby="folder-watch-deletions-help" ${c.reflect_deletions ? 'checked' : ''}> ${label('scheduler.watch_deletions', '사라진 도서를 서재 휴지통으로 이동')}</label>
      <small id="folder-watch-deletions-help" data-i18n="scheduler.watch_deletions_help">${escape(watchText('scheduler.watch_deletions_help', '원본 파일은 삭제하지 않습니다. 전체 또는 대량 누락은 연결 장애로 보고 보류합니다. 처음 켤 때는 기준 목록만 저장합니다.'))}</small>
      <p class="folder-watch-status" data-role="folder-watch-status" role="status"></p>
      <div class="folder-watch-error" data-role="folder-watch-error" role="alert" hidden></div>
      <div class="folder-watch-actions"><button class="btn-toggle" type="button" data-close data-i18n="common.close">${escape(watchText('common.close', '닫기'))}</button><button class="btn-toggle active" type="submit" data-i18n="common.save">${escape(watchText('common.save', '저장'))}</button></div>
    </form>`;
}

function failureMessage(data, key, fallback) {
  const reference = errorReference(data);
  const detail = stripErrorReference(String(data?.error || ''), reference);
  const message = watchText(key, fallback);
  return { text: detail ? `${message} ${detail}` : message, reference };
}

function showFailure(box, failure) {
  box.replaceChildren();
  const text = document.createElement('p');
  text.textContent = failure.text;
  box.append(text);
  if (failure.reference) box.append(createErrorReference(failure.reference));
  box.hidden = false;
}

// 상태 줄(감시 상태 · 최근 확인 · 서버 오류)은 언어가 바뀌면 다시 쓴다.
function renderStatus(form, watch) {
  const status = form.querySelector('[data-role="folder-watch-status"]');
  const lines = [watchStatusText(watch), lastCheckText(watch.last_check)];
  if (watch.error) lines.push(watch.error);
  status.textContent = lines.filter(Boolean).join('\n');
}

export async function openFolderWatch(libraryId, type, onSaved) {
  document.getElementById('folder-watch-dialog')?.close();
  document.getElementById('folder-watch-dialog')?.remove();
  const opener = document.activeElement instanceof HTMLElement && document.activeElement !== document.body
    ? document.activeElement : null;
  const dialog = document.createElement('dialog');
  dialog.id = 'folder-watch-dialog';
  dialog.className = 'folder-watch-dialog';
  dialog.setAttribute('aria-labelledby', 'folder-watch-title');
  let watchState = null;
  const onLanguage = () => {
    const form = dialog.querySelector('form');
    if (form && watchState) renderStatus(form, watchState);
  };
  // 닫히면 연 버튼으로 돌아간다. 저장 뒤 행이 다시 그려져 버튼이 바뀌었으면 같은 서재의 새 버튼을 찾는다.
  dialog.addEventListener('close', () => {
    window.removeEventListener('kiwiki_language_changed', onLanguage);
    dialog.remove();
    const target = opener?.isConnected ? opener
      : document.querySelector(`[data-role="folder-watch-settings"][data-library-id="${CSS.escape(String(libraryId))}"]`);
    if (target && (document.activeElement === document.body || !document.activeElement)) target.focus({ preventScroll: true });
  });
  window.addEventListener('kiwiki_language_changed', onLanguage);
  dialog.innerHTML = `<h3 id="folder-watch-title" data-i18n="scheduler.watch_settings">${escape(watchText('scheduler.watch_settings', '폴더 감시 설정'))}</h3>
    <p data-role="folder-watch-loading" role="status" data-i18n="scheduler.watch_loading">${escape(watchText('scheduler.watch_loading', '폴더 감시 설정을 불러오는 중…'))}</p>
    <div class="folder-watch-error" data-role="folder-watch-error" role="alert" hidden></div>
    <div class="folder-watch-actions"><button class="btn-toggle active" type="button" data-close data-i18n="common.close">${escape(watchText('common.close', '닫기'))}</button></div>`;
  dialog.querySelector('[data-close]').onclick = () => dialog.close();
  document.body.append(dialog);
  dialog.showModal();
  const url = `/api/media/libraries/${libraryId}/watch?type=${encodeURIComponent(type)}`;
  let data = null;
  try {
    const response = await fetch(url, {cache: 'no-store'});
    data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) throw data;
  } catch (failure) {
    if (!dialog.isConnected) return;
    dialog.querySelector('[data-role="folder-watch-loading"]').hidden = true;
    showFailure(dialog.querySelector('[data-role="folder-watch-error"]'),
      failureMessage(failure instanceof Error ? {} : failure, 'scheduler.watch_load_failed', '폴더 감시 설정을 불러오지 못했습니다.'));
    return;
  }
  if (!dialog.isConnected) return;
  watchState = data.watch;
  const hadFocus = dialog.contains(document.activeElement);
  dialog.innerHTML = formMarkup(data.watch.config, data.watch.available_modes);
  const form = dialog.querySelector('form');
  form.elements.mode.value = data.watch.config.mode;
  renderStatus(form, data.watch);
  form.querySelector('[data-close]').onclick = () => dialog.close();
  // 불러오는 동안 닫기 단추에 있던 포커스를 새 양식의 첫 칸으로 옮긴다.
  if (hadFocus || !dialog.contains(document.activeElement)) form.elements.enabled.focus();
  const errorBox = form.querySelector('[data-role="folder-watch-error"]');
  form.onsubmit = async event => {
    event.preventDefault();
    errorBox.hidden = true;
    const invalid = Array.from(form.elements).find(el => el.willValidate && !el.checkValidity());
    if (invalid) {
      invalid.reportValidity();
      invalid.focus();
      return;
    }
    const submit = form.querySelector('[type=submit]');
    const keepFocus = document.activeElement;
    submit.disabled = true;
    form.setAttribute('aria-busy', 'true');
    let saved = false;
    try {
      const body = {enabled: form.elements.enabled.checked, mode: form.elements.mode.value,
        interval: Number(form.elements.interval.value), settle: Number(form.elements.settle.value),
        reflect_deletions: form.elements.reflect_deletions.checked, rclone_remote: form.elements.rclone_remote?.value || ''};
      const res = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      const result = await res.json().catch(() => ({}));
      if (!res.ok || !result.success) {
        showFailure(errorBox, failureMessage(result, 'scheduler.watch_save_failed', '폴더 감시 설정을 저장하지 못했습니다.'));
      } else {
        saved = true;
      }
    } catch (_) {
      showFailure(errorBox, failureMessage({}, 'scheduler.watch_save_failed', '폴더 감시 설정을 저장하지 못했습니다.'));
    } finally {
      submit.disabled = false;
      form.removeAttribute('aria-busy');
    }
    if (saved) {
      dialog.close();
      onSaved?.();
      return;
    }
    // 단추가 잠시 꺼지며 잃은 포커스를 되돌린다.
    if (dialog.isConnected && !dialog.contains(document.activeElement)) (keepFocus?.isConnected ? keepFocus : submit).focus();
  };
}
