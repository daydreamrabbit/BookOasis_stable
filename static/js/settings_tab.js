// settings_tab.js - 환경설정 제어 통합 엔트리포인트 및 프록시 모듈
import { applySettingsToUI, loadInitialSystemSettings, loadGeneralSettings, submitGeneralSettings, loadMySettings, submitMySettings } from './settings/general.js';
import { loadPluginsSettings } from './settings/plugins.js?rev=20260921-plugin-settings-account-sync-v6';
import { initReportsTab, loadReportList, loadReportDetail } from './settings/reports.js';
import { loadUsersList } from './settings/users.js?rev=20261122-role-management-v1';
import { loadPermissionsMatrix } from './settings/permissions.js?rev=20260921-admin-permissions-v1';
import { loadQueueStatus } from './settings/queue.js';
import { openMetadataHistory, stopMetadataHistory } from './settings/metadata_history.js';
import { loadMcpPendingChanges } from './settings/mcp_pending.js';
import { loadExternalDomainsSettings } from './settings/external_domains.js';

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

    const btn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('.settings-tab-btn[data-settings-tab]')
      : null;
    if (!btn) return;

    event.preventDefault();
    const tabId = btn.getAttribute('data-settings-tab') || 'about';
    switchSettingsTab(tabId);
  }, true);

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
}

async function refreshScheduleTabData() {
  if (!isScheduleTabVisible()) return;
  if (scheduleRefreshPending) return scheduleRefreshPending;
  const requests = [];
  if (window.refreshLibraryScheduleStatuses) {
    requests.push(window.refreshLibraryScheduleStatuses());
  } else if (window.loadLibrarySchedules) {
    requests.push(window.loadLibrarySchedules());
  }
  if (window.loadQueueStatus) {
    requests.push(window.loadQueueStatus());
  }
  scheduleRefreshPending = Promise.allSettled(requests);
  try { await scheduleRefreshPending; }
  finally { scheduleRefreshPending = null; }
}

window.addEventListener('bookoasis:view-changing', event => {
  if (event.detail?.viewName !== 'settings') {
    stopScheduleRefresh();
    stopMetadataHistory();
  }
});

function setAboutUpdateStatus(versionInfoEl, messageKey, fallbackText, color) {
  if (!versionInfoEl) return;
  versionInfoEl.textContent = i18n.t(messageKey) || fallbackText;
  versionInfoEl.style.color = color;
}

function setAboutVersionLoadError(dashEl, latestEl, stateEl, messageKey, fallbackText) {
  const text = i18n.t(messageKey) || fallbackText;
  dashEl.textContent = text;
  stateEl.textContent = i18n.t('common.error') || '오류';
  if (latestEl) latestEl.textContent = text;
}

// 관리자 전용 설정 탭 목록. switchSettingsTab()의 접근 차단과 applySettingsTabAccessControl()의
// 탭 버튼 노출 여부가 이 목록 하나를 공유한다 - 둘이 따로 놀면 "버튼은 보이는데 눌러보면
// 차단"되거나 반대로 "버튼은 없는데 URL 직접 조작하면 열림" 같은 불일치가 생긴다.
export const ADMIN_ONLY_SETTINGS_TABS = ['schedule', 'metadata-history', 'general', 'plugins', 'reports', 'trash', 'users', 'permissions', 'mcp-pending', 'external-domains'];
const SETTINGS_TAB_STORAGE_KEY = 'bookoasis:settings:activeTab';

function isAdminUser() {
  return !!(window.currentUser && window.currentUser.role === 'admin');
}

function defaultSettingsTab() {
  return isAdminUser() ? 'schedule' : 'my';
}

