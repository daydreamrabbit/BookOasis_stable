// static/js/video_library.js - 영상 강좌 전용 브라우징 화면
// 사이드바(라이브러리 목록 + 추가/수정/삭제/스캔 CRUD)는 기존 category/index.js를 그대로 재사용하고
// (data-library-type="video" 상태에서 Home/History/즐겨찾기/컬렉션/스마트추천/플러그인 메뉴는 CSS로 숨김),
// 그리드 콘텐츠(강좌 카드)만 전용 렌더러로 대체한다. 카드 클릭은 오디오북과 동일하게 공용 상세화면
// 파이프라인(openBookDetail)을 그대로 타서, 상세화면/에피소드 목록/재생시간 저장 UI가 오디오북과 일치한다.
import { openBookDetail } from './detail/index.js';
import { updateLibraryTotalCount, updateSearchActionButtonUI } from './book_list.js';
import { positionMenuAtPoint, hideFloatingMenu, bindFloatingMenuOutsideClose } from './context_menu_manager.js';
import { state } from './state.js';
import { renderState, focusStateAction, isSessionEnded, sessionEndedState, errorReference } from './app_state.js';
import { listEmptyState, NO_LIBRARIES_CHANGED_EVENT } from './list_empty_state.js';
import { toggleSeriesFavorite } from './api.js';
import { readNextFavoriteStatus, isFavoritePending, setFavoritePending, showFavoriteFailure } from './favorite_toggle.js';

function escapeHtml(str) {
  return String(str || '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[ch]));
}

// 언어 팩 문구. 사전이 없거나 키가 없으면(키가 그대로 오면) 한국어 기본 문구에 같은 변수를 넣어 쓴다.
function tr(key, fallback, vars = {}) {
  const text = window.i18n?.t?.(key, vars);
  if (typeof text === 'string' && text && text !== key) return text;
  return fallback.replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match));
}

// 강좌 전체 길이. 공용 formatDurationLong은 한국어로만 쓰므로 같은 규칙(0초면 '분석전', 시간이 있으면 시간·분)을 언어 팩으로 쓴다.
function formatDuration(totalSeconds) {
  const sec = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  if (sec <= 0) return tr('detail.not_analyzed', '분석전');
  const hours = Math.floor(sec / 3600);
  const minutes = Math.floor((sec % 3600) / 60);
  if (hours > 0) return tr('video_library.duration_hours', '{hours}시간 {minutes}분', { hours, minutes });
  return tr('video_library.duration_minutes', '{minutes}분', { minutes });
}

let lastLoadedVideos = [];
let lastLoadedLibraryId = null;

// 영상 강좌 카드 전용 우클릭 컨텍스트 메뉴 - 일반 도서용 book-context-menu는
// books 테이블 기준 액션(즉시 스캔/읽지 않음 처리 등)이라 video_id에 대응하지 않으므로,
// 실제로 동작하는 항목(상세보기/즐겨찾기/컬렉션 추가)만 담은 축소 메뉴를 별도로 둔다.
let videoContextMenuBound = false;
let currentContextCard = null;

function bindVideoContextMenuOnce() {
  if (videoContextMenuBound) return;
  videoContextMenuBound = true;
  const menu = document.getElementById('video-context-menu');
  if (!menu) return;

  menu.addEventListener('click', (event) => {
    if (event.target.closest('[data-role="video-context-close"]')) {
      hideFloatingMenu(menu);
      return;
    }
    const actionEl = event.target.closest('[data-role="video-context-action"]');
    if (!actionEl || !currentContextCard) return;
    const action = actionEl.getAttribute('data-action');
    const card = currentContextCard;
    hideFloatingMenu(menu);

    if (action === 'open-detail') {
      const videoId = parseInt(card.getAttribute('data-video-id'), 10);
      const title = card.getAttribute('data-video-title') || '';
      if (Number.isFinite(videoId)) {
        openBookDetail(null, title, card.dataset.libraryId || lastLoadedLibraryId, videoId, title);
      }
    } else if (action === 'toggle-favorite') {
      card.querySelector('[data-role="video-course-favorite"]')?.click();
    } else if (action === 'add-to-collection') {
      card.querySelector('[data-role="video-course-add-collection"]')?.click();
    }
  });

  bindFloatingMenuOutsideClose(menu);
}

