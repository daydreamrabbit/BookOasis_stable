// viewer/report_problem.js – 뷰어 오류 자리의 한 줄 조치 (알림센터 5단계).
// 일반 사용자: [관리자에게 알리기] → POST /api/problems/user-report (관리자 알림센터에 '사용자 신고' 카드).
// 관리자: 신고 대신 바로 [진단] 모달을 연다. view_manager.showViewerError가 부른다.
import { state } from '../state.js';
import { requestJson } from '../api.js';
import { errorReference, stripErrorReference } from '../app_state.js';

const REPORTABLE_TYPES = ['general', 'adult'];

function t(key, fallback) {
  const text = window.i18n && typeof window.i18n.t === 'function' ? window.i18n.t(key, {}, null) : null;
  return text && text !== key ? text : fallback;
}

function plainText(html) {
  const div = document.createElement('div');
  div.innerHTML = String(html ?? '');
  return (div.textContent || '').replace(/\s+/g, ' ').trim();
}

function isAdmin() {
  const user = state.currentUser || window.currentUser || {};
  return String(user.role || '').toLowerCase() === 'admin';
}

// 신고하지 못했을 때의 알림. '알리지 못했습니다.' 뒤에 서버가 준 까닭(끝의 " [문의 번호]"를 뗀 것)을 붙이고,
// 문의 번호(본문 error_id, 없으면 5xx 응답의 X-Request-ID)는 알림에 따로 한 줄로 보인다.
// 연결이 끊긴 요청은 api.js가 번역한 안내를 까닭으로 쓰고, 그 밖의 예외 원문은 보이지 않는다.
// 저장소 장애(503)의 서버 안내는 첫 문구와 같아서 한 번만 쓴다.
function reportFailure(failure) {
  const reference = errorReference(failure);
  const headline = t('viewer.report_failed', '알리지 못했습니다.');
  const reason = stripErrorReference(failure?.error || failure?.message || '', reference);
  return { message: reason && reason !== headline ? `${headline} ${reason}` : headline, reference };
}

export function clearViewerReportAction() {
  const row = document.getElementById('viewer-common-report');
  if (row) {
    row.hidden = true;
    row.innerHTML = '';
  }
}

export function showViewerReportAction(message, subMessage) {
  const row = document.getElementById('viewer-common-report');
  const viewer = document.getElementById('media-viewer-modal');
  const dbType = state.currentLibraryType || 'general';
  const bookId = state.activeBookId;
  if (!row || !bookId || !REPORTABLE_TYPES.includes(dbType) || !viewer || viewer.style.display === 'none') {
    clearViewerReportAction();
    return;
  }
  const errorText = [plainText(message), plainText(subMessage)].filter(Boolean).join(' · ').slice(0, 300);
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'viewer-report-btn';
  row.innerHTML = '';
  row.appendChild(btn);
  row.hidden = false;

  if (isAdmin()) {
    btn.textContent = t('problems.action.diagnose', '진단');
    btn.addEventListener('click', async () => {
      const m = await import('../book_diagnosis.js');
      const title = document.getElementById('viewer-title-text')?.textContent || '';
      m.openBookDiagnosis(dbType, bookId, title);
    });
    return;
  }

  btn.textContent = t('problems.action.report', '관리자에게 알리기');
  btn.addEventListener('click', async () => {
    // 보내는 동안은 disabled 대신 aria-disabled로 막는다. disabled는 단추의 초점을 빼앗아,
    // 실패한 뒤 키보드로 다시 누르려면 뷰어 안에서 단추를 다시 찾아가야 했다.
    if (btn.getAttribute('aria-disabled') === 'true') return;
    btn.setAttribute('aria-disabled', 'true');
    let result = null;
    try {
      // 로그인이 풀린 401은 api.js가 'bookoasis:session-expired'로 알린다(session_notice.js). 뷰어는 떠나지 않는다.
      result = await requestJson('/api/problems/user-report', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ type: dbType, book_id: bookId, where: 'viewer', message: errorText, format: state.currentViewerFormat || '' }),
      });
    } catch (err) {
      // api.js가 던진 연결 끊김·시간 초과는 번역된 안내(error_code)를 가진다.
      result = err?.error_code ? err : null;
      console.warn('[Viewer] report failed:', err);
    }
    if (!btn.isConnected || row.firstElementChild !== btn) return;
    btn.removeAttribute('aria-disabled');
    if (result?.success === true) {
      const hadFocus = document.activeElement === btn;
      const done = document.createElement('span');
      done.className = 'viewer-report-done';
      done.textContent = t('viewer.report_sent', '관리자에게 알렸습니다.');
      row.replaceChildren(done);
      // 단추가 사라져도 초점이 뷰어 밖(body)으로 빠지지 않고, 화면 낭독기는 알린 결과를 읽는다.
      if (hadFocus) {
        done.tabIndex = -1;
        done.focus();
      }
      return;
    }
    const failure = reportFailure(result);
    if (typeof window.showToast === 'function') {
      window.showToast(failure.message, 'error', failure.reference ? { reference: failure.reference } : undefined);
    }
  });
}
