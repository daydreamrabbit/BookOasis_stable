import { cancelThemePreview } from './settings/theme_settings.js';
import { state } from './state.js';
import { loadSettingsLibraries } from './settings/libraries.js';
// settings_tab.js - 환경설정 제어 통합 엔트리포인트 및 프록시 모듈
import { applySettingsToUI, loadInitialSystemSettings, loadGeneralSettings, submitGeneralSettings, loadMySettings, submitMySettings } from './settings/general.js';
import { lazyModule } from './utils/lazy_module.js';
import { ensureMarked } from './utils/script_loader.js';
import { errorReference, stripErrorReference } from './app_state.js';
import { initReportsTab, loadReportList, loadReportDetail } from './settings/reports.js';
import { loadUsersList } from './settings/users.js';
import { loadPermissionsMatrix } from './settings/permissions.js';
import { loadQueueStatus } from './settings/queue.js';
import { openMetadataHistory, stopMetadataHistory } from './settings/metadata_history.js';
import { loadMcpPendingChanges } from './settings/mcp_pending.js';
import { loadExternalDomainsSettings } from './settings/external_domains.js';
import { revealSettingsPanel } from './settings/tab_reveal.js';
import { setSafeHtml } from './utils/safe_html.js';

// 플러그인 관리 화면과 메타데이터 설정 화면은 해당 탭을 처음 열 때 불러온다.
// 설정에 들어오는 것만으로 플러그인 관리 목록이나 플러그인 스크립트를 받지 않게 하기 위함이다.
const loadPluginsModule = lazyModule(() => import('./settings/plugins.js'));
const loadMetadataSettingsModule = lazyModule(() => import('./settings/metadata_settings.js'));
const METADATA_SETTINGS_TABS = ['metadata-collection', 'metadata-covers', 'metadata-works', 'metadata-maintenance'];
let metadataSettingsRequest = 0;

async function loadPluginsSettings() {
  return (await loadPluginsModule()).loadPluginsSettings();
}

async function openMetadataSettingsTab(tabId) {
  const request = ++metadataSettingsRequest;
  const module = await loadMetadataSettingsModule();
  // 모듈을 받는 사이 다른 탭으로 옮겼으면 열지 않는다.
  if (request === metadataSettingsRequest) await module.openMetadataSettings(tabId);
}

function stopMetadataSettingsTab() {
  metadataSettingsRequest += 1;
  loadMetadataSettingsModule.peek()?.stopMetadataSettings();
}

export {
  applySettingsToUI,
  loadInitialSystemSettings,
  loadGeneralSettings,
  submitGeneralSettings,
  loadMySettings,
  submitMySettings,
  loadPluginsSettings,
  initReportsTab,
  loadReportList,
  loadReportDetail,
  loadUsersList,
  loadPermissionsMatrix,
  loadViewerSettings,
  submitViewerSettings,
  loadExternalDomainsSettings,
  loadMcpPendingChanges
};

function initSettingsTabDelegation() {
  if (window.__settingsTabDelegationBound) return;

  document.addEventListener('click', (event) => {
    const updateAction = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="github-update-check"], [data-role="github-update-start"]')
      : null;
    if (updateAction) {
      event.preventDefault();
      if (updateAction.getAttribute('data-role') === 'github-update-check') {
        refreshGithubUpdateInfo();
      } else {
        startGithubUpdate();
      }
      return;
    }

    const group = event.target.closest?.('[data-settings-group]');
    if (group) {
      // 이번 방문에서 이 묶음에 마지막으로 열어 둔 탭을 다시 열고, 없으면 보이는 첫 탭을 연다.
      const sections = document.getElementById(group.getAttribute('aria-controls'));
      const tabs = Array.from(sections?.querySelectorAll('[data-settings-tab]') || []).filter(tab => !tab.hidden);
      const lastTab = lastSettingsTabByGroup.get(group.dataset.settingsGroup);
      const section = tabs.find(tab => tab.dataset.settingsTab === lastTab) || tabs[0];
      if (section) switchSettingsTab(section.dataset.settingsTab);
      return;
    }
    const btn = event.target.closest?.('.settings-tab-btn[data-settings-tab]');
    if (!btn) return;

    event.preventDefault();
    const tabId = btn.getAttribute('data-settings-tab') || 'about';
    switchSettingsTab(tabId);
    // 직접 고른 탭만 제목을 화면 안으로 가져온다(좁은 화면). 처음 열 때와 보관함 전환은 그대로 둔다.
    // 권한이 없어 기본 탭으로 바뀐 경우에도 실제로 열린 탭(aria-selected)의 제목으로 간다.
    revealSettingsPanel(document.querySelector('#library-settings-view [data-settings-tab][aria-selected="true"]') || btn);
  }, true);

  // 탭 목록 안에서는 방향키와 Home/End로 초점만 옮긴다. 패널은 Enter·Space(버튼 클릭)로 연다.
  document.addEventListener('keydown', (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const tab = event.target.closest?.('#library-settings-view .settings-navigation [role="tab"]');
    if (!tab) return;
    const tabs = Array.from(tab.closest('[role="tablist"]')?.querySelectorAll('[role="tab"]') || [])
      .filter(item => !item.hidden);
    const index = tabs.indexOf(tab);
    let next;
    if (event.key === 'ArrowRight') next = tabs[(index + 1) % tabs.length];
    else if (event.key === 'ArrowLeft') next = tabs[(index - 1 + tabs.length) % tabs.length];
    else if (event.key === 'Home') next = tabs[0];
    else if (event.key === 'End') next = tabs[tabs.length - 1];
    else return;
    event.preventDefault();
    next?.focus();
  });

  window.__settingsTabDelegationBound = true;
}