function showVideoContextMenu(x, y, card, libraryId) {
  bindVideoContextMenuOnce();
  currentContextCard = card;
  card.dataset.libraryId = libraryId ?? '';

  const title = card.getAttribute('data-video-title') || '';
  const titleEl = document.getElementById('video-ctx-title');
  if (titleEl) titleEl.textContent = title || tr('context_menu.video_menu_title', '강좌 메뉴');

  const favBtn = card.querySelector('[data-role="video-course-favorite"]');
  const favLabelEl = document.getElementById('video-ctx-favorite-label');
  if (favLabelEl) favLabelEl.textContent = favBtn?.classList.contains('active') ? tr('detail.favorite_remove', '즐겨찾기 해제') : tr('detail.favorite_add', '즐겨찾기 추가');

  positionMenuAtPoint('video-context-menu', x, y, { zIndex: 20060 });
}

function updateVideoTotalCount(videos) {
  const totalEpisodes = videos.reduce((sum, v) => sum + (parseInt(v.total_episodes, 10) || 0), 0);
  updateLibraryTotalCount(videos, { total_series_count: videos.length, total_book_count: totalEpisodes });
}

// 강좌 목록이 고른 빈 안내. 고르는 함수를 안내에 붙여 두어, 서재가 하나도 없는지 나중에 알게 되면
// 같은 조건으로 안내만 다시 고른다(목록이 사이드바의 서재 목록보다 먼저 그려질 수 있다).
const videoEmptyChoosers = new WeakMap();

function renderVideoEmptyState(container, choose) {
  const block = renderState(container, choose());
  if (block) {
    block.dataset.emptySource = 'video';
    videoEmptyChoosers.set(block, choose);
  }
  return block;
}

window.addEventListener(NO_LIBRARIES_CHANGED_EVENT, (event) => {
  if (state.currentLibraryType !== 'video' || event.detail?.type !== 'video') return;
  const container = document.getElementById('books-list-container');
  const block = container?.querySelector(':scope > .app-state[data-empty-source="video"]');
  const choose = block && videoEmptyChoosers.get(block);
  if (!choose) return;
  const hadFocus = block.contains(document.activeElement);
  renderVideoEmptyState(container, choose);
  if (hadFocus) container.querySelector('.app-state__action')?.focus({ preventScroll: true });
});

