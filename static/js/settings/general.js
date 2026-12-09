// general.js - "일반 설정"/"내 설정" 탭의 폼 로드·저장 오케스트레이션 + 이벤트 위임 진입점
//
// 테마/커버저장소이관/단축키녹화/VAAPI점검·스캐너트리거처럼 서로 무관한 관심사는
// 각자의 파일(theme_settings.js, cover_storage_settings.js, shortcut_recorder.js,
// system_actions.js)로 분리돼 있다. 이 파일은 "일반 설정"/"내 설정" 두 폼 자체의
// 로드/저장 흐름과, 그 폼에서 발생하는 이벤트를 각 모듈로 위임하는 역할만 담당한다.
import { state } from '../state.js';
import * as api from '../api.js';
import { syncCoreDetailOptions, shouldSaveCoreDetailOption } from './core_detail_options.js';
import { DEFAULT_DASHBOARD_THEME, changeDashboardTheme, initThemePicker, populateCustomThemeOptions, rescanCustomThemesUi, toggleDashboardInsightsSetting } from './theme_settings.js';
import { startCoverStorageMigration } from './cover_storage_settings.js';
import { loadSection, saveSection, rememberSavedValue, restoreFocus } from './general_sections.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';
import { beginPersonalSave } from './my_settings_feedback.js';
import './shortcut_recorder.js';
import { runVaapiCheck, triggerLazyScanNow } from './system_actions.js';
import { loadHomeDashboardLayout } from '../dashboard.js';

// 메타데이터 기능 사용 여부나 상세 화면 선택이 바뀌면 화면이 쓰는 시스템 설정을 다시 읽는다.
window.addEventListener('kiwiki:metadata-settings-saved', event => {
  if (event.detail?.runtime) loadInitialSystemSettings();
});

function initGeneralDelegation() {
  // 화면 테마는 고르면 미리보기만 하고, '적용'을 누르면 savePersonalTheme으로 저장한다(theme_settings.js).
  initThemePicker({ save: savePersonalTheme });
  if (window.__generalDelegationBound) return;

  document.addEventListener('submit', (event) => {
    const form = event && event.target;
    if (!form?.matches('form[data-general-section]')) return;
    submitGeneralSettings(event);
  }, true);

  document.addEventListener('submit', (event) => {
    const form = event && event.target;
    if (!form || form.id !== 'settings-my-form') return;
    submitMySettings(event);
  }, true);

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="general-lazy-scan-now"]')
      : null;
    if (!target) return;
    event.preventDefault();
    triggerLazyScanNow();
  }, true);

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('#btn-check-vaapi')
      : null;
    if (!target) return;
    event.preventDefault();
    const form = target.closest('form[data-general-section]');
    const controls = form?.querySelector('fieldset');
    if (!isAdminUser() || !controls || controls.disabled) return;
    const focused = document.activeElement;
    controls.disabled = true;
    form.setAttribute('aria-busy', 'true');
    ++generalLoadVersion;
    runVaapiCheck().then(value => {
      const field = form.elements.namedItem('FFMPEG_VAAPI_DEVICE');
      if (field && value !== undefined) {
        field.value = value;
        field.removeAttribute('aria-invalid');
        rememberSavedValue(field, value);
      }
    }).finally(() => {
      ++generalLoadVersion;
      form.removeAttribute('aria-busy');
      controls.disabled = false;
      restoreFocus(form, focused);
    });
  }, true);

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="custom-theme-rescan"]')
      : null;
    if (!target) return;
    event.preventDefault();
    rescanCustomThemesUi();
  }, true);

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="cover-storage-migrate"]')
      : null;
    if (!target) return;
    event.preventDefault();
    startCoverStorageMigration();
  }, true);

  document.addEventListener('change', (event) => {
    const target = event && event.target;
    if (!target) return;
    if (target.id === 'my-setting-card-width') {
      void savePersonalCardWidth(target);
      return;
    }
    if (target.matches?.('[data-role="my-dashboard-insights"]')) {
      void savePersonalFields(target.form, target.name);
      return;
    }
    if (target.matches && target.matches('[data-role="my-reverse-hw-nav-keys"]')) {
      // 기기별 하드웨어 키 매핑 차이 보정용 - 계정 동기화 없이 이 기기(브라우저)에만 저장
      localStorage.setItem('viewer_reverse_hw_nav_keys', target.checked ? '1' : '0');
    }
  }, true);

  document.addEventListener('input', (event) => {
    const target = event && event.target;
    if (!target) return;
    if (target.matches && target.matches('[data-role="general-thumbnail-width"]')) {
      const valueEl = document.getElementById('setting-thumbnail-width-val');
      if (valueEl) valueEl.innerText = target.value;
    }
  }, true);

  document.addEventListener('click', event => {
    if (event.target.closest('[data-role="reload-general"]')) loadGeneralSettings();
    if (event.target.closest('[data-role="reload-personal"]')) loadMySettings();
    const importButton = event.target.closest('#my-import-previous-appearance');
    if (importButton) void importPreviousAppearance(importButton.form);
  });
  window.__generalDelegationBound = true;
}

