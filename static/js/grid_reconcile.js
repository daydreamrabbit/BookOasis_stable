// grid_reconcile.js – 백그라운드 갱신 때 도서 그리드를 통째로 지우지 않고 시리즈 키 기준으로 맞춘다.
// 예전에는 스캔이 끝날 때마다 그리드를 비우고(innerHTML='') 1쪽부터 다시 그려서, 보이던 표지가 모두
// 빈 칸에서 다시 나타나고(깜빡임) 스크롤·키보드 초점·선택이 흔들렸다. 여기서는
// - 바뀌지 않은 카드는 그 엘리먼트(불러온 표지 포함)를 그대로 두고,
// - 바뀐 카드만 새로 만들되 같은 표지면 불러온 이미지를 옮겨 오고(adoptCover),
// - 새 카드는 제자리에 끼우고, 없어진 카드는 빼고, 순서가 바뀐 카드만 최소한으로 옮긴다(가장 긴 증가 부분열).
// - 화면 위쪽에서 떼어 둔 카드(grid_pruning.js)도 같은 순서 안에서 맞춘다.
// - 끝나면 화면에 보이던 카드가 같은 자리에 오도록 스크롤을 되돌리고, 키보드 초점을 돌려 놓는다.
// - onChanges({ removed, replaced })로 목록에서 빠진 카드와 [옛 카드, 새 카드] 쌍을 알려 준다(선택 정리용).

export function seriesItemKey(item) {
  if (!item || typeof item !== 'object') return '';
  if (item.series_key) return String(item.series_key);
  if (item.is_author_group) return `author:${item.author_key || item.series_name || ''}`;
  return `${item.library_id ?? ''}:${item.representative_book_id || item.id || ''}:${item.series_name || ''}`;
}

export function seriesItemSignature(item) {
  try {
    return JSON.stringify(item);
  } catch {
    return '';
  }
}

// 같은 시리즈가 두 번 오면(목록이 바뀌는 사이 페이지 경계가 밀린 경우) 처음 것만 남긴다.
// seen에 이미 그린 키를 넘기면 그 키도 건너뛴다(무한 스크롤로 이어 붙일 때).
export function uniqueSeries(items, seen = new Set()) {
  const result = [];
  for (const item of items || []) {
    const key = seriesItemKey(item);
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(item);
  }
  return result;
}

// values[i] >= 0 인 위치들 가운데 값이 증가하는 가장 긴 부분열의 위치 집합.
function increasingRun(values) {
  const tails = [];
  const tailIndex = [];
  const previous = new Array(values.length).fill(-1);
  values.forEach((value, index) => {
    if (value < 0) return;
    let low = 0;
    let high = tails.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (tails[middle] < value) low = middle + 1;
      else high = middle;
    }
    tails[low] = value;
    tailIndex[low] = index;
    previous[index] = low > 0 ? tailIndex[low - 1] : -1;
  });
  const keep = new Set();
  let cursor = tailIndex[tails.length - 1];
  while (cursor !== undefined && cursor >= 0) {
    keep.add(cursor);
    cursor = previous[cursor];
  }
  return keep;
}

function isCard(node) {
  return !!node && node.nodeType === 1 && node.classList.contains('book-card');
}

