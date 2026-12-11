// dashboard.js – 대시보드 데이터 로드 및 수평 휠/버튼 스크롤 제어
import './dashboard_welcome.js';
import { withPluginGlobals } from './utils/script_loader.js';
import { state } from './state.js';
import * as api from './api.js';
import { renderDashboardHistory, renderDashboardRecentlyAdded } from './ui.js';
import { updateLibraryTotalCount } from './book_list.js';
import { loadPluginHealthPanel } from './plugin_health_panel.js';
import { isDashboardDataReusable, shouldLoadDashboardLayout } from './dashboard_cache.js';
import { escapeHtml, renderState } from './app_state.js';
import { noVisibleLibrariesState, NO_LIBRARIES_CHANGED_EVENT } from './list_empty_state.js';
import { keepInHistory } from './history_completion.js';
import { bindImageFallback, safeImageUrl, safeLinkUrl, sanitizeHtml } from './utils/safe_html.js';

let dashboardLoadToken = 0;
let pluginsLoadToken = 0;
let dashboardRowLastScope = null;
const dashboardDataCacheByType = new Map();
const dashboardInFlightByType = new Map();
const homeLayoutModeByType = new Map();

// 화면 언어 문구. 사전이 아직 없으면(첫 렌더가 i18n 준비보다 빠를 때) 한국어 기본 문구를 쓴다.
function tr(key, vars, fallback) {
  const value = window.i18n?.t?.(key, vars || {}, fallback);
  return value && value !== key ? value : fallback;
}

// innerHTML로 그리는 고정 문구에는 data-i18n을 붙인다. 사전이 늦게 오거나 언어를 바꾸면 translateDOM이 다시 번역한다.
function i18nSpan(key, fallback) {
  return `<span data-i18n="${key}">${escapeHtml(tr(key, null, fallback))}</span>`;
}

function hasDashboardContent(row) {
  return !!row && ((row.__dashboardReady === true && row.childElementCount > 0) || !!row.querySelector('.book-card'));
}

function dashboardScope(type, sectionId) {
  return sectionId == null ? type : `${type}:${sectionId}`;
}

function renderDashboardRowIfChanged(row, scope, books, render) {
  if (!row) return;
  const signature = `${scope}:${JSON.stringify(books)}`;
  if (hasDashboardContent(row) && row.__dashboardSignature === signature) return;
  render(books);
  row.__dashboardSignature = signature;
  row.__dashboardReady = true;
}

function showDashboardErrorIfEmpty(row, key, fallback) {
  if (!row || hasDashboardContent(row)) return;
  row.innerHTML = `<div class="loading-spinner">${i18nSpan(key, fallback)}</div>`;
  row.__dashboardSignature = '';
}

// 신규 추가 도서 줄. 볼 수 있는 서재가 하나도 없으면 '최근에 추가된 도서가 없습니다' 대신
// 목록과 같은 '볼 수 있는 서재가 아직 없습니다'(관리자는 '아직 서재가 없습니다'와 서재 설정 단추)를 보인다.
// (위 두 함수는 test_dashboard_return.mjs가 따로 잘라 실행하므로 이 코드는 그 사이에 두지 않는다.)
function renderRecentlyAddedRow(books) {
  const row = document.getElementById('dashboard-new-row');
  const notice = books.length ? null : noVisibleLibrariesState({ compact: true });
  if (!row || !notice) {
    renderDashboardRecentlyAdded(books);
    return;
  }
  renderState(row, notice);
}

// 홈이 서재 목록보다 먼저 그려졌다면, 서재가 하나도 없는지 알게 됐을 때 비어 있는 신규 추가 도서 줄만 다시 그린다.
// (서재가 없음 ↔ 있음이 바뀔 때만 오므로, 새로 그린 줄에는 이전 안내의 단추가 없다.)
window.addEventListener(NO_LIBRARIES_CHANGED_EVENT, (event) => {
  const row = document.getElementById('dashboard-new-row');
  const type = String(state.currentLibraryType || 'general');
  const scope = dashboardScope(type, state.currentLibrarySectionId);
  const changedScope = dashboardScope(event.detail?.type, event.detail?.sectionId);
  if (!row || changedScope !== scope || row.__dashboardSignature !== `${scope}:[]`) return;
  renderRecentlyAddedRow([]);
});

export function invalidateDashboardData(libraryType = null) {
  if (libraryType) dashboardDataCacheByType.delete(libraryType);
  else dashboardDataCacheByType.clear();
}

// 대시보드 섹션 제목("최근 읽은 도서"/"신규 추가 도서")은 오디오북/영상 강좌 세션에서도
// "도서" 문구를 그대로 쓰고 있었다 - 상단 총계 배지(book_list.js::updateLibraryTotalCount)와
// 동일한 이유로 세션 타입별 라벨을 따로 둔다.
function updateDashboardSectionLabels(targetType) {
  const recentTitleEl = document.getElementById('dashboard-recent-title');
  const recentSuffixEl = document.getElementById('dashboard-recent-title-suffix');
  const newTitleEl = document.getElementById('dashboard-new-title');

  const recentKey = targetType === 'audiobook'
    ? 'dashboard.recent_title_audiobook'
    : targetType === 'video'
      ? 'dashboard.recent_title_video'
      : 'dashboard.recent_title';
  const newKey = targetType === 'audiobook'
    ? 'dashboard.new_books_title_audiobook'
    : targetType === 'video'
      ? 'dashboard.new_books_title_video'
      : 'dashboard.new_books_title';
  const suffixKey = targetType === 'video'
    ? 'dashboard.recent_title_suffix_video'
    : 'dashboard.recent_title_suffix';

  // 키도 함께 바꿔 둔다. 언어를 바꾸면 translateDOM이 오디오북·강좌 제목을 일반 도서 제목으로 되돌리지 않는다.
  for (const [el, key] of [[recentTitleEl, recentKey], [newTitleEl, newKey], [recentSuffixEl, suffixKey]]) {
    if (!el) continue;
    el.dataset.i18n = key;
    el.textContent = i18n.t(key);
  }
}

export function loadDashboardData(options = {}) {
  const targetType = state.currentLibraryType || 'general';
  const sectionId = state.currentLibrarySectionId;
  const scope = dashboardScope(targetType, sectionId);
  const forceRefresh = options && options.force === true;
  const context = `${scope}:${state.hideCompletedInHistory ? 'hide-completed' : 'show-completed'}:${state.homeDashboardPluginMode ? 'plugin-layout' : 'classic-layout'}`;
  const historyRow = document.getElementById('dashboard-history-row');
  const newRow = document.getElementById('dashboard-new-row');
  const isScopeSwitched = dashboardRowLastScope !== scope;
  const cached = dashboardDataCacheByType.get(targetType);

  // 강제 갱신 요청이 실패했을 때 이전 스냅샷을 새 데이터인 것처럼 재사용하지 않는다.
  if (forceRefresh) dashboardDataCacheByType.delete(targetType);

  updateDashboardSectionLabels(targetType);
  resumeHomeWidgetData(targetType);
  if (isDashboardDataReusable({
    forceRefresh,
    typeSwitched: isScopeSwitched,
    historyReady: hasDashboardContent(historyRow),
    recentlyAddedReady: hasDashboardContent(newRow),
    cached,
    context,
  })) {
    // 목록/컬렉션 화면 진입 시 공용 카운트 배지가 비워질 수 있으므로,
    // 캐시 복귀 때 홈의 전체 권수도 함께 복구한다.
    updateLibraryTotalCount([], cached.totals);
    return Promise.resolve({ cached: true });
  }

  const inFlight = dashboardInFlightByType.get(targetType);
  if (!forceRefresh && inFlight && inFlight.token === dashboardLoadToken && inFlight.context === context) {
    return inFlight.promise;
  }

  const request = refreshDashboardData(targetType, sectionId, context);
  const token = dashboardLoadToken;
  let trackedRequest;
  trackedRequest = request.finally(() => {
    if (dashboardInFlightByType.get(targetType)?.promise === trackedRequest) {
      dashboardInFlightByType.delete(targetType);
    }
  });
  dashboardInFlightByType.set(targetType, { token, context, promise: trackedRequest });
  return trackedRequest;
}
window.loadDashboardData = loadDashboardData;
window.invalidateDashboardData = invalidateDashboardData;

