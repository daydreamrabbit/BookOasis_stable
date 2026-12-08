// reports.js - 스캔 에러 리포트 클라이언트 제어 모듈
import { state } from '../state.js';
import * as api from '../api.js';
import { formatRelativeTime } from '../utils/time.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

let currentReportErrors = [];
let currentReportPage = 1;
const ITEMS_PER_PAGE = 50;
const escapeReportText = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));

// 리포트 문구(settings.report_*). 언어팩에 없거나 i18n이 아직 없으면 우리말 문구를 쓴다. 결과는 HTML에 넣을 수 있게 이스케이프한다.
function reportText(key, fallback, values = {}) {
  return escapeReportText(window.i18n ? window.i18n.t(key, values, fallback) : fallback);
}

// 스캔 보고서의 오류 문구. 스캐너는 코드("ERR_OFFSET_FAIL: 원인")를 남기고, 예전 보고서에는 한국어 문장이 남아 있다.
// 앞부분만 언어 팩 문구로 바꾸고 뒤의 원인(파일 경로·예외 원문)은 그대로 둔다. 자르는 길이는 접두어 길이에서 얻는다.
const SCAN_ERROR_PREFIXES = [
  ['ERR_OFFSET_FAIL: ', 'ERR_OFFSET_FAIL'],
  ['오프셋 분석 실패: ', 'ERR_OFFSET_FAIL'],
  ['ERR_LAZY_COVER_FAIL: ', 'ERR_LAZY_COVER_FAIL'],
  ['Lazy 스캔 중 표지 복원 실패: ', 'ERR_LAZY_COVER_FAIL'],
  ['ERR_LAZY_OFFSET_FAIL: ', 'ERR_LAZY_OFFSET_FAIL'],
  ['ERR_LAZY_DB_WRITE_FAIL: ', 'ERR_LAZY_DB_WRITE_FAIL'],
];
const LEGACY_NO_COVER = '도서 내 표지 이미지가 존재하지 않거나 추출 결과가 0바이트(빈 파일)입니다.';

function scanErrorLabel(code) {
  const key = `scan_errors.${code}`;
  const text = window.i18n ? window.i18n.t(key) : '';
  return text && text !== key ? text : '';
}

function scanErrorText(message) {
  const text = String(message ?? '');
  if (text === 'ERR_NO_COVER' || text === LEGACY_NO_COVER) return scanErrorLabel('ERR_NO_COVER') || text;
  const hit = SCAN_ERROR_PREFIXES.find(([prefix]) => text.startsWith(prefix));
  if (!hit) return text;
  const label = scanErrorLabel(hit[1]);
  return label ? `${label}: ${text.slice(hit[0].length)}` : text;
}

// 표 한 칸짜리 안내. 지금 보여 주는 안내를 기억해 두었다가 언어가 바뀌면 같은 안내를 새 언어로 다시 그린다.
const REPORT_TONES = {
  muted: 'var(--app-text-muted)',
  accent: 'var(--app-accent)',
  ok: 'color-mix(in srgb, #22c55e 55%, var(--app-text-primary))',
  error: 'color-mix(in srgb, #ef4444 65%, var(--app-text-primary))',
};
const REPORT_ICONS = {
  info: 'fa-solid fa-info-circle',
  loading: 'fa-solid fa-circle-notch fa-spin fa-lg',
  ok: 'fa-solid fa-circle-check',
  error: 'fa-solid fa-triangle-exclamation',
};
let reportNotice = null;

// 서버 안내는 받았을 때의 화면 언어로 번역돼 온다. 그 뒤 언어를 바꾸면 서버 안내 대신 화면 언어 안내를 쓴다.
const currentReportLang = () => String(window.i18n?.currentLang || '');

function showReportNotice(key, fallback, icon = 'info', tone = 'muted', { server = '', reference = '' } = {}) {
  reportNotice = { key, fallback, icon, tone, server, reference, lang: currentReportLang() };
  paintReportNotice();
}