// 강좌가 하나도 안 보일 때: 검색 때문인지(검색어와 '검색 지우기'), 서재가 비었는지 구분해 알린다.
function renderVideoCourseCards(videos, libraryId, query = '') {
  const container = document.getElementById('books-list-container');
  if (!container) return;

  if (videos.length === 0) {
    const typed = String(document.getElementById('library-search')?.value || '').trim();
    renderVideoEmptyState(container, () => listEmptyState({ search: !!query, filters: false, query: typed || query, content: 'courses' }));
    return;
  }

  const addToCollection = escapeHtml(tr('collections.add_title', '컬렉션에 추가'));
  // 별 단추는 눌림 상태(aria-pressed)를 알리므로 이름은 '즐겨찾기' 하나다.
  const favoriteLabel = escapeHtml(tr('video_library.favorite', '즐겨찾기'));
  const episodeBadge = count => escapeHtml(tr(count === 1 ? 'video_library.episode_badge_one' : 'video_library.episode_badge', '{count}편', { count }));
  // #books-list-container 자체가 이미 .books-grid(display:grid) 클래스를 갖고 있으므로,
  // 일반 도서 그리드와 동일하게 카드를 컨테이너의 직속 자식으로 주입해야 한다.
  // (내부에 .books-grid로 한 번 더 감싸면 그리드가 중첩되어 카드가 1열로 무너지고 커버 이미지가 넘친다.)
  container.innerHTML = videos.map(v => {
    const isFav = Number(v.is_favorite) === 1;
    return `
    <div class="book-card" data-role="video-course-card" data-video-id="${v.id}" data-video-title="${escapeHtml(v.title)}">
      <div class="book-card-cover">
        <div class="book-card-overlay"></div>
        <img src="/api/media/videos/${v.id}/cover" alt="${escapeHtml(v.title)}" decoding="async" loading="lazy" onload="this.classList.add('is-loaded')">
        <div class="book-badge-count">${episodeBadge(Number(v.total_episodes) || 0)}</div>
        <button class="btn-card-fav-toggle" data-role="video-course-add-collection" title="${addToCollection}"
                style="position:absolute; top:8px; left:8px; background: rgba(var(--app-panel-rgb), 0.75); border:none; color:var(--app-accent-text); width:1.9rem; height:1.9rem; border-radius:50%; cursor:pointer; display:flex; align-items:center; justify-content:center; z-index:2;">
          <i class="fa-solid fa-folder-plus" aria-hidden="true"></i>
        </button>
        <button type="button" class="btn-card-fav-toggle ${isFav ? 'active' : ''}" data-role="video-course-favorite" data-next-status="${isFav ? 0 : 1}" aria-pressed="${isFav ? 'true' : 'false'}" title="${favoriteLabel}"
                style="position:absolute; top:8px; right:8px; background: rgba(var(--app-panel-rgb), 0.75); border:none; color:${isFav ? '#eab308' : '#94a3b8'}; width:1.9rem; height:1.9rem; border-radius:50%; cursor:pointer; display:flex; align-items:center; justify-content:center; z-index:2;">
          <i aria-hidden="true" class="${isFav ? 'fa-solid' : 'fa-regular'} fa-star"></i>
        </button>
      </div>
      <div class="book-card-info">
        <p class="book-card-title" title="${escapeHtml(v.title)}">${escapeHtml(v.title)}</p>
        <span style="font-size:0.72rem; color: var(--app-text-muted);">${formatDuration(v.total_duration)}</span>
      </div>
    </div>
  `;
  }).join('');

  container.querySelectorAll('[data-role="video-course-add-collection"]').forEach(el => {
    el.addEventListener('click', (event) => {
      event.stopPropagation();
      event.preventDefault();
      const card = el.closest('[data-role="video-course-card"]');
      const videoId = parseInt(card?.getAttribute('data-video-id'), 10);
      const title = card?.getAttribute('data-video-title') || '';
      if (!Number.isFinite(videoId)) return;
      import('./tab_collections.js').then((colls) => {
        colls.openAddToCollectionModal({ video_id: videoId, title });
      });
    });
  });

  container.querySelectorAll('[data-role="video-course-favorite"]').forEach(el => {
    el.addEventListener('click', async (event) => {
      event.stopPropagation();
      event.preventDefault();
      const card = el.closest('[data-role="video-course-card"]');
      const title = card?.getAttribute('data-video-title') || '';
      // 요청이 끝나기 전 재클릭은 무시한다. 다음 상태는 지금 별 상태에서 계산한다.
      if (!title || isFavoritePending(el)) return;
      const nextStatus = readNextFavoriteStatus(el) === 1;

      const icon = el.querySelector('i');
      const paint = (active) => {
        el.classList.toggle('active', active);
        el.setAttribute('data-next-status', active ? 0 : 1);
        el.setAttribute('aria-pressed', active ? 'true' : 'false');
        el.style.color = active ? '#eab308' : '#94a3b8';
        if (icon) icon.className = active ? 'fa-solid fa-star' : 'fa-regular fa-star';
      };

      // 낙관적 UI 갱신. 실패하면 원래 상태로 되돌리고 서버가 보낸 이유와 문의 번호를 알린다(초점은 별에 그대로 둔다).
      setFavoritePending(el, true);
      paint(nextStatus);
      const data = await toggleSeriesFavorite('video', title, nextStatus);
      setFavoritePending(el, false);
      if (data?.success) {
        const videoId = parseInt(card?.getAttribute('data-video-id'), 10);
        const cached = lastLoadedVideos.find(v => v.id === videoId);
        if (cached) cached.is_favorite = nextStatus ? 1 : 0;
      } else {
        console.error('[VideoLibrary] favorite toggle failed:', data);
        paint(!nextStatus);
        showFavoriteFailure(data);
      }
    });
  });

  container.querySelectorAll('[data-role="video-course-card"]').forEach(el => {
    el.addEventListener('click', (event) => {
      const videoId = parseInt(el.getAttribute('data-video-id'), 10);
      const title = el.getAttribute('data-video-title') || '';
      if (Number.isFinite(videoId)) {
        openBookDetail(event, title, libraryId, videoId, title);
      }
    });
    el.addEventListener('contextmenu', (event) => {
      event.preventDefault();
      event.stopPropagation();
      showVideoContextMenu(event.clientX, event.clientY, el, libraryId);
    });
  });
}