function isAdminUser() {
  return !!(window.currentUser && window.currentUser.role === 'admin');
}

// 설정값을 CSS 변수 및 메모리 상태에 적용하는 헬퍼 함수
export function applySettingsToUI(settings) {
  syncCoreDetailOptions();
  if (settings.DASHBOARD_THEME !== undefined) changeDashboardTheme(settings.DASHBOARD_THEME);
  if (settings.SHOW_DASHBOARD_INSIGHTS !== undefined) toggleDashboardInsightsSetting(settings.SHOW_DASHBOARD_INSIGHTS !== '0');
  if (settings.PAGE_LIMIT) {
    state.LIMIT = parseInt(settings.PAGE_LIMIT, 10) || 60;
  }
  if (settings.HIDE_COMPLETED_IN_HISTORY !== undefined) {
    state.hideCompletedInHistory = (settings.HIDE_COMPLETED_IN_HISTORY === '1');
  }
  if (settings.TAG_FILTER_SEARCH_SCOPE_ALL !== undefined) {
    state.tagFilterSearchInAll = (settings.TAG_FILTER_SEARCH_SCOPE_ALL === '1');
  }
  if (settings.SHOW_TXT_NO_COVER_INFO_BANNER !== undefined) {
    state.showTxtNoCoverInfoBanner = (settings.SHOW_TXT_NO_COVER_INFO_BANNER === '1');
  }
  if (settings.SHOW_SIDEBAR_CATEGORY_ALL !== undefined) {
    state.showSidebarCategoryAll = (settings.SHOW_SIDEBAR_CATEGORY_ALL !== '0');
  }
  if (settings.HDD_AGGRESSIVE_WARMUP !== undefined) {
    state.hddAggressiveWarmup = (settings.HDD_AGGRESSIVE_WARMUP === '1');
  }
  if (settings.AUDIO_MINI_PLAYER_MODE !== undefined) {
    state.audioMiniPlayerMode = (settings.AUDIO_MINI_PLAYER_MODE === 'right_dock') ? 'right_dock' : 'mini';
  }
  if (settings.AUDIO_RIGHT_DOCK_DIM_ENABLED !== undefined) {
    state.audioRightDockDimEnabled = (settings.AUDIO_RIGHT_DOCK_DIM_ENABLED === '1');
  }
  if (settings.DETAIL_VOLUME_GRID_VIEW !== undefined) {
    state.detailVolumeGridView = (settings.DETAIL_VOLUME_GRID_VIEW === '1');
  }
  if (settings.COLLAPSE_DETAIL_GENRE_TAGS !== undefined) {
    state.collapseDetailGenreTags = (settings.COLLAPSE_DETAIL_GENRE_TAGS === '1');
  }
  if (settings.SHOW_CONTENT_RATING_BADGE !== undefined) {
    state.showContentRatingBadge = (settings.SHOW_CONTENT_RATING_BADGE === '1');
  }
  // Library cards no longer display connection status, even for saved opt-ins.
  state.showMetadataConnectionStatus = false;
  if (settings.SMART_RECOMMEND_ENABLED !== undefined) {
    state.smartRecommendEnabled = (settings.SMART_RECOMMEND_ENABLED !== '0');
  }
  if (settings.STATS_ENABLED !== undefined) {
    state.statsEnabled = (settings.STATS_ENABLED !== '0');
  }
  if (settings.SHOW_SIDEBAR_STATS !== undefined) {
    state.showSidebarStats = (settings.SHOW_SIDEBAR_STATS !== '0');
  }
  if (settings.BOOK_RECOMMEND_ENABLED !== undefined) {
    state.bookRecommendEnabled = (settings.BOOK_RECOMMEND_ENABLED !== '0');
  }
  if (settings.RATINGS_ENABLED !== undefined) {
    state.ratingsEnabled = (settings.RATINGS_ENABLED !== '0');
    // 별점을 끄면 정렬 메뉴에서 '내 별점' 정렬이 빠진다. 저장해 둔 그 정렬도 가나다순으로 되돌린다.
    if (!state.ratingsEnabled && String(state.currentSortDirection || '').startsWith('rating_')) {
      state.currentSortDirection = 'asc';
      try { localStorage.setItem('library_sort_direction', 'asc'); } catch (e) { /* 저장소를 쓸 수 없어도 화면 상태는 바꾼다 */ }
      // 서재 화면이 있으면(book_list.js는 이미 불러와 있다) 정렬 버튼 이름표도 바꾼다.
      if (typeof document !== 'undefined' && document.getElementById('btn-lib-sort')) {
        import('../book_list.js').then(list => list.updateSortButtonUI?.()).catch(() => {});
      }
    }
  }
  if (settings.HOME_DASHBOARD_PLUGIN_MODE !== undefined) {
    state.homeDashboardPluginMode = (settings.HOME_DASHBOARD_PLUGIN_MODE === '1');
  }
  ['general', 'adult', 'audiobook', 'video'].forEach((sessionKey) => {
    const settingKey = `DETAIL_VIEW_PROVIDER_${sessionKey.toUpperCase()}`;
    if (settings[settingKey] !== undefined) {
      state.detailViewProviders[sessionKey] = settings[settingKey] || 'core';
    }
  });

  if (typeof window !== 'undefined') {
    window.__audioMiniPlayerMode = state.audioMiniPlayerMode || 'mini';
    window.__audioRightDockDimEnabled = (state.audioRightDockDimEnabled === true);
    if (typeof window.applyAudioMiniPlayerMode === 'function') {
      window.applyAudioMiniPlayerMode(window.__audioMiniPlayerMode);
    }
  }
}

