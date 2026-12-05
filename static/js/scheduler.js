// scheduler.js – 라이브러리 스케줄 목록 로딩 및 관리 UI 전용 모듈
import { state } from './state.js';
import { openFolderWatch, watchSummary } from './folder_watch.js';
import * as api from './api.js';
import { bindFloatingMenuOutsideClose, hideFloatingMenu, positionMenuAtElement } from './context_menu_manager.js';
import { hydrateCronHelperFromCron, onCronHelperModeChange, updateCronHelperSummary, applyCronHelperToInput, localizeCronHelper } from './cron_helper.js';
import { parseServerDateTime, formatRelativeTime, formatUtcOffset, zoneOffsetMinutes } from './utils/time.js';
import { errorReference, stripErrorReference } from './app_state.js';

// 번역이 없으면(키를 그대로 돌려주는 경우 포함) 기본 문구를 쓴다.
function schedText(key, fallback, values = {}) {
  const text = window.i18n?.t(key, values, fallback);
  return text && text !== key ? text : fallback;
}

// 서버 실패 응답의 문구와 문의 번호. 문구 끝의 번호를 떼어 번호가 한 번만 보이게 한다.
function failureDetail(data, fallback = '') {
  const reference = errorReference(data);
  return { reference, message: stripErrorReference(data?.error, reference) || fallback };
}

function withReference(message, reference) {
  return reference ? `${message}\n${schedText('common.error_reference_label', '문의 번호')}: ${reference}` : message;
}

// 포커스가 갈 곳을 잃었는지(body이거나 화면에서 사라진 요소).
function focusIsLost() {
  const active = document.activeElement;
  return !active || active === document.body || !active.isConnected || active.getClientRects().length === 0;
}

function buildStatusBadge(scanStatus) {
  if (scanStatus === 'scanning') {
    return `<span class="badge-scan-status scanning"><i aria-hidden="true" class="fa-solid fa-circle-notch fa-spin"></i> ${i18n.t('settings.status_scanning')}</span>`;
  }
  if (scanStatus === 'failed') {
    return `<span class="badge-scan-status failed">${i18n.t('settings.status_failed')}</span>`;
  }
  return `<span class="badge-scan-status ready">${i18n.t('settings.status_ready')}</span>`;
}

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatLastScan(value) {
  const scannedAt = parseServerDateTime(value);
  if (!scannedAt) {
    return {
      relative: i18n.t('settings.scan_never') || '기록 없음',
      exact: i18n.t('settings.scan_never') || '기록 없음'
    };
  }

  const relative = formatRelativeTime(scannedAt);
  const pad = value => String(value).padStart(2, '0');
  // '3달 전' 옆에 펼쳐 보이는 시각이다. 해가 바뀌어도 헷갈리지 않게 연도까지 적는다(작업 메뉴의 '최근 스캔 시각'과 같은 표기).
  const exact = `${scannedAt.getFullYear()}-${pad(scannedAt.getMonth() + 1)}-${pad(scannedAt.getDate())} ${pad(scannedAt.getHours())}:${pad(scannedAt.getMinutes())}`;
  return {relative, exact};
}

function compactPath(path) {
  const normalized = String(path || '').replace(/\\/g, '/');
  const segments = normalized.split('/').filter(Boolean);
  if (segments.length <= 3) return normalized;
  return `…/${segments.slice(-3).join('/')}`;
}

function buildCompactPaths(physicalPath) {
  return String(physicalPath || '').split(/\r?\n/).filter(Boolean).map(path => {
    const fullPath = escapeHtml(path.trim());
    const shortPath = escapeHtml(compactPath(path.trim()));
    // 줄인 경로가 전체 경로와 다를 때만 펼칠 내용이 있다. 그때만 펼침 상태를 화면 낭독기에 알린다.
    const expandable = shortPath === fullPath ? '' : ' aria-expanded="false"';
    return `<button type="button" class="schedule-path-toggle" data-role="schedule-path-toggle" data-expanded="false"${expandable} data-short-path="${shortPath}" data-full-path="${fullPath}" title="${fullPath}">${shortPath}</button>`;
  }).join('');
}

// 스캔 정보 칸에 쓰는 문구. detail은 예전에 마우스를 올려야만 보이던 내용(자동 스캔 여부 · 정확한 시각)이다.
function describeLastScan(lastScannedAt, cronSchedule = '') {
  const scanInfo = formatLastScan(lastScannedAt);
  const hasSchedule = String(cronSchedule || '').trim().length > 0;
  const scheduleLabel = hasSchedule
    ? i18n.t('settings.scan_schedule_enabled')
    : i18n.t('settings.scan_schedule_disabled');
  return {
    hasSchedule,
    relative: scanInfo.relative,
    detail: `${scheduleLabel} · ${scanInfo.exact}`,
    // 버튼의 이름. 보이는 글자('3달 전')를 그대로 담고, 무엇의 시각인지 머리글 문구를 앞에 붙인다.
    name: `${i18n.t('settings.col_scan_info')}: ${scanInfo.relative}`,
  };
}

// 점과 '3달 전'은 버튼이다. 누르면(터치·Enter·Space) 바로 아래에 detail이 펼쳐진다. 마우스를 올리면 예전처럼 title로도 보인다.
function buildLastScanInfo(libraryId, lastScannedAt, cronSchedule = '') {
  const info = describeLastScan(lastScannedAt, cronSchedule);
  const detailId = `sched-scan-detail-${libraryId}`;
  return `<button type="button" class="schedule-scan-info" data-role="schedule-scan-toggle" aria-expanded="false" aria-controls="${detailId}" aria-label="${escapeHtml(info.name)}" title="${escapeHtml(info.detail)}"><span class="schedule-cron-dot ${info.hasSchedule ? 'enabled' : 'disabled'}" aria-hidden="true"></span><span class="schedule-scan-time">${escapeHtml(info.relative)}</span></button><span class="schedule-scan-detail" id="${detailId}" hidden>${escapeHtml(info.detail)}</span>`;
}

