// card_keyboard.js – 작품 카드와 상세 화면의 권 카드를 키보드로 연다.
// 카드는 <div>라서 포커스를 받아도 Enter에 반응하지 않는다. 카드마다 리스너를 달지 않고 document에서 한 번만 듣고,
// 카드 자신이 포커스를 가진 채 Enter가 눌리면 click을 보낸다. 그래서 마우스 클릭과 같은 경로(ui.js, detail/index.js)로 한 번만 열린다.
const CARD_SELECTOR = '.book-card[tabindex], .vol-grid-card[tabindex]';

// 뷰어처럼 화면을 덮는 창이 떠 있으면 뒤에 남은 카드가 포커스를 갖고 있어도 다시 열지 않는다.
// 화면에 보이는 부분 중 한 곳이라도 카드가 드러나 있는지로 판단한다(위에 붙은 머리말이 일부만 가린 경우는 연다).
function isExposed(card) {
  const rect = card.getBoundingClientRect();
  const left = Math.max(rect.left, 0);
  const top = Math.max(rect.top, 0);
  const right = Math.min(rect.right, window.innerWidth);
  const bottom = Math.min(rect.bottom, window.innerHeight);
  if (right - left < 1 || bottom - top < 1) return true;   // 스크롤로 화면 밖에 있는 카드는 가려진 것이 아니다.
  const xs = [left + 8, (left + right) / 2, right - 8];
  const ys = [top + 8, (top + bottom) / 2, bottom - 8];
  return xs.some(x => ys.some(y => card.contains(document.elementFromPoint(x, y))));
}

function onCardKeydown(event) {
  if (event.key !== 'Enter' || event.defaultPrevented || event.repeat || event.isComposing) return;
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const card = event.target;
  // 카드 안의 버튼(즐겨찾기, 이어 읽기, 선택)이나 입력란에서 누른 Enter는 건드리지 않는다.
  if (!card?.matches?.(CARD_SELECTOR) || !isExposed(card)) return;
  event.preventDefault();
  card.click();
}

if (!window.__bookOasisCardKeyboardBound) {
  window.__bookOasisCardKeyboardBound = true;
  document.addEventListener('keydown', onCardKeydown);
}
