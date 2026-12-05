// diagnosis_render.js – 도서 [진단] 결과(services/book_diagnosis_service.py)를 HTML로 바꾸는 순수 함수.
// DOM에 의존하지 않아 node 테스트(tests/test_notification_render.mjs)에서 그대로 불러 쓴다.
// 모달 열기/조치 실행은 static/js/book_diagnosis.js.
import { escapeActivityText, tr } from './notification_render.js';
import { stripErrorReference } from './app_state.js';

const CHECK_ICONS = {
  ok: 'fa-circle-check',
  fail: 'fa-circle-xmark',
  warn: 'fa-triangle-exclamation',
  skip: 'fa-circle-minus',
};

const CHECK_FALLBACK = { ok: '정상', fail: '문제 있음', warn: '확인 필요', skip: '생략' };

function attr(value) {
  return escapeActivityText(value).replace(/"/g, '&quot;');
}

function vars(raw) {
  const out = {};
  Object.entries(raw || {}).forEach(([k, v]) => { out[k] = typeof v === 'number' ? v.toLocaleString() : (v ?? ''); });
  return out;
}

export function diagnosisCheckText(check) {
  return tr(check?.key, vars(check?.vars), CHECK_FALLBACK[check?.status] || '');
}

export function diagnosisActionLabel(action) {
  if (action?.id === 'rescan_path') return tr('diagnose.action.rescan_folder', {}, '폴더 재스캔');
  if (action?.id === 'rescan_book') return tr('diagnose.action.rescan_book', {}, '이 책 재스캔');
  return action?.id || '';
}

// 결론 톤: 실패 항목이 있으면 error, 경고만 있으면 notice, 아니면 done
export function diagnosisTone(result) {
  const statuses = (result?.checks || []).map(c => c.status);
  if (statuses.includes('fail')) return 'error';
  if (statuses.includes('warn') || (result?.problems || []).length) return 'notice';
  return 'done';
}

export function diagnosisHtml(result) {
  const book = result?.book;
  const head = book
    ? `<div class="diagnose-book">
         <div class="diagnose-book-title">${escapeActivityText(book.title || `#${book.id}`)}</div>
         <div class="diagnose-book-path" title="${attr(book.file_path)}">${escapeActivityText([book.library, book.file_path].filter(Boolean).join(' · '))}</div>
       </div>`
    : '';
  const checks = (result?.checks || []).map(check => `
      <li class="diagnose-check is-${attr(check.status)}">
        <i class="fa-solid ${CHECK_ICONS[check.status] || CHECK_ICONS.skip}" aria-hidden="true"></i>
        <span>${escapeActivityText(diagnosisCheckText(check))}</span>
      </li>`).join('');
  const conclusion = result?.conclusion
    ? `<div class="diagnose-conclusion notify-tone-${diagnosisTone(result)}">→ ${escapeActivityText(tr(result.conclusion.key, vars(result.conclusion.vars), ''))}</div>`
    : '';
  const actions = (result?.actions || []).map(action => `
      <button type="button" class="notify-card-btn" data-diagnose-action="${attr(action.id)}"
        data-library-id="${attr(action.library_id ?? '')}" data-scan-path="${attr(action.scan_path ?? '')}"
        data-book-id="${attr(action.book_id ?? '')}">${escapeActivityText(diagnosisActionLabel(action))}</button>`).join('');
  const problems = (result?.problems || []).length
    ? `<div class="diagnose-problems">
         <div class="diagnose-subtitle">${escapeActivityText(tr('diagnose.open_problems', {}, '열린 문제 기록'))}</div>
         <ul>${result.problems.map(p => `<li>${escapeActivityText(tr(p.title_key, {}, p.code))}${p.occurrence_count > 1 ? ` ×${p.occurrence_count}` : ''}${p.message ? ` <span class="diagnose-problem-msg">${escapeActivityText(p.message)}</span>` : ''}</li>`).join('')}</ul>
       </div>`
    : '';
  return `${head}<ul class="diagnose-checks">${checks}</ul>${conclusion}${actions ? `<div class="diagnose-actions">${actions}</div>` : ''}${problems}`;
}

// 개수가 1이면 '<키>_one' 문구(영어 단수형)를 먼저 쓴다.
function trCount(key, vars, fallback) {
  if (Number(vars?.count) === 1) {
    const one = tr(`${key}_one`, vars, '');
    if (one) return one;
  }
  return tr(key, vars, fallback);
}

// 경로 스캔 응답(POST /api/media/libraries/<id>/scan-path)의 scan_errors를 경로별 줄로 바꾼다.
// 지금 서버는 오류 건수(숫자)를 보낸다. 목록(문자열 또는 {path, error|message, count})이 와도 같은 모양으로 받는다.
export function pathScanErrors(data, scanPath = '') {
  const raw = data?.scan_errors;
  if (Array.isArray(raw)) {
    return raw.map((item) => {
      if (item && typeof item === 'object') {
        return {
          path: String(item.path ?? item.file ?? scanPath ?? ''),
          text: String(item.error ?? item.message ?? ''),
          count: Math.max(1, Math.floor(Number(item.count) || 1)),
        };
      }
      return { path: String(scanPath ?? ''), text: String(item ?? ''), count: 1 };
    }).filter(item => item.path || item.text);
  }
  const count = Math.floor(Number(raw) || 0);
  return count > 0 ? [{ path: String(scanPath ?? ''), text: '', count }] : [];
}

// 경로별 오류 한 줄(글자로만 쓴다): "<경로>: 오류 3건" 또는 "<경로>: <서버가 보낸 오류 글>".
export function pathScanErrorLine(item) {
  const path = item.path || tr('diagnose.path_scan_selected', {}, '선택한 경로');
  if (item.text) return `${path}: ${item.text}`;
  return trCount('diagnose.path_scan_error_line', { path, count: item.count }, `${path}: 오류 ${item.count}건`);
}

/**
 * 진단 창의 조치(폴더 재스캔, 이 책 재스캔) 응답을 알림 하나로 바꾼다.
 * result: { ok, data, reference } — ok는 HTTP 성공이면서 success === true인 경우.
 * 돌려주는 값: { kind: 'success'|'info'|'warning'|'error', message, reference?, lines? }
 * - 이미 대기 중인 같은 작업(409, already_queued)은 실패가 아니라 안내(info)다.
 * - 경로 스캔이 오류와 함께 끝나면(scan_errors) 경고와 경로별 줄을 돌려준다.
 * - 실패 문구는 서버가 번역해 보낸 error에서 끝의 " [문의 번호]"를 뗀 것이고, 번호는 reference로 따로 돌려준다.
 */
export function scanActionOutcome(action, result, scanPath = '') {
  const data = result?.data && typeof result.data === 'object' ? result.data : {};
  if (result?.ok) {
    if (action === 'rescan_path') {
      const lines = pathScanErrors(data, scanPath);
      if (lines.length) {
        const count = lines.reduce((sum, item) => sum + item.count, 0);
        return {
          kind: 'warning',
          message: trCount('diagnose.path_scan_errors', { count }, `폴더를 다시 스캔했지만 오류 ${count}건이 있습니다. 스캔 리포트를 확인해 주세요.`),
          lines: lines.map(pathScanErrorLine),
        };
      }
      return { kind: 'success', message: tr('problems.action.done', {}, '처리했습니다.') };
    }
    return { kind: 'success', message: tr('problems.action.queued', {}, '재스캔을 등록했습니다.') };
  }
  if (data.already_queued === true || data.error_code === 'scan_already_queued') {
    return { kind: 'info', message: tr('diagnose.scan_already_queued', {}, '같은 스캔이 이미 대기 중이거나 실행 중입니다. 그 작업에서 처리합니다.') };
  }
  const reference = String(result?.reference || '');
  const server = stripErrorReference(data.error, reference);
  return {
    kind: 'error',
    message: server
      ? tr('problems.action.failed', { error: server }, `처리하지 못했습니다: ${server}`)
      : tr('context_menu.toast_request_failed', {}, '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.'),
    reference,
  };
}
