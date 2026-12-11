// plugins.js - 따로 설치한(외부) 플러그인 설정 제어 모듈
//
// 앱에 포함된 메타데이터 수집·표지·작품 정보·유지보수 설정은 이 화면이 아니라
// settings/metadata_settings.js(라이브러리 메뉴)에서 일반 설정 화면으로 다룬다.
// 이 모듈은 '플러그인 설정' 탭을 열 때만 불러온다(settings_tab.js의 lazyModule).
import { state } from '../state.js';
import * as api from '../api.js';
import { withPluginGlobals } from '../utils/script_loader.js';
import { loadInitialSystemSettings } from './general.js';
import { fetchMetadataSettings, patchMetadataSettings } from './metadata_settings_api.js';
import { restoreFocus } from './general_sections.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

function tr(key, fallback, values = {}) {
  return window.i18n?.t ? window.i18n.t(key, values, fallback) : fallback;
}

// 배경에 맞춰 대비를 지키는 상태 색. 테마의 본문 글자색과 섞어 밝은 테마에서도 읽히게 한다.
const STATUS_COLORS = {
  progress: 'color-mix(in srgb, #38bdf8 50%, var(--app-text-primary))',
  ok: 'color-mix(in srgb, #22c55e 55%, var(--app-text-primary))',
  warn: 'color-mix(in srgb, #f59e0b 50%, var(--app-text-primary))',
  error: 'color-mix(in srgb, #ef4444 65%, var(--app-text-primary))',
};

// 관리 목록에는 따로 설치한 플러그인만 둔다. 서버가 이미 걸러 주지만 한 번 더 확인한다.
function externalPlugins(plugins) {
  return (Array.isArray(plugins) ? plugins : []).filter(plugin => plugin && plugin.builtin !== true);
}

const PLUGIN_SETTINGS_ORDER_STORAGE_KEY = 'kiwiki:pluginSettingsOrder';
const PLUGIN_SETTINGS_ORDER_SETTING_KEY = 'PLUGIN_SETTINGS_ORDER';