// 상태만 갱신할 때는 버튼을 새로 만들지 않고 글자만 바꾼다. 펼쳐 둔 내용과 버튼의 포커스가 그대로 남는다.
function refreshLastScanInfo(cell, libraryId, lastScannedAt, cronSchedule = '') {
  const button = cell.querySelector('[data-role="schedule-scan-toggle"]');
  const time = button?.querySelector('.schedule-scan-time');
  const dot = button?.querySelector('.schedule-cron-dot');
  const detail = cell.querySelector('.schedule-scan-detail');
  if (!time || !dot || !detail) {
    cell.innerHTML = buildLastScanInfo(libraryId, lastScannedAt, cronSchedule);
    return;
  }
  const info = describeLastScan(lastScannedAt, cronSchedule);
  const dotClass = `schedule-cron-dot ${info.hasSchedule ? 'enabled' : 'disabled'}`;
  if (dot.className !== dotClass) dot.className = dotClass;
  if (time.textContent !== info.relative) time.textContent = info.relative;
  if (detail.textContent !== info.detail) detail.textContent = info.detail;
  if (button.getAttribute('aria-label') !== info.name) button.setAttribute('aria-label', info.name);
  if (button.getAttribute('title') !== info.detail) button.setAttribute('title', info.detail);
}

export function toggleScheduleScanDetail(button) {
  const detail = document.getElementById(button.getAttribute('aria-controls') || '');
  if (!detail) return;
  const expand = button.getAttribute('aria-expanded') !== 'true';
  button.setAttribute('aria-expanded', String(expand));
  detail.hidden = !expand;
}

function isScheduleEnabled(lib) {
  return lib.schedule_enabled !== 0 && lib.schedule_enabled !== '0';
}

function buildScheduleRow(lib) {
  const statusBadge = buildStatusBadge(lib.scan_status);
  const safeNameAttr = escapeHtml(lib.name || '');
  const safeRcloneRcUrlAttr = escapeHtml(lib.rclone_rc_url || '');
  const safeCronScheduleAttr = escapeHtml(lib.cron_schedule || '');
  const lastScannedAt = lib.last_scanned_at || '-';

  const scheduleEnabled = isScheduleEnabled(lib);
  // 좁은 화면에서는 머리글 줄이 없으므로 스위치가 무엇을 켜고 끄는지 이름에 직접 담는다(예: "사용: 만화").
  const enabledLabel = escapeHtml(`${i18n.t('settings.col_schedule_enabled')}: ${lib.name || ''}`);

  return `
    <tr data-library-id="${lib.id}" data-library-type="${escapeHtml(state.currentLibraryType)}" class="${scheduleEnabled ? '' : 'schedule-row-disabled'}" style="border-bottom: 1px solid rgba(255,255,255,0.05); hover: background: rgba(255,255,255,0.02);">
      <td style="padding: 1rem; font-weight: 600; color: var(--app-text-primary);">${escapeHtml(lib.name)}<span data-watch-status>${watchSummary(lib.watch)}</span>${lib.watch ? `<button type="button" class="btn-toggle active" data-role="folder-watch-settings" data-library-id="${lib.id}" aria-label="${escapeHtml(`${schedText('scheduler.watch_settings', '폴더 감시 설정')}: ${lib.name || ''}`)}" style="margin-top:8px;min-height:32px;padding:0.35rem 0.65rem;font-size:0.75rem;white-space:nowrap">${escapeHtml(schedText('scheduler.watch_settings', '폴더 감시 설정'))}</button>` : ''}</td>
      <td class="schedule-path-cell">${buildCompactPaths(lib.physical_path)}</td>
      <td style="padding: 1rem; text-align: center;">
        <div style="position: relative; display: inline-block; width: 44px; height: 24px; vertical-align: middle;">
          <input type="checkbox" id="sched-enabled-${lib.id}" data-role="schedule-enabled-toggle" data-library-id="${lib.id}" aria-label="${enabledLabel}" ${scheduleEnabled ? 'checked' : ''} style="opacity: 0; width: 0; height: 0; position: absolute;">
          <label for="sched-enabled-${lib.id}" class="toggle-switch-slider" title="${escapeHtml(schedText('scheduler.toggle_title', '자동 스캔 사용 (직접 실행하는 스캔에는 영향 없음)'))}"></label>
        </div>
      </td>
      <td data-role="schedule-status" style="padding: 1rem; text-align: center;">${statusBadge}</td>
      <td data-role="schedule-scan-info" style="padding: 1rem; text-align: center;">${buildLastScanInfo(lib.id, lastScannedAt, lib.cron_schedule)}</td>
      <td style="padding: 1rem; text-align: center;">
        <button class="btn-toggle" data-role="schedule-config" data-library-id="${lib.id}" data-library-name="${safeNameAttr}" data-is-remote="${lib.is_remote || 0}" data-rclone-rc-url="${safeRcloneRcUrlAttr}" data-cron-schedule="${safeCronScheduleAttr}" data-vfs-refresh="${lib.vfs_refresh_before_scan || 0}" style="white-space: nowrap; padding: 0.3rem 0.6rem; font-size: 0.75rem; border-radius: 4px; display: inline-flex; align-items: center; gap: 0.2rem;" title="${escapeHtml(schedText('scheduler.config_title', '스캔 설정 열기'))}">
          <i class="fa-solid fa-gear" aria-hidden="true"></i> ${escapeHtml(schedText('settings.col_config', '설정'))}
        </button>
      </td>
      <td style="padding: 1rem; text-align: center;">
        <button class="btn-toggle active" data-role="schedule-action" data-library-id="${lib.id}" data-library-name="${escapeHtml(lib.name)}" data-last-scanned-at="${lastScannedAt}" aria-haspopup="menu" aria-expanded="false" style="white-space: nowrap; padding: 0.3rem 0.6rem; font-size: 0.75rem; border-radius: 4px; display: inline-flex; align-items: center; gap: 0.2rem;" title="${escapeHtml(schedText('scheduler.action_title', '작업 메뉴 열기'))}">
          ${escapeHtml(schedText('settings.col_action', '작업'))} <i class="fa-solid fa-chevron-down" style="font-size: 0.65rem;" aria-hidden="true"></i>
        </button>
      </td>
    </tr>
  `;
}