async function refreshDashboardData(targetType, sectionId, context) {
  const requestToken = ++dashboardLoadToken;
  const scope = dashboardScope(targetType, sectionId);
  const isCurrentDashboard = () => requestToken === dashboardLoadToken
    && state.currentLibraryId === 'home'
    && dashboardScope(state.currentLibraryType || 'general', state.currentLibrarySectionId) === scope;

  updateDashboardSectionLabels(targetType);

  const historyRow = document.getElementById('dashboard-history-row');
  const newRow = document.getElementById('dashboard-new-row');
  const countSpan = document.getElementById('library-total-count');
  const isScopeSwitched = dashboardRowLastScope !== scope;
  const hasExistingRows = hasDashboardContent(historyRow) || hasDashboardContent(newRow);
  if (countSpan && (isScopeSwitched || (!dashboardDataCacheByType.has(targetType) && !hasExistingRows))) {
    countSpan.innerText = '';
  }

  dashboardRowLastScope = scope;

  // 탭 타입 전환 시 이전 탭의 카드를 즉시 지우고 로딩 스피너로 초기화 (1~2초 잔상 현상 방지)
  if (isScopeSwitched || !hasDashboardContent(historyRow)) {
    if (historyRow) {
      historyRow.__dashboardReady = false;
      historyRow.__dashboardSignature = '';
    }
    if (historyRow) historyRow.innerHTML = `<div class="loading-spinner"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${i18nSpan('dashboard.loading_recent', '최근 항목을 불러오는 중...')}</div>`;
  }
  if (isScopeSwitched || !hasDashboardContent(newRow)) {
    if (newRow) {
      newRow.__dashboardReady = false;
      newRow.__dashboardSignature = '';
    }
    if (newRow) newRow.innerHTML = `<div class="loading-spinner"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${i18nSpan('dashboard.loading_new', '신규 항목을 불러오는 중...')}</div>`;
  }

  let allCoreDataLoaded = true;
  let dashboardTotals = null;

  try {
    // 0. 독서 동기부여 위젯 로드
    if (typeof window.loadDashboardInsights === 'function') {
      window.loadDashboardInsights(targetType);
    }

    // 0-1. 플러그인 로드 상태 패널 (관리자 전용, 나머지 대시보드 로딩을 막지 않도록 별도 실행)
    loadPluginHealthPanel();

    // 0-2. 홈 화면 플러그인 배치 모드 레이아웃. 순서와 위젯 카드 자리만 먼저 확정해
    // 화면에 보여주고, 플러그인 데이터는 각 카드에서 따로 로드한다. 위젯 서버 응답이
    // 느려도 홈의 코어 섹션까지 숨겨지지 않게 한다.
    const homeWidgetStackEl = document.getElementById('home-widget-stack');
    const expectedLayoutMode = state.homeDashboardPluginMode ? 'plugin' : 'classic';
    if (shouldLoadDashboardLayout({
      targetType,
      renderedType: homeWidgetStackEl?.dataset.ssrType,
      expectedMode: expectedLayoutMode,
      cachedMode: homeLayoutModeByType.get(targetType),
    })) {
      if (homeWidgetStackEl) homeWidgetStackEl.classList.add('home-widget-stack--loading');
      loadHomeDashboardLayout(targetType, { allowSsr: true }).catch((e) => {
        console.error('[Dashboard] 홈 위젯 레이아웃 적용 실패:', e);
        if (homeWidgetStackEl) homeWidgetStackEl.classList.remove('home-widget-stack--loading');
      });
    }

    // 1. 세 요청은 병렬로 시작하고, 각 영역은 자기 응답이 도착하는 즉시 그린다.
    // Promise.all로 묶어두면 느린 한 요청이 최근 읽은 도서와 신규 도서 표시까지 지연시킨다.
    const totalsPromise = api.fetchBooksTotals({type: targetType, libraryId: 'all', readFilter: ''})
      .then((data) => {
        if (!data || !data.success) {
          allCoreDataLoaded = false;
          return;
        }
        dashboardTotals = data;
        if (isCurrentDashboard()) updateLibraryTotalCount([], data);
      })
      .catch((err) => {
        allCoreDataLoaded = false;
        console.error('[Dashboard] 보관함 합계 로드 실패:', err);
      });

    const historyPromise = api.fetchReadingHistory(targetType)
      .then((data) => {
        if (!isCurrentDashboard()) return;
        if (!data || !data.success) {
          allCoreDataLoaded = false;
          if (data && data.error) console.error('[Dashboard] 히스토리 로드 실패:', data.error);
          showDashboardErrorIfEmpty(historyRow, 'dashboard.history_load_fail', '히스토리를 불러오지 못했습니다.');
          return;
        }
        if (!isCurrentDashboard()) return;

        let books = data.books || [];
        // 서재의 이력 목록과 같은 규칙이다(history_completion.js: 오디오북·영상은 완료 상태만, 덜 읽은 권이 남은 시리즈는 남긴다).
        if (state.hideCompletedInHistory) books = books.filter(keepInHistory);
        renderDashboardRowIfChanged(historyRow, scope, books, renderDashboardHistory);
      })
      .catch((err) => {
        allCoreDataLoaded = false;
        if (!isCurrentDashboard()) return;
        console.error('[Dashboard] 히스토리 로드 실패:', err);
        showDashboardErrorIfEmpty(historyRow, 'dashboard.history_load_fail', '히스토리를 불러오지 못했습니다.');
      });

    const params = new URLSearchParams({ type: targetType, _: Date.now() });
    if (sectionId != null) params.set('section_id', sectionId);
    const recentlyAddedPromise = fetch(`/api/media/recently-added?${params}`, {cache: 'no-store'})
      .then(res => res.json())
      .then((data) => {
        if (!isCurrentDashboard()) return;
        if (data && data.success) {
          renderDashboardRowIfChanged(newRow, scope, data.books || [], renderRecentlyAddedRow);
        } else {
          allCoreDataLoaded = false;
          if (data && data.error) console.error('[Dashboard] 신규 도서 로드 실패:', data.error);
          showDashboardErrorIfEmpty(newRow, 'dashboard.new_books_load_fail', '신규 도서를 불러오지 못했습니다.');
        }
      })
      .catch((err) => {
        allCoreDataLoaded = false;
        if (!isCurrentDashboard()) return;
        console.error('[Dashboard] 신규 도서 로드 실패:', err);
        showDashboardErrorIfEmpty(newRow, 'dashboard.new_books_load_fail', '신규 도서를 불러오지 못했습니다.');
      });

    await Promise.all([totalsPromise, historyPromise, recentlyAddedPromise]);
    if (allCoreDataLoaded && isCurrentDashboard()) {
      dashboardDataCacheByType.set(targetType, { loadedAt: Date.now(), context, totals: dashboardTotals });
    }

  } catch (e) {
    if (!isCurrentDashboard()) return;
    console.error('대시보드 데이터 로드 오류:', e);
    showDashboardErrorIfEmpty(historyRow, 'dashboard.server_error', '서버 연결 오류');
    showDashboardErrorIfEmpty(newRow, 'dashboard.server_error', '서버 연결 오류');
  }
}
// 스캔 완료(scan_activity_status.js)와 홈에서의 즐겨찾기 토글(ui.js)이 window.loadDashboardData()로
// 홈을 갱신하려 하는데, 이 전역이 없어서 그 호출들이 조용히 무시되고 있었다.
window.loadDashboardData = loadDashboardData;


let homeLayoutLoadToken = 0;

function resumeHomeWidgetData(targetType) {
  const stack = document.getElementById('home-widget-stack');
  if (stack?.dataset.ssrType !== targetType) return;
  stack.querySelectorAll('.home-widget-slot[data-widget-kind="plugin"]').forEach(el => {
    if (el.style.display === 'none') return;
    const id = `home-widget-content-${el.getAttribute('data-widget-id')}`;
    const content = document.getElementById(id);
    if (content && !content.__widgetReady && !content.__widgetLoading) {
      loadDashboardWidgetData(el.dataset.pluginId, Number(el.dataset.limit) || 10, id, pluginsLoadToken);
    }
  });
}