function parsePluginOrder(rawValue) {
  if (Array.isArray(rawValue)) return rawValue.map(String);
  if (typeof rawValue !== 'string' || !rawValue.trim()) return [];
  try {
    const parsed = JSON.parse(rawValue);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch (e) {
    return [];
  }
}

function getLocalPluginSettingsOrder() {
  let savedOrder = [];
  try {
    savedOrder = parsePluginOrder(localStorage.getItem(PLUGIN_SETTINGS_ORDER_STORAGE_KEY) || '[]');
  } catch (e) {}
  return savedOrder;
}

async function loadSyncedPluginSettingsOrder() {
  const localOrder = getLocalPluginSettingsOrder();
  try {
    const response = typeof window.syncPluginDeskPreferences === 'function'
      ? await window.syncPluginDeskPreferences(true)
      : await api.fetchUserSettings();
    const overrides = response?.overrides || {};
    if (Object.prototype.hasOwnProperty.call(overrides, PLUGIN_SETTINGS_ORDER_SETTING_KEY)) {
      const serverOrder = parsePluginOrder(overrides[PLUGIN_SETTINGS_ORDER_SETTING_KEY]);
      localStorage.setItem(PLUGIN_SETTINGS_ORDER_STORAGE_KEY, JSON.stringify(serverOrder));
      return serverOrder;
    }
    // 기존 브라우저에만 저장돼 있던 순서는 서버 설정이 없는 최초 한 번에 이관한다.
    if (localOrder.length > 0) {
      api.updateUserSetting(PLUGIN_SETTINGS_ORDER_SETTING_KEY, JSON.stringify(localOrder)).catch((error) => {
        console.error('[Plugins-Settings] 기존 플러그인 순서 서버 이관 실패:', error);
      });
    }
  } catch (error) {
    console.warn('[Plugins-Settings] 서버 플러그인 순서 조회 실패, 로컬 값을 사용합니다.', error);
  }
  return localOrder;
}

function sortPluginsBySavedOrder(plugins, savedOrder) {
  if (savedOrder.length === 0) return [...plugins];
  const rank = new Map(savedOrder.map((pluginId, index) => [pluginId, index]));
  return [...plugins].sort((left, right) => {
    const leftRank = rank.has(String(left.id)) ? rank.get(String(left.id)) : Number.MAX_SAFE_INTEGER;
    const rightRank = rank.has(String(right.id)) ? rank.get(String(right.id)) : Number.MAX_SAFE_INTEGER;
    return leftRank - rightRank;
  });
}

function initPluginSettingsCardSorting(container) {
  if (!container) return;

  const locked = document.querySelector('[data-role="plugin-desk-lock-toggle"]')?.dataset.locked !== '0';
  container.classList.toggle('plugin-settings-cards-unlocked', !locked);
  if (container.__pluginSettingsSortable) {
    container.__pluginSettingsSortable.option('disabled', locked);
    return;
  }
  if (typeof Sortable === 'undefined') return;

  const scrollContainer = container.closest('.library-main-content') || true;
  container.__pluginSettingsSortable = Sortable.create(container, {
    animation: 180,
    draggable: '.plugin-settings-card',
    handle: '.plugin-settings-card-drag-handle',
    ghostClass: 'plugin-settings-card-sortable-ghost',
    disabled: locked,
    // 설정 화면은 window가 아니라 .library-main-content가 스크롤됩니다. 자동 탐지에만
    // 맡기면 포인터가 현재 보이는 카드 영역을 벗어나는 순간 스크롤 대상이 끊길 수 있으므로
    // 실제 스크롤 컨테이너를 명시하고, 마우스와 터치 모두 폴리필 자동 스크롤을 사용합니다.
    scroll: scrollContainer,
    scrollSensitivity: 110,
    scrollSpeed: 18,
    bubbleScroll: true,
    forceAutoScrollFallback: true,
    onEnd: () => {
      const order = Array.from(container.querySelectorAll(':scope > .plugin-settings-card'))
        .map(card => card.dataset.pluginSettingsCardId)
        .filter(Boolean);
      try {
        localStorage.setItem(PLUGIN_SETTINGS_ORDER_STORAGE_KEY, JSON.stringify(order));
      } catch (e) {}
      api.updateUserSetting(PLUGIN_SETTINGS_ORDER_SETTING_KEY, JSON.stringify(order))
        .then((result) => {
          if (!result?.success) throw new Error(result?.error || 'plugin order was not saved');
          if (typeof window.syncPluginDeskPreferences === 'function') {
            window.syncPluginDeskPreferences(true);
          }
        })
        .catch((error) => {
          console.error('[Plugins-Settings] 플러그인 순서 서버 저장 실패:', error);
          if (typeof window.showToast === 'function') {
            window.showToast(tr('settings.plugin_order_failed', '플러그인 순서를 서버에 저장하지 못했습니다.'), 'error');
          }
        });
    },
  });
}

function setPluginControlsAvailable(container, available) {
  const actions = container.closest('#plugin-settings-management-section')
    ?.querySelector('.plugin-settings-header-actions');
  const providerSettings = document.getElementById('settings-detail-view-provider-section');
  for (const element of [actions, providerSettings]) {
    if (element) element.style.display = available ? '' : 'none';
  }
}

function renderReadOnlyPluginRegistry(container, plugins) {
  const message = document.createElement('p');
  message.setAttribute('role', 'status');
  message.dataset.i18n = 'settings.plugins_read_only';
  message.textContent = tr('settings.plugins_read_only',
    '현재 PostgreSQL 모드에서는 외부 플러그인 설정, 실행 및 설치를 사용할 수 없습니다. 저장된 등록 기록만 표시합니다.');
  const entries = externalPlugins(plugins);
  if (entries.length === 0) {
    container.replaceChildren(message);
    return;
  }
  const records = document.createElement('ul');
  for (const entry of entries) {
    const item = document.createElement('li');
    item.textContent = entry.name && entry.name !== entry.id ? entry.name + ' (' + entry.id + ')' : entry.id;
    records.append(item);
  }
  container.replaceChildren(message, records);
}

// 플러그인 목록 조회 및 동적 UI 생성
export async function loadPluginsSettings() {
  console.log('[Plugins-Settings] loadPluginsSettings() 함수 진입');
  const container = document.getElementById('settings-plugins-container');
  console.log('[Plugins-Settings] container 엘리먼트 검색 결과:', container);
  if (!container) {
    console.warn('[Plugins-Settings] 경고: #settings-plugins-container 엘리먼트를 찾을 수 없습니다.');
    return;
  }

  container.innerHTML = `<div role="status" style="text-align: center; padding: 2rem; color: var(--app-accent);"><i class="fa-solid fa-circle-notch fa-spin fa-2x" aria-hidden="true"></i><br><br><span data-i18n="common.loading">${escapeHtmlText(tr('common.loading', '불러오는 중...'))}</span></div>`;

  try {
    console.log('[Plugins-Settings] api.fetchMetadataPluginsForManagement() API 호출 시작');
    const data = await api.fetchMetadataPluginsForManagement();
    console.log('[Plugins-Settings] API 응답 데이터 수신 완료:', data);
    if (data.success && data.read_only === true) {
      setPluginControlsAvailable(container, false);
      renderReadOnlyPluginRegistry(container, data.plugins);
      return;
    }
    setPluginControlsAvailable(container, true);
    const savedOrder = await loadSyncedPluginSettingsOrder();
    const plugins = data.success ? externalPlugins(data.plugins) : [];
    if (plugins.length > 0) {
      container.innerHTML = '';
      const orderedPlugins = sortPluginsBySavedOrder(plugins, savedOrder);
      orderedPlugins.forEach(p => {
        const schema = p.config_schema || [];
        const config = p.config || {};
        const hasCustomSettingsUi = !!(p.settings_ui && p.settings_ui.html);
        const updateManifest = p.update_manifest || null;
        const showSampleUpdateButton = !!(
          updateManifest &&
          updateManifest.enabled &&
          updateManifest.show_sample_update_button
        );

        const hasConfigurableBody = hasCustomSettingsUi || schema.length > 0 || showSampleUpdateButton;

        const card = document.createElement('div');
        card.className = 'plugin-settings-card';
        card.dataset.pluginSettingsCardId = String(p.id);
        card.dataset.pluginName = String(p.name || p.id);
        const idAttr = escapeHtmlAttr(p.id);

        // 접힌 상태에서는 플러그인 이름과 활성화 토글만 보이고, 헤더를 눌렀을 때 설정 본문을 펼칩니다.
        // 이름은 버튼이라 키보드로도 펼칠 수 있고, 스위치는 이 이름을 접근 가능한 이름으로 쓴다.
        // 변수가 들어가는 문구(ID, 순서 이동, 샘플 업데이트)는 applyPluginCardLabels가 채운다.
        card.innerHTML = `
              <div class="plugin-settings-card-header" data-role="plugin-card-toggle" data-plugin-id="${p.id}">
                  <div class="plugin-settings-card-title-wrap">
                      <i class="fa-solid fa-chevron-right plugin-settings-card-chevron" data-plugin-chevron="${p.id}" aria-hidden="true"></i>
                      <div class="plugin-settings-card-title-content">
                          <h4 class="plugin-settings-card-title">
                              <button type="button" class="plugin-settings-card-expand" aria-expanded="false" aria-controls="plugin-body-${idAttr}" style="display: inline-flex; align-items: center; min-height: 24px; margin: 0; padding: 0; border: 0; background: none; color: inherit; font: inherit; text-align: start; cursor: pointer;">
                                  <span id="plugin-name-${idAttr}">${escapeHtmlText(p.name)}</span>
                              </button>
                              ${hasConfigurableBody ? `<span class="plugin-settings-card-badge" style="color: color-mix(in srgb, #a855f7 50%, var(--app-text-primary));" data-i18n="settings.plugin_has_settings">${escapeHtmlText(tr('settings.plugin_has_settings', '설정 있음'))}</span>` : ''}
                          </h4>
                          <span class="plugin-settings-card-id" data-plugin-label="id"></span>
                      </div>
                  </div>
                  <div class="plugin-toggle-zone" data-role="plugin-toggle-zone">
                      <button type="button" class="plugin-settings-card-drag-handle" data-plugin-label="drag">
                          <i class="fa-solid fa-grip-vertical" aria-hidden="true"></i>
                      </button>
                      <span id="plugin-status-text-${idAttr}" class="plugin-toggle-status ${p.enabled ? 'is-enabled' : 'is-disabled'}" style="color: ${p.enabled ? STATUS_COLORS.ok : 'var(--app-text-muted)'};" data-i18n="${p.enabled ? 'settings.plugin_enabled' : 'settings.plugin_disabled'}">${escapeHtmlText(p.enabled ? tr('settings.plugin_enabled', '사용 중') : tr('settings.plugin_disabled', '사용 안 함'))}</span>
                      <label class="plugin-toggle-switch">
                          <input type="checkbox" class="plugin-toggle-checkbox" data-plugin-id="${p.id}" aria-labelledby="plugin-name-${idAttr}" aria-describedby="plugin-status-text-${idAttr}" ${p.enabled ? 'checked' : ''}>
                          <span class="toggle-slider"></span>
                      </label>
                  </div>
              </div>

              <div class="plugin-settings-card-body" id="plugin-body-${idAttr}" data-plugin-body="${p.id}">
                  <form class="plugin-config-form" data-plugin-id="${p.id}">
                      ${hasCustomSettingsUi ? `
                      <div class="plugin-settings-ui-root" data-plugin-settings-root="${p.id}" data-plugin-config='${escapeHtmlAttr(JSON.stringify(config))}'>
                        ${p.settings_ui.html}
                      </div>
                      ` : (schema.length > 0 ? schema.map(f => {
                        const curVal = config[f.key];
                        return renderSchemaField(f, curVal);
                      }).join('') : `<p class="plugin-settings-empty" data-i18n="settings.plugin_no_config">${escapeHtmlText(tr('settings.plugin_no_config', '이 플러그인은 따로 설정할 값이 없습니다.'))}</p>`)}

                      ${(hasCustomSettingsUi || schema.length > 0) ? `
                      <div class="plugin-config-actions">
                          <button type="submit" class="btn-submit plugin-config-save">
                              <i class="fa-regular fa-floppy-disk" aria-hidden="true"></i> <span data-i18n="settings.plugin_save">${escapeHtmlText(tr('settings.plugin_save', '설정 저장'))}</span>
                          </button>
                      </div>
                      ` : ''}

                      ${showSampleUpdateButton ? `
                      <div class="plugin-sample-update-panel">
                        <button type="button" class="plugin-sample-update-btn" data-plugin-id="${p.id}" style="color: var(--app-text-primary);">
                          <i class="fa-solid fa-cloud-arrow-down" aria-hidden="true"></i> <span data-plugin-label="sample-update"></span>
                        </button>
                        <div id="plugin-sample-update-status-${idAttr}" class="plugin-sample-update-status" role="status"></div>
                      </div>
                      ` : ''}
                  </form>
              </div>
        `;
        container.appendChild(card);
        applyPluginCardLabels(card);
      });

      injectPluginSettingsStyles(plugins);
      applyConfigValues(container, plugins);
      await initPluginSettingsScripts(container, plugins);

      // 이벤트 바인딩
      bindPluginEvents();
      initPluginSettingsCardSorting(container);
      loadDetailViewProviderSettings(plugins);
    } else {
      const empty = document.createElement('div');
      empty.className = 'plugin-settings-empty-state';
      empty.style.cssText = 'text-align: center; padding: 2rem; color: var(--app-text-muted);';
      empty.dataset.i18n = 'settings.plugins_empty';
      empty.textContent = tr('settings.plugins_empty', '따로 설치한 플러그인이 없습니다.');
      container.replaceChildren(empty);
      loadDetailViewProviderSettings([]);
    }
  } catch (err) {
    console.error('플러그인 목록 조회 에러:', err);
    container.innerHTML = `<div role="alert" style="text-align: center; padding: 2rem; color: ${STATUS_COLORS.error};" data-i18n="settings.plugins_server_error">${escapeHtmlText(tr('settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.'))}</div>`;
  }

  initSamplePluginsModal();
}

// category_tab/detail_sidebar_widget과 동일한 세션 노출 규칙(utils/plugin_session_helper.py의
// resolve_plugin_sessions 서버측 로직을 그대로 반영): 생략 시 general만, 'all'이면 4개 세션 전체,
// 배열이면 그 세션들만.
const DETAIL_VIEW_SESSIONS = ['general', 'adult', 'audiobook', 'video'];
function resolvePluginSessionsClient(manifest) {
  const sessions = manifest && manifest.sessions;
  if (sessions === 'all') return DETAIL_VIEW_SESSIONS;
  if (Array.isArray(sessions) && sessions.length > 0) {
    return sessions.filter((s) => DETAIL_VIEW_SESSIONS.includes(s));
  }
  return ['general'];
}

const DETAIL_VIEW_SESSION_LABELS = {
  general: ['header.general_books', '일반 도서'],
  adult: ['header.adult_books', '성인 도서'],
  audiobook: ['header.audiobooks', '오디오북'],
  video: ['header.videos', '영상 강좌'],
};
const EXTENSION_RENDERER_PREFIX = 'extension:';
let detailViewRequest = 0;

function detailViewNote(container, key, fallback) {
  const note = document.createElement('p');
  note.className = 'detail-view-provider-note';
  note.style.cssText = 'font-size: 0.82rem; color: var(--app-text-muted); margin: 0;';
  note.dataset.i18n = key;
  note.textContent = tr(key, fallback);
  container.replaceChildren(note);
}

// 외부 플러그인이 제공하는 상세 화면만 보관함별로 고른다.
// 앱의 통합 상세/기본 상세는 '라이브러리 › 작품 정보'에서 정하므로, 여기서는
// "앱 상세 화면 사용"이라는 한 항목으로만 나타내고 그 선택(통합/기본)은 그대로 둔다.
export async function loadDetailViewProviderSettings(plugins) {
  const container = document.getElementById('settings-detail-view-provider-rows');
  if (!container) return;
  const request = ++detailViewRequest;

  const detailViewPlugins = externalPlugins(plugins)
    .filter((p) => p.enabled && p.detail_view && typeof p.detail_view === 'object');
  const eligibleBySession = Object.fromEntries(DETAIL_VIEW_SESSIONS.map((sessionKey) => [
    sessionKey,
    detailViewPlugins.filter((p) => resolvePluginSessionsClient(p.detail_view).includes(sessionKey)),
  ]));
  const sessions = DETAIL_VIEW_SESSIONS.filter((sessionKey) => eligibleBySession[sessionKey].length > 0);
  if (sessions.length === 0) {
    detailViewNote(container, 'settings.plugins_renderer_none',
      '상세 화면을 제공하는 외부 플러그인이 없습니다. 앱 상세 화면은 ‘라이브러리 › 작품 정보’에서 고릅니다.');
    return;
  }

  let current;
  try {
    current = await fetchMetadataSettings('general');
  } catch (err) {
    if (request !== detailViewRequest) return;
    console.error('[Plugins-Settings] 상세 화면 현재 설정 조회 실패:', err);
    detailViewNote(container, 'settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.');
    return;
  }
  // 조회하는 사이 목록을 다시 그렸으면 늦게 온 응답은 버린다.
  if (request !== detailViewRequest) return;
  const renderers = current.detail_renderers && typeof current.detail_renderers === 'object'
    ? current.detail_renderers
    : {};
  const appDefault = current.enabled === false ? 'classic' : 'integrated';

  container.replaceChildren(...sessions.map((sessionKey) => {
    const eligible = eligibleBySession[sessionKey];
    const saved = String(renderers[sessionKey] || '');
    const savedExternal = saved.startsWith(EXTENSION_RENDERER_PREFIX)
      ? saved.slice(EXTENSION_RENDERER_PREFIX.length)
      : '';
    // 저장된 외부 플러그인이 꺼졌거나 삭제됐으면 앱 상세 화면으로 표시한다.
    const selected = eligible.some((p) => String(p.id) === savedExternal) ? savedExternal : '';
    const [labelKey, labelFallback] = DETAIL_VIEW_SESSION_LABELS[sessionKey];

    const row = document.createElement('div');
    row.className = 'library-form-group-row detail-view-provider-row';
    row.style.cssText = 'display: flex; align-items: center; gap: 0.8rem; flex-wrap: wrap;';

    const selectId = `detail-view-provider-${sessionKey}`;
    const label = document.createElement('label');
    label.htmlFor = selectId;
    label.style.cssText = 'font-weight: 700; color: var(--app-text-primary); font-size: 0.88rem; min-width: 90px;';
    label.dataset.i18n = labelKey;
    label.textContent = tr(labelKey, labelFallback);

    const select = document.createElement('select');
    select.id = selectId;
    select.className = 'detail-view-provider-select';
    select.dataset.session = sessionKey;
    select.dataset.settingKey = `DETAIL_VIEW_PROVIDER_${sessionKey.toUpperCase()}`;
    // 외부 플러그인을 골랐다가 되돌릴 때 쓸 앱 상세 화면(통합/기본).
    select.dataset.appRenderer = saved === 'integrated' || saved === 'classic' ? saved : appDefault;
    select.dataset.savedValue = selected;
    select.style.cssText = 'flex: 1; min-width: 0; max-width: 360px; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); color: var(--app-text-primary); padding: 0.5rem 0.7rem; border-radius: 6px;';

    const appOption = document.createElement('option');
    appOption.value = '';
    appOption.dataset.i18n = 'settings.plugins_renderer_app';
    appOption.textContent = tr('settings.plugins_renderer_app', '앱 상세 화면 사용 (라이브러리 › 작품 정보에서 선택)');
    select.append(appOption, ...eligible.map((p) => {
      const option = document.createElement('option');
      option.value = String(p.id);
      option.textContent = String(p.detail_view.title || p.name || p.id);
      return option;
    }));
    select.value = selected;
    select.addEventListener('change', () => saveDetailViewProvider(select));

    row.append(label, select);
    return row;
  }));
}

async function saveDetailViewProvider(select) {
  const sessionKey = select.dataset.session;
  const value = select.value;
  select.disabled = true;
  try {
    if (value) {
      // 외부 플러그인 선택은 기존 플러그인 설정 경로로 저장한다.
      const res = await api.updateSystemSetting(select.dataset.settingKey, value);
      if (!res.success) throw new Error(res.error || '');
      // 저장 직후 새로고침 없이 바로 반영되도록 메모리 상태도 즉시 갱신
      // (안 그러면 openBookDetail()이 여전히 페이지 로드 시점의 구값을 참조해
      // "선택은 했는데 화면이 안 바뀐다"는 혼란을 준다).
      state.detailViewProviders[sessionKey] = value;
    } else {
      // 앱 상세 화면으로 되돌릴 때는 앱 설정 API에 통합/기본 선택만 보낸다.
      await patchMetadataSettings('general', { detail_renderers: { [sessionKey]: select.dataset.appRenderer } });
    }
    select.dataset.savedValue = value;
    await loadInitialSystemSettings();
    if (typeof window.showToast === 'function') {
      window.showToast(tr('settings.plugins_renderer_saved', '상세 화면 설정을 저장했습니다.'), 'success');
    }
  } catch (err) {
    console.error('[Plugins-Settings] 상세 화면 설정 저장 에러:', err);
    // 저장하지 못했으면 화면도 저장된 값으로 되돌린다.
    select.value = select.dataset.savedValue || '';
    const reason = err?.message || tr('settings.plugins_server_error', '서버와 통신 중 오류가 발생했습니다.');
    const message = tr('settings.plugins_renderer_failed', '상세 화면 설정을 저장하지 못했습니다 · {error}', { error: reason });
    if (typeof window.showToast === 'function') window.showToast(message, 'error');
    else alert(message);
  } finally {
    select.disabled = false;
    if (select.isConnected) select.focus({ preventScroll: true });
  }
}

function escapeHtmlAttr(value) {
  return String(value || '')
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function escapeHtmlText(value) {
  return String(value || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function renderSchemaField(f, curVal) {
  const label = f.label || f.key;
  const required = !!f.required;
  const descHtml = f.description ? `<p style="font-size: 0.76rem; color: var(--app-text-muted); margin: 0.4rem 0 0 0;">${f.description}</p>` : '';
  const key = f.key || '';
  const type = (f.type || 'text').toLowerCase();

  if (type === 'checkbox') {
    const checked = curVal === true || curVal === '1' || curVal === 1 || curVal === 'true';
    return `
      <div class="library-form-group" style="margin: 0;">
        <label style="font-weight: 700; color: var(--app-text-primary); font-size: 0.88rem; margin-bottom: 0.4rem; display: block;">
          ${label} ${required ? '<span style="color:#f43f5e;">*</span>' : ''}
        </label>
        <label style="display:flex; align-items:center; gap:0.5rem; color: var(--app-text-muted);">
          <input type="checkbox" name="${key}" ${checked ? 'checked' : ''}>
          <span data-i18n="settings.plugin_field_enable">${escapeHtmlText(tr('settings.plugin_field_enable', '사용'))}</span>
        </label>
        ${descHtml}
      </div>
    `;
  }

  if (type === 'select') {
    const options = Array.isArray(f.options) ? f.options : [];
    const cur = curVal ?? f.default ?? '';
    return `
      <div class="library-form-group" style="margin: 0;">
        <label style="font-weight: 700; color: var(--app-text-primary); font-size: 0.88rem; margin-bottom: 0.4rem; display: block;">
          ${label} ${required ? '<span style="color:#f43f5e;">*</span>' : ''}
        </label>
        <select name="${key}" ${required ? 'required' : ''} style="width: 100%; max-width: 480px; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); color: var(--app-text-primary); padding: 0.6rem 0.8rem; border-radius: 6px; outline: none; transition: border-color 0.2s;">
          ${options.map(opt => {
            const val = typeof opt === 'object' ? opt.value : opt;
            const text = typeof opt === 'object' ? (opt.label || opt.value) : opt;
            const selected = String(cur) === String(val) ? 'selected' : '';
            return `<option value="${escapeHtmlAttr(val)}" ${selected}>${escapeHtmlText(text)}</option>`;
          }).join('')}
        </select>
        ${descHtml}
      </div>
    `;
  }

  const inputType = (type === 'number' || type === 'password' || type === 'text') ? type : 'text';
  const value = curVal ?? f.default ?? '';
  return `
    <div class="library-form-group" style="margin: 0;">
      <label style="font-weight: 700; color: var(--app-text-primary); font-size: 0.88rem; margin-bottom: 0.4rem; display: block;">
        ${label} ${required ? '<span style="color:#f43f5e;">*</span>' : ''}
      </label>
      <input type="${inputType}" name="${key}" value="${escapeHtmlAttr(value)}" ${required ? 'required' : ''} style="width: 100%; max-width: 480px; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); color: var(--app-text-primary); padding: 0.6rem 0.8rem; border-radius: 6px; outline: none; transition: border-color 0.2s;">
      ${descHtml}
    </div>
  `;
}

function injectPluginSettingsStyles(plugins) {
  plugins.forEach((p) => {
    if (!p.settings_ui || !p.settings_ui.css) return;
    const styleId = `plugin-settings-style-${p.id}`;
    const existing = document.getElementById(styleId);
    if (existing) {
      existing.textContent = p.settings_ui.css;
      return;
    }
    const style = document.createElement('style');
    style.id = styleId;
    style.textContent = p.settings_ui.css;
    document.head.appendChild(style);
  });
}

function applyConfigValues(container, plugins) {
  plugins.forEach((p) => {
    const form = container.querySelector(`form.plugin-config-form[data-plugin-id="${p.id}"]`);
    if (!form) return;
    const config = p.config || {};
    Object.keys(config).forEach((key) => {
      const el = form.querySelector(`[name="${CSS.escape(key)}"]`);
      if (!el) return;
      if (el.type === 'checkbox') {
        el.checked = config[key] === true || config[key] === '1' || config[key] === 1 || config[key] === 'true';
      } else {
        el.value = config[key] ?? '';
      }
    });
  });
}

// 외부 플러그인이 직접 제공한 설정 화면 스크립트를 실행한다.
// 이 경로는 따로 설치한 플러그인 전용이며, 앱에 포함된 설정 화면은 이 경로를 쓰지 않는다.
async function initPluginSettingsScripts(container, plugins) {
  for (const p of plugins) {
    if (!p.settings_ui || !p.settings_ui.js) continue;
    const root = container.querySelector(`[data-plugin-settings-root="${p.id}"]`);
    if (!root || root.dataset.pluginScriptInited === '1') continue;
    try {
      const fn = new Function('window', 'pluginId', 'root', 'config', p.settings_ui.js);
      await withPluginGlobals(p.settings_ui.js, () => {
        if (root.isConnected) return fn(window, p.id, root, p.config || {});
      });
      root.dataset.pluginScriptInited = '1';
    } catch (e) {
      console.error(`[Plugins-Settings] custom script init failed (${p.id}):`, e);
    }
  }
}

// 카드에서 변수가 들어가는 문구. 처음 그릴 때와 화면 언어를 바꿀 때 부른다.
function applyPluginCardLabels(card) {
  const id = card.dataset.pluginSettingsCardId || '';
  const name = card.dataset.pluginName || id;
  const idLine = card.querySelector('[data-plugin-label="id"]');
  if (idLine) idLine.textContent = tr('settings.plugin_id', `플러그인 ID: ${id}`, { id });
  const drag = card.querySelector('[data-plugin-label="drag"]');
  if (drag) {
    const label = tr('settings.plugin_drag', `${name} 플러그인 순서 이동`, { name });
    drag.title = label;
    drag.setAttribute('aria-label', label);
  }
  const update = card.querySelector('[data-plugin-label="sample-update"]');
  if (update) {
    const busy = update.closest('button')?.getAttribute('aria-busy') === 'true';
    update.textContent = busy
      ? tr('settings.plugin_updating', '업데이트 중…')
      : tr('settings.plugin_sample_update', `샘플 업데이트 (${id})`, { id });
  }
  const status = card.querySelector('.plugin-sample-update-status');
  if (status) paintSampleStatus(status);
}

function setPluginStateText(node, enabled) {
  const key = enabled ? 'settings.plugin_enabled' : 'settings.plugin_disabled';
  node.dataset.i18n = key;
  node.textContent = tr(key, enabled ? '사용 중' : '사용 안 함');
  node.classList.toggle('is-enabled', enabled);
  node.classList.toggle('is-disabled', !enabled);
  node.style.color = enabled ? STATUS_COLORS.ok : 'var(--app-text-muted)';
}

// 샘플 업데이트 상태 줄. view는 { text, tone, reference }를 돌려주는 함수라서
// 화면 언어를 바꾸면 같은 결과를 새 언어로 다시 그린다. 문의 번호는 이 줄에만 한 번 나온다.
const sampleStatusViews = new WeakMap();

function sampleHintView() {
  return { text: tr('settings.plugin_sample_update_hint', '현재 버전이 GitHub 버전보다 낮을 때 업데이트할 수 있습니다.') };
}

function setSampleStatus(node, view) {
  if (!node) return;
  sampleStatusViews.set(node, view);
  paintSampleStatus(node);
}

function paintSampleStatus(node) {
  const { text, tone = '', reference = '' } = (sampleStatusViews.get(node) || sampleHintView)();
  const line = document.createElement('span');
  line.textContent = text;
  const ref = createErrorReference(reference);
  if (ref) ref.style.fontSize = 'inherit';
  node.replaceChildren(...(ref ? [line, ref] : [line]));
  node.dataset.tone = tone;
  node.style.color = STATUS_COLORS[tone] || '';
}

function sampleUpdateView(res) {
  const reload = res.reload || null;
  const reloadFailed = !!reload && reload.reload_ok === false;
  const reference = reloadFailed ? errorReference(reload) : '';
  return () => {
    const from = res.local_version ?? '';
    const to = res.github_version ?? '';
    const parts = [tr('settings.plugin_update_done', `업데이트 완료 (${from} → ${to})`, { from, to })];
    if (reloadFailed) {
      parts.push(tr('settings.plugin_reload_failed', '플러그인을 다시 불러오지 못했습니다. 필요하면 컨테이너를 다시 시작하세요.'));
    } else if (reload) {
      const count = reload.removed_count || 0;
      parts.push(tr('settings.plugin_reload_done', `다시 불러오기 완료 (모듈 ${count}개)`, { count }));
    }
    return { text: parts.join(' · '), tone: reloadFailed ? 'warn' : 'ok', reference };
  };
}

function sampleFailureView(res) {
  const reference = errorReference(res);
  const message = stripErrorReference(res?.error, reference);
  return () => ({
    text: message || tr('settings.plugin_update_failed', '업데이트하지 못했습니다.'),
    tone: 'error',
    reference,
  });
}

window.addEventListener('kiwiki_language_changed', () => {
  document.querySelectorAll('#settings-plugins-container > .plugin-settings-card').forEach(applyPluginCardLabels);
});

// 플러그인 이벤트 핸들러 바인딩
function bindPluginEvents() {
  const container = document.getElementById('settings-plugins-container');
  if (!container) return;

  if (!window.__pluginsStaticDelegationBound) {
    document.addEventListener('click', (event) => {
      const guide = event && event.target && typeof event.target.closest === 'function'
        ? event.target.closest('[data-role="plugins-contrib-guide"]')
        : null;
      if (!guide) return;
      event.preventDefault();
      alert(tr('settings.plugin_contrib_pending', '아직 준비 중인 기여 항목입니다. GitHub 기여 가이드를 확인해 주세요.'));
    }, true);
    window.__pluginsStaticDelegationBound = true;
  }

  // 0. 카드 헤더 클릭 시 설정 본문 펼치기/접기 (토글 스위치 영역 클릭은 제외)
  container.querySelectorAll('.plugin-settings-card-header').forEach(header => {
    header.addEventListener('click', (e) => {
      if (e.target.closest('[data-role="plugin-toggle-zone"]')) return;
      const pluginId = header.dataset.pluginId;
      const body = container.querySelector(`[data-plugin-body="${CSS.escape(pluginId)}"]`);
      const chevron = container.querySelector(`[data-plugin-chevron="${CSS.escape(pluginId)}"]`);
      if (!body) return;
      // 최초 렌더에서는 CSS 클래스가 본문을 숨기므로 body.style.display는 빈 문자열이다.
      // 인라인 값만 보면 첫 클릭을 열린 상태로 오인해 다시 숨기게 되므로 계산된 상태를 사용한다.
      const isOpen = window.getComputedStyle(body).display !== 'none';
      body.style.display = isOpen ? 'none' : 'flex';
      if (chevron) chevron.classList.toggle('plugin-settings-card-chevron-open', !isOpen);
      header.querySelector('.plugin-settings-card-expand')?.setAttribute('aria-expanded', String(!isOpen));
    });
  });

  // 1. 활성/비활성 스위치 토글 이벤트
  container.querySelectorAll('.plugin-toggle-checkbox').forEach(chk => {
    chk.addEventListener('change', async (e) => {
      const pluginId = e.target.dataset.pluginId;
      const isEnabled = e.target.checked;
      const statusText = document.getElementById(`plugin-status-text-${pluginId}`);

      let res = null;
      try {
        res = await api.toggleMetadataPlugin(state.currentLibraryType, pluginId, isEnabled);
      } catch (err) {
        console.error('플러그인 활성 토글 에러:', err);
      }
      if (!res?.success) {
        // 서버가 바꾸지 않았으면 스위치도 원래 상태로 돌린다.
        e.target.checked = !isEnabled;
        alert(res
          ? tr('settings.plugins_toggle_fail', '사용 여부를 바꾸지 못했습니다: {error}', { error: res.error || '' })
          : tr('settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.'));
        return;
      }
      if (statusText) setPluginStateText(statusText, isEnabled);
      try {
        await loadInitialSystemSettings();
      } catch (err) {
        console.error('플러그인 활성 토글 뒤 설정 다시 읽기 에러:', err);
      }

      // 플러그인 활성 토글에 따른 전역 검색 플러그인 캐시 무효화 처리
      if (typeof window.invalidateMetadataPluginsCache === 'function') {
        window.invalidateMetadataPluginsCache();
      }

      if (typeof window.showToast === 'function') {
        window.showToast(res.message, 'success');
      }
    });
  });

  // 2. 각 플러그인의 설정 저장 폼 이벤트
  container.querySelectorAll('.plugin-config-form').forEach(form => {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const pluginId = form.dataset.pluginId;
      
      // 폼 데이터를 딕셔너리로 취합
      const configData = {};
      const inputs = form.querySelectorAll('input, select, textarea');
      inputs.forEach(inp => {
        if (inp.name) {
          if (inp.type === 'checkbox') {
            configData[inp.name] = !!inp.checked;
          } else {
            configData[inp.name] = String(inp.value ?? '').trim();
          }
        }
      });

      const submitBtn = form.querySelector('button.plugin-config-save');
      const submitLabel = submitBtn?.querySelector('[data-i18n]');
      const setSubmitLabel = (key, fallback) => {
        if (!submitLabel) return;
        submitLabel.dataset.i18n = key;
        submitLabel.textContent = tr(key, fallback);
      };
      // 저장하는 동안 버튼을 막으면 포커스가 빠지므로, 끝난 뒤 원래 자리로 돌려놓는다.
      const focused = document.activeElement;
      try {
        if (submitBtn) {
          submitBtn.disabled = true;
          setSubmitLabel('settings.plugin_saving', '저장 중…');
        }

        const res = await api.saveMetadataPluginConfig(state.currentLibraryType, pluginId, configData);
        if (res.success) {
          if (typeof window.showToast === 'function') {
            window.showToast(res.message, 'success');
          } else {
            alert(res.message);
          }
        } else {
          alert(tr('settings.plugins_save_fail', '설정을 저장하지 못했습니다: {error}', { error: res.error || '' }));
        }
      } catch (err) {
        console.error('플러그인 설정 저장 에러:', err);
        alert(tr('settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.'));
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
          setSubmitLabel('settings.plugin_save', '설정 저장');
        }
        restoreFocus(form, focused);
      }
    });
  });

  // 3. 샘플 업데이트 버튼 (plugin update_manifest.show_sample_update_button 기반)
  container.querySelectorAll('.plugin-sample-update-btn').forEach(btn => {
    btn.addEventListener('click', async (e) => {
      const pluginId = e.currentTarget.dataset.pluginId;
      const card = btn.closest('.plugin-settings-card');
      const form = btn.closest('form');
      const statusEl = document.getElementById(`plugin-sample-update-status-${pluginId}`);
      const icon = btn.querySelector('i');
      // 업데이트하는 동안 버튼을 막으면 포커스가 빠지므로, 끝난 뒤 원래 자리로 돌려놓는다.
      const focused = document.activeElement;
      btn.disabled = true;
      btn.setAttribute('aria-busy', 'true');
      if (icon) icon.className = 'fa-solid fa-circle-notch fa-spin';
      if (card) applyPluginCardLabels(card);
      setSampleStatus(statusEl, () => ({
        text: tr('settings.plugin_update_progress', '업데이트를 확인하고 적용하는 중…'),
        tone: 'progress',
      }));
      // 알림(toast)은 한 번만, 문의 번호 없이 보낸다. 번호는 상태 줄에 남는다.
      let toast = null;
      try {
        const res = await api.sampleUpdateMetadataPlugin(pluginId);
        const view = res.success ? sampleUpdateView(res) : sampleFailureView(res);
        setSampleStatus(statusEl, view);
        const { text, tone } = view();
        toast = [text, tone === 'ok' ? 'success' : 'error'];
      } catch (err) {
        console.error('샘플 플러그인 업데이트 에러:', err);
        setSampleStatus(statusEl, () => ({
          text: tr('settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.'),
          tone: 'error',
        }));
      } finally {
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
        if (icon) icon.className = 'fa-solid fa-cloud-arrow-down';
        if (card) applyPluginCardLabels(card);
        if (form) restoreFocus(form, focused);
      }
      if (toast && typeof window.showToast === 'function') window.showToast(...toast);
    });
  });
}

// ── 샘플 플러그인 설치 모달 ──────────────────────────────

function openSamplePluginsModal() {
  const modal = document.getElementById('sample-plugins-modal');
  if (!modal) return;
  modal.style.display = 'flex';
  loadSamplePluginsList();
}

function closeSamplePluginsModal() {
  const modal = document.getElementById('sample-plugins-modal');
  if (modal) modal.style.display = 'none';
}

async function loadSamplePluginsList() {
  const list = document.getElementById('sample-plugins-list');
  if (!list) return;
  list.innerHTML = `<div role="status" style="text-align: center; padding: 1.5rem; color: var(--app-accent);"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> <span data-i18n="common.loading">${escapeHtmlText(tr('common.loading', '불러오는 중...'))}</span></div>`;

  try {
    const data = await api.fetchSamplePlugins();
    if (!data.success || !data.samples || data.samples.length === 0) {
      list.innerHTML = `<div style="text-align: center; padding: 1.5rem; color: var(--app-text-muted);" data-i18n="settings.plugin_samples_empty">${escapeHtmlText(tr('settings.plugin_samples_empty', '설치할 수 있는 샘플 플러그인이 없습니다.'))}</div>`;
      return;
    }

    list.innerHTML = data.samples.map((s) => `
      <div class="sample-plugin-item" style="display: flex; justify-content: space-between; align-items: center; gap: 1rem; padding: 0.9rem 1rem; background: rgba(var(--app-panel-rgb), 0.4); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 8px;">
        <div style="min-width: 0;">
          <div id="sample-plugin-name-${escapeHtmlAttr(s.id)}" style="color: var(--app-text-primary); font-weight: 600; font-size: 0.92rem;">${escapeHtmlText(s.name)}</div>
          <div style="color: var(--app-text-muted); font-size: 0.75rem;">${escapeHtmlText(s.id)}</div>
        </div>
        ${s.installed
          ? `<span style="flex-shrink: 0; font-size: 0.8rem; color: ${STATUS_COLORS.ok}; font-weight: 600; display: inline-flex; align-items: center; gap: 0.35rem;"><i class="fa-solid fa-check" aria-hidden="true"></i> <span data-i18n="settings.plugin_installed">${escapeHtmlText(tr('settings.plugin_installed', '설치됨'))}</span></span>`
          : `<button type="button" class="sample-plugin-install-btn" data-plugin-id="${escapeHtmlAttr(s.id)}" aria-describedby="sample-plugin-name-${escapeHtmlAttr(s.id)}" style="flex-shrink: 0; padding: 0.45rem 0.9rem; font-size: 0.8rem; border-radius: 6px; border: 1px solid rgba(168,85,247,0.5); background: rgba(168,85,247,0.18); color: var(--app-text-primary); cursor: pointer; display: inline-flex; align-items: center; gap: 0.4rem; min-height: 32px;">
              <i class="fa-solid fa-download" aria-hidden="true"></i> <span data-i18n="settings.plugin_install">${escapeHtmlText(tr('settings.plugin_install', '설치'))}</span>
            </button>`
        }
      </div>
    `).join('');

    list.querySelectorAll('.sample-plugin-install-btn').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const pluginId = btn.dataset.pluginId;
        const prevText = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> <span data-i18n="settings.plugin_installing">${escapeHtmlText(tr('settings.plugin_installing', '설치 중…'))}</span>`;
        try {
          const res = await api.installSamplePlugin(pluginId);
          if (res.success) {
            if (typeof window.showToast === 'function') {
              window.showToast(res.message, 'success');
            }
            await loadSamplePluginsList();
            await loadPluginsSettings();
          } else {
            const message = res.error || tr('settings.plugin_install_failed', '설치하지 못했습니다.');
            if (typeof window.showToast === 'function') {
              window.showToast(message, 'error');
            } else {
              alert(message);
            }
            btn.disabled = false;
            btn.innerHTML = prevText;
          }
        } catch (err) {
          console.error('샘플 플러그인 설치 에러:', err);
          if (typeof window.showToast === 'function') {
            window.showToast(tr('settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.'), 'error');
          }
          btn.disabled = false;
          btn.innerHTML = prevText;
        }
      });
    });
  } catch (err) {
    console.error('샘플 플러그인 목록 조회 에러:', err);
    list.innerHTML = `<div role="alert" style="text-align: center; padding: 1.5rem; color: ${STATUS_COLORS.error};" data-i18n="settings.plugins_server_error">${escapeHtmlText(tr('settings.plugins_server_error', '서버 연결 중 오류가 발생했습니다.'))}</div>`;
  }
}

function initSamplePluginsModal() {
  if (window.__samplePluginsModalBound) return;
  window.__samplePluginsModalBound = true;

  document.addEventListener('click', (event) => {
    const openBtn = event.target.closest('[data-role="open-sample-plugins-modal"]');
    if (openBtn) {
      event.preventDefault();
      openSamplePluginsModal();
      return;
    }
    const closeBtn = event.target.closest('[data-role="close-sample-plugins-modal"]');
    if (closeBtn) {
      event.preventDefault();
      closeSamplePluginsModal();
    }
  });
}