// Only effective, account-scoped responses may change the rendered card width.
let widthRevision = 0;

function applyCardWidth(value) {
  const width = parseInt(value, 10) || 160;
  document.documentElement.style.setProperty('--book-card-width', `${width}px`);
}

async function savePersonalCardWidth(select) {
  const value = select.value;
  const status = document.getElementById('my-card-width-status');
  // 저장하는 동안 잠그면 키보드로 고르던 초점이 body로 빠진다. 끝났을 때 그대로 빠져 있으면 선택 상자로 돌려준다.
  const hadFocus = document.activeElement === select;
  select.disabled = true;
  select.dataset.saving = '1';
  ++widthRevision;
  try {
    const result = await api.updateUserSetting('BOOK_THUMBNAIL_WIDTH', value);
    if (!result.success) throw result;
    select.dataset.saved = value;
    applyCardWidth(result.width);
    document.getElementById('my-card-width-default').textContent = result.default_width;
    delete status.dataset.state;
    status.textContent = i18n.t('settings.card_width_saved');
  } catch (failure) {
    select.value = select.dataset.saved;
    // 실패 응답 본문이나 연결 오류(ApiRequestError)에 문의 번호가 있으면 안내 아래에 한 줄로 둔다.
    status.dataset.state = 'error';
    status.replaceChildren(i18n.t('settings.card_width_failed'),
      ...[createErrorReference(errorReference(failure))].filter(Boolean));
  } finally {
    ++widthRevision;
    delete select.dataset.saving;
    select.disabled = false;
    const now = document.activeElement;
    if (hadFocus && select.isConnected && (!now || now === document.body || now === document.documentElement)) {
      select.focus({ preventScroll: true });
    }
  }
}

