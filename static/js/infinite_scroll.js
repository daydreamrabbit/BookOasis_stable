// infinite_scroll.js – IntersectionObserver 기반 무한 스크롤 제어 모듈
import { state } from './state.js';
import { loadBooksList, loadPreviousBooksPage } from './book_list.js';

let infiniteScrollObserver = null;
let infiniteScrollTopObserver = null;

// 다음 쪽을 미리 부르는 거리. 예전 800px(화면 하나 정도)은 빠르게 내리면 다음 쪽이 도착하기 전에 바닥에 닿았다.
// 화면 높이의 2.5배(최소 1600px) 안으로 목록 끝이 들어오면 부른다. 한 쪽이 붙은 뒤 옵저버를 다시 걸 때
// 끝이 아직 이 거리 안이면 곧바로 그다음 쪽을 부른다.
export function nextPagePrefetchDistance(root) {
  const height = Number(root?.clientHeight) || Number(globalThis.innerHeight) || 800;
  return Math.max(1600, Math.round(height * 2.5));
}

export function initInfiniteScrollObserver() {
  const spinner = document.getElementById('infinite-scroll-spinner');
  const spinnerTop = document.getElementById('infinite-scroll-spinner-top');
  const mainContent = document.querySelector('.library-main-content');

  if (spinner) {
    if (infiniteScrollObserver) {
      infiniteScrollObserver.disconnect();
    }

    infiniteScrollObserver = new IntersectionObserver((entries) => {
      // 한 번의 콜백에 같은 대상의 알림이 여럿 올 수 있다(쪽이 붙은 직후 '벗어남'과 곧바로 '들어옴').
      // 첫 알림만 보면 지금은 보이는데도 '벗어남'으로 읽어 다음 쪽을 부르지 않고 멈췄다. 마지막 알림이 지금 상태다.
      const entry = entries[entries.length - 1];
      if (entry?.isIntersecting) {
        const detailView = document.getElementById('book-detail-view');
        if (detailView && detailView.style.display !== 'none') return;

        const currentId = state.currentLibraryId || '';
        if (['history', 'home', 'settings', 'collection', 'plugins', 'stats'].includes(currentId) || currentId.startsWith('plugin_')) return;
        if (state.isLoading || !state.hasMore) return;

        console.log('[InfiniteScroll-Observer] Spinner intersected -> Loading next page...');
        loadBooksList(true);
      }
    }, {
      root: mainContent || null,
      rootMargin: `0px 0px ${nextPagePrefetchDistance(mainContent)}px 0px`,
      threshold: 0
    });

    infiniteScrollObserver.observe(spinner);
  }

  // 초성 점프 등으로 중간 페이지부터 로드된 경우, 위로 스크롤하면 이전 페이지를 이어붙인다.
  if (spinnerTop) {
    if (infiniteScrollTopObserver) {
      infiniteScrollTopObserver.disconnect();
    }

    infiniteScrollTopObserver = new IntersectionObserver((entries) => {
      const entry = entries[entries.length - 1];
      if (entry?.isIntersecting) {
        const detailView = document.getElementById('book-detail-view');
        if (detailView && detailView.style.display !== 'none') return;

        const currentId = state.currentLibraryId || '';
        if (['history', 'home', 'settings', 'collection', 'plugins', 'stats'].includes(currentId) || currentId.startsWith('plugin_')) return;
        if (state.isLoading || state.isLoadingPrevious || !state.hasPrevious) return;

        console.log('[InfiniteScroll-Observer] Top spinner intersected -> Loading previous page...');
        loadPreviousBooksPage();
      }
    }, {
      root: mainContent || null,
      rootMargin: '800px 0px 0px 0px',
      threshold: 0
    });

    infiniteScrollTopObserver.observe(spinnerTop);
  }
}
