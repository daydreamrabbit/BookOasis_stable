// session_notice.js — 로그인이 풀렸을 때 화면 위에 남는 안내 하나.
//
// api.js는 보호된 API가 처음 401(login_required)을 돌려줄 때 'bookoasis:session-expired'를 한 번 보낸다.
// detail.redirecting이 true면 곧 로그인 화면으로 넘어가므로 아무것도 하지 않는다. 넘어가지 않는 조회
// (홈 독서 기록, 설정 불러오기 등)는 화면마다 '불러오지 못했습니다'와 소용없는 '다시 시도'만 보였다.
// 이 안내가 무슨 일인지와 '다시 로그인'을 준다. 닫으면 이 페이지에서는 다시 띄우지 않는다.
//
// 다른 모듈이 import하지 않고 index.html이 다른 모듈보다 먼저 불러온다. 그래야 첫 요청의 401보다
// 듣는 쪽이 먼저 생긴다(api.js는 이 이벤트를 페이지마다 한 번만 보낸다).

const NOTICE_ID = 'session-ended-notice';
const ANNOUNCE_DELAY_MS = 60;
let dismissed = false;

function translate(key, fallback) {
  const value = window.i18n?.t?.(key);
  return value && value !== key ? value : fallback;
}

// data-i18n이 있으면 언어를 바꿀 때 i18n.translateDOM이 다시 쓴다.
function textNode(tag, key, fallback, className) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  el.setAttribute('data-i18n', key);
  el.textContent = translate(key, fallback);
  return el;
}

function isModal(dialog) {
  try { return !!dialog?.open && dialog.matches(':modal'); } catch { return false; }
}

// 모달 대화상자가 열려 있으면 그 밖은 누를 수 없으므로(inert) 맨 위 모달 안에 둔다. 그 대화상자가 닫히면 body로 돌아온다.
function placeNotice(notice) {
  const focused = document.activeElement?.closest?.('dialog');
  const modals = [...document.querySelectorAll('dialog[open]')].filter(isModal);
  const host = isModal(focused) ? focused : (modals[modals.length - 1] || document.body);
  if (notice.parentElement === host) return;
  if (host === document.body) {
    host.prepend(notice);
    return;
  }
  host.appendChild(notice);
  host.addEventListener('close', () => {
    if (notice.isConnected && notice.parentElement === host && !dismissed) document.body.prepend(notice);
  }, { once: true });
}

function buildNotice() {
  const notice = document.createElement('div');
  notice.id = NOTICE_ID;
  notice.className = 'session-notice';
  notice.dataset.sessionNotice = '';
  notice.setAttribute('role', 'alert');
  return notice;
}

function fillNotice(notice) {
  const icon = document.createElement('i');
  icon.className = 'fa-solid fa-right-from-bracket session-notice__icon';
  icon.setAttribute('aria-hidden', 'true');

  const body = document.createElement('div');
  body.className = 'session-notice__body';
  body.append(
    textNode('strong', 'common.session_ended_title', '로그인이 만료되었습니다', 'session-notice__title'),
    textNode('span', 'common.session_ended_desc', '계속하려면 다시 로그인해 주세요.', 'session-notice__desc'),
  );

  const login = document.createElement('button');
  login.type = 'button';
  login.className = 'app-state__action app-state__action--primary session-notice__login';
  login.dataset.sessionNoticeLogin = '';
  login.append(textNode('span', 'common.sign_in_again', '다시 로그인'));
  login.addEventListener('click', () => window.location.assign('/login'));

  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'session-notice__close';
  close.dataset.sessionNoticeClose = '';
  const closeIcon = document.createElement('i');
  closeIcon.className = 'fa-solid fa-xmark';
  closeIcon.setAttribute('aria-hidden', 'true');
  close.append(closeIcon, textNode('span', 'common.close', '닫기', 'sr-only'));
  close.addEventListener('click', dismissSessionNotice);

  notice.replaceChildren(icon, body, login, close);
}

export function showSessionNotice() {
  if (dismissed || !document.body) return null;
  let notice = document.getElementById(NOTICE_ID);
  if (notice) {
    placeNotice(notice);
    return notice;
  }
  // 빈 알림 영역을 먼저 붙이고 조금 뒤에 채워야 화면 낭독기가 새 알림으로 읽는다.
  notice = buildNotice();
  placeNotice(notice);
  setTimeout(() => {
    if (!notice.isConnected || dismissed) return;
    placeNotice(notice);
    fillNotice(notice);
  }, ANNOUNCE_DELAY_MS);
  return notice;
}

export function dismissSessionNotice() {
  dismissed = true;
  const notice = document.getElementById(NOTICE_ID);
  if (!notice) return;
  notice.remove();
}

window.addEventListener('bookoasis:session-expired', (event) => {
  if (event.detail?.redirecting) return;
  showSessionNotice();
});