function isAccessibleSettingsTab(tabId) {
  if (tabId === 'viewer') return false; // Use the reader's live appearance/margin controls.
  if (!tabId || !document.getElementById(`settings-tab-${tabId}`)) return false;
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

// 관리자가 아니면 관리자 전용 탭 버튼 자체를 화면에서 숨긴다 (비활성화 표시가 아니라 노출 차단).
export function applySettingsTabAccessControl() {
  const isAdmin = isAdminUser();
  document.querySelectorAll('.settings-tab-btn[data-settings-tab]').forEach((btn) => {
    const tabId = btn.getAttribute('data-settings-tab');
    if (ADMIN_ONLY_SETTINGS_TABS.includes(tabId)) {
      btn.style.display = isAdmin ? '' : 'none';
    }
  });
}

// 환경설정 내부 탭 전환 함수
export function switchSettingsTab(tabId) {
  if (tabId === 'viewer') tabId = 'my';
  initSettingsTabDelegation();
  // 일반 사용자는 어드민 전용 탭에 접근하지 못하도록 차단 및 'about'으로 우회
  // (버튼 자체는 applySettingsTabAccessControl()이 이미 숨기지만, URL 직접 조작 등
  // 버튼을 거치지 않는 호출에 대비해 여기서도 한 번 더 막는다)
  const isAdmin = isAdminUser();

  if (!isAdmin && ADMIN_ONLY_SETTINGS_TABS.includes(tabId)) {
    console.warn(`[Settings-Tab] Access denied for tab '${tabId}'. Redirecting to 'about'...`);
    switchSettingsTab(defaultSettingsTab());
    return;
  }

  if (!isAccessibleSettingsTab(tabId)) {
    tabId = defaultSettingsTab();
  }

  console.log(`[Settings-Tab] Switching to settings tab: ${tabId}`);
  
  // 1. 모든 탭 버튼 active 클래스 해제
  document.querySelectorAll('.settings-tab-btn').forEach(btn => {
    btn.classList.remove('active');
  });
  
  // 2. 모든 탭 콘텐츠 숨기기
  document.querySelectorAll('.settings-tab-content').forEach(content => {
    content.style.display = 'none';
    content.classList.remove('active');
  });
  
  // 3. 대상 탭 활성화 및 표시
  const targetContent = document.getElementById(`settings-tab-${tabId}`);
  if (targetContent) {
    targetContent.style.display = 'flex';
    targetContent.classList.add('active');
  }
  
  // 4. 활성화된 버튼 표시
  const activeBtn = Array.from(document.querySelectorAll('.settings-tab-btn')).find(btn => {
    return btn.getAttribute('data-settings-tab') === tabId;
  });
  if (activeBtn) {
    activeBtn.classList.add('active');
  }

  rememberSettingsTab(tabId);

  // 5. 각 탭 데이터 조회 로드
  if (tabId === 'general') {
    loadGeneralSettings();
  } else if (tabId === 'my') {
    loadMySettings();
  } else if (tabId === 'viewer') {
    loadViewerSettings();
  } else if (tabId === 'plugins') {
    loadPluginsSettings();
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
  } else if (tabId === 'schedule') {
    refreshScheduleTabData();
    if (!window.queueRefreshInterval && (window.loadQueueStatus || window.loadLibrarySchedules)) {
      window.queueRefreshInterval = setInterval(refreshScheduleTabData, 5000);
    }
  }

  // Handle queue refresh interval clearing if leaving schedule tab
  if (tabId !== 'metadata-history') stopMetadataHistory();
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
      dashEl.textContent = `v${data.version.dashboard}`;
      dashEl.removeAttribute('data-i18n');
      if (dbmsEl) dbmsEl.textContent = data.version.dbms || '확인 필요';
      stateEl.textContent = data.version.state;

      if (latestEl) {
        if (data.github_version && data.github_version.dashboard) {
          latestEl.textContent = `v${data.github_version.dashboard}`;
        } else {
          latestEl.textContent = i18n.t('settings.about_load_failed') || '불러오기 실패';
        }
      }

      if (versionInfoEl && data.update) {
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
            '#94a3b8'
          );
        }
      }
      await refreshGithubUpdateInfo(data);
    } else {
      if (dbmsEl) dbmsEl.textContent = '확인 필요';
      setAboutVersionLoadError(dashEl, latestEl, stateEl, 'settings.about_load_failed', '불러오기 실패');
      setAboutUpdateStatus(versionInfoEl, 'settings.about_update_status_failed', '업데이트 상태 확인 실패', '#f43f5e');
    }
  } catch (e) {
    console.error('About 정보 로딩 실패:', e);
    if (dbmsEl) dbmsEl.textContent = '확인 필요';
    setAboutVersionLoadError(dashEl, latestEl, stateEl, 'settings.about_connection_error', '연결 오류');
    setAboutUpdateStatus(versionInfoEl, 'settings.about_update_status_failed', '업데이트 상태 확인 실패', '#f43f5e');
    await refreshGithubUpdateInfo();
  }
}

// 업데이트 내역 (Changelog) 탭 로딩
async function loadChangelog() {
  const contentEl = document.getElementById('changelog-content');
  const loadingEl = document.getElementById('changelog-loading');
  if (!contentEl || !loadingEl) return;
  if (contentEl.innerHTML.trim() !== '') return; // 이미 로딩됨

  loadingEl.style.display = 'block';
  contentEl.style.display = 'none';

  try {
    const res = await fetch('/api/media/changelog', {cache: 'no-store'});
    if (res.ok) {
      const data = await res.json();
      if (!data.success || typeof data.content !== 'string') throw new Error(data.error || '패치 노트를 불러오지 못했습니다.');
      const text = data.content;
      // marked.js를 통해 렌더링
      if (typeof marked !== 'undefined') {
        contentEl.innerHTML = marked.parse(text);
      } else {
        // Fallback for raw text
        contentEl.innerHTML = `<pre style="white-space: pre-wrap; font-family: inherit;">${text}</pre>`;
      }
    } else {
      contentEl.innerHTML = `<p style="color: #ef4444;">${i18n.t('settings.changelog_error') || '패치 노트를 불러오지 못했습니다. (서버 응답 오류)'}</p>`;
    }
  } catch (e) {
    console.error('Changelog 로딩 실패:', e);
    contentEl.innerHTML = `<p style="color: #ef4444;">${i18n.t('settings.changelog_error') || '패치 노트를 불러오지 못했습니다. (네트워크 오류)'}</p>`;
  } finally {
    loadingEl.style.display = 'none';
    contentEl.style.display = 'block';
  }
}