// 최초 로드 시 설정 일괄 호출 적용
// 관리자 전용 API(/api/media/settings)가 아니라, 모든 로그인 사용자가 접근 가능한
// 공개 UI 설정 API를 사용한다. 예전에는 관리자 전용 API를 썼는데, 일반 사용자는
// 403으로 실패해서 applySettingsToUI가 아예 호출되지 않아 관리자가 저장한 값과
// 무관하게 항상 JS 기본값으로만 동작하는 버그가 있었다.
let publicLoadVersion = 0;
let uiRevision = 0;
const appliedRevision = new Map();

function applyEffectiveSettings(settings, requestedAt, personal = false) {
  // An accepted account read or write supersedes pending public reads of those
  // same keys. Other values from the public response still apply.
  const revision = personal ? ++uiRevision : requestedAt;
  const accepted = {};
  for (const [key, value] of Object.entries(settings)) {
    if ((appliedRevision.get(key) ?? 0) > requestedAt) continue;
    appliedRevision.set(key, revision);
    accepted[key] = value;
  }
  Object.assign(state.systemSettings, accepted);
  applySettingsToUI(accepted);
}

export async function loadInitialSystemSettings() {
  const load = ++publicLoadVersion;
  const requestedAt = ++uiRevision;
  const revision = widthRevision;
  try {
    const res = await api.fetchPublicUiSettings();
    if (load !== publicLoadVersion) return;
    if (res.success && res.settings) {
      // 별점이 꺼진 줄 아는 상세 화면은 이 시각부터 1분 동안 설정을 다시 묻지 않는다(api.refreshRatingsEnabled).
      state.publicSettingsReadAt = Date.now();
      state.activeDetailViewProviders = res.active_detail_view_providers || {};
      if (revision === widthRevision) applyCardWidth(res.settings.BOOK_THUMBNAIL_WIDTH);
      applyEffectiveSettings({ DASHBOARD_THEME: DEFAULT_DASHBOARD_THEME, SHOW_DASHBOARD_INSIGHTS: '1', ...res.settings }, requestedAt);
    }
  } catch (e) {
    console.error('[Settings] 최초 시스템 설정 로딩 실패:', e);
  }

}

// Previous releases saved browser preferences without an account ID.
let personalOverrides;
const previousAppearanceKeys = {
  DASHBOARD_THEME: 'app_dashboard_theme',
  SHOW_DASHBOARD_INSIGHTS: 'show_dashboard_insights'
};

function previousAppearance() {
  if (!personalOverrides || !window.currentUser?.id) return [];
  return Object.entries(previousAppearanceKeys).flatMap(([key, storageKey]) => {
    if (key in personalOverrides) return [];
    const value = localStorage.getItem(storageKey);
    const changed = key === 'DASHBOARD_THEME' ? value && value !== 'purple' : value === '0';
    return changed ? [{ key, storageKey, value }] : [];
  });
}

function showPreviousAppearance() {
  const row = document.getElementById('my-previous-appearance');
  if (row) row.hidden = previousAppearance().length === 0;
}