function paintReportNotice() {
  const tableBody = document.getElementById('report-detail-table-body');
  if (!tableBody || !reportNotice) return;
  const { key, fallback, icon, tone, reference, lang } = reportNotice;
  const server = lang === currentReportLang() ? reportNotice.server : '';
  const strong = tone === 'ok' || tone === 'error' ? ' font-weight: 600;' : '';
  const role = tone === 'error' ? 'alert' : 'status';
  // 서버 안내는 이스케이프한 글자로만 넣는다. 문의 번호는 같은 알림 안에 따로 한 줄로 둔다.
  const text = server ? escapeReportText(server) : reportText(key, fallback);
  tableBody.innerHTML = `
    <tr>
      <td colspan="3" style="padding: 2rem; text-align: center; color: ${REPORT_TONES[tone]};${strong}">
        <div role="${role}"><i class="${REPORT_ICONS[icon]}" style="margin-right: 0.3rem;" aria-hidden="true"></i> ${text}</div>
      </td>
    </tr>
  `;
  const line = createErrorReference(reference);
  if (line) tableBody.querySelector('[role]')?.append(line);
}

// 연결 실패·시간 초과·읽을 수 없는 응답. api.js가 예외 대신 이런 실패 객체를 돌려줄 수도 있다.
const CONNECTION_FAILURES = new Set(['network_error', 'timeout', 'invalid_response']);

// 리포트 목록·내용을 받지 못했을 때. api.js가 실패 객체를 돌려주든(성공 아님) 예외를 던지든 같은 안내다.
// 서버 안내(끝의 문의 번호를 뗀 것)가 있으면 그 글을, 없거나 연결 실패면 화면 언어 안내를 보이고 문의 번호를 한 줄 더한다.
// 상태 코드가 5xx인데 문의 번호가 없는 안내는 예외 원문일 수 있어(e96b791) 쓰지 않는다.
// 사용자가 그만둔 요청(AbortError)은 알리지 않는다. 선택 상자는 그대로 두어 다른 서재·리포트를 고를 수 있다.
function showReportFailure(key, fallback, failure) {
  if (failure?.name === 'AbortError') return;
  const reference = errorReference(failure);
  const status = Number(failure?.http_status) || 0;
  const usable = !CONNECTION_FAILURES.has(failure?.error_code) && (status < 500 || reference);
  const server = usable ? stripErrorReference(failure?.error, reference) : '';
  showReportNotice(key, fallback, 'error', 'error', { server, reference });
}

// 리포트 목록의 항목 이름: 시각과 (작업 중단 | 오류 n건).
function reportOptionText(option) {
  const time = option.dataset.reportTime || '';
  return option.dataset.reportKind === 'task_interruption'
    ? (window.i18n ? window.i18n.t('settings.report_option_interrupted', { time }, `${time} (작업 중단)`) : `${time} (작업 중단)`)
    : (window.i18n
      ? window.i18n.t('settings.report_option_errors', { time, count: option.dataset.reportCount }, `${time} (오류 ${option.dataset.reportCount}건)`)
      : `${time} (오류 ${option.dataset.reportCount}건)`);
}

window.addEventListener('kiwiki_language_changed', () => {
  paintReportNotice();
  document.querySelectorAll('#report-file-select option[data-report-kind]').forEach(option => {
    option.textContent = reportOptionText(option);
  });
  if (!reportNotice && currentReportErrors.length) renderReportPage();
});

