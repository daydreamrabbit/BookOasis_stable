// tab_reveal.js - 설정 탭을 직접 골랐을 때 고른 탭의 제목을 화면 안으로 가져온다.
//
// 좁은 화면에서는 탭 목록이 본문 위에 길게 쌓여, 탭을 눌러도 바뀐 내용의 제목이 화면 아래에 남는다.
// - 제목이 이미 보이면 아무것도 하지 않는다. 넓은 화면의 동작과 포커스 위치가 그대로다.
// - 처음 열 때나 보관함 전환처럼 코드가 탭을 바꾸는 경우에는 부르지 않는다(settings_tab.js의 클릭 처리만 부른다).

import { prefersReducedMotion } from '../utils/motion.js';

const HEADING_GAP = 8;
const MIN_VISIBLE = 32;   // 제목 윗부분이 이만큼은 보여야 "보인다"고 본다.

// 동작 줄이기 판정은 utils/motion.js의 공용 함수를 쓴다. 이 모듈에서 가져다 쓰던 곳을 위해 다시 내보낸다.
export { prefersReducedMotion };

function isRendered(node) {
  return !!node?.getClientRects?.().length;
}

// 탭 내용의 첫 제목. 제목이 없거나 접혀 있으면 탭 내용 자체를 쓴다.
export function panelHeading(panel) {
  if (!panel) return null;
  const headings = Array.from(panel.querySelectorAll?.('.section-title, h2, h3') || []);
  return headings.find(isRendered) || panel;
}

// 스크롤 영역에서 실제로 보이는 세로 범위. 위에 붙어 있는 머리말(sticky)이 가리는 만큼은 뺀다.
function visibleBounds(target, win) {
  const scroller = target.closest?.('.library-main-content') || null;
  const header = scroller?.querySelector?.('.library-header') || null;
  const sticky = header && win.getComputedStyle(header).position === 'sticky'
    ? header.getBoundingClientRect().height : 0;
  const box = scroller?.getBoundingClientRect();
  return {
    sticky,
    top: Math.max(0, box?.top ?? 0) + sticky,
    bottom: Math.min(win.innerHeight, box?.bottom ?? win.innerHeight),
  };
}

// link: 방금 고른 탭 버튼(aria-controls가 탭 내용을 가리킨다). 포커스를 옮겼으면 true.
export function revealSettingsPanel(link, win = window) {
  const doc = win.document;
  const panel = doc.getElementById(link?.getAttribute?.('aria-controls') || '');
  const target = panelHeading(panel);
  if (!target || !isRendered(target)) return false;

  const rect = target.getBoundingClientRect();
  const bounds = visibleBounds(target, win);
  const offscreen = rect.top < bounds.top || rect.top + Math.min(rect.height, MIN_VISIBLE) > bounds.bottom;
  // 다른 탭 안의 버튼으로 넘어온 경우 그 버튼은 숨겨져 포커스가 사라진다. 이때도 제목으로 옮긴다.
  const active = doc.activeElement;
  const focusLost = !!active && active !== doc.body && !isRendered(active);
  if (!offscreen && !focusLost) return false;

  if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
  target.focus({ preventScroll: true });
  if (offscreen) {
    target.style.scrollMarginTop = `${Math.ceil(bounds.sticky) + HEADING_GAP}px`;
    // 움직임 줄이기를 켠 사용자에게는 부드러운 스크롤 없이 바로 옮긴다.
    target.scrollIntoView({ block: 'start', behavior: prefersReducedMotion(win) ? 'auto' : 'smooth' });
  }
  return true;
}