async function refreshGithubUpdateInfo(loadedData = null) {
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
  statusEl.textContent = userSettingsText('settings.update_checking', 'GitHub 업데이트 확인 중...');
  if (applyButton) {
    applyButton.disabled = true;
    applyButton.style.display = 'none';
  }

  try {
    let data = loadedData;
    if (!data) {
      const response = await fetch('/api/media/about', {cache: 'no-store'});
      data = await response.json();
      if (!response.ok || !data.success) throw new Error(data.error || '버전 정보를 불러오지 못했습니다.');
    }
    if (!data.success) throw new Error(data.error || '버전 정보를 불러오지 못했습니다.');
    currentEl.textContent = `v${data.version?.dashboard || '?'}`;
    latestEl.textContent = data.github_version?.dashboard ? `v${data.github_version.dashboard}` : '확인 실패';
    githubUpdateInfo = data.update?.can_update && data.github_version?.commit
      ? {version: data.github_version.dashboard, commit: data.github_version.commit}
      : null;
    if (githubUpdateInfo && applyButton) {
      applyButton.disabled = false;
      applyButton.style.display = 'inline-flex';
      statusEl.textContent = userSettingsText('settings.update_available', '새 업데이트를 설치할 수 있습니다.');
      statusEl.style.color = '#4ade80';
    } else {
      statusEl.textContent = data.github_version?.dashboard
        ? userSettingsText('settings.update_not_available', '이 서버는 최신 버전입니다.')
        : userSettingsText('settings.update_unavailable', 'GitHub 버전을 확인할 수 없습니다.');
      statusEl.style.color = 'var(--app-text-muted)';
    }
  } catch (error) {
    githubUpdateInfo = null;
    statusEl.textContent = error.message || userSettingsText('settings.update_unavailable', 'GitHub 버전을 확인할 수 없습니다.');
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
    statusEl.textContent = userSettingsText('settings.update_queued', '서버 업데이트 요청을 전달하고 있습니다...');
    statusEl.style.color = 'var(--app-text-muted)';
  }
  try {
    const response = await fetch('/api/media/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(githubUpdateInfo)
    });
    const data = await response.json();
    if (!response.ok || !data.success) throw new Error(data.error || '서버 업데이트를 시작하지 못했습니다.');
    githubUpdatePollStartedAt = Date.now();
    pollGithubUpdateStatus(data.request_id);
  } catch (error) {
    if (statusEl) {
      statusEl.textContent = error.message || '서버 업데이트를 시작하지 못했습니다.';
      statusEl.style.color = '#f87171';
    }
    if (applyButton) applyButton.disabled = false;
  }
}

function userSettingsText(key, fallback, values = {}) {
  return window.i18n?.t(key, values, fallback) || fallback;
}

function pollGithubUpdateStatus(requestId) {
  if (githubUpdatePollTimer) clearInterval(githubUpdatePollTimer);
  const statusEl = document.getElementById('github-update-status');
  const applyButton = document.querySelector('[data-role="github-update-start"]');
  const messages = {
    queued: '업데이트 대기 중...', checking: 'GitHub와 서버 상태를 확인 중...',
    waiting: '진행 중인 스캔이 끝나기를 기다리는 중...', downloading: 'GitHub 소스를 내려받는 중...',
    building: '새 서버 이미지를 만드는 중...', restarting: 'BookOasis를 재시작하는 중...',
    verifying: '재시작 후 서버 상태를 확인 중...'
  };
  const poll = async () => {
    try {
      const response = await fetch(`/api/media/update/status?request_id=${encodeURIComponent(requestId)}`, {cache: 'no-store'});
      const data = await response.json();
      if (!response.ok || !data.success) throw new Error(data.error || '업데이트 상태를 확인하지 못했습니다.');
      const status = data.status || {};
      if (statusEl) {
        statusEl.textContent = status.message || messages[status.state] || '서버 업데이트 중...';
        statusEl.style.color = status.state === 'failed' ? '#f87171' : 'var(--app-text-muted)';
      }
      if (status.state === 'complete') {
        clearInterval(githubUpdatePollTimer);
        githubUpdatePollTimer = null;
        if (statusEl) {
          statusEl.textContent = status.message || '업데이트가 완료되어 화면을 새로고침합니다.';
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
        statusEl.textContent = '업데이트 작업 응답을 기다리는 중입니다. 잠시 후 다시 확인해 주세요.';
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