function initReportsDelegation() {
  if (window.__reportsDelegationBound) return;

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="reports-history-refresh"], [data-role="report-page"], [data-role="reports-delete-file"], [data-role="reports-delete-history"]')
      : null;
    if (!target) return;

    event.preventDefault();
    const role = target.getAttribute('data-role');
    if (role === 'reports-delete-file') {
      void deleteSelectedReport(target);
      return;
    }
    if (role === 'reports-delete-history') {
      void deleteScanHistory(target);
      return;
    }
    if (role === 'reports-history-refresh') {
      loadScanHistory();
      return;
    }
    const page = Number.parseInt(target.getAttribute('data-page') || '', 10);
    if (role === 'report-page' && Number.isFinite(page)) {
      currentReportPage = page;
      renderReportPage();
      // 쪽 단추를 다시 그리므로 포커스를 지금 쪽 단추로 옮겨 키보드 사용자가 자리를 잃지 않게 한다.
      document.querySelector('#report-pagination-container [aria-current="page"]')?.focus();
    }
  }, true);

  document.addEventListener('change', (event) => {
    const target = event && event.target;
    if (!target) return;
    if (target.matches && target.matches('[data-role="reports-library-select"]')) {
      loadReportList();
      return;
    }
    if (target.matches && target.matches('[data-role="reports-file-select"]')) {
      loadReportDetail();
    }
  }, true);

  window.__reportsDelegationBound = true;
}

// 스캔 에러 리포트 탭 초기화 및 라이브러리 목록 적재
export async function initReportsTab() {
  initReportsDelegation();
  console.log('[Reports] initReportsTab() 호출');
  const libSelect = document.getElementById('report-library-select');
  const fileSelect = document.getElementById('report-file-select');
  const tableBody = document.getElementById('report-detail-table-body');
  
  if (!libSelect) return;
  
  libSelect.innerHTML = `<option value="" data-i18n="settings.report_select_category">${reportText('settings.report_select_category', '-- 서재 선택 --')}</option>`;
  fileSelect.innerHTML = `<option value="" data-i18n="settings.report_select_report">${reportText('settings.report_select_report', '-- 리포트 선택 --')}</option>`;
  currentReportErrors = [];
  if (tableBody) showReportNotice('settings.report_empty_message', '서재와 리포트를 고르면 오류 내역이 표시됩니다.');

  try {
    loadScanHistory();
    const res = await api.fetchLibraries(state.currentLibraryType || 'general');
    if (res.success && res.libraries) {
      res.libraries.forEach(lib => {
        const option = document.createElement('option');
        option.value = lib.id;
        option.textContent = lib.name;
        libSelect.appendChild(option);
      });
    }
  } catch (err) {
    console.error('[Reports] 라이브러리 목록 로드 실패:', err);
  }
}

// 스캔 히스토리의 문구(settings.scan_history_*). 언어팩에 없거나 i18n이 아직 없으면 우리말 문구를 쓴다.
function historyText(key, fallback) {
  return escapeReportText(window.i18n ? window.i18n.t(`settings.scan_history_${key}`, {}, fallback) : fallback);
}

// 상태 값 → [번역 키, 우리말, 글자색, 아이콘]. 서버는 취소를 cancelled / canceled 두 철자로 보낼 수 있다.
const SCAN_HISTORY_STATUS = {
  completed: ['status_completed', '완료', 'color-mix(in srgb, #22c55e 55%, var(--app-text-primary))', 'fa-circle-check'],
  running: ['status_running', '스캔중', 'color-mix(in srgb, #38bdf8 50%, var(--app-text-primary))', 'fa-circle-notch fa-spin'],
  failed: ['status_failed', '실패', 'color-mix(in srgb, #ef4444 65%, var(--app-text-primary))', 'fa-triangle-exclamation'],
  cancelled: ['status_cancelled', '취소', 'color-mix(in srgb, #f59e0b 50%, var(--app-text-primary))', 'fa-ban'],
  canceled: ['status_cancelled', '취소', 'color-mix(in srgb, #f59e0b 50%, var(--app-text-primary))', 'fa-ban'],
};

// 언어 팩 문구. i18n이 없거나 팩에 없는 키면 빈 글을 돌려준다(키 이름을 화면에 내지 않는다).
function packText(key, values = {}) {
  const text = window.i18n ? window.i18n.t(key, values) : '';
  return text === key ? '' : text;
}