export function reconcileGrid(container, incoming, {
  buildCard,
  prunedCards = [],
  setPrunedCards = () => false,
  scrollRoot = null,
  adoptCover = null,
  onChanges = null,
} = {}) {
  const items = uniqueSeries(incoming);
  const live = Array.from(container.children).filter(isCard);
  const liveSet = new Set(live);
  const oldPruned = Array.from(prunedCards);
  const stats = { kept: 0, created: 0, updated: 0, removed: 0, moved: 0, pruned: 0, scrollAdjust: 0 };

  // 1. 지금 보이는 카드와 그 위치(스크롤 기준점), 키보드 초점.
  const anchors = [];
  if (scrollRoot) {
    const box = scrollRoot.getBoundingClientRect();
    for (const card of live) {
      const rect = card.getBoundingClientRect();
      if (rect.bottom > box.top && rect.top < box.bottom) anchors.push([card, rect.top]);
      else if (anchors.length) break;
    }
  }
  const active = document.activeElement;
  const focusedCard = active && container.contains(active) ? active.closest('.book-card') : null;
  const focusedIndex = focusedCard ? live.indexOf(focusedCard) : -1;

  // 2. 키가 같은 카드는 다시 쓰고, 내용이 바뀐 카드만 새로 만든다.
  const byKey = new Map();
  for (const card of [...oldPruned, ...live]) {
    if (card._seriesKey && !byKey.has(card._seriesKey)) byKey.set(card._seriesKey, card);
  }
  const replacedBy = new Map();
  const next = items.map((item) => {
    const key = seriesItemKey(item);
    const old = byKey.get(key);
    if (old) byKey.delete(key);
    if (old && old._seriesSignature === seriesItemSignature(item)) {
      stats.kept += 1;
      return old;
    }
    const card = buildCard(item);
    if (old) {
      adoptCover?.(old, card);
      replacedBy.set(old, card);
      stats.updated += 1;
    } else {
      stats.created += 1;
    }
    return card;
  });
  const liveReplacement = new Set();
  replacedBy.forEach((card, old) => { if (liveSet.has(old)) liveReplacement.add(card); });

  // 3. 떼어 둔 위쪽 구간: 지금 화면에 있는 첫 카드보다 앞에 오는 카드는 떼어 둔 채로 둔다.
  let split = 0;
  if (oldPruned.length) {
    split = next.findIndex((card) => liveSet.has(card) || liveReplacement.has(card));
    if (split < 0) split = 0;
  }
  if (split > 0 && !setPrunedCards(next.slice(0, split))) split = 0;
  if (split === 0 && oldPruned.length) setPrunedCards([]);
  stats.pruned = split;
  const desired = next.slice(split);

  // 4. 화면 구간: 바뀐 카드는 제자리에서 바꾸고, 없어진 카드는 빼고, 순서는 필요한 만큼만 옮긴다.
  replacedBy.forEach((card, old) => { if (liveSet.has(old) && old.parentNode === container) old.replaceWith(card); });
  const removedCards = Array.from(byKey.values());
  removedCards.forEach((card) => {
    stats.removed += 1;
    if (card.parentNode === container) card.remove();
  });
  const current = Array.from(container.children).filter(isCard);
  const position = new Map(current.map((card, index) => [card, index]));
  const keep = increasingRun(desired.map((card) => (position.has(card) ? position.get(card) : -1)));
  const desiredSet = new Set(desired);
  current.forEach((card) => { if (!desiredSet.has(card)) card.remove(); });
  let reference = null;
  for (let index = desired.length - 1; index >= 0; index -= 1) {
    const card = desired[index];
    if (!keep.has(index)) {
      if (position.has(card)) stats.moved += 1;
      container.insertBefore(card, reference);
    }
    reference = card;
  }

  // 5. 보이던 카드가 같은 자리에 오도록 스크롤을 맞춘다(브라우저 자동 보정은 이 영역에서 꺼져 있다).
  if (scrollRoot) {
    for (const [card, top] of anchors) {
      const target = card.isConnected ? card : replacedBy.get(card);
      if (!target || !target.isConnected) continue;
      const delta = target.getBoundingClientRect().top - top;
      if (Math.abs(delta) >= 1) scrollRoot.scrollTop += delta;
      stats.scrollAdjust = Math.round(delta);
      break;
    }
  }

  // 6. 키보드 초점: 같은 카드(또는 그 카드를 대신한 새 카드), 없어졌으면 그 자리에 온 카드로.
  if (focusedCard) {
    let target = focusedCard.isConnected ? focusedCard : replacedBy.get(focusedCard);
    if (!target || !target.isConnected) {
      const remaining = Array.from(container.children).filter(isCard);
      target = remaining[Math.min(Math.max(focusedIndex, 0), remaining.length - 1)] || null;
    }
    const wanted = target === focusedCard && active.isConnected ? active : target;
    if (wanted && document.activeElement !== wanted) wanted.focus({ preventScroll: true });
  }
  onChanges?.({ removed: removedCards, replaced: Array.from(replacedBy.entries()) });
  return stats;
}
