/* library_type_toggle.js – 일반도서/성인도서/오디오북 미디어 타입 토글 및 권한 관리 모듈 */
import { state } from './state.js';
import { loadLibraries } from './category.js';

const LEGACY_SESSION_EVENT = 'bookoasis:session-change'; // kiwiki-rename: keep (documented plugin event)

let libraryTypeCollapseInitialized = false;
let libraryTypeCollapseMediaQuery = null;

// 번역 키와, 언어팩을 아직 읽지 못했을 때 쓰는 기본 문구.
const LIBRARY_TYPE_LABELS = {
  general: ['header.general_books', '일반 도서'],
  adult: ['header.adult_books', '성인 도서'],
  audiobook: ['header.audiobooks', '오디오북'],
  video: ['header.videos', '영상 강좌'],
};

// 언어 팩 문구. 사전을 아직 못 읽었으면(키가 그대로 오면) 한국어 기본 문구를 쓴다.
function feedbackText(key, fallback, vars = {}) {
  const text = window.i18n?.t?.(key, vars);
  if (text && text !== key) return text;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? vars[name] : match));
}

// 열 권한이 없는 보관함 종류를 고르면 보이는 안내.
const ACCESS_DENIED = {
  adult: ['header.library_access_denied_adult', '성인 도서를 볼 권한이 없습니다.'],
  audiobook: ['header.library_access_denied_audiobook', '오디오북을 볼 권한이 없습니다.'],
  video: ['header.library_access_denied_video', '영상 강좌를 볼 권한이 없습니다.'],
};

function updateMobileLibraryTypeLabel(type = state.currentLibraryType || 'general') {
  const label = document.getElementById('mobile-library-type-label');
  if (!label) return;
  const [key, fallback] = LIBRARY_TYPE_LABELS[type] || LIBRARY_TYPE_LABELS.general;
  // 키를 남겨 두면 언어를 바꿀 때 i18n.translateDOM()이 다시 번역한다.
  label.dataset.i18n = key;
  const translated = window.i18n?.t?.(key, {}, fallback);
  // 번역이 없으면 i18n은 키를 그대로 돌려준다. 그때는 기본 문구를 쓴다.
  label.textContent = translated && translated !== key ? translated : fallback;
}

export function canAccessAdultLibrary() {
  const user = state.currentUser || window.currentUser || {};
  const raw = user.has_adult_access;
  return raw === true || raw === 1 || String(raw) === '1';
}

export function canAccessAudiobookLibrary() {
  const user = state.currentUser || window.currentUser || {};
  const raw = user.has_audiobook_access;
  return raw === true || raw === 1 || String(raw) === '1';
}

export function canAccessVideoLibrary() {
  const user = state.currentUser || window.currentUser || {};
  const raw = user.has_video_access;
  return raw === true || raw === 1 || String(raw) === '1';
}

export function canDownloadFiles() {
  const user = state.currentUser || window.currentUser || {};
  const raw = user.has_download_access;
  return raw === true || raw === 1 || String(raw) === '1';
}

export function canAccessLibraryType(type) {
  if (type === 'adult') return canAccessAdultLibrary();
  if (type === 'audiobook') return canAccessAudiobookLibrary();
  if (type === 'video') return canAccessVideoLibrary();
  return true;
}

function isMobileLibraryLayout() {
  return typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(max-width: 1200px)').matches;
}

export function applyLibraryTypeCollapseState(collapsed = true) {
  const toggleGroup = document.getElementById('library-type-toggle-group');
  const collapseButton = document.getElementById('btn-toggle-library-types');
  if (!toggleGroup || !collapseButton) return;

  // 데스크톱에서는 기존 한 줄 탭을 항상 표시하고, 접힘 상태는 모바일에서만 적용한다.
  const showMediaTabs = canAccessAudiobookLibrary() || canAccessVideoLibrary();
  const shouldCollapse = isMobileLibraryLayout() && !showMediaTabs && Boolean(collapsed);
  toggleGroup.classList.toggle('library-type-toggle-group--collapsed', shouldCollapse);
  collapseButton.setAttribute('aria-expanded', String(!shouldCollapse));
  collapseButton.setAttribute(
    'title',
    shouldCollapse ? '미디어 종류 펼치기' : '미디어 종류 접기'
  );
  collapseButton.dataset.i18nTitle = shouldCollapse
    ? 'header.library_types_expand'
    : 'header.library_types_collapse';
  const translationKey = shouldCollapse
    ? 'header.library_types_expand'
    : 'header.library_types_collapse';
  const fallbackLabel = shouldCollapse ? '미디어 종류 펼치기' : '미디어 종류 접기';
  const translatedLabel = window.i18n?.t?.(translationKey) || fallbackLabel;
  collapseButton.title = translatedLabel;
  // 버튼 안의 보관함 이름(#mobile-library-type-label)도 번역 키를 가지므로 펼침/접힘 문구만 고른다.
  const label = collapseButton.querySelector('.sr-only[data-i18n]');
  if (label) {
    label.dataset.i18n = translationKey;
    label.textContent = translatedLabel;
  }
}