async function onScheduleEnabledToggle(checkbox) {
  const libraryId = Number.parseInt(checkbox.dataset.libraryId || '', 10);
  if (!Number.isFinite(libraryId) || libraryId <= 0) return;

  const enabled = checkbox.checked;
  const row = checkbox.closest('tr[data-library-id]');
  // 요청 중에는 스위치를 잠근다. 잠긴 요소는 포커스를 잃으므로 끝나면 같은 스위치로 돌려놓는다.
  const hadFocus = document.activeElement === checkbox;
  checkbox.disabled = true;
  try {
    let res;
    try {
      res = await api.updateLibraryScheduleEnabled(row.dataset.libraryType, libraryId, enabled);
    } catch (_) {
      res = { success: false, error: schedText('scheduler.server_error', '서버 연결 중 오류가 발생했습니다.') };
    }
    if (!res || !res.success) {
      // 실패 시 체크박스를 원래 상태로 되돌림 (서버 상태와 UI 불일치 방지)
      checkbox.checked = !enabled;
      const { message, reference } = failureDetail(res, schedText('scheduler.server_error', '서버 연결 중 오류가 발생했습니다.'));
      if (typeof window.showToast === 'function') {
        window.showToast(withReference(schedText('scheduler.toggle_enabled_fail', `스케줄 사용 여부 변경 실패: ${message}`, { error: message }), reference), 'error');
      }
    } else {
      row.classList.toggle('schedule-row-disabled', !enabled);
    }
  } finally {
    if (row.isConnected && row.dataset.libraryType === state.currentLibraryType) ++scheduleRequest;
    checkbox.disabled = false;
    if (hadFocus && checkbox.isConnected && focusIsLost()) checkbox.focus({ preventScroll: true });
  }
}

function initScheduleActionDelegation() {
  if (window.__scheduleActionDelegationBound) return;

  document.addEventListener('click', (event) => {
    const watchButton = event.target.closest?.('[data-role="folder-watch-settings"]');
    if (watchButton) {
      event.preventDefault();event.stopImmediatePropagation();
      openFolderWatch(Number(watchButton.dataset.libraryId), watchButton.closest('tr').dataset.libraryType, loadLibrarySchedules);
      return;
    }
    const configBtn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('button[data-role="schedule-config"]')
      : null;
    if (configBtn) {
      event.preventDefault();
      event.stopPropagation();
      if (typeof event.stopImmediatePropagation === 'function') {
        event.stopImmediatePropagation();
      }

      const libraryId = Number.parseInt(configBtn.dataset.libraryId || '', 10);
      if (!Number.isFinite(libraryId) || libraryId <= 0) return;
      openScanSettingsModal(
        libraryId,
        String(configBtn.dataset.libraryName || '').trim(),
        Number.parseInt(configBtn.dataset.isRemote || '0', 10) || 0,
        String(configBtn.dataset.rcloneRcUrl || ''),
        String(configBtn.dataset.cronSchedule || ''),
        Number.parseInt(configBtn.dataset.vfsRefresh || '0', 10) || 0,
        configBtn.closest('tr').dataset.libraryType
      );
      return;
    }

    const btn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('button[data-role="schedule-action"]')
      : null;
    if (btn) {
      event.preventDefault();
      event.stopPropagation();
      if (typeof event.stopImmediatePropagation === 'function') {
        event.stopImmediatePropagation();
      }

      const libraryId = Number.parseInt(btn.dataset.libraryId || '', 10);
      const libraryName = String(btn.dataset.libraryName || '').trim();
      if (!Number.isFinite(libraryId) || libraryId <= 0) return;

      showScheduleActionMenuFromButton(btn, libraryId, libraryName);
      return;
    }

    const pathBtn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="schedule-path-toggle"]')
      : null;
    if (pathBtn) {
      event.preventDefault();
      toggleSchedulePath(pathBtn);
      return;
    }

    const scanBtn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="schedule-scan-toggle"]')
      : null;
    if (scanBtn) {
      event.preventDefault();
      toggleScheduleScanDetail(scanBtn);
      return;
    }

    const staticAction = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="schedule-scan-all"], [data-role="schedule-apply-helper"], [data-role="schedule-modal-close"], [data-role="schedule-modal-save"]')
      : null;
    if (!staticAction) return;

    event.preventDefault();
    event.stopPropagation();
    if (typeof event.stopImmediatePropagation === 'function') {
      event.stopImmediatePropagation();
    }

    const actionRole = staticAction.getAttribute('data-role');
    if (actionRole === 'schedule-scan-all') {
      runAllLibrariesScanNow(false);
      return;
    }
    if (actionRole === 'schedule-apply-helper') {
      applyCronHelperToInput();
      return;
    }
    if (actionRole === 'schedule-modal-close') {
      closeScanSettingsModal();
      return;
    }
    if (actionRole === 'schedule-modal-save') {
      saveScanSettingsFromModal();
    }
  }, true);

  document.addEventListener('change', (event) => {
    const target = event && event.target;
    if (!target || !(target.matches instanceof Function)) return;

    if (target.matches('[data-role="schedule-helper-mode"]')) {
      onCronHelperModeChange();
      return;
    }
    if (target.matches('[data-role="schedule-helper-weekday"]')) {
      updateCronHelperSummary();
    }
    if (target.matches('[data-role="schedule-enabled-toggle"]')) {
      onScheduleEnabledToggle(target);
    }
  }, true);

  document.addEventListener('input', (event) => {
    const target = event && event.target;
    if (!target || !(target.matches instanceof Function)) return;

    if (target.matches('[data-role="schedule-helper-time"], [data-role="schedule-helper-monthday"]')) {
      updateCronHelperSummary();
    }
  }, true);

  // '작업' 버튼에서 아래·위 화살표를 누르면 메뉴가 열리고 첫(마지막) 항목에 포커스가 간다. Enter·Space는 버튼의 클릭으로 열린다.
  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const btn = event.target && typeof event.target.closest === 'function'
      ? event.target.closest('button[data-role="schedule-action"]')
      : null;
    if (!btn) return;
    const libraryId = Number.parseInt(btn.dataset.libraryId || '', 10);
    if (!Number.isFinite(libraryId) || libraryId <= 0) return;
    event.preventDefault();
    showScheduleActionMenuFromButton(btn, libraryId, String(btn.dataset.libraryName || '').trim(),
      {focus: event.key === 'ArrowUp' ? 'last' : 'first'});
  });

  // 언어를 바꾸면 행 안의 상태·버튼 문구도 새 언어로 다시 그린다(탭이 열려 있을 때만 조회한다).
  window.addEventListener('bookoasis_language_changed', () => {
    refreshLibraryScheduleStatuses().catch(() => {});
    refreshScanSettingsLanguage();
  });

  window.__scheduleActionDelegationBound = true;

  bindFloatingMenuOutsideClose('schedule-action-context-menu', {
    eventTypes: ['click'],
    capture: true,
  });
}