// 최초 페이지 로드 때 서버가 렌더한 레이아웃과 이후 JS가 갱신한 레이아웃을 기억한다.
// 같은 타입으로 홈에 다시 들어오면 배치 API를 다시 호출하지 않고 현재 DOM을 재사용한다.
// 서버가 마지막으로 내려준 "현재 레이아웃에 실제로 포함된" 위젯 id 목록. 코어 3섹션의
// DOM 래퍼는 제거해도 항상 #home-widget-stack에 남아있고 display:none으로만 숨겨지기
// 때문에, 드래그 재정렬/위젯 추가·제거 시 DOM을 그대로 스캔하면 이미 뺀 코어 섹션이
// "숨김 상태로 다시 레이아웃에 포함"되며 부활해버린다 - 그래서 저장할 때는 항상 이
// 목록으로 "진짜 포함된" id만 걸러낸다.
let lastHomeWidgetOrder = [];

function getPresentWidgetOrder(stack) {
  const presentIds = new Set(lastHomeWidgetOrder.map((w) => w.id));
  return Array.from(stack.children)
    .filter((el) => el.classList && el.classList.contains('home-widget-slot') && presentIds.has(el.getAttribute('data-widget-id')))
    .map((el) => ({ id: el.getAttribute('data-widget-id'), hidden: el.style.display === 'none' }));
}

// "보이는 슬롯 중 첫 번째가 아닌 'full' 슬롯"에만 구분선을 그려준다 - 재정렬/숨김으로
// 순서가 바뀌어도 고정 <hr>과 달리 항상 올바른 위치에만 남는다. 'grid' 위젯끼리는
// 카드 자체 테두리로 이미 구분되므로 divider를 적용하지 않되, "이전에 보이는 위젯이
// 있었는지" 판단에는 grid/full 구분 없이 포함시킨다.
export function refreshHomeWidgetDividers() {
  const stack = document.getElementById('home-widget-stack');
  if (!stack) return;
  let seenVisible = false;
  Array.from(stack.children).forEach((el) => {
    if (!el.classList || !el.classList.contains('home-widget-slot')) return;
    const hidden = el.style.display === 'none';
    const isFull = el.classList.contains('home-widget-slot--full');
    el.classList.toggle('home-widget-slot--divider', !hidden && isFull && seenVisible);
    if (!hidden) seenVisible = true;
  });
}
window.refreshHomeWidgetDividers = refreshHomeWidgetDividers;

// 모바일에서 위젯 카드 전체가 Sortable 드래그 대상이라(plugin-card-header가
// pointer-events:none인 이유 참고) 손가락 스크롤 제스처가 그대로 드래그 시작으로 잡혀
// 스크롤이 안 되는 문제가 있었다 - 기본을 "잠금"으로 두고 명시적으로 해제해야만
// Sortable이 활성화되게 한다. 기기별 UI 편집 상태일 뿐 서버 동기화 대상이 아니므로
// localStorage에만 남긴다(HOME_WIDGET_LAYOUT처럼 기기 간 동기화가 필요한 데이터가 아님).
const HOME_WIDGET_LOCK_STORAGE_KEY = 'kiwiki:homeWidgetsLocked';

function isHomeWidgetsLocked() {
  try {
    const raw = localStorage.getItem(HOME_WIDGET_LOCK_STORAGE_KEY);
    return raw === null ? true : raw === '1';
  } catch (e) {
    return true;
  }
}

function applyHomeWidgetLockUi(locked) {
  const btn = document.getElementById('home-widget-lock-toggle');
  if (btn) {
    btn.setAttribute('data-locked', locked ? '1' : '0');
    btn.classList.toggle('home-widget-lock-toggle--unlocked', !locked);
    btn.innerHTML = locked
      ? `<i class="fa-solid fa-lock" aria-hidden="true"></i> ${i18nSpan('settings.plugin_desk_lock', '배치 잠금')}`
      : `<i class="fa-solid fa-lock-open" aria-hidden="true"></i> ${i18nSpan('settings.plugin_desk_unlocked', '배치 편집 중')}`;
  }

  // 잠금은 정렬만 막는 상태가 아니라 레이아웃 편집 전체를 막는 상태다.
  // 기본 상태에서는 제거 버튼을 숨기고, 명시적으로 잠금을 해제했을 때만
  // CSS가 제거 버튼을 표시하도록 클래스를 부여한다.
  const stack = document.getElementById('home-widget-stack');
  if (stack) stack.classList.toggle('home-widget-stack--layout-unlocked', !locked);
}

function setHomeWidgetsLocked(locked) {
  try {
    localStorage.setItem(HOME_WIDGET_LOCK_STORAGE_KEY, locked ? '1' : '0');
  } catch (e) {
    // localStorage 접근 불가(프라이빗 모드 등) - 이번 세션 동안만 UI에 반영
  }
  applyHomeWidgetLockUi(locked);
  const stack = document.getElementById('home-widget-stack');
  if (stack && stack.__homeSortable) {
    stack.__homeSortable.option('disabled', locked);
  }
}

if (!window.__homeWidgetLockDelegationBound) {
  document.addEventListener('click', (event) => {
    const toggleBtn = event.target.closest('#home-widget-lock-toggle');
    if (!toggleBtn) return;
    event.preventDefault();
    setHomeWidgetsLocked(!isHomeWidgetsLocked());
  });
  window.__homeWidgetLockDelegationBound = true;
}

// 서버가 이미 렌더해둔 순서를 그대로 인정하고, fetch/DOM 재배치 없이 상호작용(Sortable,
// 위젯 데이터 fetch)만 붙인다. 플러그인 카드는 서버가 껍데기(제목/아이콘/자리)까지는
// 그려뒀지만 콘텐츠(get_dashboard_data)는 아직 없으므로 그것만 병렬로 채운다.
function consumeSsrHomeLayout(stack, requestToken) {
  const ssrMode = stack.dataset.ssrMode;

  if (ssrMode !== 'plugin') {
    // 서버가 이미 클래식 순서(코어 3개, 기본 배치)로 렌더링해뒀다 - 할 일 없음
    lastHomeWidgetOrder = [];
    stack.classList.remove('home-widget-stack--loading');
    return;
  }

  stack.classList.add('home-widget-stack--plugin-mode');
  lastHomeWidgetOrder = Array.from(stack.children)
    .filter((el) => el.classList && el.classList.contains('home-widget-slot'))
    .map((el) => ({ id: el.getAttribute('data-widget-id'), hidden: el.style.display === 'none' }));

  refreshHomeWidgetDividers();
  stack.classList.remove('home-widget-stack--loading');

  if (typeof Sortable !== 'undefined') {
    stack.__homeSortable = Sortable.create(stack, {
      animation: 180,
      ghostClass: 'dragging',
      disabled: isHomeWidgetsLocked(),
      onEnd: function () {
        const order = getPresentWidgetOrder(stack);
        lastHomeWidgetOrder = order;
        api.updateUserSetting('HOME_WIDGET_LAYOUT', JSON.stringify(order)).catch((e) => {
          console.error('[Dashboard] 홈 위젯 순서 저장 실패:', e);
        });
        refreshHomeWidgetDividers();
      }
    });
    applyHomeWidgetLockUi(isHomeWidgetsLocked());
  }
  applyHomeWidgetLockUi(isHomeWidgetsLocked());

  const dataFetchPromises = [];
  stack.querySelectorAll('.home-widget-slot[data-widget-kind="plugin"]').forEach((el) => {
    if (requestToken !== homeLayoutLoadToken) return;
    if (el.style.display === 'none') return;
    const pluginId = el.getAttribute('data-plugin-id');
    const limit = Number(el.getAttribute('data-limit')) || 10;
    const contentId = `home-widget-content-${el.getAttribute('data-widget-id')}`;
    dataFetchPromises.push(loadDashboardWidgetData(pluginId, limit, contentId, pluginsLoadToken));
  });
  Promise.all(dataFetchPromises).catch((e) => {
    console.error('[Dashboard] SSR 홈 위젯 데이터 로드 실패:', e);
  });

  // 카탈로그(+ 위젯 추가 버튼)도 서버가 이미 그려뒀다 - 버튼 클릭은 전역 delegation이 처리한다.
}

