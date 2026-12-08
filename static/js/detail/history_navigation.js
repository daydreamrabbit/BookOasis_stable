// A browser popstate can require an asynchronous list restore before returning
// to a retained detail. Start that work, then reactivate detail synchronously
// so the intermediate list never gets painted as a separate screen.
export async function restoreBehindDetail(navigate, activateDetail) {
  const pendingNavigation = navigate();
  activateDetail();
  await pendingNavigation;
}

export function matchesRetainedDetailHistory(retained, target) {
  if (!retained?.hasContent || target?.view !== 'detail') return false;

  return String(retained.series || '') === String(target.series || '')
    && (!target.libraryId || String(retained.libraryId || '') === String(target.libraryId))
    && (!target.repBookId || String(retained.representativeBookId || '') === String(target.repBookId))
    && (!target.type || String(retained.libraryType || 'general') === String(target.type));
}

// A related series is a new navigation entry; refreshing or restoring the
// same series must not append another entry (including browser back/forward).
export function isDifferentDetail(previous, next) {
  return previous?.view === 'detail' && (
    String(previous.series || '') !== String(next.series || '')
    || String(previous.libraryId || '') !== String(next.libraryId || '')
    || String(previous.type || 'general') !== String(next.type || 'general')
  );
}

// 브라우저 뒤로·앞으로 가기(안드로이드 뒤로 제스처 포함)가 보이는 상세를 떠나기 전에 상세 화면에 묻는다.
// 저장하지 않은 편집이 있는 상세 번들(내장 상세)은 이 이벤트를 받아 확인 창을 띄우고, 사용자가 머무르기를
// 고르면 preventDefault()로 알린다.
export const DETAIL_LEAVE_EVENT = 'kiwiki:detail-leave';

export function askDetailToLeave(target = window) {
  return target.dispatchEvent(new CustomEvent(DETAIL_LEAVE_EVENT, { cancelable: true }));
}

// 지금 기록의 순번(Navigation API). 모르는 브라우저에서는 null이다.
export function currentHistoryIndex(nav = globalThis.navigation) {
  const index = nav?.currentEntry?.index;
  return Number.isInteger(index) && index >= 0 ? index : null;
}

// 머무르기로 상세 기록에 되돌아가는 중이면 그 상세 기록의 state.
let pendingDetailReturn = null;

// popstate를 그대로 처리해도 되면 true. 사용자가 상세에 머무르기를 고르면 방금 떠난 상세 기록으로 되돌아가고
// false를 돌려준다(화면은 바꾸지 않는다). 뷰어를 닫는 뒤로 가기와 같은 상세로 오는 기록은 묻지 않는다.
// entry는 상세 기록이 지금 기록이 될 때 남긴 { state, index }다(detail/index.js, tab_media_library.js).
// 새 기록을 넣지 않고 history.go로 되돌아간다. popstate 안에서 pushState로 넣은 기록은 Chrome이 사용자 동작 없이
// 넣은 기록으로 보고 다음 뒤로 가기에서 앱 기록 전체를 건너뛰고, 앞으로 가기 기록과 순서도 흐트러진다.
export function allowHistoryLeaveFromDetail({
  detailVisible, viewerOpen, nextState, entry, ask = askDetailToLeave, historyApi = window.history,
  currentIndex = currentHistoryIndex(),
}) {
  if (!detailVisible || viewerOpen || !entry?.state) return true;
  if (nextState?.view === 'detail' && !isDifferentDetail(entry.state, nextState)) return true;
  if (ask()) return true;
  // 순번을 알면 몇 칸을 옮겨 왔든 그 상세 기록으로 간다. 모르면 한 칸 뒤로 온 것으로 본다(가장 흔한 뒤로 가기).
  const delta = Number.isInteger(entry.index) && Number.isInteger(currentIndex) ? entry.index - currentIndex : 1;
  if (delta) {
    pendingDetailReturn = entry.state;
    historyApi.go(delta);
  }
  return false;
}

// 머무르기로 상세 기록에 되돌아와 생긴 popstate면 true다. 이 popstate는 화면을 바꾸지 않는다.
// 다음 popstate 한 번만 확인하고 표시를 지운다.
export function consumeDetailReturn(nextState) {
  const expected = pendingDetailReturn;
  pendingDetailReturn = null;
  return !!expected && nextState?.view === 'detail' && !isDifferentDetail(expected, nextState);
}

// 키보드로 상세를 떠나는 앱 이동(로고 Enter, 검색 Enter, 서재 종류 단축키) 전에 상세 화면에 묻는다.
// 상세가 보이지 않으면 묻지 않는다. 떠나도 되면 true.
export function mayLeaveVisibleDetail(ask = askDetailToLeave, doc = globalThis.document) {
  const view = doc?.getElementById?.('book-detail-view');
  const hidden = !view || view.style.display === 'none' || globalThis.getComputedStyle?.(view).display === 'none';
  return hidden ? true : ask();
}