// 환경설정 (스케줄 관리) 리스트 로드 및 렌더링
function setScheduleRefreshError(data = null) {
  const notice = document.getElementById('schedule-refresh-status');
  if (!notice) return;
  notice.hidden = !data;
  notice.textContent = data
    ? `${i18n.t('scheduler.refresh_unavailable', {}, '스케줄 상태를 갱신하지 못했습니다. 기존 표시를 유지하며 잠시 후 다시 확인합니다.')}${data.http_status ? ` (HTTP ${data.http_status})` : ''}`
    : '';
}

let scheduleRequest = 0;
let renderedConfiguration = null;

function scheduleTabIsOpen() {
  return document.getElementById('settings-tab-schedule')?.classList.contains('active')
    && document.getElementById('library-settings-view')?.getClientRects().length > 0;
}

function renderSchedules(container, libraries) {
  // Rebuild when the editor's values, row order or display language change. Status-only polling
  // leaves focus, an expanded path, and an in-flight toggle on their DOM nodes.
  const configuration = JSON.stringify([i18n.currentLang, libraries.map(lib => [
    lib.id, lib.name, lib.physical_path, lib.is_remote, lib.cron_schedule,
    lib.rclone_rc_url, lib.vfs_refresh_before_scan, Boolean(lib.watch),
  ])]);
  if (configuration !== renderedConfiguration) {
    // 행을 새로 그리면 버튼도 새로 만들어진다. 포커스가 행 안의 버튼에 있었거나(저장 뒤 대화상자가 돌려준 포커스 포함)
    // 다시 그리는 동안 갈 곳을 잃으면, 같은 서재의 같은 버튼으로 옮긴다.
    const active = document.activeElement;
    const focusedControl = container.contains(active) ? active.closest('[data-role]') : null;
    const focusKey = focusedControl
      ? [focusedControl.dataset.role, focusedControl.closest('tr[data-library-id]')?.dataset.libraryId]
      : null;
    container.innerHTML = libraries.length ? libraries.map(buildScheduleRow).join('')
      : `<tr><td colspan="7" style="text-align:center; padding:2rem;">${i18n.t('settings.no_categories')}</td></tr>`;
    renderedConfiguration = configuration;
    if (focusKey && focusKey[1] && focusIsLost()) {
      container.querySelector(`tr[data-library-id="${CSS.escape(focusKey[1])}"] [data-role="${CSS.escape(focusKey[0])}"]`)
        ?.focus({ preventScroll: true });
    }
    // 작업 메뉴가 열린 채로 행을 새로 그렸으면 새 '작업' 버튼에 열림 상태를 다시 적는다(행이 사라졌으면 메뉴를 닫는다).
    syncScheduleMenuState();
    return;
  }

  for (const [index, lib] of libraries.entries()) {
    const row = container.rows[index];
    const checkbox = row.querySelector('[data-role="schedule-enabled-toggle"]');
    if (!checkbox.disabled) {
      checkbox.checked = isScheduleEnabled(lib);
      row.classList.toggle('schedule-row-disabled', !checkbox.checked);
    }
    row.querySelector('[data-watch-status]').innerHTML = watchSummary(lib.watch);
    const statusCell = row.querySelector('[data-role="schedule-status"]');
    const badge = buildStatusBadge(lib.scan_status);
    if (statusCell.innerHTML !== badge) statusCell.innerHTML = badge;
    refreshLastScanInfo(row.querySelector('[data-role="schedule-scan-info"]'), lib.id,
      lib.last_scanned_at || '-', lib.cron_schedule);
    row.querySelector('[data-role="schedule-action"]').dataset.lastScannedAt = lib.last_scanned_at || '-';
  }
}