// 사용자가 "내 설정 > 홈 화면 플러그인 배치 모드"를 켠 경우, /api/media/home-layout이
// 계산해준 순서대로 코어 3섹션 + home_widget 플러그인 카드를 #home-widget-stack 안에서
// 재배치한다. 꺼져 있으면(mode !== 'plugin') 코어 섹션을 기본 DOM 순서로 되돌리고
// 이전에 동적으로 삽입된 플러그인 카드를 정리한다 - 설계는
// docs/plan_home_dashboard_pluginization.md 참고.
export async function loadHomeDashboardLayout(targetType, { allowSsr = false } = {}) {
  const requestToken = ++homeLayoutLoadToken;
  const stack = document.getElementById('home-widget-stack');
  if (!stack) return;

  // SSR 스냅샷은 "자연스러운 최초 로드" 경로(loadDashboardData)에서만 소비를 시도한다.
  // 위젯 추가/제거, 순서 변경, 설정 화면에서 모드를 방금 켠 뒤의 명시적 재조회처럼 "지금 막
  // 바뀐 걸 반영해야 하는" 호출에서 SSR을 쓰면, 페이지가 그려질 때의 낡은 스냅샷을 최신
  // 상태로 착각해 방금의 변경이 반영 안 된 것처럼 보일 수 있다.
  if (allowSsr) {
    if (stack.dataset.ssrType === targetType && stack.dataset.ssrMode) {
      homeLayoutModeByType.set(targetType, stack.dataset.ssrMode);
      consumeSsrHomeLayout(stack, requestToken);
      return;
    }
  }

  let data;
  try {
    data = await api.fetchHomeLayout(targetType);
  } catch (e) {
    console.error('[Dashboard] 홈 레이아웃 조회 실패:', e);
    return;
  }
  if (requestToken !== homeLayoutLoadToken) return;

  // 이후 같은 타입으로 홈에 재진입할 때 이 DOM을 바로 재사용할 수 있게 현재 배치를 기록한다.
  stack.dataset.ssrType = targetType;
  stack.dataset.ssrMode = data && data.mode ? data.mode : 'classic';
  if (data && data.success) {
    homeLayoutModeByType.set(targetType, data.mode === 'plugin' ? 'plugin' : 'classic');
  }

  // 이전 로드에서 동적으로 삽입한 플러그인 위젯 카드는 매번 새로 그린다 (중복/오염 방지)
  stack.querySelectorAll('.home-widget-slot[data-widget-kind="plugin"]').forEach((el) => el.remove());

  if (stack.__homeSortable) {
    stack.__homeSortable.destroy();
    stack.__homeSortable = null;
  }

  if (!data || !data.success || data.mode !== 'plugin') {
    // 클래식 모드: 코어 3섹션을 원래 순서로 되돌린다. 독서 인사이트 표시 여부는
    // SHOW_DASHBOARD_INSIGHTS 사용자 설정(theme_settings.js)이 별도로 관리하므로 건드리지 않는다.
    stack.classList.remove('home-widget-stack--plugin-mode');
    lastHomeWidgetOrder = [];
    ['core.reading_insights', 'core.recent', 'core.new'].forEach((id) => {
      const el = stack.querySelector(`[data-widget-id="${id}"]`);
      if (!el) return;
      stack.appendChild(el);
      if (id !== 'core.reading_insights') el.style.display = '';
    });
    refreshHomeWidgetDividers();
    renderHomeWidgetCatalog([]);
    stack.classList.remove('home-widget-stack--loading');
    return;
  }

  // 플러그인 배치 모드: 코어 3섹션도 사용자가 닫을 수 있으므로, data.widgets에 없는 코어
  // 섹션은(=닫아서 레이아웃에서 빠진 것) 여기서 명시적으로 숨긴다. 아래 for문은 widgets에
  // '있는' 항목만 처리하기 때문에 없는 항목은 별도로 다뤄야 한다.
  stack.classList.add('home-widget-stack--plugin-mode');
  const widgets = Array.isArray(data.widgets) ? data.widgets : [];
  lastHomeWidgetOrder = widgets.map((w) => ({ id: w.id, hidden: !!w.hidden }));
  const presentCoreIds = new Set(widgets.filter((w) => w.kind === 'core').map((w) => w.id));
  ['core.reading_insights', 'core.recent', 'core.new'].forEach((id) => {
    if (presentCoreIds.has(id)) return;
    const el = stack.querySelector(`[data-widget-id="${id}"]`);
    if (el) el.style.display = 'none';
  });

  // 위젯 데이터 조회(get_dashboard_data)는 위젯별로 독립적인 API 호출이라, 카드를 하나
  // 그릴 때마다 순서대로 await하면 위젯 수만큼 왕복이 그대로 직렬로 쌓인다 - 카드는 순서대로
  // 즉시 다 그려 넣고, 데이터 fetch만 한꺼번에 병렬로 실행한다.
  const dataFetchPromises = [];

  for (const widget of widgets) {
    if (requestToken !== homeLayoutLoadToken) return;

    if (widget.kind === 'core') {
      const el = stack.querySelector(`[data-widget-id="${widget.id}"]`);
      if (!el) continue;
      stack.appendChild(el);
      // 독서 인사이트는 자체 설정으로 이미 숨겨져 있을 수 있으므로 명시적으로 숨김일 때만 덮어쓴다
      if (widget.hidden) el.style.display = 'none';
      else if (widget.id !== 'core.reading_insights') el.style.display = '';
      continue;
    }

    // 플러그인 위젯: 공통 데스크 탭([플러그인] 탭)과 동일한 카드 마크업/데이터 소스
    // (get_dashboard_data → loadDashboardWidgetData)를 그대로 재사용한다.
    const widgetId = widget.id;
    const contentId = `home-widget-content-${widgetId}`;
    const iconClass = widget.icon || 'fa-solid fa-puzzle-piece';
    const title = escapeHtml(widget.title || widget.plugin_id || widgetId);
    const provider = escapeHtml(widget.provider || widget.title || 'Plugin');
    const subtitle = widget.subtitle ? `<div class="plugin-widget-subtitle">${escapeHtml(widget.subtitle)}</div>` : '';
    let layoutClass = ' home-widget-slot--full';
    if (widget.layout === 'grid') {
      const span = Number(widget.size) || 1;
      layoutClass = span >= 3 ? ' home-widget-slot--span-3' : (span === 2 ? ' home-widget-slot--span-2' : '');
    }

    const cardHtml = `
      <div class="plugin-card home-widget-slot${layoutClass}" id="home-widget-${escapeHtml(widgetId)}" data-widget-id="${escapeHtml(widgetId)}" data-widget-kind="plugin" data-plugin-id="${escapeHtml(widget.plugin_id)}" data-limit="${Number(widget.limit) || 10}"${widget.hidden ? ' style="display:none;"' : ''}>
          <h4 class="plugin-card-header">
              <span class="plugin-card-header-title"><i class="${escapeHtml(iconClass)}" aria-hidden="true"></i><span class="plugin-card-header-title-text">${title}</span></span>
              ${widget.plugin_id === 'rabbit_plugins' ? '' : `<span class="plugin-card-provider">${i18nSpan('dashboard.widget_provider_label', '제공:')} ${provider}</span>`}
              <button type="button" class="home-widget-remove-btn" data-remove-widget-id="${escapeHtml(widgetId)}" title="${escapeHtml(tr('dashboard.widget_remove', null, '홈 화면에서 위젯 제거'))}" data-i18n-title="dashboard.widget_remove"><i class="fa-solid fa-xmark" aria-hidden="true"></i><span class="sr-only" data-i18n="dashboard.widget_remove">${escapeHtml(tr('dashboard.widget_remove', null, '홈 화면에서 위젯 제거'))}</span></button>
          </h4>
          ${subtitle}
          <div id="${escapeHtml(contentId)}" class="plugin-widget-body">
              <div class="loading-spinner loading-spinner--widget"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${i18nSpan('dashboard.widget_loading', '위젯 데이터를 불러오는 중...')}</div>
          </div>
      </div>
    `;
    stack.insertAdjacentHTML('beforeend', cardHtml);
    if (!widget.hidden) {
      dataFetchPromises.push(loadDashboardWidgetData(widget.plugin_id, Number(widget.limit) || 10, contentId, pluginsLoadToken));
    }
  }

  if (requestToken !== homeLayoutLoadToken) return;
  refreshHomeWidgetDividers();

  // 순서 변경은 기기 간 동기화가 필요한 "내 홈 화면"이므로
  // 서버 개인화 설정(HOME_WIDGET_LAYOUT)에 즉시 저장한다.
  if (typeof Sortable !== 'undefined') {
    stack.__homeSortable = Sortable.create(stack, {
      animation: 180,
      ghostClass: 'dragging',
      disabled: isHomeWidgetsLocked(),
      onEnd: function () {
        const order = getPresentWidgetOrder(stack);
        lastHomeWidgetOrder = order;
        api.updateUserSetting('HOME_WIDGET_LAYOUT', JSON.stringify(order)).catch((e) => {
          console.error('[Dashboard] 홈 위젯 순서 저장 실패:', e);
        });
        refreshHomeWidgetDividers();
      }
    });
    applyHomeWidgetLockUi(isHomeWidgetsLocked());
  }
  applyHomeWidgetLockUi(isHomeWidgetsLocked());

  renderHomeWidgetCatalog(data.catalog || []);
  stack.classList.remove('home-widget-stack--loading');

  // 코어 섹션과 위젯 자리까지는 이미 화면에 표시했다. 느린 위젯 응답은 해당 카드 안에서만
  // 기다리게 해 홈 화면 전체가 가려지는 일을 막는다.
  await Promise.all(dataFetchPromises);
}

