// book_diagnosis.js – 도서 [진단] 모달 (관리자). 도서 메뉴와 알림센터 문제 카드의 도서 줄에서 연다.
// 결과 렌더는 diagnosis_render.js(순수 함수), 서버는 GET /api/problems/diagnose.
import { diagnosisHtml, scanActionOutcome } from './diagnosis_render.js';
import { escapeActivityText, tr } from './notification_render.js';
import { refreshSystemStatus } from './scan_activity_status.js';
import { createErrorReference, errorReference, stripErrorReference } from './app_state.js';
import { activateFocusTrap } from './utils/focus_trap.js';

let current = null; // { dbType, bookId }
let loadSerial = 0;
let loadController = null;
const pendingActions = new Set();
// 열린 동안의 초점 가두기를 푸는 함수. 창은 class가 library-modal이 아니라서 공통 대화상자 관찰에 잡히지 않으므로 직접 건다.
let releaseFocus = null;

function ensureModal() {
  let modal = document.getElementById('diagnose-modal');
  if (modal) return modal;
  modal = document.createElement('div');
  modal.id = 'diagnose-modal';
  modal.className = 'diagnose-modal';
  modal.hidden = true;
  modal.innerHTML = `
    <div class="diagnose-dialog" role="dialog" aria-modal="true" aria-labelledby="diagnose-modal-title">
      <header class="diagnose-header">
        <strong id="diagnose-modal-title"></strong>
        <button type="button" class="diagnose-close" data-diagnose-action="close" aria-label="close"><i class="fa-solid fa-xmark" aria-hidden="true"></i></button>
      </header>
      <div class="diagnose-body" data-role="diagnose-body"></div>
      <div class="diagnose-notice" data-role="diagnose-notice" hidden></div>
      <footer class="diagnose-footer">
        <button type="button" class="notify-card-btn" data-diagnose-action="rerun"></button>
      </footer>
    </div>`;
  document.body.appendChild(modal);
  modal.addEventListener('click', event => {
    event.stopPropagation();
    if (event.target === modal) { closeBookDiagnosis(); return; }
    const btn = event.target.closest('[data-diagnose-action]');
    if (btn) runAction(btn);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !modal.hidden) closeBookDiagnosis();
  });
  return modal;
}

function setBody(html) {
  const body = document.querySelector('#diagnose-modal [data-role="diagnose-body"]');
  if (body) body.innerHTML = html;
}

// 응답 본문과 문의 번호. 본문이 JSON이 아니면(프록시 오류 화면 등) 빈 본문으로 보고, 5xx면 헤더의 번호를 쓴다.
async function readResult(res) {
  const parsed = await res.json().catch(() => null);
  const data = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  const reference = errorReference(data)
    || (res.status >= 500 ? errorReference({ error_id: res.headers?.get?.('X-Request-ID') }) : '');
  return { ok: res.ok && data.success === true, status: res.status, data, reference };
}