// 영상 세션으로 전환될 때(툴바 토글 클릭 / 딥링크) 호출 - Home은 오디오북과 동일하게
// 공용 대시보드(최근 시청/신규 추가)를 그대로 재사용한다. 개별 강좌 그리드 로드는
// 사이드바에서 라이브러리를 클릭했을 때(selectCategory 경유)로 미룬다.
export async function loadVideoLibraryView() {
  lastLoadedVideos = [];
  lastLoadedLibraryId = null;
  if (typeof window.selectCategory === 'function') {
    window.selectCategory('home');
  }
  if (typeof window.loadLibraries === 'function') {
    await window.loadLibraries();
  }
}

// 강좌 목록을 불러오지 못했을 때: 목록 화면과 같은 안내와 '다시 시도', 서버 문의 번호를 보여 준다.
function showVideoLoadFailure(container, libraryId, failure) {
  const block = renderState(container, isSessionEnded(failure) ? sessionEndedState() : {
    kind: 'error',
    titleKey: 'book_list.load_failed_title',
    descKey: 'common.try_again_later',
    reference: errorReference(failure),
    actions: [{
      id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true,
      onClick: () => retryKeepingFocus(container, libraryId),
    }],
  });
  focusStateAction(block);
}

// '다시 시도'로 다시 그리면 누른 버튼이 사라진다. 초점을 잃었으면 새로 그린 목록 안의 첫 버튼·링크로,
// 없으면 목록 자리로 옮긴다(강좌 카드는 Tab으로 닿지 않는다).
async function retryKeepingFocus(container, libraryId) {
  await loadVideoCourseGrid(libraryId);
  const active = document.activeElement;
  if ((active && active !== document.body && active.isConnected) || history.state?.view === 'viewer') return;
  const target = container.querySelector('button, a[href], [tabindex="0"]');
  if (target) {
    target.focus({ preventScroll: true });
    return;
  }
  if (container.hasAttribute('tabindex')) {
    container.focus({ preventScroll: true });
    return;
  }
  // 목록 자리는 이번 한 번만 초점을 받는다. 초점이 떠나면 원래대로 Tab 순서에서 빠진다.
  container.setAttribute('tabindex', '-1');
  container.addEventListener('blur', () => container.removeAttribute('tabindex'), { once: true });
  container.focus({ preventScroll: true });
}

// 가장 최근에 연 강좌 목록. 그사이 다른 서재나 다른 종류로 옮겼으면 늦게 온 응답으로 화면을 덮지 않는다.
let videoGridSerial = 0;