let scheduleRefreshPending = null;
let githubUpdateInfo = null;
let githubUpdatePollTimer = null;
let githubUpdatePollStartedAt = 0;

function isScheduleTabVisible() {
  const settings = document.getElementById('library-settings-view');
  const tab = document.getElementById('settings-tab-schedule');
  return !document.hidden && settings?.getClientRects().length > 0
    && tab?.classList.contains('active') && tab.getClientRects().length > 0;
}

function stopScheduleRefresh() {
  if (window.queueRefreshInterval) clearInterval(window.queueRefreshInterval);
  window.queueRefreshInterval = null;
  scheduleRefreshPending = null;
}

async function refreshScheduleTabData() {
  if (!isScheduleTabVisible()) return;
  const type = state.currentLibraryType;
  if (scheduleRefreshPending && scheduleRefreshPending.type === type) return scheduleRefreshPending.promise;
  const requests = [];
  if (window.refreshLibraryScheduleStatuses) {
    requests.push(window.refreshLibraryScheduleStatuses());
  } else if (window.loadLibrarySchedules) {
    requests.push(window.loadLibrarySchedules());
  }
  if (window.loadQueueStatus) {
    requests.push(window.loadQueueStatus());
  }
  const pending = {type, promise: Promise.allSettled(requests)};
  scheduleRefreshPending = pending;
  try { await pending.promise; }
  finally { if (scheduleRefreshPending === pending) scheduleRefreshPending = null; }
}

window.addEventListener('bookoasis:view-changing', event => {
  if (event.detail?.viewName !== 'settings') {
    stopScheduleRefresh();
    stopMetadataHistory();
    stopMetadataSettingsTab();
  }
});

// 정보 탭과 업데이트 패널의 값 칸. 번역 문구로 채운 칸은 data-i18n을 그 키로 바꿔 화면 언어를 바꾸면 함께 바뀌게 하고,
// 서버가 준 값(버전, 서버 안내 문장)으로 채운 칸은 data-i18n을 지워 다시 번역할 때 "불러오는 중"으로 돌아가지 않게 한다.
function setAboutKeyText(el, key, fallback) {
  if (!el) return;
  el.textContent = userSettingsText(key, fallback);
  el.setAttribute('data-i18n', key);
}

function setAboutValueText(el, text) {
  if (!el) return;
  el.removeAttribute('data-i18n');
  el.textContent = text;
}

function setAboutUpdateStatus(versionInfoEl, messageKey, fallbackText, color) {
  if (!versionInfoEl) return;
  setAboutKeyText(versionInfoEl, messageKey, fallbackText);
  versionInfoEl.style.color = color;
}

function setAboutVersionLoadError(dashEl, latestEl, stateEl, messageKey, fallbackText) {
  setAboutKeyText(dashEl, messageKey, fallbackText);
  setAboutKeyText(stateEl, 'common.error', '오류');
  setAboutKeyText(latestEl, messageKey, fallbackText);
}

// 러너(GitHub Actions)가 배포하는 서버는 앱 안에서 업데이트하지 않는다. 이때 /api/media/about 은
// update.reason='managed_by_runner', can_update=false, github_version.dashboard=null 을 준다.
// GitHub 조회 실패도 최신 버전 확인도 아니므로 정보 탭과 업데이트 내역 탭 모두 따로 표시한다.
function isRunnerManagedUpdate(data) {
  return data?.update?.reason === 'managed_by_runner';
}

// 배포된 커밋은 40자리 SHA로 올 때만 앞 7자리를 보여 준다. 없거나 형식이 다르면 표시하지 않는다.
function shortInstalledCommit(data) {
  const commit = String(data?.update?.installed_commit ?? '').trim().toLowerCase();
  return /^[0-9a-f]{40}$/.test(commit) ? commit.slice(0, 7) : '';
}