// 아직 레이아웃에 추가하지 않은 home_widget 플러그인 목록을 "+ 위젯 추가" 버튼 그룹으로
// 보여준다. 설치된 플러그인이 늘어나도 사용자가 명시적으로 고른 것만 홈 화면에 쌓이도록
// 하기 위한 카탈로그다 (2026-09-07 결정, docs/plan_home_dashboard_pluginization.md 참고).
function renderHomeWidgetCatalog(catalog) {
  const el = document.getElementById('home-widget-catalog');
  if (!el) return;

  if (!Array.isArray(catalog) || catalog.length === 0) {
    el.style.display = 'none';
    el.innerHTML = '';
    return;
  }

  el.style.display = 'flex';
  el.innerHTML = `
    <span class="home-widget-catalog-label"><i class="fa-solid fa-plus" aria-hidden="true"></i> ${i18nSpan('dashboard.widget_add_label', '위젯 추가:')}</span>
    ${catalog.map((w) => `
      <button type="button" class="home-widget-catalog-btn" data-add-widget-id="${escapeHtml(w.id)}">
        <i class="${escapeHtml(w.icon || 'fa-solid fa-puzzle-piece')}" aria-hidden="true"></i> ${escapeHtml(w.title || w.plugin_id || w.id)}
      </button>
    `).join('')}
  `;
}

// 서버가 마지막으로 내려준 "실제 포함된" 순서(lastHomeWidgetOrder)를 기준으로
// HOME_WIDGET_LAYOUT을 변경(추가/제거)하고 저장한다. DOM을 직접 스캔하지 않는 이유는
// getPresentWidgetOrder() 주석 참고 - 코어 섹션은 제거해도 DOM에는 hidden 상태로 남기 때문.
// mutateFn은 {id, hidden}[] 배열을 받아 새 배열을 반환해야 한다.
async function mutateHomeWidgetLayout(mutateFn) {
  const next = mutateFn(lastHomeWidgetOrder);
  lastHomeWidgetOrder = next;
  await api.updateUserSetting('HOME_WIDGET_LAYOUT', JSON.stringify(next));
}

if (!window.__homeWidgetCatalogDelegationBound) {
  document.addEventListener('click', async (event) => {
    const addBtn = event.target.closest('[data-add-widget-id]');
    if (addBtn) {
      const widgetId = addBtn.getAttribute('data-add-widget-id');
      addBtn.disabled = true;
      try {
        await mutateHomeWidgetLayout((current) => (
          current.some((w) => w.id === widgetId) ? current : [...current, { id: widgetId, hidden: false }]
        ));
        await loadHomeDashboardLayout(state.currentLibraryType || 'general');
      } catch (e) {
        console.error('[Dashboard] 홈 위젯 추가 실패:', e);
        addBtn.disabled = false;
      }
      return;
    }

    const removeBtn = event.target.closest('[data-remove-widget-id]');
    if (removeBtn) {
      if (isHomeWidgetsLocked()) return;
      const widgetId = removeBtn.getAttribute('data-remove-widget-id');
      try {
        await mutateHomeWidgetLayout((current) => current.filter((w) => w.id !== widgetId));
        await loadHomeDashboardLayout(state.currentLibraryType || 'general');
      } catch (e) {
        console.error('[Dashboard] 홈 위젯 제거 실패:', e);
      }
    }
  });
  window.__homeWidgetCatalogDelegationBound = true;
}

export async function loadDashboardPlugins(requestToken = null) {
  const section = document.getElementById('dashboard-plugins-section');
  const container = document.getElementById('dashboard-plugins-container');
  const tabsContainer = document.getElementById('plugins-view-tabs');
  const dynamicWrapper = document.getElementById('plugins-dynamic-contents-wrapper');

  if (!section || !container) return;

  const currentToken = requestToken !== null ? requestToken : ++pluginsLoadToken;

  // 1. 이전 동적 생성 탭 및 콘텐츠 초기화
  if (tabsContainer) {
    tabsContainer.querySelectorAll('.plugin-dynamic-tab-btn').forEach(btn => btn.remove());
  }
  if (dynamicWrapper) {
    dynamicWrapper.innerHTML = '';
  }
  container.innerHTML = '';
  // 이전 방문에서 동적 플러그인 탭을 열어 둔 상태가 DOM에 남아 있더라도 재진입 시에는
  // 항상 공통 데스크를 즉시 표시한다. 네트워크 응답을 기다리기 전에도 탭 버튼이 작동한다.
  switchPluginsViewTab('common-desk');

  try {
    const [res, pluginPreferences] = await Promise.all([
      fetch(`/api/media/dashboard/widgets?type=${state.currentLibraryType}`),
      syncPluginDeskPreferences(),
    ]);
    const data = await res.json();

    if (currentToken !== pluginsLoadToken) return;

    if (data.success && data.widgets && data.widgets.length > 0) {
      section.style.display = 'block';

      // 순서 복원을 위한 정렬 리스트 획득
      const savedOrder = getSyncedPluginDeskOrder(pluginPreferences);

      // widgets 정렬 처리 (all_desk_tab가 없고 순서 저장이 있는 경우 우선 적용)
      const commonWidgets = data.widgets.filter(w => !w.all_desk_tab);
      const tabWidgets = data.widgets.filter(w => w.all_desk_tab);

      commonWidgets.sort((a, b) => {
        const idxA = savedOrder.indexOf(String(a.id));
        const idxB = savedOrder.indexOf(String(b.id));
        if (idxA !== -1 && idxB !== -1) return idxA - idxB;
        if (idxA !== -1) return -1;
        if (idxB !== -1) return 1;
        return 0;
      });

      // 위젯별 get_dashboard_data 호출은 서로 독립적이라 카드 그릴 때마다 순서대로 await하면
      // 위젯 수만큼 왕복이 직렬로 쌓인다 - 카드는 순서대로 즉시 그려 넣고 데이터 fetch만
      // 한꺼번에 병렬로 실행한다.
      const dataFetchPromises = [];

      // 2. 공통 데스크 위젯 카드 렌더링
      for (const widget of commonWidgets) {
        if (currentToken !== pluginsLoadToken) return;

        const widgetId = String(widget.id || '').trim();
        if (!widgetId) continue;

        const contentId = `dashboard-widget-content-${widgetId}`;
        const iconClass = widget.icon || 'fa-solid fa-puzzle-piece';
        const title = escapeHtml(widget.title || widget.name || widgetId);
        const provider = escapeHtml(widget.provider || widget.name || 'Plugin');
        const subtitle = widget.subtitle ? `<div class="plugin-widget-subtitle">${escapeHtml(widget.subtitle)}</div>` : '';

        const cardHtml = `
          <div class="plugin-card" id="plugin-${escapeHtml(widgetId)}">
              <h4 class="plugin-card-header">
                  <span class="plugin-card-header-title"><i class="${escapeHtml(iconClass)}" aria-hidden="true"></i><span class="plugin-card-header-title-text">${title}</span></span>
                  <span class="plugin-card-provider">${i18nSpan('dashboard.widget_provider_label', '제공:')} ${provider}</span>
              </h4>
              ${subtitle}
              <div id="${escapeHtml(contentId)}" class="plugin-widget-body">
                  <div class="loading-spinner loading-spinner--widget"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${i18nSpan('dashboard.widget_loading', '위젯 데이터를 불러오는 중...')}</div>
              </div>
          </div>
        `;
        container.insertAdjacentHTML('beforeend', cardHtml);
        dataFetchPromises.push(loadDashboardWidgetData(widgetId, Number(widget.limit) || 10, contentId, currentToken));
      }

      // 3. 독점 탭 플러그인 구성
      for (const widget of tabWidgets) {
        if (currentToken !== pluginsLoadToken) return;

        const widgetId = String(widget.id || '').trim();
        if (!widgetId) continue;

        const contentId = `dashboard-widget-content-${widgetId}`;
        const iconClass = widget.icon || 'fa-solid fa-puzzle-piece';
        const title = escapeHtml(widget.title || widget.name || widgetId);
        const provider = escapeHtml(widget.provider || widget.name || 'Plugin');
        const subtitle = widget.subtitle ? `<div class="plugin-widget-subtitle plugin-widget-subtitle--tab">${escapeHtml(widget.subtitle)}</div>` : '';

        // 탭 버튼 생성
        if (tabsContainer) {
          const tabBtnHtml = `
            <button class="settings-tab-btn plugin-dynamic-tab-btn" id="tab-btn-${escapeHtml(widgetId)}" data-role="plugins-view-tab" data-plugin-tab="${escapeHtml(widgetId)}">
              <i class="${escapeHtml(iconClass)}" aria-hidden="true"></i> <span>${title}</span>
            </button>
          `;
          const lockButton = tabsContainer.querySelector('[data-role="plugin-desk-lock-toggle"]');
          if (lockButton) lockButton.insertAdjacentHTML('beforebegin', tabBtnHtml);
          else tabsContainer.insertAdjacentHTML('beforeend', tabBtnHtml);
        }

        // 탭 본문 생성
        if (dynamicWrapper) {
          const tabContentHtml = `
            <div class="plugins-tab-content plugin-dynamic-tab-content" id="plugins-content-${escapeHtml(widgetId)}">
              <div class="dashboard-section">
                <div class="section-header">
                  <h3 class="section-title">
                    <i class="${escapeHtml(iconClass)}" aria-hidden="true"></i> <span>${title}</span>
                  </h3>
                  <span class="plugin-tab-provider">${i18nSpan('dashboard.widget_provider_label', '제공:')} ${provider}</span>
                </div>
                ${subtitle}
                <div id="${escapeHtml(contentId)}" class="plugin-tab-widget-body">
                  <div class="loading-spinner loading-spinner--widget-grid"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${i18nSpan('dashboard.widget_tab_loading', '데이터를 불러오는 중...')}</div>
                </div>
              </div>
            </div>
          `;
          dynamicWrapper.insertAdjacentHTML('beforeend', tabContentHtml);
        }

        dataFetchPromises.push(loadDashboardWidgetData(widgetId, Number(widget.limit) || 12, contentId, currentToken));
      }

      await Promise.all(dataFetchPromises);
      if (currentToken !== pluginsLoadToken) return;

      // 4. Sortable 활성화 (공통 데스크 카드들). 기본은 잠금이며 사용자가 명시적으로
      // 배치 편집을 켠 동안에만 카드 이동을 허용한다.
      if (typeof Sortable !== 'undefined' && container && commonWidgets.length > 0) {
        if (container.__pluginDeskSortable) {
          container.__pluginDeskSortable.destroy();
        }
        container.__pluginDeskSortable = Sortable.create(container, {
          animation: 180,
          ghostClass: 'dragging',
          disabled: isPluginDeskLocked(),
          onEnd: function () {
            const newOrder = Array.from(container.children).map(child => child.id.replace('plugin-', ''));
            localStorage.setItem('plugins_order', JSON.stringify(newOrder));
            api.updateUserSetting(PLUGIN_DESK_ORDER_SETTING_KEY, JSON.stringify(newOrder))
              .then((result) => {
                if (!result?.success) throw new Error(result?.error || '플러그인 데스크 순서 저장 실패');
                pluginDeskPreferencesPromise = null;
              })
              .catch((error) => {
                console.error('[Dashboard] 플러그인 데스크 순서 서버 저장 실패:', error);
                if (typeof window.showToast === 'function') {
                  window.showToast(tr('dashboard.plugin_desk_save_fail', null, '플러그인 배치를 서버에 저장하지 못했습니다.'), 'error');
                }
              });
          }
        });
      }
      applyPluginDeskLockUi(isPluginDeskLocked());

    } else {
      section.style.display = 'none';
      container.innerHTML = '';
    }
  } catch (e) {
    console.error('대시보드 위젯 로드 오류:', e);
    section.style.display = 'none';
  }
}