// 보관함 종류 → 화면 이름의 번역 키(scan_activity_status.js와 같다).
const HISTORY_STORE_KEYS = { general: 'header.general_books', adult: 'header.adult_books', audiobook: 'header.audiobooks', video: 'header.videos' };

// 행의 이름. 서버는 지워진 서재처럼 이름을 모르는 행을 이름 없이 보낸다(repositories/scan_history.py).
// 그런 행은 화면 언어로 서재 번호와 보관함을, 서재가 없는 작업이면 작업 종류와 보관함을 적는다.
function historyName(item) {
  if (item.library_name) return String(item.library_name);
  const storeKey = Object.prototype.hasOwnProperty.call(HISTORY_STORE_KEYS, item.db_type) ? HISTORY_STORE_KEYS[item.db_type] : '';
  const store = (storeKey && packText(storeKey)) || String(item.db_type ?? '');
  if (item.library_id) return packText('notify.scan.library_fallback', { id: item.library_id, db_type: store });
  const task = packText(`notify.scan.task.${item.task_type}`) || packText('notify.scan.task.default');
  return packText('settings.scan_history_task_without_library', { task, db_type: store });
}

// 스캔이 아닌 작업(서재 삭제·이동)은 이름 밑에 종류를 적는다. 대기열 화면과 같은 번역 키와 아이콘이다.
const HISTORY_TASK_LABELS = {
  library_delete: ['queue.type_library_delete', 'fa-trash-can'],
  library_transfer: ['queue.type_library_transfer', 'fa-right-left'],
};

// 마지막으로 받은 내용. 언어를 바꾸면 서버에 다시 묻지 않고 이것으로 행을 다시 그린다.
let scanHistoryView = null;

function scanHistoryNotice(icon, text, colour = 'var(--app-text-muted)') {
  return `
    <tr>
      <td colspan="6" style="padding: 2rem; text-align: center; color: ${colour};">
        ${icon}${text}
      </td>
    </tr>
  `;
}

