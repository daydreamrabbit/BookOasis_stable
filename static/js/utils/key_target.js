// key_target.js – 키를 누른 곳이 글을 쓰는 자리인지 판단한다(전역 단축키 공용).
//
// document나 window에 단 키 처리기에서 event.target은 Shadow DOM 안쪽을 가리키지 못하고 그림자 루트의
// 주인(host) 요소로 보인다. 플러그인 홈 위젯이나 뷰어의 듣기 설정처럼 열린(open) Shadow DOM 안에 있는
// 입력칸에서 쓴 q·숫자·화살표·Space가 보스키, 서재 종류 바꾸기, 쪽 넘기기로 처리되지 않도록,
// 실제로 키를 받은 요소(event.composedPath()의 첫 요소)를 본다.
// 닫힌(closed) Shadow DOM 안쪽은 밖에서 볼 수 없으므로 판단하지 못한다.
// easter_egg_boss_key.js는 모듈이 아닌 일반 스크립트라 같은 판단을 따로 갖고 있다. 고치면 함께 고친다.

// 글을 쓰거나 값을 고르는 데 키를 쓰는 역할. 이런 요소에서 누른 키는 그 요소의 것이다.
const EDITING_ROLES = new Set(['textbox', 'searchbox', 'combobox', 'spinbutton']);

// 키를 실제로 받은 요소. Shadow DOM 밖이면 event.target과 같다.
export function keyEventOrigin(event) {
  const path = typeof event?.composedPath === 'function' ? event.composedPath() : null;
  const first = path && path.length ? path[0] : null;
  if (first && first.nodeType === 1) return first;
  return event?.target ?? null;
}

// 입력칸·글상자·고르기 상자, 편집 가능한 글(contenteditable), 글상자 역할을 하는 요소인지.
export function isEditableElement(element) {
  if (!element || typeof element !== 'object') return false;
  if (element.isContentEditable) return true;
  const tag = String(element.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  const role = typeof element.getAttribute === 'function' ? element.getAttribute('role') : null;
  return !!role && EDITING_ROLES.has(role.trim().toLowerCase());
}

// 이 키가 글을 쓰는 중에 눌렸는지: 한글 같은 입력기 조합 중이거나, 키를 받은 요소가 편집 가능한 자리다.
export function isEditingKeyEvent(event) {
  if (!event) return false;
  if (event.isComposing || event.keyCode === 229) return true;
  return isEditableElement(keyEventOrigin(event));
}