async function fetchAndRenderSchedules(visibleOnly) {
  initScheduleActionDelegation();
  const container = document.getElementById('settings-libraries-list');
  if (!container || (visibleOnly && !scheduleTabIsOpen())) return;
  const type = state.currentLibraryType;
  const request = ++scheduleRequest;
  if (container.dataset.libraryType !== type) {
    container.dataset.libraryType = type;
    renderedConfiguration = null;
    // 다른 종류의 서재 목록으로 바뀐다. 번호가 같은 서재가 있을 수 있으므로 열려 있던 작업 메뉴는 닫는다.
    closeScheduleMenu();
    container.innerHTML = `<tr><td colspan="7">${i18n.t('settings.loading_schedules')}</td></tr>`;
    setScheduleRefreshError();
  }
  const data = await api.fetchLibrarySchedules(type);
  if (request !== scheduleRequest || type !== state.currentLibraryType || !container.isConnected
      || (visibleOnly && !scheduleTabIsOpen())) return;
  setScheduleRefreshError(data.success ? null : data);
  if (data.success) {
    renderSchedules(container, data.libraries);
  } else if (renderedConfiguration === null) {
    container.replaceChildren();
  }
}

export function loadLibrarySchedules() {
  return fetchAndRenderSchedules(false);
}

export function refreshLibraryScheduleStatuses() {
  return fetchAndRenderSchedules(true);
}
window.refreshLibraryScheduleStatuses = refreshLibraryScheduleStatuses;

export function toggleSchedulePath(button) {
  const expanded = button.dataset.expanded === 'true';
  button.dataset.expanded = String(!expanded);
  if (button.hasAttribute('aria-expanded')) button.setAttribute('aria-expanded', String(!expanded));
  button.textContent = expanded ? button.dataset.shortPath : button.dataset.fullPath;
}
window.toggleSchedulePath = toggleSchedulePath;

// 스케줄 저장 (모달 등에서 범용 호출 가능한 헬퍼)
export async function saveLibrarySchedule(libraryId, cronVal, vfsRefresh, rcloneRcVal, name = '', type = state.currentLibraryType) {
  try {
    const data = await api.updateLibrarySchedule(type, libraryId, cronVal, vfsRefresh, rcloneRcVal);
    if (data.success) {
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('scheduler.save_success', {name: name}), 'success');
      } else {
        alert(i18n.t('scheduler.save_done'));
      }
      loadLibrarySchedules();
      if (typeof window.loadLibraries === 'function') {
        window.loadLibraries();
      }
      return true;
    } else {
      const { message, reference } = failureDetail(data, schedText('scheduler.server_error', '서버 연결 중 오류가 발생했습니다.'));
      alert(withReference(schedText('scheduler.save_fail', `스케줄 변경 실패: ${message}`, { error: message }), reference));
      return false;
    }
  } catch (e) {
    console.error('스케줄 변경 API 요청 에러:', e);
    alert(schedText('scheduler.server_error', '서버 연결 중 오류가 발생했습니다.'));
    return false;
  }
}

// 즉시스캔 실행
export async function runLibraryScanNow(libraryId, name, force = false, type = state.currentLibraryType) {
  try {
    const data = await api.triggerLibraryScan(type, libraryId, force);
    if (data.success) {
      const modeText = force ? i18n.t('scheduler.scan_force') : i18n.t('scheduler.scan_incremental');
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('scheduler.scan_req_success', {name: name, modeText: modeText}), 'success');
      } else {
        alert(i18n.t('scheduler.scan_req_done', {modeText: modeText}));
      }
      loadLibrarySchedules();
    } else {
      alert(i18n.t('scheduler.scan_fail', {error: data.error}));
    }
  } catch (e) {
    console.error('즉시 스캔 API 요청 에러:', e);
    alert(i18n.t('scheduler.server_error'));
  }
}

// 일괄 스캔 즉시 실행
export async function runAllLibrariesScanNow(force = false) {
  try {
    const data = await api.triggerAllLibrariesScan(state.currentLibraryType, force);
    if (data.success) {
      if (typeof window.showToast === 'function') {
        window.showToast(data.message, 'success');
      } else {
        alert(data.message);
      }
      loadLibrarySchedules();
    } else {
      alert(i18n.t('scheduler.scan_fail', {error: data.error}));
    }
  } catch (e) {
    console.error('일괄 스캔 API 요청 에러:', e);
    alert(i18n.t('scheduler.server_error'));
  }
}

// HTML 인라인 리스너와의 연동을 위해 글로벌 바인딩
window.runAllLibrariesScanNow = runAllLibrariesScanNow;

// ── 작업 메뉴 ────────────────────────────────────────────────────────────────
// '작업' 버튼이 여는 메뉴(templates/components/context_menus.html의 #schedule-action-context-menu)를
// 키보드와 화면 낭독기로도 쓰게 한다. 그 템플릿은 여러 메뉴가 함께 쓰므로 고치지 않고, 역할과 포커스는 여기서 붙인다.
//
// 메뉴를 연 '작업' 버튼. 행이 다시 그려지면 버튼이 새로 만들어지므로 서재 번호도 기억해 두었다가 다시 찾는다.
const scheduleMenu = {anchor: null, libraryId: null};

function scheduleMenuElement() {
  return document.getElementById('schedule-action-context-menu');
}