// 배포처는 서버가 알려 준다. GitHub 리포 주소 형식일 때만 링크에 반영한다.
function setAboutRepositoryLink(url) {
  const link = document.querySelector('#settings-tab-about [data-i18n="settings.about_col_github"]')
    ?.parentElement?.querySelector('a');
  const match = /^https:\/\/github\.com\/[A-Za-z0-9][\w.-]*\/([A-Za-z0-9][\w.-]*)$/.exec(String(url ?? ''));
  if (!link || !match) return;
  const icon = link.querySelector('i');
  link.href = match[0];
  link.rel = 'noopener noreferrer';
  link.textContent = `${match[1]} `;
  if (icon) link.append(icon);
}

function showAboutRunnerManaged(latestEl, versionInfoEl, data) {
  const commit = shortInstalledCommit(data);
  if (latestEl) {
    // 화면 전체를 다시 번역할 때 "불러오는 중"으로 되돌아가지 않고 새 언어로 바뀌게 한다.
    setAboutKeyText(latestEl, 'settings.update_latest_managed', '앱에서 확인하지 않음');
    latestEl.style.color = 'var(--app-text-secondary)';
  }
  if (versionInfoEl) {
    if (commit) {
      setAboutValueText(versionInfoEl,
        userSettingsText('settings.about_update_managed_commit', `배포 러너가 관리 · 현재 커밋 ${commit}`, {commit}));
    } else {
      setAboutKeyText(versionInfoEl, 'settings.about_update_managed', '배포 러너가 관리 (앱 내 업데이트 없음)');
    }
    versionInfoEl.style.color = 'var(--app-text-secondary)';
  }
  setAboutRepositoryLink(data.github_url);
}

function showUpdatePanelRunnerManaged(latestEl, statusEl, data) {
  const commit = shortInstalledCommit(data);
  setAboutKeyText(latestEl, 'settings.update_latest_managed', '앱에서 확인하지 않음');
  // 화면 전체를 다시 번역할 때 "GitHub 업데이트 확인 중"으로 되돌아가지 않게 한다.
  if (commit) {
    setAboutValueText(statusEl, userSettingsText(
      'settings.update_managed_commit',
      `이 서버는 배포 러너가 관리합니다. 앱 안에서는 업데이트할 수 없습니다. 현재 커밋: ${commit}`,
      {commit}
    ));
  } else {
    setAboutKeyText(statusEl, 'settings.update_managed', '이 서버는 배포 러너가 관리합니다. 앱 안에서는 업데이트할 수 없습니다.');
  }
  statusEl.style.color = 'var(--app-text-secondary)';
}

// 관리자 전용 설정 탭 목록. switchSettingsTab()의 접근 차단과 applySettingsTabAccessControl()의
// 탭 버튼 노출 여부가 이 목록 하나를 공유한다 - 둘이 따로 놀면 "버튼은 보이는데 눌러보면
// 차단"되거나 반대로 "버튼은 없는데 URL 직접 조작하면 열림" 같은 불일치가 생긴다.
export const ADMIN_ONLY_SETTINGS_TABS = ['libraries', 'schedule', 'metadata-history', ...METADATA_SETTINGS_TABS, 'general', 'plugins', 'reports', 'trash', 'users', 'permissions', 'mcp-pending', 'external-domains'];
const SETTINGS_TAB_STORAGE_KEY = 'bookoasis:settings:activeTab';
// 묶음별로 마지막에 연 탭. 새로고침하면 비워지고, 그때는 SETTINGS_TAB_STORAGE_KEY의 탭 하나만 복원한다.
const lastSettingsTabByGroup = new Map();

function isAdminUser() {
  return !!(window.currentUser && window.currentUser.role === 'admin');
}

function defaultSettingsTab() {
  return isAdminUser() ? 'libraries' : 'my';
}

function isAccessibleSettingsTab(tabId) {
  if (tabId === 'viewer') return false; // Use the reader's live appearance/margin controls.
  if (!tabId || !document.getElementById(`settings-tab-btn-${tabId}`)) return false;
  return isAdminUser() || !ADMIN_ONLY_SETTINGS_TABS.includes(tabId);
}

function rememberSettingsTab(tabId) {
  try {
    sessionStorage.setItem(SETTINGS_TAB_STORAGE_KEY, tabId);
  } catch (e) {}

  // 새로고침 뒤에도 현재 history entry가 어느 설정 탭이었는지 알 수 있게 남긴다.
  // 다른 화면의 history state에는 설정 탭 정보를 섞지 않는다.
  if (window.history?.state && String(window.history.state.libraryId || '') === 'settings') {
    try {
      history.replaceState({ ...history.state, settingsTab: tabId }, '', window.location.href);
    } catch (e) {}
  }
}