async function importPreviousAppearance(form) {
  const fieldset = form.querySelector('fieldset');
  const owner = String(window.currentUser?.id || '');
  if (!owner || fieldset.disabled) return;
  const candidates = previousAppearance();
  if (!candidates.length) return;
  ++personalLoadVersion;
  form.setAttribute('aria-busy', 'true');
  fieldset.disabled = true;
  const status = document.getElementById('my-appearance-import-status');
  status.hidden = false;
  status.textContent = i18n.t('settings.advanced_saving');
  try {
    for (const { key, storageKey, value } of candidates) {
      const response = await api.updateUserSetting(key, value, { migrateFor: owner });
      if (!response?.success) throw new Error(response?.error || i18n.t('settings.general_server_error'));
      if (response.value === value && localStorage.getItem(storageKey) === value) {
        localStorage.removeItem(storageKey);
      }
    }
    status.textContent = i18n.t('settings.advanced_saved');
  } catch (error) {
    status.textContent = i18n.t('settings.general_save_fail', { error: error.message });
  } finally {
    form.removeAttribute('aria-busy');
    fieldset.disabled = false;
    await loadMySettings();
  }
}

// Keep in-flight responses from an earlier load from replacing a later save.
let generalLoadVersion = 0;

export async function loadGeneralSettings() {
  initGeneralDelegation();
  const panel = document.getElementById('settings-general-form');
  if (!panel || !isAdminUser()) return;
  const version = ++generalLoadVersion;
  const error = document.getElementById('general-settings-load-error');
  try {
    const data = await api.fetchSystemSettings();
    if (version !== generalLoadVersion) return;
    if (!data?.success || !data.settings) throw Object.assign(new Error(data?.error), { data });
    const settings = {
      ...data.settings,
      COMIC_LOADING_DELAY: localStorage.getItem('comic_loading_delay') ?? '700'
    };
    panel.querySelectorAll('[data-general-section]').forEach(form => loadSection(form, settings));
    const width = document.getElementById('setting-thumbnail-width');
    const widthLabel = document.getElementById('setting-thumbnail-width-val');
    if (width && widthLabel) widthLabel.textContent = width.value;
    showGeneralLoadError(error, null);
  } catch (err) {
    if (version === generalLoadVersion) showGeneralLoadError(error, err);
    console.error('[Settings] Could not load general settings', err);
  }
}

// 불러오기 실패 상자: 문의 번호가 있으면 한 줄 덧붙인다. 다시 시도가 성공해 상자가 사라질 때
// 초점이 그 안(다시 시도 버튼)에 있었다면 첫 구역 제목으로 옮겨 <body>로 떨어지지 않게 한다.
function showGeneralLoadError(box, failure) {
  const hadFocus = box.contains(document.activeElement);
  box.querySelector('.app-state__ref')?.remove();
  const line = failure ? createErrorReference(errorReference(failure)) : null;
  if (line) box.querySelector('[role="status"]')?.after(line);
  box.hidden = !failure;
  if (hadFocus && !failure) document.querySelector('#settings-general-form summary')?.focus();
}

// 저장 실패 줄: "저장 실패 · 항목 · 사유" 아래에 문의 번호(서버가 준 경우)를 한 번씩 붙인다.
function showSaveFailures(status, failed) {
  const references = [];
  const error = failed.map(({ field, error, cause }) => {
    const reference = errorReference(cause);
    if (reference && !references.includes(reference)) references.push(reference);
    return [field.labels?.[0]?.textContent.trim() || field.name, stripErrorReference(error, reference)].filter(Boolean).join(' · ');
  }).join('\n');
  status.replaceChildren(i18n.t('settings.advanced_save_error', { error }),
    ...references.map(reference => createErrorReference(reference)).filter(Boolean));
}