const PLUGIN_DESK_LOCK_STORAGE_KEY = 'kiwiki:pluginDeskLocked';
const PLUGIN_DESK_LOCK_SETTING_KEY = 'PLUGIN_DESK_LOCKED';
const PLUGIN_DESK_ORDER_SETTING_KEY = 'PLUGIN_DESK_ORDER';
const PLUGIN_SETTINGS_ORDER_SETTING_KEY = 'PLUGIN_SETTINGS_ORDER';
let pluginDeskLockedState = readLocalPluginDeskLocked();
let pluginDeskPreferencesPromise = null;

function parsePluginDeskOrder(rawValue) {
  if (Array.isArray(rawValue)) return rawValue.map(String);
  if (typeof rawValue !== 'string' || !rawValue.trim()) return [];
  try {
    const parsed = JSON.parse(rawValue);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch (e) {
    return [];
  }
}

function readLocalPluginDeskLocked() {
  try {
    const raw = localStorage.getItem(PLUGIN_DESK_LOCK_STORAGE_KEY);
    return raw === null ? true : raw === '1';
  } catch (e) {
    return true;
  }
}

function getSyncedPluginDeskOrder(preferences) {
  const overrides = preferences?.overrides || {};
  if (Object.prototype.hasOwnProperty.call(overrides, PLUGIN_DESK_ORDER_SETTING_KEY)) {
    const serverOrder = parsePluginDeskOrder(overrides[PLUGIN_DESK_ORDER_SETTING_KEY]);
    try { localStorage.setItem('plugins_order', JSON.stringify(serverOrder)); } catch (e) {}
    return serverOrder;
  }

  let localOrder = [];
  try { localOrder = parsePluginDeskOrder(localStorage.getItem('plugins_order') || '[]'); } catch (e) {}
  if (localOrder.length > 0) {
    api.updateUserSetting(PLUGIN_DESK_ORDER_SETTING_KEY, JSON.stringify(localOrder)).catch((error) => {
      console.error('[Dashboard] 기존 플러그인 데스크 순서 서버 이관 실패:', error);
    });
  }
  return localOrder;
}

async function syncPluginDeskPreferences(force = false) {
  if (!pluginDeskPreferencesPromise || force) {
    pluginDeskPreferencesPromise = api.fetchUserSettings()
      .then((response) => {
        if (!response?.success) throw new Error(response?.error || '사용자 설정 조회 실패');
        const overrides = response.overrides || {};
        if (Object.prototype.hasOwnProperty.call(overrides, PLUGIN_DESK_LOCK_SETTING_KEY)) {
          pluginDeskLockedState = String(overrides[PLUGIN_DESK_LOCK_SETTING_KEY]) !== '0';
          try {
            localStorage.setItem(PLUGIN_DESK_LOCK_STORAGE_KEY, pluginDeskLockedState ? '1' : '0');
          } catch (e) {}
        } else {
          // 기존 브라우저의 잠금 선택을 서버 설정이 없는 최초 한 번에 이관한다.
          api.updateUserSetting(PLUGIN_DESK_LOCK_SETTING_KEY, pluginDeskLockedState ? '1' : '0').catch((error) => {
            console.error('[Dashboard] 기존 플러그인 잠금 상태 서버 이관 실패:', error);
          });
        }
        applyPluginDeskLockUi(pluginDeskLockedState);
        return response;
      })
      .catch((error) => {
        console.warn('[Dashboard] 플러그인 배치 서버 설정 조회 실패, 로컬 값을 사용합니다.', error);
        applyPluginDeskLockUi(pluginDeskLockedState);
        return { success: false, overrides: {} };
      });
  }
  return pluginDeskPreferencesPromise;
}

function isPluginDeskLocked() {
  return pluginDeskLockedState;
}

function applyPluginDeskLockUi(locked) {
  document.querySelectorAll('[data-role="plugin-desk-lock-toggle"]').forEach((btn) => {
    btn.dataset.locked = locked ? '1' : '0';
    btn.classList.toggle('plugin-desk-lock-toggle--unlocked', !locked);
    // 키를 함께 두어 언어를 바꾸면 translateDOM이 이름과 도움말을 다시 번역한다.
    const titleKey = locked ? 'settings.plugin_desk_lock_title' : 'settings.plugin_desk_unlocked_title';
    btn.dataset.i18nTitle = titleKey;
    btn.setAttribute('title', tr(titleKey, null, locked ? '플러그인 카드 배치 잠금' : '플러그인 카드 배치 편집 중'));
    btn.innerHTML = locked
      ? `<i class="fa-solid fa-lock" aria-hidden="true"></i>${i18nSpan('settings.plugin_desk_lock', '배치 잠금')}`
      : `<i class="fa-solid fa-lock-open" aria-hidden="true"></i>${i18nSpan('settings.plugin_desk_unlocked', '배치 편집 중')}`;
  });
  const container = document.getElementById('dashboard-plugins-container');
  if (container) container.classList.toggle('plugin-desk-layout-unlocked', !locked);
  const settingsContainer = document.getElementById('settings-plugins-container');
  if (settingsContainer) {
    settingsContainer.classList.toggle('plugin-settings-cards-unlocked', !locked);
    if (settingsContainer.__pluginSettingsSortable) {
      settingsContainer.__pluginSettingsSortable.option('disabled', locked);
    }
  }
}

async function persistVisiblePluginOrders() {
  const updates = [];
  const settingsContainer = document.getElementById('settings-plugins-container');
  const settingsOrder = settingsContainer
    ? Array.from(settingsContainer.querySelectorAll(':scope > .plugin-settings-card'))
      .map((card) => card.dataset.pluginSettingsCardId)
      .filter(Boolean)
    : [];
  if (settingsOrder.length > 0) {
    try { localStorage.setItem('kiwiki:pluginSettingsOrder', JSON.stringify(settingsOrder)); } catch (e) {}
    updates.push(api.updateUserSetting(PLUGIN_SETTINGS_ORDER_SETTING_KEY, JSON.stringify(settingsOrder)));
  }

  const deskContainer = document.getElementById('dashboard-plugins-container');
  const deskOrder = deskContainer
    ? Array.from(deskContainer.children)
      .map((child) => String(child.id || '').replace(/^plugin-/, ''))
      .filter(Boolean)
    : [];
  if (deskOrder.length > 0) {
    try { localStorage.setItem('plugins_order', JSON.stringify(deskOrder)); } catch (e) {}
    updates.push(api.updateUserSetting(PLUGIN_DESK_ORDER_SETTING_KEY, JSON.stringify(deskOrder)));
  }

  const results = await Promise.all(updates);
  const failed = results.find((result) => !result?.success);
  if (failed) throw new Error(failed.error || '플러그인 배치 저장 실패');
  pluginDeskPreferencesPromise = null;
}

async function setPluginDeskLocked(locked) {
  const previousLocked = pluginDeskLockedState;
  pluginDeskLockedState = !!locked;
  try {
    localStorage.setItem(PLUGIN_DESK_LOCK_STORAGE_KEY, pluginDeskLockedState ? '1' : '0');
  } catch (e) {}
  applyPluginDeskLockUi(pluginDeskLockedState);
  const container = document.getElementById('dashboard-plugins-container');
  if (container?.__pluginDeskSortable) {
    container.__pluginDeskSortable.option('disabled', pluginDeskLockedState);
  }
  try {
    // 잠그는 순간 현재 DOM 순서를 먼저 확정 저장한다. 드롭 직후 Sortable의 onEnd 저장과
    // 잠금 요청이 경합해 예전 순서가 다시 로드되는 문제를 방지한다.
    if (pluginDeskLockedState) await persistVisiblePluginOrders();
    const result = await api.updateUserSetting(PLUGIN_DESK_LOCK_SETTING_KEY, pluginDeskLockedState ? '1' : '0');
    if (!result?.success) throw new Error(result?.error || '플러그인 잠금 상태 저장 실패');
    pluginDeskPreferencesPromise = null;
  } catch (error) {
    console.error('[Dashboard] 플러그인 잠금 상태 서버 저장 실패:', error);
    pluginDeskLockedState = previousLocked;
    try { localStorage.setItem(PLUGIN_DESK_LOCK_STORAGE_KEY, previousLocked ? '1' : '0'); } catch (e) {}
    applyPluginDeskLockUi(previousLocked);
    if (typeof window.showToast === 'function') {
      window.showToast(tr('dashboard.plugin_desk_lock_save_fail', null, '플러그인 배치 잠금 상태를 서버에 저장하지 못했습니다.'), 'error');
    }
  }
}

if (!window.__pluginDeskLockDelegationBound) {
  document.addEventListener('click', (event) => {
    const btn = event.target?.closest?.('[data-role="plugin-desk-lock-toggle"]');
    if (!btn) return;
    event.preventDefault();
    event.stopPropagation();
    setPluginDeskLocked(!isPluginDeskLocked());
  }, true);
  window.__pluginDeskLockDelegationBound = true;
}

// 설정 화면과 플러그인 데스크 양쪽에 같은 제어 버튼이 있으므로 첫 렌더부터 저장된
// 잠금 상태를 동기화한다. 이후 어느 쪽에서 바꿔도 applyPluginDeskLockUi가 둘 다 갱신한다.
applyPluginDeskLockUi(isPluginDeskLocked());
window.syncPluginDeskPreferences = syncPluginDeskPreferences;
syncPluginDeskPreferences();

// 플러그인 뷰 내부 탭 전환 함수
export function switchPluginsViewTab(tabId) {
  // 1. 버튼 활성화 클래스 조율
  const tabsContainer = document.getElementById('plugins-view-tabs');
  if (tabsContainer) {
    tabsContainer.querySelectorAll('button').forEach(btn => btn.classList.remove('active'));
    const activeBtn = document.getElementById(tabId === 'common-desk' ? 'tab-btn-common-desk' : `tab-btn-${tabId}`);
    if (activeBtn) activeBtn.classList.add('active');
  }

  // 2. 본문 활성화 전환
  document.querySelectorAll('.plugins-tab-content').forEach(el => {
    el.style.display = 'none';
  });

  const activeContent = document.getElementById(tabId === 'common-desk' ? 'plugins-content-common-desk' : `plugins-content-${tabId}`);
  if (activeContent) {
    activeContent.style.display = 'flex';
  }
}
window.switchPluginsViewTab = switchPluginsViewTab;

if (!window.__pluginsViewTabDelegationBound) {
  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="plugins-view-tab"], [data-role="dashboard-widget-item"]')
      : null;
    if (!target) return;

    console.log('[Dashboard-Delegation] Delegation target clicked:', target);
    event.preventDefault();
    if (target.getAttribute('data-role') === 'plugins-view-tab') {
      switchPluginsViewTab(target.getAttribute('data-plugin-tab') || 'common-desk');
      return;
    }

    const action = target.getAttribute('data-item-action');
    if (action === 'open-reader' && typeof window.openReader === 'function') {
      const bookId = Number.parseInt(target.getAttribute('data-book-id') || '', 10);
      const pagesRead = Number.parseInt(target.getAttribute('data-pages-read') || '0', 10) || 0;
      const totalPages = Number.parseInt(target.getAttribute('data-total-pages') || '0', 10) || 0;
      console.log('[Dashboard-Delegation] Delegated open-reader:', { bookId, pagesRead, totalPages });
      if (Number.isFinite(bookId) && bookId > 0) {
        window.openReader(bookId, target.getAttribute('data-file-format') || '', target.getAttribute('data-book-title') || '', pagesRead, totalPages);
      }
      return;
    }

    if (action === 'open-detail' && typeof window.openBookDetail === 'function') {
      console.log('[Dashboard-Delegation] Delegated open-detail:', target.getAttribute('data-series-name'));
      window.openBookDetail(event, target.getAttribute('data-series-name') || '', target.getAttribute('data-library-id') || null);
    }
  }, true);
  window.__pluginsViewTabDelegationBound = true;
}