function scheduleMenuItems(menu) {
  return Array.from(menu.querySelectorAll('.context-menu-item'));
}

function scheduleMenuAnchor() {
  if (scheduleMenu.anchor?.isConnected) return scheduleMenu.anchor;
  if (scheduleMenu.libraryId == null) return null;
  scheduleMenu.anchor = document.querySelector(
    `#settings-libraries-list button[data-role="schedule-action"][data-library-id="${scheduleMenu.libraryId}"]`);
  return scheduleMenu.anchor;
}

// 메뉴가 열려 있는지를 '작업' 버튼의 aria-expanded에 적는다.
// 메뉴는 바깥을 누르거나 다른 메뉴가 열릴 때도 닫히므로(style.display), 메뉴의 style이 바뀔 때마다 다시 맞춘다.
function syncScheduleMenuState() {
  const menu = scheduleMenuElement();
  const open = Boolean(menu) && menu.style.display !== 'none';
  const anchor = open ? scheduleMenuAnchor() : null;
  for (const button of document.querySelectorAll('button[data-role="schedule-action"][aria-expanded="true"]')) {
    if (button !== anchor) button.setAttribute('aria-expanded', 'false');
  }
  if (anchor) {
    if (anchor.getAttribute('aria-expanded') !== 'true') anchor.setAttribute('aria-expanded', 'true');
  } else if (open && menu.dataset.keyboardReady === '1') {
    // 메뉴를 연 서재의 행이 사라졌다. 고를 대상이 없는 메뉴를 남겨 두지 않는다.
    hideFloatingMenu(menu);
  }
}

// restoreFocus: 메뉴 안에서 닫았을 때(항목 선택, 닫기, Esc, Tab) 포커스를 '작업' 버튼으로 돌려놓는다.
// 바깥을 눌러 닫힐 때는 누른 곳이 포커스를 가져가므로 건드리지 않는다.
function closeScheduleMenu({restoreFocus = false} = {}) {
  const menu = scheduleMenuElement();
  if (!menu) return;
  const anchor = menu.style.display !== 'none' ? scheduleMenuAnchor() : null;
  hideFloatingMenu(menu);
  syncScheduleMenuState();
  if (restoreFocus && anchor) anchor.focus();
}

function focusScheduleMenuItem(menu, index) {
  const items = scheduleMenuItems(menu);
  if (!items.length) return;
  items[((index % items.length) + items.length) % items.length].focus({preventScroll: true});
}

// Space는 뗄 때 고른다. 누를 때 고르면 포커스가 '작업' 버튼으로 돌아간 뒤의 keyup이 그 버튼을 다시 누를 수 있다.
let scheduleMenuSpaceItem = null;

function onScheduleMenuKeydown(event) {
  if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
  const menu = event.currentTarget;
  const items = scheduleMenuItems(menu);
  const current = items.indexOf(document.activeElement);
  switch (event.key) {
    case 'ArrowDown':
      focusScheduleMenuItem(menu, current + 1);
      break;
    case 'ArrowUp':
      focusScheduleMenuItem(menu, current < 0 ? -1 : current - 1);
      break;
    case 'Home':
      focusScheduleMenuItem(menu, 0);
      break;
    case 'End':
      focusScheduleMenuItem(menu, -1);
      break;
    case 'Enter':
      // 키를 누르고 있어 되풀이되는 입력으로는 고르지 않는다(메뉴를 연 Enter가 곧바로 첫 항목을 고르지 않게).
      if (!event.repeat && current >= 0) items[current].click();
      break;
    case ' ':
      scheduleMenuSpaceItem = current >= 0 ? items[current] : null;
      break;
    case 'Escape':
      closeScheduleMenu({restoreFocus: true});
      break;
    case 'Tab':
      // 메뉴를 닫고 포커스를 '작업' 버튼에 돌려놓는다. 기본 동작은 막지 않으므로 브라우저가 거기서 다음(이전) 요소로 옮긴다.
      closeScheduleMenu({restoreFocus: true});
      return;
    default:
      return;
  }
  // 페이지 스크롤이나 다른 단축키(Esc로 닫히는 다른 창)로 이어지지 않게 한다.
  event.preventDefault();
  event.stopPropagation();
}

function onScheduleMenuKeyup(event) {
  if (event.key !== ' ') return;
  const item = scheduleMenuSpaceItem;
  scheduleMenuSpaceItem = null;
  if (!item || item !== document.activeElement) return;
  event.preventDefault();
  event.stopPropagation();
  item.click();
}

// 한 번만: 목록과 항목에 메뉴 역할을 적고 키보드 조작을 건다.
function prepareScheduleMenu(menu) {
  if (menu.dataset.keyboardReady === '1') return;
  menu.dataset.keyboardReady = '1';
  const list = menu.querySelector('.context-menu-list');
  const header = menu.querySelector('.context-menu-header');
  if (header && !header.id) header.id = 'schedule-action-menu-header';
  if (list) {
    list.setAttribute('role', 'menu');
    // 머리글의 '최근 스캔 시각'을 메뉴의 설명으로 읽어 준다.
    if (header) list.setAttribute('aria-describedby', header.id);
  }
  for (const item of scheduleMenuItems(menu)) {
    item.setAttribute('role', 'menuitem');
    item.tabIndex = -1;
  }
  for (const icon of menu.querySelectorAll('i')) icon.setAttribute('aria-hidden', 'true');
  menu.addEventListener('keydown', onScheduleMenuKeydown);
  menu.addEventListener('keyup', onScheduleMenuKeyup);
  new MutationObserver(syncScheduleMenuState).observe(menu, {attributes: true, attributeFilter: ['style']});
}

