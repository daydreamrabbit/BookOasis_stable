// motion.js - 운영체제의 '동작 줄이기'(prefers-reduced-motion: reduce)를 따른다.
//
// Chrome은 스크립트가 부른 scrollTo·scrollBy·scrollIntoView의 behavior: 'smooth'를 이 설정에 맞춰 바꾸지 않는다.
// 부드러운 스크롤을 쓰는 곳은 scrollBehavior()로 고르게 해, 동작 줄이기를 켠 사용자에게는 바로 옮겨 준다.
// CSS 쪽(전환·등장 움직임)은 style.css 끝의 같은 미디어 절이 맡는다.

export function prefersReducedMotion(win = globalThis.window) {
  return !!win?.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
}

export function scrollBehavior(win = globalThis.window) {
  return prefersReducedMotion(win) ? 'auto' : 'smooth';
}