function scanHistoryRow(item) {
  const triggerBadge = item.trigger_type === 'cron'
    ? `<span style="display: inline-block; padding: 0.2rem 0.5rem; background: rgba(34, 197, 94, 0.15); color: color-mix(in srgb, #22c55e 55%, var(--app-text-primary)); border: 1px solid rgba(34, 197, 94, 0.3); border-radius: 4px; font-size: 0.75rem; font-weight: 600;">${historyText('trigger_cron', '예약 실행')}</span>`
    : `<span style="display: inline-block; padding: 0.2rem 0.5rem; background: color-mix(in srgb, var(--app-accent) 15%, transparent); color: var(--app-accent-text); border: 1px solid color-mix(in srgb, var(--app-accent) 30%, transparent); border-radius: 4px; font-size: 0.75rem; font-weight: 600;">${historyText('trigger_manual', '수동 실행')}</span>`;

  // 표에 없는 상태 값(예전 기록, 'pending')은 '대기'로 보인다.
  const status = Object.prototype.hasOwnProperty.call(SCAN_HISTORY_STATUS, item.status) ? SCAN_HISTORY_STATUS[item.status] : null;
  const statusBadge = status
    ? `<span style="color: ${status[2]}; font-weight: 600;"><i class="fa-solid ${status[3]}" aria-hidden="true"></i> ${historyText(status[0], status[1])}</span>`
    : `<span style="color: var(--app-text-muted);">${historyText('status_pending', '대기')}</span>`;

  const startedAt = escapeReportText(item.started_at || item.enqueue_at || '-');
  const finishedAt = item.finished_at
    ? escapeReportText(item.finished_at)
    : (item.status === 'running' ? historyText('in_progress', '진행 중...') : '-');
  const relativeTime = escapeReportText(formatRelativeTime(item.finished_at || item.started_at || item.enqueue_at));
  const task = Object.prototype.hasOwnProperty.call(HISTORY_TASK_LABELS, item.task_type) ? HISTORY_TASK_LABELS[item.task_type] : null;
  const taskLabel = task
    ? `<span class="scan-history-task" style="display: block; margin-top: 0.2rem; color: var(--app-text-secondary); font-size: 0.78rem; font-weight: 600;"><i class="fa-solid ${task[1]}" aria-hidden="true"></i> ${escapeReportText(packText(task[0]))}</span>`
    : '';
  // 서재 삭제·이동의 실패는 서버가 화면 언어로 보낸 사유 밑에 문의 번호를 적는다(대기열 화면과 같다).
  const reference = errorReference(item);
  const referenceLine = reference
    ? `<span class="scan-history-reference" style="display: block;">${escapeReportText(packText('common.error_reference_label'))}: <span translate="no">${escapeReportText(reference)}</span></span>`
    : '';

  return `
    <tr style="border-bottom: 1px solid rgba(255,255,255,0.05); hover: background: rgba(255,255,255,0.02);">
      <td style="padding: 0.8rem 1rem; font-weight: 600; color: var(--app-text-primary);">${escapeReportText(historyName(item))}${taskLabel}</td>
      <td style="padding: 0.8rem 1rem; text-align: center; color: color-mix(in srgb, var(--app-accent) 60%, var(--app-text-primary)); font-weight: 600; font-size: 0.82rem;">${relativeTime}</td>
      <td style="padding: 0.8rem 1rem; text-align: center; color: var(--app-text-muted); font-family: monospace; font-size: 0.8rem;">${startedAt}</td>
      <td style="padding: 0.8rem 1rem; text-align: center; color: var(--app-text-muted); font-family: monospace; font-size: 0.8rem;">${finishedAt}</td>
      <td style="padding: 0.8rem 1rem; text-align: center;">${triggerBadge}</td>
      <td style="padding: 0.8rem 1rem; text-align: center; font-size: 0.8rem;">${statusBadge}
        ${item.finished_at && ['completed', 'failed', 'cancelled'].includes(item.status)
          ? `<button type="button" class="btn-toggle" data-role="reports-delete-history" data-history-id="${escapeReportText(item.id)}">${escapeReportText(i18n.t('common.delete'))}</button>` : ''}
      </td>
    </tr>
    ${item.failure_reason ? `<tr class="scan-history-failure-reason"><td colspan="6" style="padding:.5rem 1rem 1rem;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--app-text-secondary)">${historyText('cause', '원인')}: ${escapeReportText(item.failure_reason)}${referenceLine}</td></tr>` : ''}
  `;
}

async function deleteScanHistory(button) {
  if (button.disabled || !confirm(reportText('settings.report_delete_confirm', '선택한 스캔 이력을 삭제할까요?'))) return;
  button.disabled = true;
  try {
    const result = await api.requestJson('/api/media/scan-history/' + encodeURIComponent(button.dataset.historyId), {method: 'DELETE'});
    if (!result.success) throw Object.assign(new Error(), result);
    await loadScanHistory();
  } catch (error) {
    showReportFailure('settings.report_delete_failed', '스캔 이력을 삭제하지 못했습니다.', error);
  } finally {
    button.disabled = false;
  }
}

// scanHistoryView를 지금 언어로 그린다.
function renderScanHistory() {
  const tbody = document.getElementById('scan-history-table-body');
  if (!tbody || !scanHistoryView) return;
  if (scanHistoryView.state === 'loading') {
    tbody.innerHTML = scanHistoryNotice(
      '<i class="fa-solid fa-circle-notch fa-spin" style="margin-right: 0.3rem; color: var(--app-accent);" aria-hidden="true"></i> ',
      historyText('loading', '최근 스캔 이력을 불러오는 중...'));
  } else if (scanHistoryView.state === 'error') {
    tbody.innerHTML = scanHistoryNotice('', historyText('error', '스캔 이력을 불러오는 도중 오류가 발생했습니다.'), REPORT_TONES.error);
    const reference = createErrorReference(scanHistoryView.reference);
    if (reference) tbody.querySelector('td')?.append(reference);
  } else if (!scanHistoryView.history.length) {
    tbody.innerHTML = scanHistoryNotice(
      '<i class="fa-solid fa-info-circle" style="margin-right: 0.3rem;" aria-hidden="true"></i> ',
      historyText('empty', '최근 기록된 스캔 작업 이력이 없습니다.'));
  } else {
    tbody.innerHTML = scanHistoryView.history.map(scanHistoryRow).join('');
  }
}