// focus: 처음 포커스를 둘 항목. 'first'(기본) 또는 'last'(위 화살표로 열었을 때).
export function showScheduleActionMenuFromButton(anchorEl, libraryId, name, {focus = 'first'} = {}) {
  if (!anchorEl) return;

  const type = anchorEl.closest('tr[data-library-type]')?.dataset.libraryType || state.currentLibraryType;

  const menu = scheduleMenuElement();
  if (!menu) return;
  prepareScheduleMenu(menu);

  const lastScannedAt = anchorEl.dataset?.lastScannedAt || '-';

  const lastScanEl = document.getElementById('schedule-action-last-scan');
  if (lastScanEl) {
    lastScanEl.textContent = lastScannedAt || '-';
  }
  // 어느 서재의 메뉴인지 이름에 담는다(예: "작업: 만화").
  menu.querySelector('.context-menu-list')?.setAttribute('aria-label', `${i18n.t('settings.col_action') || '작업'}: ${name}`);

  const choose = force => () => {
    closeScheduleMenu({restoreFocus: true});
    runLibraryScanNow(libraryId, name, force, type);
  };
  document.getElementById('schedule-action-scan').onclick = choose(false);
  document.getElementById('schedule-action-force').onclick = choose(true);
  document.getElementById('schedule-action-close').onclick = () => {
    closeScheduleMenu({restoreFocus: true});
  };

  scheduleMenu.anchor = anchorEl;
  scheduleMenu.libraryId = libraryId;
  scheduleMenuSpaceItem = null;
  positionMenuAtElement(menu, anchorEl, { zIndex: 20070 });
  syncScheduleMenuState();
  // 포커스를 메뉴의 항목으로 옮긴다. 화살표로 항목을 고를 수 있고, 예전처럼 '작업' 버튼에는 포커스가 남지 않는다
  // (터치 화면에서 포커스 잔상 때문에 다시 누른 것이 무시되던 경우를 줄이려던 blur()와 같은 효과).
  focusScheduleMenuItem(menu, focus === 'last' ? -1 : 0);
}
window.showScheduleActionMenuFromButton = showScheduleActionMenuFromButton;

// One library can be closed and reopened while an earlier save is still pending.
let scheduleEditorRevision = 0;

function setScheduleSaving(modal, saving) {
  modal.querySelector('fieldset').disabled = saving;
  modal.querySelector('[data-role="schedule-modal-save"]').disabled = saving;
  modal.setAttribute('aria-busy', String(saving));
}
export function openScanSettingsModal(libraryId, name, isRemote, rcloneRcUrl, cronSchedule, vfsRefresh, type = state.currentLibraryType) {
  const modal = document.getElementById('library-scan-settings-modal');
  if (!modal) return;

  ++scheduleEditorRevision;
  setScheduleSaving(modal, false);
  modal.dataset.libraryType = type;
  modal.dataset.libraryName = name;
  document.getElementById('scan-settings-library-id').value = libraryId;
  const cronInput = document.getElementById('scan-settings-cron');
  if (cronInput) {
    cronInput.value = cronSchedule;
    cronInput.oninput = () => {
      const modeEl = document.getElementById('scan-settings-helper-mode');
      if (modeEl && modeEl.value === 'custom') {
        updateCronHelperSummary();
      }
    };
  }
  localizeCronHelper();
  hydrateCronHelperFromCron(cronSchedule);
  renderScanSettingsTitle(modal);
  showServerTimeZone(modal);

  const rcloneContainer = document.getElementById('scan-settings-rclone-container');
  if (isRemote === 1) {
    rcloneContainer.innerHTML = `
      <input type="text" id="scan-settings-rclone" class="form-control" style="width: 100%; box-sizing: border-box; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); color: var(--app-text-primary); padding: 0.5rem 0.8rem; border-radius: 6px;" value="${escapeHtml(rcloneRcUrl)}" data-i18n-placeholder="scheduler.rclone_placeholder" placeholder="${escapeHtml(schedText('scheduler.rclone_placeholder', '예: http://localhost:5572'))}" spellcheck="false" autocomplete="off">
    `;
  } else {
    rcloneContainer.innerHTML = `
      <span style="font-size: 0.88rem; color: var(--app-text-secondary);"><i class="fa-solid fa-ban" aria-hidden="true"></i> <span data-i18n="settings.not_required_local">${escapeHtml(schedText('settings.not_required_local', '불필요 (로컬)'))}</span></span>
    `;
  }

  const vfsContainer = document.getElementById('scan-settings-vfs-container');
  if (isRemote === 1) {
    const checked = vfsRefresh === 1 ? 'checked' : '';
    vfsContainer.innerHTML = `
      <div style="display: flex; align-items: center; gap: 0.4rem; font-size: 0.85rem; color: var(--app-accent-text); margin-top: 0.5rem;">
        <input type="checkbox" id="scan-settings-vfs-refresh" style="cursor: pointer; accent-color: var(--app-accent); width: auto;" ${checked}>
        <label for="scan-settings-vfs-refresh" style="cursor: pointer; margin: 0;" data-i18n="settings.vfs_refresh_before_scan">${escapeHtml(schedText('settings.vfs_refresh_before_scan', 'VFS 갱신 후 스캔'))}</label>
      </div>
    `;
  } else {
    vfsContainer.innerHTML = `
      <div style="font-size: 0.85rem; color: var(--app-text-secondary); margin-top: 0.5rem;">
        <i class="fa-solid fa-hard-drive" aria-hidden="true"></i> <span data-i18n="settings.local_storage">${escapeHtml(schedText('settings.local_storage', '로컬 스토리지'))}</span>
      </div>
    `;
  }

  modal.style.display = 'flex';
}
window.openScanSettingsModal = openScanSettingsModal;

