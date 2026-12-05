// return_focus.js – 상세 화면을 닫고 목록·홈으로 돌아올 때 키보드 초점을 열었던 카드로 돌려놓는다.
//
// 상세 화면이 가려지면 그 안에 있던 초점(뒤로 버튼, 상태 블록의 버튼 등)은 BODY로 떨어진다.
// 키보드·화면 낭독기 사용자는 그러면 페이지 처음부터 다시 찾아가야 한다.
// 그래서 상세를 열 때 초점이 있던 요소(또는 누른 카드)를 기억해 두고, 상세가 아닌 화면으로 바뀐 뒤
// 초점이 갈 곳을 잃었을 때만 그 요소로 돌려놓는다. 그 요소가 다시 그려져 사라졌으면 같은 작품의
// 카드를, 그것도 없으면 보이는 첫 카드를 고른다. 사용자가 이미 다른 곳에 초점을 두었으면 건드리지 않는다.

let remembered = null;

function isVisible(element) {
  return !!element && element.isConnected && element.getClientRects().length > 0;
}

function focusIsLost(detailView) {
  const active = document.activeElement;
  if (!active || active === document.body || active === document.documentElement) return true;
  if (detailView && detailView.contains(active)) return true;
  return !isVisible(active);
}

function seriesCard(seriesName, bookId) {
  if (!seriesName) return null;
  const cards = Array.from(document.querySelectorAll('.book-card'))
    .filter(card => card.dataset.seriesName === seriesName && isVisible(card));
  return cards.find(card => !bookId || String(card.dataset.bookId || '') === String(bookId)) || cards[0] || null;
}

function firstVisibleCard() {
  return Array.from(document.querySelectorAll('.book-card')).find(isVisible) || null;
}

function focusableIn(card) {
  if (!card) return null;
  if (card.tabIndex >= 0 || card.matches('a[href], button')) return card;
  return card.querySelector('a[href], button, [tabindex="0"]') || null;
}

function pickTarget() {
  if (!remembered) return firstVisibleCard();
  const { element, seriesName, bookId } = remembered;
  if (isVisible(element)) return element;
  return seriesCard(seriesName, bookId) || firstVisibleCard();
}

// 상세를 처음 열 때(이미 열린 상세 안에서 다른 작품으로 옮겨 갈 때는 부르지 않는다) 돌아올 곳을 기억한다.
export function rememberDetailOpener(openingCard, seriesName, bookId) {
  const active = document.activeElement;
  const fromFocus = active && active !== document.body && active !== document.documentElement ? active : null;
  const card = openingCard || fromFocus?.closest?.('.book-card') || null;
  remembered = {
    element: fromFocus && (!card || card.contains(fromFocus) || fromFocus === card) ? fromFocus : (card || fromFocus),
    seriesName: card?.dataset?.seriesName || seriesName || '',
    bookId: card?.dataset?.bookId || bookId || '',
  };
}

export function restoreFocusAfterDetail(detailView) {
  const attempt = () => {
    if (!focusIsLost(detailView)) return true;
    const target = focusableIn(pickTarget());
    if (!target) return false;
    target.focus({ preventScroll: true });
    return document.activeElement === target;
  };
  // 목록이 늦게 다시 그려질 수 있으므로 한 프레임 뒤와 조금 뒤에 한 번 더 확인한다.
  requestAnimationFrame(() => {
    if (attempt()) return;
    setTimeout(attempt, 250);
  });
}

// 상세가 보이는 동안 다른 화면으로 바뀌면(뒤로 버튼, 브라우저 뒤로, 홈으로) 초점을 돌려놓는다.
export function installDetailReturnFocus() {
  if (window.__bookOasisDetailReturnFocus) return;
  window.__bookOasisDetailReturnFocus = true;
  window.addEventListener('bookoasis:view-changing', (event) => {
    const viewName = event.detail?.viewName;
    const detailView = document.getElementById('book-detail-view');
    if (viewName === 'detail' || !detailView) return;
    const detailWasShown = detailView.style.display !== 'none' && detailView.getClientRects().length > 0;
    if (!detailWasShown) return;
    restoreFocusAfterDetail(detailView);
  });
}