// 머리글은 data-i18n으로 바뀐다. 행의 종류·상태·경과 시각은 여기서 그렸으므로 언어가 바뀌면 다시 그린다.
window.addEventListener('kiwiki_language_changed', renderScanHistory);

// 스캔 히스토리 이력 (최대 20건, 레이지스캔 제외) 비동기 로딩 및 렌더링
export async function loadScanHistory() {
  if (!document.getElementById('scan-history-table-body')) return;

  scanHistoryView = {state: 'loading'};
  renderScanHistory();

  try {
    const data = await api.requestJson('/api/media/scan-history');
    scanHistoryView = data?.success === true && Array.isArray(data.history)
      ? {state: 'loaded', history: data.history}
      : {state: 'error', reference: errorReference(data)};
    renderScanHistory();
  } catch (err) {
    console.error('[Reports] 스캔 히스토리 로드 실패:', err);
    scanHistoryView = {state: 'error'};
    renderScanHistory();
  }
}
window.loadScanHistory = loadScanHistory;

// 라이브러리 선택 변경 시 리포트 파일 리스트 적재
export async function loadReportList() {
  const libSelect = document.getElementById('report-library-select');
  const fileSelect = document.getElementById('report-file-select');
  const tableBody = document.getElementById('report-detail-table-body');
  
  if (!libSelect || !fileSelect) return;
  
  const libraryId = libSelect.value;
  fileSelect.innerHTML = `<option value="" data-i18n="settings.report_select_report">${reportText('settings.report_select_report', '-- 리포트 선택 --')}</option>`;
  syncReportDeleteButton();
  currentReportErrors = [];
  const paginationContainer = document.getElementById('report-pagination-container');
  if (paginationContainer) paginationContainer.innerHTML = '';
  showReportNotice('settings.report_empty_message', '서재와 리포트를 고르면 오류 내역이 표시됩니다.');

  if (!libraryId) return;

  try {
    const res = await api.fetchScanReports(libraryId, state.currentLibraryType || 'general');
    if (libSelect.value !== libraryId) return;
    if (res?.success && res.reports) {
      if (res.reports.length === 0) {
        fileSelect.innerHTML = `<option value="" data-i18n="settings.report_none">${reportText('settings.report_none', '-- 리포트 없음 --')}</option>`;
        showReportNotice('settings.report_none_for_library', '이 서재에서 발견된 스캔 오류가 없습니다.', 'ok', 'ok');
        return;
      }

      res.reports.forEach(rep => {
        const option = document.createElement('option');
        option.value = rep.filename;
        option.dataset.reportTime = String(rep.timestamp ?? '');
        option.dataset.reportKind = rep.kind === 'task_interruption' ? 'task_interruption' : 'errors';
        option.dataset.reportCount = String(rep.errors_count ?? 0);
        option.textContent = reportOptionText(option);
        fileSelect.appendChild(option);
      });

      // 첫 번째 리포트 자동 로드
      fileSelect.selectedIndex = 1;
      loadReportDetail();
    } else {
      showReportFailure('settings.report_list_failed', '리포트 목록을 불러오지 못했습니다.', res);
    }
  } catch (err) {
    console.error('[Reports] 리포트 목록 로드 실패:', err);
    if (libSelect.value === libraryId) showReportFailure('settings.report_list_failed', '리포트 목록을 불러오지 못했습니다.', err?.name === 'AbortError' ? err : null);
  }
}