export function getPreferredSettingsTab() {
  const historyTab = window.history?.state && String(window.history.state.libraryId || '') === 'settings'
    ? window.history.state.settingsTab
    : null;
  if (historyTab === 'viewer') return 'my';
  if (isAccessibleSettingsTab(historyTab)) return historyTab;

  try {
    const storedTab = sessionStorage.getItem(SETTINGS_TAB_STORAGE_KEY);
    if (storedTab === 'viewer') return 'my';
    if (isAccessibleSettingsTab(storedTab)) return storedTab;
  } catch (e) {}

  return defaultSettingsTab();
}

// Check the current role again when the library shell initializes.
export function applySettingsTabAccessControl() {
  const nav = document.querySelector('#library-settings-view .settings-navigation');
  if (!nav) return;
  for (const group of nav.querySelectorAll('[data-settings-group]')) {
    const sections = document.getElementById(group.getAttribute('aria-controls'));
    const links = Array.from(sections.querySelectorAll('[data-settings-tab]'));
    for (const link of links) link.hidden = !isAccessibleSettingsTab(link.dataset.settingsTab);
    group.hidden = links.every(link => link.hidden);
    if (group.hidden) sections.hidden = true;
  }
}

// 탭 내용에 포커스를 받는 컨트롤이 하나도 없으면(예: 일반 사용자의 업데이트 내역) Tab이 내용을 건너뛰고 화면 밖으로 나간다.
// 그런 탭 내용만 Tab으로 닿게 하고, 컨트롤이 있으면 뺀다. 컨트롤이 있는 긴 탭 내용까지 포커스를 받으면
// 브라우저가 내용 한가운데로 스크롤하기 때문이다. 내용은 나중에 채워지므로 바뀔 때마다 다시 본다.
const PANEL_CONTROLS = 'a[href], button, input:not([type="hidden"]), select, textarea, summary, iframe, [contenteditable="true"], [tabindex]';
let panelTabStopObserver = null;

function syncPanelTabStop(panel) {
  const hasControl = Array.from(panel.querySelectorAll(PANEL_CONTROLS))
    .some(control => control.tabIndex >= 0 && !control.disabled && control.getClientRects().length > 0);
  if (!hasControl) panel.tabIndex = 0;
  else if (panel.getAttribute('tabindex') === '0' && document.activeElement !== panel) panel.removeAttribute('tabindex');
}

function watchPanelTabStop(panel) {
  panelTabStopObserver?.disconnect();
  syncPanelTabStop(panel);
  panelTabStopObserver = new MutationObserver(() => syncPanelTabStop(panel));
  panelTabStopObserver.observe(panel, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['hidden', 'disabled', 'style', 'open'],
  });
}

export function switchSettingsTab(tabId) {
  initSettingsTabDelegation();
  if (tabId === 'viewer') tabId = 'my';
  if (!isAccessibleSettingsTab(tabId)) tabId = defaultSettingsTab();
  if (tabId !== 'my') cancelThemePreview('tab');
  const root = document.getElementById('library-settings-view');
  const link = document.getElementById(`settings-tab-btn-${tabId}`);
  if (!root || !link) return;

  const groupId = link.dataset.group;
  lastSettingsTabByGroup.set(groupId, tabId);
  // 선택한 탭만 Tab 키로 닿고(탭 목록마다 한 곳), 나머지는 방향키로 옮겨 간다.
  for (const group of root.querySelectorAll('[data-settings-group]')) {
    const selected = group.dataset.settingsGroup === groupId;
    document.getElementById(group.getAttribute('aria-controls')).hidden = !selected;
    group.setAttribute('aria-selected', String(selected));
    group.tabIndex = selected ? 0 : -1;
  }
  for (const section of root.querySelectorAll('[data-settings-tab]')) {
    const selected = section === link;
    section.classList.toggle('active', selected);
    section.setAttribute('aria-selected', String(selected));
    section.tabIndex = selected ? 0 : -1;
  }
  for (const panel of root.querySelectorAll('.settings-tab-content')) {
    const selected = panel.id === link.getAttribute('aria-controls');
    panel.style.display = selected ? 'flex' : 'none';
    panel.classList.toggle('active', selected);
    panel.setAttribute('role', 'tabpanel');
    if (selected) panel.setAttribute('aria-labelledby', link.id);
    if (selected) watchPanelTabStop(panel);
  }

  rememberSettingsTab(tabId);

  // 5. 각 탭 데이터 조회 로드
  if (tabId === 'libraries') {
    loadSettingsLibraries();
  } else if (tabId === 'general') {
    loadGeneralSettings();
  } else if (tabId === 'my') {
    loadMySettings();

  } else if (tabId === 'plugins') {
    // 모듈을 받지 못한 경우의 안내는 lazyModule이 이미 띄운다.
    loadPluginsSettings().catch(() => {});
  } else if (tabId === 'reports') {
    initReportsTab();
  } else if (tabId === 'users') {
    loadUsersList();
  } else if (tabId === 'permissions') {
    loadPermissionsMatrix();
  } else if (tabId === 'mcp-pending') {
    loadMcpPendingChanges();
  } else if (tabId === 'trash') {
    if (window.loadTrashList) {
      window.loadTrashList();
    }
  } else if (tabId === 'external-domains') {
    loadExternalDomainsSettings();
  } else if (tabId === 'about') {
    loadAboutInfo();
  } else if (tabId === 'changelog') {
    loadChangelog();
  } else if (tabId === 'metadata-history') {
    openMetadataHistory();
  } else if (METADATA_SETTINGS_TABS.includes(tabId)) {
    openMetadataSettingsTab(tabId).catch(() => {});
  } else if (tabId === 'schedule') {
    refreshScheduleTabData();
    if (!window.queueRefreshInterval && (window.loadQueueStatus || window.loadLibrarySchedules)) {
      window.queueRefreshInterval = setInterval(refreshScheduleTabData, 5000);
    }
  }

  // Handle queue refresh interval clearing if leaving schedule tab
  if (tabId !== 'metadata-history') stopMetadataHistory();
  if (!METADATA_SETTINGS_TABS.includes(tabId)) stopMetadataSettingsTab();
  if (tabId !== 'schedule') {
    stopScheduleRefresh();
  }
}

