// account_menu.js – 상단 헤더의 계정 아이콘 팝오버(사용자명/KOReader 동기화/로그아웃) 개폐 제어
// scan_activity_status.js의 팝오버 패턴을 그대로 재사용한다.
import { initKosyncSettings } from './kosync_settings.js';

// restoreFocus: 메뉴 안에 키보드 초점이 있을 때 닫히면(Esc) 메뉴를 연 단추로 돌려준다.
// 그냥 숨기면 초점이 문서(body)로 빠져 다음 Tab이 엉뚱한 곳에서 시작한다. 초점이 밖에 있으면 옮기지 않는다.
function setAccountMenuOpen(open, { restoreFocus = false } = {}) {
  const button = document.getElementById('btn-account-menu');
  const popover = document.getElementById('account-menu-popover');
  if (!button || !popover) return;
  const focusInside = !open && !popover.hidden && popover.contains(document.activeElement);
  popover.hidden = !open;
  button.setAttribute('aria-expanded', open ? 'true' : 'false');
  if (restoreFocus && focusInside) button.focus();
}

function initAccountMenuPopover() {
  const button = document.getElementById('btn-account-menu');
  const popover = document.getElementById('account-menu-popover');
  if (!button || !popover || button.dataset.bound === '1') return;
  button.dataset.bound = '1';

  button.addEventListener('click', event => {
    event.stopPropagation();
    setAccountMenuOpen(popover.hidden);
  });
  popover.addEventListener('click', event => {
    event.stopPropagation();
    const profileButton = event.target.closest('[data-role="account-menu-profile"]');
    if (profileButton) {
      setAccountMenuOpen(false);
      if (typeof window.selectCategory === 'function') window.selectCategory('profile');
      return;
    }
    const settingsButton = event.target.closest('[data-role="account-menu-settings"]');
    if (!settingsButton) return;
    setAccountMenuOpen(false);
    if (typeof window.selectCategory === 'function') {
      window.selectCategory('settings');
    }
  });
  document.addEventListener('click', () => setAccountMenuOpen(false));
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') setAccountMenuOpen(false, { restoreFocus: true });
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => {
    initAccountMenuPopover();
    initKosyncSettings();
  });
} else {
  initAccountMenuPopover();
  initKosyncSettings();
}
