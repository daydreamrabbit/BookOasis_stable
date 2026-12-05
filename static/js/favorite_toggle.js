// favorite_toggle.js – 카드 즐겨찾기 별 버튼의 상태 계산/적용/복원 (DOM 요소 하나만 다루는 순수 헬퍼)과 실패 안내
//
// 예전에는 버튼의 data-next-status를 그대로 읽어 요청했는데, 성공 후 그 속성을 갱신하지 않고 목록도
// 다시 그리지 않아서 같은 카드의 별을 두 번 누르면 같은 상태(예: 등록)를 또 보내 해제할 수 없었다.
// 다음 상태는 항상 "지금 화면의 별 상태"에서 계산하고, 적용할 때 data-next-status도 함께 맞춘다.
import { errorReference, stripErrorReference } from './app_state.js';

const ACTIVE_ICON_CLASS = 'fa-solid fa-star';
const INACTIVE_ICON_CLASS = 'fa-regular fa-star';

export function readNextFavoriteStatus(btn) {
  return btn && btn.classList.contains('active') ? 0 : 1;
}

export function applyFavoriteState(btn, active) {
  if (!btn) return;
  if (active) btn.classList.add('active');
  else btn.classList.remove('active');
  const icon = btn.querySelector('i');
  if (icon) icon.className = active ? ACTIVE_ICON_CLASS : INACTIVE_ICON_CLASS;
  btn.setAttribute('data-next-status', active ? '0' : '1');
  btn.setAttribute('aria-pressed', active ? 'true' : 'false');
}

export function snapshotFavoriteState(btn) {
  const icon = btn.querySelector('i');
  return {
    active: btn.classList.contains('active'),
    iconClass: icon ? icon.className : null,
    nextStatus: btn.getAttribute('data-next-status'),
    ariaPressed: btn.getAttribute('aria-pressed'),
  };
}

function restoreAttribute(btn, name, value) {
  if (value === null || value === undefined) btn.removeAttribute(name);
  else btn.setAttribute(name, value);
}

export function restoreFavoriteState(btn, snapshot) {
  if (!btn || !snapshot) return;
  if (snapshot.active) btn.classList.add('active');
  else btn.classList.remove('active');
  const icon = btn.querySelector('i');
  if (icon && snapshot.iconClass !== null) icon.className = snapshot.iconClass;
  restoreAttribute(btn, 'data-next-status', snapshot.nextStatus);
  restoreAttribute(btn, 'aria-pressed', snapshot.ariaPressed);
}

// 요청이 끝나기 전에 같은 별을 다시 눌러 서로 엇갈린 요청이 나가는 것을 막는다.
export function isFavoritePending(btn) {
  return !!btn && btn.dataset && btn.dataset.favoritePending === '1';
}

export function setFavoritePending(btn, pending) {
  if (btn && btn.dataset) btn.dataset.favoritePending = pending ? '1' : '0';
}

function translate(key) {
  const value = typeof window !== 'undefined' ? window.i18n?.t?.(key) : '';
  return value && value !== key ? value : '';
}

// 즐겨찾기 요청이 실패했을 때 보여 줄 글과 문의 번호.
// result: api.js의 toggleFavorite/toggleSeriesFavorite/toggleAuthorFavorite가 돌려준 실패 본문.
// - 서버가 번역해 보낸 이유(끝의 " [번호]"는 뗀다)를 그대로 쓰고, 번호는 따로 돌려준다.
// - 서버에 닿지 못했으면 연결을 확인하라는 글, 503인데 이유가 없으면 잠시 뒤 다시 하라는 글을 쓴다.
// 돌려준 글은 textContent로만 넣어야 한다(innerHTML 금지).
export function favoriteFailureNotice(result, fallbackKey = 'modal.fav_fail') {
  if (result?.error_code === 'network_error') {
    return { message: translate('book_list.card_fav_network_failed') || '서버에 연결하지 못해 즐겨찾기를 바꾸지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.', reference: '' };
  }
  const reference = errorReference(result);
  const reason = typeof result?.error === 'string' ? stripErrorReference(result.error, reference) : '';
  if (reason) return { message: reason, reference };
  if (Number(result?.http_status) === 503) {
    return { message: translate('book_list.card_fav_busy') || '서버가 바빠 즐겨찾기를 바꾸지 못했습니다. 잠시 후 다시 시도해 주세요.', reference };
  }
  return { message: translate(fallbackKey) || translate('modal.fav_fail') || '즐겨찾기 갱신에 실패했습니다.', reference };
}

// 실패를 오류 토스트(role="alert")로 알린다. 초점은 옮기지 않는다.
export function showFavoriteFailure(result, fallbackKey) {
  const notice = favoriteFailureNotice(result, fallbackKey);
  if (typeof window !== 'undefined' && typeof window.showToast === 'function') {
    window.showToast(notice.message, 'error', { reference: notice.reference });
  }
  return notice;
}