async function persistGeneralField(name, value) {
  if (name === 'COMIC_LOADING_DELAY') {
    localStorage.setItem('comic_loading_delay', value);
    return;
  }
  const response = await api.updateSystemSetting(name, value);
  if (!response?.success) {
    throw Object.assign(new Error(response?.error || i18n.t('settings.general_server_error')), { data: response });
  }
}

export async function submitGeneralSettings(event) {
  event?.preventDefault();
  if (!isAdminUser()) return;
  const form = event?.target?.closest('form[data-general-section]')
    || document.activeElement?.closest('form[data-general-section]');
  if (!form || form.querySelector('fieldset').disabled) return;
  const status = form.querySelector('[role="status"]');
  if (!status) return;
  ++generalLoadVersion;
  status.textContent = i18n.t('settings.advanced_saving');
  const result = await saveSection(form, persistGeneralField);
  if (!result) {
    status.textContent = '';
    return;
  }
  ++generalLoadVersion;
  const { saved, failed } = result;
  if (failed.length) {
    showSaveFailures(status, failed);
  } else {
    status.textContent = i18n.t(saved.length ? 'settings.advanced_saved' : 'settings.advanced_no_changes');
  }
  if (saved.some(name => ['BOOK_THUMBNAIL_WIDTH', 'PAGE_LIMIT', 'HDD_AGGRESSIVE_WARMUP', 'RECENT_BOOKS_LIMIT', 'STATS_ENABLED'].includes(name))) {
    await loadInitialSystemSettings();
    window.loadLibraries?.();
  } else if (saved.includes('RATINGS_ENABLED')) {
    await loadInitialSystemSettings();
  }
}

let personalLoadVersion = 0;

// The viewer module adds custom fonts to this list only after a book has been opened, so Settings
// lists them itself. (A saved font that is not listed is still shown by loadSection.)
function addViewerFontOptions(select, customFonts) {
  if (!select || !customFonts?.success || !Array.isArray(customFonts.fonts)) return;
  const names = customFonts.fonts.map(font => String(font?.name || '').trim()).filter(Boolean);
  // Same order and label (the file name) as viewer.js loadCustomFontsList.
  names.sort((a, b) => b.localeCompare(a, undefined, { sensitivity: 'base' }));
  names.forEach(name => {
    if (!Array.from(select.options).some(option => option.value === name)) select.add(new Option(name, name));
  });
}

export async function loadMySettings() {
  initGeneralDelegation();
  const form = document.getElementById('settings-my-form');
  if (!form) return;
  const load = ++personalLoadVersion;
  const revision = widthRevision;
  const error = document.getElementById('my-settings-load-error');
  try {
    await loadInitialSystemSettings();
    await populateCustomThemeOptions();
    const requestedAt = ++uiRevision;
    const [res, customFonts] = await Promise.all([
      api.fetchUserSettings({ fresh: true }),
      api.fetchCustomFonts().catch(() => null),
    ]);
    if (load !== personalLoadVersion) return;
    if (!res?.success || !res.settings) throw new Error(res?.error);
    const s = { ...res.settings };
    s.DASHBOARD_THEME ??= DEFAULT_DASHBOARD_THEME;
    s.SHOW_DASHBOARD_INSIGHTS ??= '1';
    s.AUDIO_MINI_PLAYER_MODE = s.AUDIO_MINI_PLAYER_MODE === 'right_dock' ? 'right_dock' : 'mini';
    if (s.VIEWER_FONT_FAMILY === 'sans-serif') s.VIEWER_FONT_FAMILY = 'pretendard';
    if (s.VIEWER_FONT_FAMILY === 'serif') s.VIEWER_FONT_FAMILY = 'batang';
    addViewerFontOptions(form.querySelector('#my-setting-viewer-font-family'), customFonts);
    applyEffectiveSettings(s, requestedAt, true);
    loadSection(form, s);
    personalOverrides = res.overrides;
    showPreviousAppearance();
    if (error) error.hidden = true;

    const width = document.getElementById('my-setting-card-width');
    if (width && revision === widthRevision && !width.dataset.saving) {
      width.value = res.overrides?.BOOK_THUMBNAIL_WIDTH ?? 'inherit';
      width.dataset.saved = width.value;
      width.disabled = false;
      document.getElementById('my-card-width-default').textContent = res.defaults?.BOOK_THUMBNAIL_WIDTH || '160';
      applyCardWidth(s.BOOK_THUMBNAIL_WIDTH);
    }
    const reverse = document.getElementById('my-setting-reverse-hw-nav-keys');
    if (reverse) reverse.checked = localStorage.getItem('viewer_reverse_hw_nav_keys') === '1';
  } catch (err) {
    if (load === personalLoadVersion) {
      if (error) error.hidden = false;
      personalOverrides = undefined;
      showPreviousAppearance();
    }
    console.error('[Settings] Could not load personal settings', err);
  }
}