// 이 S/W는... 버전 정보 로딩 및 렌더링
async function loadAboutInfo() {
  const dashEl = document.getElementById('about-ver-dashboard');
  const dbmsEl = document.getElementById('about-ver-dbms');
  const latestEl = document.getElementById('about-ver-latest');
  const stateEl = document.getElementById('about-ver-state');
  const versionInfoEl = document.getElementById('about-update-status');
  if (!dashEl || !stateEl) return;
  
  try {
    const res = await fetch('/api/media/about');
    const data = await res.json();
    if (data.success) {
      setAboutValueText(dashEl, `v${data.version.dashboard}`);
      if (data.version.dbms) setAboutValueText(dbmsEl, data.version.dbms);
      else setAboutKeyText(dbmsEl, 'settings.about_needs_check', '확인 필요');
      setAboutValueText(stateEl, data.version.state);

      const runnerManaged = isRunnerManagedUpdate(data);
      if (runnerManaged) showAboutRunnerManaged(latestEl, versionInfoEl, data);
      if (data.update?.reason === 'github_updates_disabled') {
        setAboutKeyText(latestEl, 'settings.update_latest_managed', '앱에서 확인하지 않음');
        setAboutKeyText(versionInfoEl, 'settings.update_disabled', 'GitHub 업데이트가 꺼져 있습니다.');
        return;
      }

      if (latestEl && !runnerManaged) {
        if (data.github_version && data.github_version.dashboard) {
          setAboutValueText(latestEl, `v${data.github_version.dashboard}`);
        } else {
          setAboutKeyText(latestEl, 'settings.about_load_failed', '불러오기 실패');
        }
      }

      if (versionInfoEl && data.update && !runnerManaged) {
        if (data.update.can_update) {
          setAboutUpdateStatus(
            versionInfoEl,
            'settings.about_update_available',
            '업데이트 가능 (현재 버전이 GitHub 버전보다 낮음)',
            '#4ade80'
          );
        } else {
          setAboutUpdateStatus(
            versionInfoEl,
            'settings.about_update_not_required',
            '업데이트 불필요 (현재 버전이 최신이거나 더 높음)',
            'var(--app-text-secondary)'
          );
        }
      }
    } else {
      setAboutKeyText(dbmsEl, 'settings.about_needs_check', '확인 필요');
      setAboutVersionLoadError(dashEl, latestEl, stateEl, 'settings.about_load_failed', '불러오기 실패');
      setAboutUpdateStatus(versionInfoEl, 'settings.about_update_status_failed', '업데이트 상태 확인 실패', '#f43f5e');
    }
  } catch (e) {
    console.error('About 정보 로딩 실패:', e);
    setAboutKeyText(dbmsEl, 'settings.about_needs_check', '확인 필요');
    setAboutVersionLoadError(dashEl, latestEl, stateEl, 'settings.about_connection_error', '연결 오류');
    setAboutUpdateStatus(versionInfoEl, 'settings.about_update_status_failed', '업데이트 상태 확인 실패', '#f43f5e');
  }
}

let changelogStatus = 'idle';