// 대화상자 제목: "<서재 이름> 스캔 설정". 서재 이름은 글자로만 넣는다(예전에는 innerHTML로 조립했다).
function renderScanSettingsTitle(modal) {
  const title = modal.querySelector('[data-role="scan-settings-title-text"]');
  if (!title) return;
  title.removeAttribute('data-i18n');
  title.textContent = schedText('scheduler.scan_settings_title', `${modal.dataset.libraryName || ''} 스캔 설정`, { name: modal.dataset.libraryName || '' });
}

// 실행 시각 안내: "서버 시간대 Asia/Seoul(UTC+09:00) 기준으로 실행합니다." 시간대는 일반 설정의 TIMEZONE이다
// (없으면 서버와 같이 UTC, services/scheduler_service.py stored_scan_timezone). 대화상자를 열 때마다 다시 읽어
// 일반 설정에서 바꾼 값이 바로 보이게 한다. 읽지 못하면 시간대 이름 없이 '서버 시간대 기준'만 남긴다.
let serverTimeZone = '';
let timeZoneRequest = 0;

function renderServerTimeZoneHint(modal) {
  const hint = modal.querySelector('#scan-settings-helper-tz');
  if (!hint) return;
  if (!serverTimeZone) {
    hint.setAttribute('data-i18n', 'scheduler.run_time_zone_pending');
    hint.textContent = schedText('scheduler.run_time_zone_pending', '서버 시간대를 기준으로 실행합니다.');
    return;
  }
  const offset = zoneOffsetMinutes(new Date(), serverTimeZone);
  // 설정 위치는 설정 메뉴의 이름 그대로 적는다: 고급 › 일반 설정 › 예약 실행 시간대.
  const setting = [
    schedText('settings.group_advanced', '고급'),
    schedText('settings.tab_general', '일반 설정'),
    schedText('settings.timezone_label', '예약 실행 시간대'),
  ].join(' › ');
  // 시간대 이름이 UTC면 "UTC (UTC)"가 되지 않게 오프셋을 숫자로 적는다.
  const offsetText = offset === null ? '?' : (offset === 0 ? 'UTC+00:00' : formatUtcOffset(offset));
  hint.removeAttribute('data-i18n');
  hint.textContent = schedText('scheduler.run_time_zone_hint',
    `서버 시간대 ${serverTimeZone}(${offsetText}) 기준으로 실행합니다. ${setting}에서 바꿀 수 있습니다.`,
    { zone: serverTimeZone, offset: offsetText, setting });
}

async function showServerTimeZone(modal) {
  const request = ++timeZoneRequest;
  renderServerTimeZoneHint(modal);
  try {
    const data = await api.fetchSystemSettings();
    if (request !== timeZoneRequest || !data?.success) return;
    const zone = String(data.settings?.TIMEZONE || '').trim() || 'UTC';
    serverTimeZone = zoneOffsetMinutes(new Date(), zone) === null ? 'UTC' : zone;
  } catch (_) {
    if (request !== timeZoneRequest) return;
  }
  renderServerTimeZoneHint(modal);
}

// 대화상자가 열린 채로 언어를 바꾸면 제목, 시간대 안내, 요일 이름, 도우미 요약을 새 언어로 다시 적는다.
function refreshScanSettingsLanguage() {
  const modal = document.getElementById('library-scan-settings-modal');
  if (!modal || modal.style.display !== 'flex') return;
  renderScanSettingsTitle(modal);
  renderServerTimeZoneHint(modal);
  localizeCronHelper();
  updateCronHelperSummary();
}

export function closeScanSettingsModal() {
  const modal = document.getElementById('library-scan-settings-modal');
  ++scheduleEditorRevision;
  if (modal) modal.style.display = 'none';
}
window.closeScanSettingsModal = closeScanSettingsModal;

export async function saveScanSettingsFromModal() {
  const modal = document.getElementById('library-scan-settings-modal');
  if (modal.style.display !== 'flex' || modal.getAttribute('aria-busy') === 'true') return;
  const revision = scheduleEditorRevision;
  const libraryId = document.getElementById('scan-settings-library-id').value;
  const cronVal = document.getElementById('scan-settings-cron').value.trim();
  
  const rcloneRcEl = document.getElementById('scan-settings-rclone');
  const rcloneRcVal = rcloneRcEl ? rcloneRcEl.value.trim() : '';
  
  const vfsRefreshEl = document.getElementById('scan-settings-vfs-refresh');
  const vfsRefresh = vfsRefreshEl && vfsRefreshEl.checked ? 'true' : 'false';

  const {libraryType, libraryName} = modal.dataset;
  // 저장 중에는 입력과 저장 버튼을 잠근다. 잠긴 버튼은 포커스를 잃으므로, 실패해서 대화상자가 남으면 누른 곳으로 돌려놓는다.
  const returnFocus = modal.contains(document.activeElement) ? document.activeElement : modal.querySelector('[data-role="schedule-modal-save"]');
  setScheduleSaving(modal, true);
  try {
    const success = await saveLibrarySchedule(libraryId, cronVal, vfsRefresh, rcloneRcVal, libraryName, libraryType);
    if (success && revision === scheduleEditorRevision) closeScanSettingsModal();
  } finally {
    if (revision === scheduleEditorRevision) {
      setScheduleSaving(modal, false);
      if (modal.style.display === 'flex' && focusIsLost()) returnFocus?.focus({ preventScroll: true });
    }
  }
}
window.saveScanSettingsFromModal = saveScanSettingsFromModal;