// tab_media_library.js의 selectCategory()가 data-library-type="video"일 때 위임하는 진입점
export async function loadVideoCourseGrid(libraryId) {
  const container = document.getElementById('books-list-container');
  if (!container) return;
  const serial = ++videoGridSerial;
  const isCurrent = () => serial === videoGridSerial && state.currentLibraryType === 'video'
    && String(state.currentLibraryId ?? '') === String(libraryId);
  renderState(container, { kind: 'loading', titleKey: 'book_list.loading' });

  try {
    const res = await fetch(`/api/media/videos?library_id=${libraryId}&_=${Date.now()}`, { cache: 'no-store' });
    // 서버 오류 페이지처럼 JSON이 아닌 본문도 실패로 다룬다(문의 번호는 헤더에서 읽는다).
    const parsed = await res.json().catch(() => null);
    const data = parsed && typeof parsed === 'object' ? parsed : { success: false };
    if (!isCurrent()) return;
    if (!data.success) {
      if (!res.ok) {
        data.http_status ??= res.status;
        if (!data.error_id && res.status >= 500) data.error_id = res.headers.get('X-Request-ID') || '';
      }
      console.warn('[VideoLibrary] course list load failed:', data.error);
      showVideoLoadFailure(container, libraryId, data);
      return;
    }

    lastLoadedVideos = data.videos || [];
    lastLoadedLibraryId = libraryId;

    // 사이드바 라이브러리 전환은 selectCategory()가 검색어를 초기화한다.
    // 같은 화면의 직접 재로딩이라면 입력창에 남아 있는 검색어를 그대로 적용한다.
    const query = (document.getElementById('library-search')?.value || '').toLowerCase().trim();
    const visibleVideos = query
      ? lastLoadedVideos.filter(v => (v.title || '').toLowerCase().includes(query))
      : lastLoadedVideos;

    updateVideoTotalCount(visibleVideos);
    renderVideoCourseCards(visibleVideos, libraryId, query);
  } catch (e) {
    if (!isCurrent()) return;
    console.error('[VideoLibrary] course list load failed:', e);
    showVideoLoadFailure(container, libraryId, e);
  }
}

// book_list.js::toggleLibrarySort()가 video 세션일 때 위임하는 진입점 - 서버 재조회 없이
// 이미 불러온 강좌 목록을 클라이언트 사이드에서 재정렬해 전용 카드 렌더러(renderVideoCourseCards)로
// 다시 그린다. 여기를 거치지 않고 loadBooksList()로 빠지면 공용 카드 렌더러가 영상을 오디오북으로
// 오인해(total_tracks 유무 기준) 재생시간/분석전 배지 대신 헤드폰 아이콘 배지를 보여주게 된다.
// videos 테이블에는 생성일시 컬럼이 없어(list_videos_by_library 참고), 날짜순 정렬은 auto-increment id를
// 대리 지표로 사용한다 (id가 클수록 최근 스캔된 항목).
export function sortVideoCourses() {
  const sortDir = state.currentSortDirection || 'asc';
  const sorted = [...lastLoadedVideos];

  if (sortDir === 'desc') {
    sorted.sort((a, b) => String(b.title || '').localeCompare(String(a.title || ''), 'ko'));
  } else if (sortDir === 'date_desc') {
    sorted.sort((a, b) => (Number(b.id) || 0) - (Number(a.id) || 0));
  } else if (sortDir === 'date_asc') {
    sorted.sort((a, b) => (Number(a.id) || 0) - (Number(b.id) || 0));
  } else {
    sorted.sort((a, b) => String(a.title || '').localeCompare(String(b.title || ''), 'ko'));
  }

  lastLoadedVideos = sorted;

  const query = (document.getElementById('library-search')?.value || '').toLowerCase().trim();
  const visibleVideos = query
    ? lastLoadedVideos.filter(v => (v.title || '').toLowerCase().includes(query))
    : lastLoadedVideos;

  updateVideoTotalCount(visibleVideos);
  renderVideoCourseCards(visibleVideos, lastLoadedLibraryId, query);
}
window.sortVideoCourses = sortVideoCourses;

// book_list.js::filterBooks()가 video 세션일 때 위임하는 진입점 - 이미 불러온 강좌 목록을
// 서버 재조회 없이 제목 기준으로 클라이언트 사이드 필터링한다.
export function filterVideoCourses() {
  const searchInput = document.getElementById('library-search');
  const query = (searchInput?.value || '').toLowerCase().trim();

  updateSearchActionButtonUI(query);

  const filtered = query
    ? lastLoadedVideos.filter(v => (v.title || '').toLowerCase().includes(query))
    : lastLoadedVideos;

  updateVideoTotalCount(filtered);
  renderVideoCourseCards(filtered, lastLoadedLibraryId, query);
}

window.loadVideoLibraryView = loadVideoLibraryView;
window.loadVideoCourseGrid = loadVideoCourseGrid;
window.filterVideoCourses = filterVideoCourses;