export function toggleLibraryTypeCollapse() {
  const toggleGroup = document.getElementById('library-type-toggle-group');
  if (!toggleGroup) return;
  const willCollapse = !toggleGroup.classList.contains('library-type-toggle-group--collapsed');
  applyLibraryTypeCollapseState(willCollapse);
}

let mediaAccessCheckedAt = 0;
let mediaAccessRequest = null;

export function refreshMediaMenuPermissions() {
  if (document.hidden || mediaAccessRequest || Date.now() - mediaAccessCheckedAt < 30000) return;
  const user = state.currentUser || window.currentUser;
  if (!user) return;
  mediaAccessCheckedAt = Date.now();
  mediaAccessRequest = fetch('/api/account/media-access', {
    cache: 'no-store', signal: AbortSignal.timeout(8000),
  }).then(async response => {
    if (!response.ok) return;
    const permissions = await response.json();
    if (!permissions.success || user !== (state.currentUser || window.currentUser)) return;
    for (const key of ['has_audiobook_access', 'has_video_access']) {
      if (typeof permissions[key] === 'boolean') user[key] = permissions[key];
    }
    applyLibraryTypeToggleVisibility();
  }).catch(() => {}).finally(() => { mediaAccessRequest = null; });
}

export function initLibraryTypeCollapse() {
  const collapseButton = document.getElementById('btn-toggle-library-types');
  if (!collapseButton) return;

  if (!libraryTypeCollapseInitialized) {
    libraryTypeCollapseInitialized = true;
    window.addEventListener('focus', refreshMediaMenuPermissions);
    document.addEventListener('visibilitychange', refreshMediaMenuPermissions);
    refreshMediaMenuPermissions();
    libraryTypeCollapseMediaQuery = typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 1200px)')
      : null;
    const handleViewportChange = () => applyLibraryTypeCollapseState(true);
    if (libraryTypeCollapseMediaQuery?.addEventListener) {
      libraryTypeCollapseMediaQuery.addEventListener('change', handleViewportChange);
    } else if (libraryTypeCollapseMediaQuery?.addListener) {
      libraryTypeCollapseMediaQuery.addListener(handleViewportChange);
    }
    document.addEventListener('click', (event) => {
      if (!isMobileLibraryLayout()) return;
      const target = event.target;
      if (target?.closest?.('#btn-toggle-library-types, #library-type-toggle-group')) return;
      const toggleGroup = document.getElementById('library-type-toggle-group');
      if (toggleGroup && !toggleGroup.classList.contains('library-type-toggle-group--collapsed')) {
        applyLibraryTypeCollapseState(true);
      }
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || !isMobileLibraryLayout()) return;
      applyLibraryTypeCollapseState(true);
    });
  }

  updateMobileLibraryTypeLabel();
  // 모바일 미디어 유형 목록은 영구 펼침 상태가 아니라 일시적인 드롭다운이다.
  // 과거 버전에서 저장된 expanded 값 때문에 새로고침 직후 본문을 가리지 않도록
  // 초기화할 때는 항상 닫힌 상태로 시작한다.
  applyLibraryTypeCollapseState(true);
}

export function applyLibraryTypeToggleVisibility() {
  const toggleGroup = document.getElementById('library-type-toggle-group');
  if (!toggleGroup) return;

  const allowAdult = canAccessAdultLibrary();
  const allowAudiobook = canAccessAudiobookLibrary();
  const allowVideo = canAccessVideoLibrary();
  const pinnedMediaTabs = allowAudiobook || allowVideo;
  toggleGroup.closest('.library-header')?.classList.toggle('library-header--media-tabs-visible', pinnedMediaTabs);
  if (pinnedMediaTabs) toggleGroup.classList.remove('library-type-toggle-group--collapsed');
  const btnGeneral = document.getElementById('btn-lib-general');
  const btnAdult = document.getElementById('btn-lib-adult');
  const btnAudiobook = document.getElementById('btn-lib-audiobook');
  const btnVideo = document.getElementById('btn-lib-video');

  for (const [button, allowed] of [[btnGeneral, true], [btnAdult, allowAdult],
    [btnAudiobook, allowAudiobook], [btnVideo, allowVideo]]) {
    if (!button) continue;
    button.hidden = !allowed;
    button.style.display = allowed ? 'inline-flex' : 'none';
  }

  const visibleCount = [btnGeneral, btnAdult, btnAudiobook, btnVideo].filter(btn => btn && btn.style.display !== 'none').length;
  toggleGroup.style.display = visibleCount > 1 ? 'inline-flex' : 'none';

  if (!canAccessLibraryType(state.currentLibraryType)) {
    state.currentLibraryType = 'general';
  }

  applyLibraryTypeButtonState(state.currentLibraryType || 'general');
}