async function savePersonalFields(form, onlyKey) {
  const written = {};
  const feedback = beginPersonalSave(form, onlyKey);
  ++personalLoadVersion;
  const result = await saveSection(form, async (key, value) => {
    let response;
    try {
      response = await api.updateUserSetting(key, value);
    } catch {
      throw feedback.failure(key, null);
    }
    if (!response?.success) throw feedback.failure(key, response);
    written[key] = value;
  }, field => (!onlyKey || field.name === onlyKey) && shouldSaveCoreDetailOption(field.name));
  if (!result) {
    feedback.cancel();
    return;
  }
  ++personalLoadVersion;
  if (result.saved.length) {
    if ('VIEWER_FONT_SIZE' in written || 'VIEWER_FONT_FAMILY' in written) {
      if ('VIEWER_FONT_SIZE' in written) {
        state.systemSettings.VIEWER_FONT_SIZE = written.VIEWER_FONT_SIZE;
        localStorage.setItem('viewer_font_size', (Number(written.VIEWER_FONT_SIZE) / 16).toFixed(2));
      }
      if ('VIEWER_FONT_FAMILY' in written) {
        state.systemSettings.VIEWER_FONT_FAMILY = written.VIEWER_FONT_FAMILY;
        localStorage.setItem('viewer_font_family', written.VIEWER_FONT_FAMILY);
      }
      window.syncViewerSettingsUI?.();
      document.dispatchEvent(new CustomEvent('viewer-preferences-updated'));
    }
    if (personalOverrides) Object.assign(personalOverrides, written);
    showPreviousAppearance();
    applyEffectiveSettings(written, ++uiRevision, true);
    if (!onlyKey) {
      window.loadLibraries?.();
      if (state.currentLibraryId === 'home') {
        loadHomeDashboardLayout(state.currentLibraryType || 'general').catch(console.error);
      }
      if (written.SMART_RECOMMEND_ENABLED === '0' && state.currentLibraryId === 'smart_rec') {
        window.selectCategory?.('home');
      }
    }
  }
  feedback.finish(result);
}

// 미리 본 화면 테마를 내 계정에 저장한다. 실패하면 던진다(문의 번호는 응답 본문이나 연결 오류에 있다).
// 성공하면 다른 저장처럼 이 값이 늦게 도착한 설정 응답보다 앞서게 반영한다 → changeDashboardTheme이 미리보기를 끝낸다.
export async function savePersonalTheme(value) {
  const response = await api.updateUserSetting('DASHBOARD_THEME', value);
  if (!response?.success) {
    throw Object.assign(new Error(response?.error || i18n.t('settings.general_server_error')), { data: response });
  }
  if (personalOverrides) personalOverrides.DASHBOARD_THEME = value;
  showPreviousAppearance();
  applyEffectiveSettings({ DASHBOARD_THEME: value }, ++uiRevision, true);
}

export async function submitMySettings(event) {
  event?.preventDefault();
  const form = document.getElementById('settings-my-form');
  if (form) await savePersonalFields(form);
}