async function loadChangelog() {
  const contentEl = document.getElementById('changelog-content');
  const loadingEl = document.getElementById('changelog-loading');
  if (!contentEl || !loadingEl) return;
  refreshGithubUpdateInfo();
  if (changelogStatus !== 'idle') return;

  changelogStatus = 'loading';
  loadingEl.style.display = 'block';
  contentEl.style.display = 'none';

  try {
    const [response, parser] = await Promise.all([
      fetch(new URL('../../api/media/changelog', import.meta.url), {cache: 'no-cache'}),
      ensureMarked().catch(() => null),
    ]);
    if (!response.ok) throw new Error(`Changelog request failed (${response.status})`);
    const text = await response.text();
    if (typeof parser?.parse === 'function') {
      setSafeHtml(contentEl, parser.parse(text), { profile: 'markdown' });
      changelogStatus = 'loaded';
    } else {
      const pre = document.createElement('pre');
      pre.style.whiteSpace = 'pre-wrap';
      pre.style.fontFamily = 'inherit';
      pre.textContent = text;
      contentEl.replaceChildren(pre);
    }
  } catch (error) {
    console.error('Changelog 로딩 실패:', error);
    const message = document.createElement('p');
    message.style.color = '#ef4444';
    message.textContent = i18n.t('settings.changelog_error') || '패치 노트를 불러오지 못했습니다.';
    contentEl.replaceChildren(message);
  } finally {
    if (changelogStatus !== 'loaded') changelogStatus = 'idle';
    loadingEl.style.display = 'none';
    contentEl.style.display = 'block';
  }
}

async function refreshGithubUpdateInfo() {
  const panel = document.getElementById('github-update-panel');
  const currentEl = document.getElementById('github-update-current');
  const latestEl = document.getElementById('github-update-latest');
  const statusEl = document.getElementById('github-update-status');
  const applyButton = document.querySelector('[data-role="github-update-start"]');
  if (!panel || !currentEl || !latestEl || !statusEl) return;
  if (window.currentUser?.role !== 'admin') {
    panel.style.display = 'none';
    return;
  }
  panel.style.display = 'block';
  setAboutKeyText(statusEl, 'settings.update_checking', 'GitHub 업데이트 확인 중...');
  if (applyButton) {
    applyButton.disabled = true;
    applyButton.style.display = 'none';
  }

  try {
    const response = await fetch('/api/media/about', {cache: 'no-store'});
    const data = await response.json();
    if (!response.ok || !data.success) throw serverUpdateError(data, 'settings.update_unavailable', 'GitHub 버전을 확인할 수 없습니다.');
    setAboutValueText(currentEl, `v${data.version?.dashboard || '?'}`);
    if (isRunnerManagedUpdate(data)) {
      // 적용 버튼은 위에서 끄고 숨긴 그대로 두고, 조회 실패·최신 버전 문구 대신 관리 주체를 알린다.
      githubUpdateInfo = null;
      showUpdatePanelRunnerManaged(latestEl, statusEl, data);
      return;
    }
    if (data.update?.reason === 'github_updates_disabled') {
      githubUpdateInfo = null;
      setAboutKeyText(latestEl, 'settings.update_latest_managed', '앱에서 확인하지 않음');
      setAboutKeyText(statusEl, 'settings.update_disabled', 'GitHub 업데이트가 꺼져 있습니다.');
      statusEl.style.color = 'var(--app-text-secondary)';
      return;
    }
    if (data.github_version?.dashboard) setAboutValueText(latestEl, `v${data.github_version.dashboard}`);
    else setAboutKeyText(latestEl, 'settings.update_latest_failed', '확인 실패');
    githubUpdateInfo = data.update?.can_update && data.github_version?.commit
      ? {version: data.github_version.dashboard, commit: data.github_version.commit}
      : null;
    if (githubUpdateInfo && applyButton) {
      applyButton.disabled = false;
      applyButton.style.display = 'inline-flex';
      setAboutKeyText(statusEl, 'settings.update_available', '새 업데이트를 설치할 수 있습니다.');
      statusEl.style.color = '#4ade80';
    } else {
      if (data.github_version?.dashboard) setAboutKeyText(statusEl, 'settings.update_not_available', '이 서버는 최신 버전입니다.');
      else setAboutKeyText(statusEl, 'settings.update_unavailable', 'GitHub 버전을 확인할 수 없습니다.');
      statusEl.style.color = 'var(--app-text-secondary)';
    }
  } catch (error) {
    githubUpdateInfo = null;
    // 서버가 준 문장만 그대로 보여 준다. 연결 오류·응답 해석 오류는 브라우저 영어 문장 대신 화면 언어 문구를 쓴다.
    if (error.fromServer) setAboutValueText(statusEl, error.message);
    else setAboutKeyText(statusEl, 'settings.update_unavailable', 'GitHub 버전을 확인할 수 없습니다.');
    if (latestEl.getAttribute('data-i18n') === 'common.loading') {
      setAboutKeyText(latestEl, 'settings.update_latest_failed', '확인 실패');
    }
    if (currentEl.getAttribute('data-i18n') === 'common.loading') setAboutValueText(currentEl, '-');
    statusEl.style.color = '#f87171';
  }
}