async function loadDashboardWidgetData(pluginId, limit, contentId, requestToken) {
  const container = document.getElementById(contentId);
  if (!container) return;
  const homeWidget = contentId.startsWith('home-widget-content-');
  const targetType = state.currentLibraryType;
  const isCurrent = () => container.isConnected
    && document.getElementById(contentId) === container
    && targetType === state.currentLibraryType
    && (homeWidget || requestToken === pluginsLoadToken);
  if (!isCurrent() || container.__widgetLoading || container.__widgetReady) return;
  container.__widgetLoading = true;

  try {
    const initialDataElement = container.querySelector('.home-widget-initial-data');
    let data = null;
    if (initialDataElement) {
      try {
        data = JSON.parse(initialDataElement.textContent || 'null');
      } catch (err) {
        console.warn(`[Dashboard] 서버 렌더 위젯 데이터 해석 실패(${pluginId}), API로 다시 조회합니다.`, err);
      }
      initialDataElement.remove();
    }
    if (!data) {
      const res = await fetch(`/api/media/dashboard/widgets/${encodeURIComponent(pluginId)}/data?type=${targetType}&limit=${limit}`, { signal: AbortSignal.timeout(20000) });
      if (!res.ok) throw new Error(`위젯 조회 실패 (HTTP ${res.status})`);
      data = await res.json();
    }

    if (!isCurrent()) return;
    container.__widgetReady = !!data?.success;

    if (data.success && (data.html || data.css)) {
      // 플러그인이 dashboard.html/dashboard.css(선택: dashboard.js)를 제공한 경우 -
      // 위젯별 Shadow DOM에 격리해서 렌더링한다. CSS/이미지를 완전히 자유롭게 쓸 수
      // 있지만, 다른 위젯이나 앱 전역 스타일과는 서로 새어나가지 않는다(카테고리 탭의
      // 무격리 전역 <style> 주입과 달리, 여러 위젯이 한 화면에 동시에 떠 있는 대시보드는
      // 격리가 필요하다).
      container.innerHTML = '';
      const shadowHost = document.createElement('div');
      shadowHost.className = 'plugin-dashboard-shadow-host';
      container.appendChild(shadowHost);
      const shadow = shadowHost.attachShadow({ mode: 'open' });
      if (data.css) {
        const styleEl = document.createElement('style');
        styleEl.textContent = data.css;
        shadow.appendChild(styleEl);
      }
      if (data.html) {
        const contentEl = document.createElement('div');
        contentEl.innerHTML = data.html;
        shadow.appendChild(contentEl);
      }
      if (data.js) {
        try {
          const scriptFn = new Function('pluginId', 'shadowRoot', 'items', data.js);
          await withPluginGlobals(data.js, () => {
            if (isCurrent()) return scriptFn(pluginId, shadow, data.items || []);
          });
        } catch (err) {
          console.error(`[Dashboard] 위젯 스크립트 실행 오류(${pluginId}):`, err);
        }
      }
      return;
    }

    if (!data?.success) {
      container.innerHTML = `<div class="plugin-widget-error">${data?.error ? escapeHtml(data.error) : i18nSpan('dashboard.widget_load_fail', '위젯 데이터를 불러오지 못했습니다.')}</div>`;
      return;
    }

    if (data.success && Array.isArray(data.items) && data.items.length > 0) {
      container.innerHTML = '';
      data.items.forEach(item => {
        if (item && (item.item_type === 'metric' || item.metric)) {
          const metric = formatDashboardMetricText(item.metric || item.title || tr('dashboard.widget_metric', null, '통계'));
          const value = formatDashboardMetricText(item.value || '-');
          const desc = formatDashboardMetricText(item.description || '');
          const metricHtml = `
            <div class="dashboard-metric-card">
              <span class="dashboard-metric-label">${metric}</span>
              <strong class="dashboard-metric-value">${value}</strong>
              ${desc ? `<span class="dashboard-metric-desc">${desc}</span>` : ''}
            </div>
          `;
          container.insertAdjacentHTML('beforeend', metricHtml);
          return;
        }

        if (!item || typeof item !== 'object') return;
        // 표지가 없거나 이미지 주소로 쓸 수 없는 값이면 외부 호스트가 아니라 앱에 들어 있는 기본 표지를 쓴다.
        const cover = safeImageUrl(item.cover) || '/static/images/default_cover.jpg';
        const title = escapeHtml(item.title || tr('dashboard.widget_item_untitled', null, '제목 없음'));
        const author = escapeHtml(item.author || tr('dashboard.widget_item_no_author', null, '저자 미상'));
        const publisher = escapeHtml(item.publisher || tr('dashboard.widget_item_no_publisher', null, '출판사 미상'));
        const pubDate = escapeHtml(item.pubDate || '');
        // http(s)·같은 사이트 주소만 링크로 쓴다. javascript:/data:/vbscript: 등은 링크가 없는 것으로 본다.
        const link = safeLinkUrl(item.link);
        const isExternal = !!link;
        const rawSeriesName = String(item.series_name || item.series || '');
        const rawLibraryId = String(item.library_id || item.libraryId || '');
        const rawBookId = item.book_id || item.bookId || null;
        const rawFileFormat = item.file_format || item.format || '';
        const rawTitle = item.title || '';
        const rawPagesRead = item.pages_read || item.pagesRead || 0;
        const rawTotalPages = item.total_pages || item.totalPages || 0;

        let clickAttr = '';
        let isClickable = false;
        if (!isExternal) {
            if (rawBookId && rawFileFormat) {
            clickAttr = `data-role="dashboard-widget-item" data-item-action="open-reader" data-book-id="${escapeHtml(rawBookId)}" data-file-format="${escapeHtml(rawFileFormat)}" data-book-title="${escapeHtml(rawTitle)}" data-pages-read="${escapeHtml(rawPagesRead)}" data-total-pages="${escapeHtml(rawTotalPages)}"`;
                isClickable = true;
            } else if (rawSeriesName) {
            clickAttr = `data-role="dashboard-widget-item" data-item-action="open-detail" data-series-name="${escapeHtml(rawSeriesName)}" data-library-id="${escapeHtml(rawLibraryId)}"`;
                isClickable = true;
            }
        }

        // 표지 주소와 링크도 플러그인이 준 문자열이다. 검사한 주소만 속성 밖으로 새지 않게 이스케이프해서 넣는다.
        // 표지는 바로 옆에 제목이 있으므로 화면 낭독기가 따로 읽지 않는다(alt="").
        const itemHtml = `
          <div class="plugin-item-card${isClickable ? ' plugin-item-card--clickable' : ''}" data-series-name="${escapeHtml(rawSeriesName)}" data-library-id="${escapeHtml(rawLibraryId)}" data-book-id="${escapeHtml(rawBookId || '')}" data-file-format="${escapeHtml(rawFileFormat)}" ${clickAttr}>
            <div class="plugin-item-cover">
              <img src="${escapeHtml(cover)}" alt="">
            </div>
            <div class="plugin-item-info">
              <a class="plugin-item-title" href="${isExternal ? escapeHtml(link) : '#'}" ${isExternal ? 'target="_blank" rel="noopener noreferrer"' : ''} title="${title}">${title}</a>
              <span class="plugin-item-meta">${author}</span>
              <div class="plugin-item-footer">
                <span class="plugin-item-publisher">${publisher}</span>
                <span class="plugin-item-pubdate">${pubDate}</span>
              </div>
            </div>
          </div>
        `;
        container.insertAdjacentHTML('beforeend', itemHtml);
        // 표지를 받지 못하면(404, 끊긴 외부 주소) 앱 기본 표지로 바꾼다.
        bindImageFallback(container.lastElementChild?.querySelector('.plugin-item-cover img'), '/static/images/default_cover.jpg');
      });
      return;
    }

    container.innerHTML = `<div class="plugin-widget-empty">${i18nSpan('dashboard.widget_empty', '표시할 데이터가 없습니다.')}</div>`;
  } catch (e) {
    console.error(`대시보드 위젯 로드 오류(${pluginId}):`, e);
    if (isCurrent()) container.innerHTML = `<div class="plugin-widget-error">${i18nSpan('dashboard.widget_server_error', '서버 연결 오류 · 홈 재진입 시 다시 시도합니다.')}</div>`;
  } finally {
    container.__widgetLoading = false;
  }
}

function formatDashboardMetricText(value) {
  // metric/value/description 필드: 플러그인이 넣은 '\n' 글자와 줄바꿈을 실제 줄바꿈으로 바꾼 뒤,
  // 허용한 서식(굵게·기울임·줄바꿈·문단·목록·링크 등)만 남긴다(utils/safe_html.js).
  // title/author/publisher 같은 고유명사 필드에는 쓰지 말 것 (escapeHtml 유지).
  const text = String(value ?? '')
    .replace(/\\r\\n/g, '\n')
    .replace(/\\n/g, '\n')
    .replace(/\r\n/g, '\n');
  return sanitizeHtml(text);
}