// 진단을 불러오지 못했을 때: 서버 안내(번호를 뗀 것)나 연결 안내를 글자로만 넣고, 문의 번호는 따로 한 줄로 둔다.
function showLoadFailure(result) {
  const body = document.querySelector('#diagnose-modal [data-role="diagnose-body"]');
  if (!body) return;
  const server = stripErrorReference(result?.data?.error, result?.reference);
  const note = document.createElement('div');
  note.className = 'notify-card-note is-error';
  note.setAttribute('role', 'alert');
  note.textContent = server
    ? tr('problems.action.failed', { error: server }, `처리하지 못했습니다: ${server}`)
    : tr('context_menu.toast_request_failed', {}, '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
  body.replaceChildren(note);
  const reference = createErrorReference(result?.reference);
  if (reference) body.append(reference);
}

// 경로 스캔이 오류와 함께 끝났을 때 경로별 줄을 창 안에 남긴다(알림은 몇 초 뒤 사라진다). 글자로만 넣는다.
function setNotice(outcome) {
  const notice = document.querySelector('#diagnose-modal [data-role="diagnose-notice"]');
  if (!notice) return;
  const lines = outcome?.lines || [];
  notice.replaceChildren();
  notice.hidden = !lines.length;
  if (!lines.length) return;
  const title = document.createElement('p');
  title.textContent = outcome.message;
  const list = document.createElement('ul');
  lines.forEach((line) => {
    const item = document.createElement('li');
    item.textContent = line;
    list.appendChild(item);
  });
  notice.append(title, list);
}

async function load() {
  if (!current) return;
  const target = current;
  const serial = ++loadSerial;
  loadController?.abort();
  const controller = new AbortController();
  loadController = controller;
  setBody(`<div class="notify-card-note">${escapeActivityText(tr('diagnose.running', {}, '진단 중... (원격 드라이브는 몇 초 걸릴 수 있습니다)'))}</div>`);
  try {
    const res = await fetch(`/api/problems/diagnose?type=${encodeURIComponent(target.dbType)}&book_id=${encodeURIComponent(target.bookId)}`, {signal: controller.signal});
    const result = await readResult(res);
    if (serial !== loadSerial || current !== target) return;
    if (!result.ok) {
      showLoadFailure(result);
      return;
    }
    setBody(diagnosisHtml(result.data));
  } catch (err) {
    if (serial !== loadSerial || current !== target || err.name === 'AbortError') return;
    // 연결 오류의 예외 글(Failed to fetch 등)은 보이지 않는다.
    showLoadFailure(null);
  }
}

// showToast는 글자를 textContent로 넣는다. 미리 이스케이프하면 &amp; 같은 글자가 그대로 보인다.
// options.reference: 서버 문의 번호(알림 아래 줄에 따로 보인다).
function toast(message, type = 'success', options) {
  if (typeof window.showToast === 'function') window.showToast(String(message ?? ''), type, options);
}

// 다시 그린 진단 결과에서 같은 조치 버튼(없으면 '다시 진단')으로 초점을 돌려준다.
function refocusAction(action, dataset) {
  const modal = document.getElementById('diagnose-modal');
  if (!modal || modal.hidden) return;
  const active = document.activeElement;
  // 창 상자 자체는 다시 그리는 동안 초점이 잠시 머무는 자리다(초점 가두기가 옮겨 둔다). 사용자가 고른 곳이 아니므로 버튼으로 옮긴다.
  const parked = active === modal.querySelector('.diagnose-dialog');
  if (active && active !== document.body && !parked && active.isConnected && modal.contains(active)) return;
  const same = [...modal.querySelectorAll(`[data-diagnose-action="${CSS.escape(action)}"]`)]
    .find(el => (el.dataset.scanPath || '') === (dataset.scanPath || '') && (el.dataset.bookId || '') === (dataset.bookId || ''));
  (same || modal.querySelector('[data-diagnose-action="rerun"]'))?.focus({ preventScroll: true });
}

async function runAction(btn) {
  const action = btn.getAttribute('data-diagnose-action');
  if (action === 'close') { closeBookDiagnosis(); return; }
  if (action === 'rerun') { load(); return; }
  if (!current) return;
  const target = current;
  const d = { ...btn.dataset };
  const key = JSON.stringify([action, d.libraryId || '', d.scanPath || '', d.bookId || '']);
  if (pendingActions.has(key)) return;
  pendingActions.add(key);
  // disabled로 잠그면 누른 버튼의 초점이 사라지므로 aria-disabled로 표시하고 겹친 요청만 막는다.
  btn.setAttribute('aria-disabled', 'true');
  let reload = false;
  try {
    let res;
    if (action === 'rescan_path') {
      const fd = new FormData();
      fd.append('type', target.dbType);
      fd.append('path', d.scanPath || '');
      res = await fetch(`/api/media/libraries/${encodeURIComponent(d.libraryId)}/scan-path`, { method: 'POST', body: fd });
    } else if (action === 'rescan_book') {
      res = await fetch('/api/media/books/scan-batch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ type: target.dbType, book_ids: [Number(d.bookId)], scope: 'book' }),
      });
    } else {
      return;
    }
    const result = await readResult(res);
    const outcome = scanActionOutcome(action, result, d.scanPath || '');
    if (current === target) setNotice(outcome);
    toast(outcome.message, outcome.kind, outcome.reference ? { reference: outcome.reference } : undefined);
    if (outcome.kind !== 'error') refreshSystemStatus();
    reload = action === 'rescan_path' && result.ok && current === target;
  } catch (err) {
    if (err?.name !== 'AbortError') {
      toast(tr('context_menu.toast_request_failed', {}, '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.'), 'error');
    }
  } finally {
    pendingActions.delete(key);
    btn.removeAttribute('aria-disabled');
  }
  if (reload) {
    await load();
    refocusAction(action, d);
  }
}

export function openBookDiagnosis(dbType, bookId, title = '') {
  if (!bookId) return;
  const modal = ensureModal();
  current = { dbType: dbType || 'general', bookId };
  modal.querySelector('#diagnose-modal-title').textContent = title
    ? `${tr('diagnose.title', {}, '진단')} · ${title}` : tr('diagnose.title', {}, '진단');
  modal.querySelector('[data-diagnose-action="rerun"]').textContent = tr('diagnose.rerun', {}, '다시 진단');
  modal.querySelector('.diagnose-close').setAttribute('aria-label', tr('common.close', {}, '닫기'));
  setNotice(null);
  modal.hidden = false;
  // 열면 초점을 창 상자로 옮기고(제목이 읽힌다) Tab을 창 안에 가둔다(뒤 화면은 inert). 닫으면 연 곳(도서 카드, 알림 카드 단추)으로 돌려준다.
  // 전에는 초점이 뒤의 도서 카드에 남아 Tab이 뒤 화면만 돌았고, body 끝에 붙은 창의 단추에는 닿지 않았다.
  // 결과를 다시 그리는 동안('진단 중…') 단추가 사라지면 초점은 창 상자에 머물렀다가 refocusAction이 같은 단추로 돌려준다.
  if (!releaseFocus) {
    const dialog = modal.querySelector('.diagnose-dialog');
    releaseFocus = activateFocusTrap(modal, { container: dialog, initialFocus: dialog, onEscape: closeBookDiagnosis });
  }
  load();
}

export function closeBookDiagnosis() {
  ++loadSerial;
  loadController?.abort();
  const modal = document.getElementById('diagnose-modal');
  if (modal) modal.hidden = true;
  current = null;
  const release = releaseFocus;
  releaseFocus = null;
  release?.();
}

window.openBookDiagnosis = openBookDiagnosis;