async function startGithubUpdate() {
  if (!githubUpdateInfo) {
    await refreshGithubUpdateInfo();
    if (!githubUpdateInfo) return;
  }
  const confirmText = userSettingsText(
    'settings.update_confirm',
    `GitHub v${githubUpdateInfo.version}을 이 서버에 적용합니다. 적용 중 BookOasis가 재시작됩니다. 진행할까요?`,
    {version: githubUpdateInfo.version}
  );
  if (!confirm(confirmText)) return;

  const applyButton = document.querySelector('[data-role="github-update-start"]');
  const statusEl = document.getElementById('github-update-status');
  if (applyButton) applyButton.disabled = true;
  if (statusEl) {
    setAboutKeyText(statusEl, 'settings.update_queued', '서버 업데이트 요청을 전달하고 있습니다...');
    statusEl.style.color = 'var(--app-text-secondary)';
  }
  try {
    const response = await fetch('/api/media/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(githubUpdateInfo)
    });
    const data = await response.json();
    if (!response.ok || !data.success) throw serverUpdateError(data, 'settings.update_start_failed', '서버 업데이트를 시작하지 못했습니다.');
    githubUpdatePollStartedAt = Date.now();
    pollGithubUpdateStatus(data.request_id);
  } catch (error) {
    if (statusEl) {
      if (error.fromServer) setAboutValueText(statusEl, error.message);
      else setAboutKeyText(statusEl, 'settings.update_start_failed', '서버 업데이트를 시작하지 못했습니다.');
      statusEl.style.color = '#f87171';
    }
    if (applyButton) applyButton.disabled = false;
  }
}

function userSettingsText(key, fallback, values = {}) {
  return window.i18n?.t(key, values, fallback) || fallback;
}

// 서버가 번역해 준 오류 문장을 쓰고, 끝의 문의 번호는 떼어 따로 한 번만 붙인다. 문장이 없으면 화면 언어의 기본 문구를 쓴다.
function updateFailureText(data, fallbackKey, fallback) {
  const reference = errorReference(data);
  const message = stripErrorReference(String(data?.error || ''), reference) || userSettingsText(fallbackKey, fallback);
  return reference
    ? `${message} (${userSettingsText('common.error_reference_label', '문의 번호')}: ${reference})`
    : message;
}

function serverUpdateError(data, fallbackKey, fallback) {
  const error = new Error(updateFailureText(data, fallbackKey, fallback));
  error.fromServer = true;
  return error;
}

function pollGithubUpdateStatus(requestId) {
  if (githubUpdatePollTimer) clearInterval(githubUpdatePollTimer);
  const statusEl = document.getElementById('github-update-status');
  const applyButton = document.querySelector('[data-role="github-update-start"]');
  const messages = {
    queued: ['settings.update_state_queued', '업데이트 대기 중...'],
    checking: ['settings.update_state_checking', 'GitHub와 서버 상태를 확인 중...'],
    waiting: ['settings.update_state_waiting', '진행 중인 스캔이 끝나기를 기다리는 중...'],
    downloading: ['settings.update_state_downloading', 'GitHub 소스를 내려받는 중...'],
    building: ['settings.update_state_building', '새 서버 이미지를 만드는 중...'],
    restarting: ['settings.update_state_restarting', 'BookOasis를 재시작하는 중...'],
    verifying: ['settings.update_state_verifying', '재시작 후 서버 상태를 확인 중...']
  };
  const poll = async () => {
    try {
      const response = await fetch(`/api/media/update/status?request_id=${encodeURIComponent(requestId)}`, {cache: 'no-store'});
      const data = await response.json();
      if (!response.ok || !data.success) throw serverUpdateError(data, 'settings.update_status_failed', '업데이트 상태를 확인하지 못했습니다.');
      const status = data.status || {};
      if (statusEl) {
        if (status.message) setAboutValueText(statusEl, status.message);
        else if (messages[status.state]) setAboutKeyText(statusEl, ...messages[status.state]);
        else setAboutKeyText(statusEl, 'settings.update_in_progress', '서버 업데이트 중...');
        statusEl.style.color = status.state === 'failed' ? '#f87171' : 'var(--app-text-secondary)';
      }
      if (status.state === 'complete') {
        clearInterval(githubUpdatePollTimer);
        githubUpdatePollTimer = null;
        if (statusEl) {
          if (status.message) setAboutValueText(statusEl, status.message);
          else setAboutKeyText(statusEl, 'settings.update_done_reload', '업데이트가 완료되어 화면을 새로고침합니다.');
          statusEl.style.color = '#4ade80';
        }
        setTimeout(() => window.location.reload(), 2500);
      } else if (status.state === 'failed') {
        clearInterval(githubUpdatePollTimer);
        githubUpdatePollTimer = null;
        if (applyButton) applyButton.disabled = false;
      }
    } catch (_) {
      if (Date.now() - githubUpdatePollStartedAt > 180000 && statusEl) {
        setAboutKeyText(statusEl, 'settings.update_still_waiting', '업데이트 작업 응답을 기다리는 중입니다. 잠시 후 다시 확인해 주세요.');
      }
    }
  };
  poll();
  githubUpdatePollTimer = setInterval(poll, 3000);
}