export function applyLibraryTypeButtonState(type) {
  const safeType = (type === 'adult' || type === 'audiobook' || type === 'video') ? type : 'general';
  state.currentLibraryType = safeType;
  window.currentLibraryType = safeType;
  updateMobileLibraryTypeLabel(safeType);
  document.documentElement.setAttribute('data-library-type', safeType);

  // 초기 로드 1회 + 세션 전환마다 항상 거치는 유일한 지점이라, 플러그인이 세션 변경을
  // 실시간으로 구독할 수 있도록 여기서 이벤트를 발행한다 (window.KiwikiPlugin.getSession() 참고)
  window.dispatchEvent(new CustomEvent('kiwiki:session-change', { detail: { libraryType: safeType } }));
  // Plugins written for the former product name subscribe to the former event name (docs/kiwiki_rename_compat.md).
  if (LEGACY_SESSION_EVENT !== 'kiwiki:session-change') {
    window.dispatchEvent(new CustomEvent(LEGACY_SESSION_EVENT, { detail: { libraryType: safeType } }));
  }

  document.querySelectorAll('#library-type-toggle-group .btn-toggle').forEach(btn => btn.classList.remove('active'));
  if (safeType === 'general') {
    document.getElementById('btn-lib-general')?.classList.add('active');
  } else if (safeType === 'adult') {
    document.getElementById('btn-lib-adult')?.classList.add('active');
  } else if (safeType === 'audiobook') {
    document.getElementById('btn-lib-audiobook')?.classList.add('active');
  } else if (safeType === 'video') {
    document.getElementById('btn-lib-video')?.classList.add('active');
  }
}

export async function switchLibraryType(type) {
  if (!canAccessLibraryType(type)) {
    const denied = ACCESS_DENIED[type];
    if (denied) alert(feedbackText(...denied));
    return;
  }

  applyLibraryTypeButtonState(type);
  localStorage.setItem('last_selected_library_type', type);
  if (isMobileLibraryLayout()) {
    applyLibraryTypeCollapseState(true);
  }

  // Keep the collection-scoped settings panel open while reloading its new collection.
  const settingsTab = state.currentLibraryId === 'settings'
    && document.querySelector('#library-settings-view [data-settings-tab][aria-selected="true"]')?.dataset.settingsTab;
  // 메타데이터 설정 탭도 보관함별 값을 다루므로 같은 탭에서 새 보관함 값을 다시 읽는다.
  const collectionScopedTabs = ['libraries', 'schedule', 'metadata-collection', 'metadata-covers', 'metadata-works', 'metadata-maintenance'];
  if (collectionScopedTabs.includes(settingsTab) && window.selectCategory) {
    window.selectCategory('settings', false, { settingsTab });
    await (window.loadLibraries || loadLibraries)();
    return;
  }

  // 영상 강좌는 일반 도서 그리드/대시보드 파이프라인을 타지 않고 전용 화면을 로드한다
  if (type === 'video') {
    if (typeof window.loadVideoLibraryView === 'function') {
      await window.loadVideoLibraryView();
    }
    return;
  }

  // 전역 뷰 상태 초기화 및 라이브러리 목록 재로드
  if (typeof window.selectCategory === 'function') {
    window.selectCategory('home');
  }
  if (typeof window.loadLibraries === 'function') {
    await window.loadLibraries();
  } else {
    await loadLibraries();
  }
}

window.canAccessAdultLibrary = canAccessAdultLibrary;
window.canAccessAudiobookLibrary = canAccessAudiobookLibrary;
window.canAccessVideoLibrary = canAccessVideoLibrary;
window.canAccessLibraryType = canAccessLibraryType;
window.applyLibraryTypeToggleVisibility = applyLibraryTypeToggleVisibility;
window.applyLibraryTypeButtonState = applyLibraryTypeButtonState;
window.switchLibraryType = switchLibraryType;
window.applyLibraryTypeCollapseState = applyLibraryTypeCollapseState;
window.toggleLibraryTypeCollapse = toggleLibraryTypeCollapse;
window.initLibraryTypeCollapse = initLibraryTypeCollapse;