// 특정 리포트 파일 로딩 및 에러 상세 렌더링
function syncReportDeleteButton() {
  const file = document.getElementById('report-file-select')?.selectedOptions[0];
  const button = document.querySelector('[data-role="reports-delete-file"]');
  if (button) button.disabled = !file?.value || button.dataset.busy === '1';
}

async function deleteSelectedReport(button) {
  if (button.disabled || !confirm(reportText('settings.report_delete_confirm', '선택한 스캔 리포트를 삭제할까요?'))) return;
  const library = document.getElementById('report-library-select').value;
  const file = document.getElementById('report-file-select').value;
  const type = state.currentLibraryType || 'general';
  button.dataset.busy = '1';
  syncReportDeleteButton();
  try {
    const response = await fetch(`/api/media/libraries/${encodeURIComponent(library)}/reports?type=${encodeURIComponent(type)}`, {
      method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({file}),
    });
    const result = await response.json();
    if (!response.ok || !result.success) {
      showReportFailure('settings.report_delete_failed', '스캔 리포트를 삭제하지 못했습니다.', result);
      return;
    }
    await loadReportList();
  } catch (error) {
    showReportFailure('settings.report_delete_failed', '스캔 리포트를 삭제하지 못했습니다.', error);
  } finally {
    delete button.dataset.busy;
    syncReportDeleteButton();
  }
}

export async function loadReportDetail() {
  syncReportDeleteButton();
  const fileSelect = document.getElementById('report-file-select');
  const tableBody = document.getElementById('report-detail-table-body');
  
  if (!fileSelect || !tableBody) return;
  
  const filename = fileSelect.value;
  currentReportErrors = [];
  const paginationContainer = document.getElementById('report-pagination-container');
  if (paginationContainer) paginationContainer.innerHTML = '';
  if (!filename) {
    showReportNotice('settings.report_empty_message', '서재와 리포트를 고르면 오류 내역이 표시됩니다.');
    return;
  }

  showReportNotice('settings.report_loading', '리포트를 불러오는 중…', 'loading', 'accent');

  try {
    const res = await api.fetchReportDetail(filename);
    if (fileSelect.value !== filename) return;
    if (res?.success && res.report && res.report.errors) {
      const errors = res.report.errors;
      if (errors.length === 0) {
        showReportNotice('settings.report_no_errors', '이 리포트에는 오류가 없습니다.', 'ok', 'ok');
        return;
      }

      currentReportErrors = errors;
      currentReportPage = 1;
      reportNotice = null;
      renderReportPage();
    } else if (res?.success) {
      showReportNotice('settings.report_bad_format', '리포트 형식이 올바르지 않습니다.', 'error', 'error');
    } else {
      showReportFailure('settings.report_load_failed', '리포트를 불러오지 못했습니다.', res);
    }
  } catch (err) {
    console.error('[Reports] 리포트 상세 로드 실패:', err);
    if (fileSelect.value === filename) showReportFailure('settings.report_load_failed', '리포트를 불러오지 못했습니다.', err?.name === 'AbortError' ? err : null);
  }
}