// 뷰어 여백 설정 로드
function loadViewerSettings() {
  const padTop = localStorage.getItem('viewer_padding_top') || '40';
  const padBottom = localStorage.getItem('viewer_padding_bottom') || '60';
  const padLeft = localStorage.getItem('viewer_padding_left') || '20';
  const padRight = localStorage.getItem('viewer_padding_right') || '20';

  const removeGapInput = document.getElementById('setting-remove-2page-center-gap');
  if (removeGapInput) {
    removeGapInput.checked = (localStorage.getItem('remove_2page_center_gap') === '1');
  }

  const topInput = document.getElementById('setting-viewer-padding-top');
  const bottomInput = document.getElementById('setting-viewer-padding-bottom');
  const leftInput = document.getElementById('setting-viewer-padding-left');
  const rightInput = document.getElementById('setting-viewer-padding-right');

  if (topInput) {
    topInput.value = padTop;
    document.getElementById('setting-viewer-padding-top-val').innerText = padTop;
  }
  if (bottomInput) {
    bottomInput.value = padBottom;
    document.getElementById('setting-viewer-padding-bottom-val').innerText = padBottom;
  }
  if (leftInput) {
    leftInput.value = padLeft;
    document.getElementById('setting-viewer-padding-left-val').innerText = padLeft;
  }
  if (rightInput) {
    rightInput.value = padRight;
    document.getElementById('setting-viewer-padding-right-val').innerText = padRight;
  }
}

// 뷰어 여백 설정 저장
function submitViewerSettings(event) {
  console.log('[Settings-Viewer] submitViewerSettings triggered');
  if (event) event.preventDefault();
  try {
    const removeGapInput = document.getElementById('setting-remove-2page-center-gap');
    if (removeGapInput) {
      localStorage.setItem('remove_2page_center_gap', removeGapInput.checked ? '1' : '0');
      console.log(`[Settings-Viewer] Saved remove_2page_center_gap: ${removeGapInput.checked ? '1' : '0'}`);
    }

    const padTop = document.getElementById('setting-viewer-padding-top').value;
    const padBottom = document.getElementById('setting-viewer-padding-bottom').value;
    const padLeft = document.getElementById('setting-viewer-padding-left').value;
    const padRight = document.getElementById('setting-viewer-padding-right').value;
    console.log(`[Settings-Viewer] Read Novel Padding from Form: Top=${padTop}, Bottom=${padBottom}, Left=${padLeft}, Right=${padRight}`);

    localStorage.setItem('viewer_padding_top', padTop);
    localStorage.setItem('viewer_padding_bottom', padBottom);
    localStorage.setItem('viewer_padding_left', padLeft);
    localStorage.setItem('viewer_padding_right', padRight);
    console.log('[Settings-Viewer] Saved Novel padding values to localStorage');

    // 실시간 뷰어 여백 즉시 반영을 위해 통합 함수 대리 호출
    if (typeof window.applyViewerPaddingRealtime === 'function') {
      window.applyViewerPaddingRealtime('novel', 'top', padTop);
      window.applyViewerPaddingRealtime('novel', 'bottom', padBottom);
      window.applyViewerPaddingRealtime('novel', 'left', padLeft);
      window.applyViewerPaddingRealtime('novel', 'right', padRight);
      console.log('[Settings-Viewer] Realtime styles applied via applyViewerPaddingRealtime');
    }

    alert(window.i18n && window.i18n.t ? window.i18n.t('settings.viewer_settings_saved') || '뷰어 여백 설정이 저장되었습니다!' : '뷰어 여백 설정이 저장되었습니다!');
  } catch (e) {
    console.error('[Settings-Viewer] Error occurred inside submitViewerSettings:', e);
  }
}

if (!window.__viewerSettingsDelegationBound) {
  document.addEventListener('submit', (event) => {
    const form = event && event.target;
    if (!form || form.id !== 'settings-viewer-form') return;
    submitViewerSettings(event);
  }, true);

  document.addEventListener('input', (event) => {
    const target = event && event.target;
    if (!target || !(target.matches instanceof Function)) return;
    if (!target.matches('[data-role="viewer-padding-range"]')) return;

    const labelId = target.getAttribute('data-target-label');
    const labelEl = labelId ? document.getElementById(labelId) : null;
    if (labelEl) {
      labelEl.innerText = target.value;
    }
  }, true);

  window.__viewerSettingsDelegationBound = true;
}