function renderReportPage() {
  const tableBody = document.getElementById('report-detail-table-body');
  const paginationContainer = document.getElementById('report-pagination-container');
  
  if (!tableBody) return;
  if (currentReportErrors.length === 0) {
    if (paginationContainer) paginationContainer.innerHTML = '';
    return;
  }
  
  const totalItems = currentReportErrors.length;
  const totalPages = Math.ceil(totalItems / ITEMS_PER_PAGE) || 1;
  
  if (currentReportPage > totalPages) currentReportPage = totalPages;
  if (currentReportPage < 1) currentReportPage = 1;
  
  const startIndex = (currentReportPage - 1) * ITEMS_PER_PAGE;
  const endIndex = Math.min(startIndex + ITEMS_PER_PAGE, totalItems);
  const pageErrors = currentReportErrors.slice(startIndex, endIndex);
  
  let html = '';
  pageErrors.forEach(err => {
    let typeBadgeColor = 'rgba(148, 163, 184, 0.15)';
    let typeTextColor = '#94a3b8';
    
    if (err.error_type === 'BadZipFile') {
      typeBadgeColor = 'rgba(239, 68, 68, 0.15)';
      typeTextColor = '#f87171';
    } else if (err.error_type === 'NoCover') {
      typeBadgeColor = 'rgba(234, 179, 8, 0.15)';
      typeTextColor = '#facc15';
    } else if (err.error_type === 'OffsetError' || err.error_type === 'OffsetIndexError') {
      typeBadgeColor = 'rgba(59, 130, 246, 0.15)';
      typeTextColor = '#60a5fa';
    }
    
    const msg = scanErrorText(err.message);

    html += `
      <tr style="border-bottom: 1px solid rgba(255,255,255,0.05); transition: background 0.2s;">
        <td style="padding: 0.8rem 1rem; color: var(--app-text-primary); font-weight: 600; word-break: break-all;">${escapeReportText(err.filename)}</td>
        <td style="padding: 0.8rem 1rem; text-align: center; vertical-align: middle;">
          <span style="background: ${typeBadgeColor}; color: ${typeTextColor}; font-size: 0.75rem; font-weight: 700; padding: 0.2rem 0.5rem; border-radius: 4px; border: 1px solid ${typeTextColor}33;">
            ${escapeReportText(err.error_type || 'Unknown')}
          </span>
        </td>
        <td style="padding: 0.8rem 1rem; color: var(--app-text-muted); font-size: 0.82rem; line-height: 1.4; word-break: break-all;">
          <div style="color: var(--app-text-muted); margin-bottom: 0.2rem; font-weight: 500;">${escapeReportText(msg)}</div>
          <div style="font-size: 0.74rem; opacity: 0.6; color: var(--app-text-muted);"><i aria-hidden="true" class="fa-regular fa-folder" style="margin-right: 0.2rem;"></i>${escapeReportText(err.file_path)}</div>
        </td>
      </tr>
    `;
  });
  tableBody.innerHTML = html;
  
  if (paginationContainer) {
    let paginationHtml = '';
    
    if (currentReportPage > 1) {
      paginationHtml += `<button type="button" data-role="report-page" data-page="${currentReportPage - 1}" class="btn-toggle" style="padding: 0.4rem 0.8rem; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); color: var(--app-text-muted); border-radius: 4px; cursor: pointer;">${reportText('common.prev', '이전')}</button>`;
    }
    
    const maxPagesToShow = 5;
    let startPage = Math.max(1, currentReportPage - Math.floor(maxPagesToShow / 2));
    let endPage = Math.min(totalPages, startPage + maxPagesToShow - 1);
    
    if (endPage - startPage + 1 < maxPagesToShow) {
      startPage = Math.max(1, endPage - maxPagesToShow + 1);
    }
    
    for (let i = startPage; i <= endPage; i++) {
      const isActive = i === currentReportPage 
        ? 'background: var(--app-accent); color: var(--app-accent-contrast); border: 1px solid var(--app-accent);'
        : 'background: rgba(var(--app-panel-rgb), 0.6); color: var(--app-text-muted); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1);';
      const current = i === currentReportPage ? ' aria-current="page"' : '';
      paginationHtml += `<button type="button" data-role="report-page" data-page="${i}"${current} class="btn-toggle" style="padding: 0.4rem 0.8rem; border-radius: 4px; cursor: pointer; ${isActive}">${i}</button>`;
    }
    
    if (currentReportPage < totalPages) {
      paginationHtml += `<button type="button" data-role="report-page" data-page="${currentReportPage + 1}" class="btn-toggle" style="padding: 0.4rem 0.8rem; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); color: var(--app-text-muted); border-radius: 4px; cursor: pointer;">${reportText('common.next', '다음')}</button>`;
    }
    
    paginationContainer.innerHTML = paginationHtml;
  }
}
