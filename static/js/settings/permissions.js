// static/js/settings/permissions.js – 권한 관리 탭 모듈
import { errorReference, stripErrorReference } from '../app_state.js';

let permissionSessionData = null;

// 화면 언어의 문구. i18n이 아직 없거나 키가 없으면 한국어 기본 문구를 쓴다.
// 번역이 없으면(키를 그대로 돌려주는 경우 포함) 기본 문구를 쓴다.
function permText(key, fallback, values = {}) {
  const text = window.i18n?.t(key, values, fallback);
  return text && text !== key ? text : fallback;
}

// 실패 알림 한 덩어리. 서버가 번역해 보낸 문구 끝의 문의 번호를 떼고, 번호는 따로 한 줄에 한 번만 적는다.
function permissionFailureText(data) {
  const reference = errorReference(data);
  const detail = stripErrorReference(data?.error, reference) || permText('common.error', '오류');
  const message = permText('settings.perm_change_failed', `권한을 변경하지 못했습니다: ${detail}`, { error: detail });
  return reference ? `${message}\n${permText('common.error_reference_label', '문의 번호')}: ${reference}` : message;
}

function alertPermissionFailure(data) {
  alert(permissionFailureText(data));
}

function alertPermissionNetworkError() {
  alert(permText('settings.perm_network_error', '서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.'));
}

// 역할 코드(admin/user)를 화면 언어의 이름으로 바꾼다. 모르는 값은 그대로 보여 준다.
function roleLabel(role) {
  if (role === 'admin') return permText('settings.user_role_admin', '관리자');
  if (role === 'user') return permText('settings.user_role_user', '일반 사용자');
  return String(role ?? '');
}

// 서버의 응답이 JSON이 아니어도(프록시 오류 페이지 등) 같은 실패 알림으로 이어지게 한다.
async function readPermissionJson(res) {
  try {
    return await res.json();
  } catch (_) {
    return { success: false, error: '', http_status: res.status };
  }
}
let activePermissionSession = 'general';

function syncCurrentUserPermission(userId, field, value) {
  if (String(window.currentUser?.id || '') !== String(userId || '')) return;
  window.currentUser[field] = value;
  if (window.applyLibraryTypeToggleVisibility) window.applyLibraryTypeToggleVisibility();
}

// 체크박스 하나에서 /update, /bulk-update 등에 보낼 change 페이로드를 만든다
// (기존 개별 change 핸들러의 파싱 로직과 동일 - dbType==='plugin'이면 문자열 ID 그대로 유지)
function buildPermissionChangeFromCheckbox(chk, hasAccess) {
  const userIdRaw = chk.getAttribute('data-user-id');
  const libraryIdRaw = chk.getAttribute('data-library-id');
  const dbType = chk.getAttribute('data-db-type');

  const parsedUserId = parseInt(userIdRaw, 10);
  if (!Number.isFinite(parsedUserId)) return null;

  let payloadLibraryId;
  if (dbType === 'plugin') {
    payloadLibraryId = (libraryIdRaw || '').trim();
    if (!payloadLibraryId) return null;
  } else {
    const parsedLibraryId = parseInt(libraryIdRaw, 10);
    if (!Number.isFinite(parsedLibraryId)) return null;
    payloadLibraryId = parsedLibraryId;
  }

  return { user_id: parsedUserId, library_id: payloadLibraryId, has_access: hasAccess, target_db: dbType };
}

// entries: [{ chk, hasAccess, prevChecked }] - 여러 체크박스 변경을 요청 1건으로 묶어 전송하고,
// 실패한 항목만 되돌린다 (행/열 전체선택, 권한 복사가 공통으로 사용).
async function sendBulkPermissionChanges(entries) {
  const changes = [];
  const validEntries = [];
  entries.forEach(entry => {
    const change = buildPermissionChangeFromCheckbox(entry.chk, entry.hasAccess);
    if (change) {
      changes.push(change);
      validEntries.push(entry);
    }
  });
  if (!changes.length) return;

  try {
    const res = await fetch('/api/admin/permissions/bulk-update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ changes })
    });
    const data = await readPermissionJson(res);
    if (!res.ok || !data.success) {
      validEntries.forEach(entry => { entry.chk.checked = entry.prevChecked; });
      alertPermissionFailure(data);
      return;
    }
    const errors = data.errors || [];
    if (errors.length) {
      errors.forEach(err => {
        const entry = validEntries[err.index];
        if (entry) entry.chk.checked = entry.prevChecked;
      });
      alert(permText('settings.perm_bulk_partial', `${errors.length}건을 바꾸지 못했습니다. (바꾼 항목 ${data.applied || 0}건)`,
        { failed: errors.length, applied: data.applied || 0 }));
    }
  } catch (err) {
    validEntries.forEach(entry => { entry.chk.checked = entry.prevChecked; });
    alertPermissionNetworkError();
  }
}

// 체크박스 목록을 받아 전체선택/해제 상태를 뒤집고, 실제로 바뀐 것만 모아 배치 전송
function togglePermissionCheckboxGroup(checkboxes) {
  const list = Array.from(checkboxes);
  if (!list.length) return;
  const shouldCheck = !list.every(chk => chk.checked);

  const entries = [];
  list.forEach(chk => {
    if (chk.checked === shouldCheck) return;
    entries.push({ chk, hasAccess: shouldCheck, prevChecked: chk.checked });
    chk.checked = shouldCheck;
  });
  if (entries.length) sendBulkPermissionChanges(entries);
}

function closeCopyPermissionPanel() {
  document.querySelectorAll('.permission-copy-panel').forEach(p => p.remove());
}

function openCopyPermissionPanel(triggerBtn) {
  closeCopyPermissionPanel();

  const sourceUserId = triggerBtn.getAttribute('data-user-id');
  const table = triggerBtn.closest('table');
  if (!table || !permissionSessionData) return;

  const users = (permissionSessionData.users || [])
    .filter(u => String(u.id) !== String(sourceUserId));
  if (!users.length) return;

  const panel = document.createElement('div');
  panel.className = 'permission-copy-panel';
  panel.style.cssText = 'position:absolute; z-index:1000; background: rgba(20,22,30,0.98); border:1px solid rgba(255,255,255,0.15); border-radius:8px; padding:0.75rem; box-shadow:0 8px 24px rgba(0,0,0,0.4); min-width:200px; max-height:260px; overflow-y:auto;';

  const rect = triggerBtn.getBoundingClientRect();
  panel.style.top = `${rect.bottom + window.scrollY + 4}px`;
  panel.style.left = `${rect.left + window.scrollX}px`;

  const listHTML = users.map(u => `
    <label style="display:flex; align-items:center; gap:0.4rem; padding:0.2rem 0; color: var(--app-text-primary); font-size:0.85rem; cursor:pointer;">
      <input type="checkbox" class="permission-copy-target" value="${escapeMenuAccessText(u.id)}">
      <span>${escapeMenuAccessText(u.username)}</span>
    </label>
  `).join('');

  panel.setAttribute('role', 'group');
  panel.setAttribute('aria-label', permText('settings.perm_copy_target', '권한을 복사할 사용자'));
  panel.innerHTML = `
    <div style="font-size:0.78rem; font-weight:700; margin-bottom:0.5rem; color: var(--app-text-primary);">${escapeMenuAccessText(permText('settings.perm_copy_target', '권한을 복사할 사용자'))}</div>
    ${listHTML}
    <button type="button" class="permission-copy-apply" style="margin-top:0.6rem; width:100%; padding:0.4rem; border-radius:6px; border:none; background: var(--app-accent, #a855f7); color: var(--app-accent-contrast, #fff); font-weight:700; cursor:pointer;">${escapeMenuAccessText(permText('settings.perm_copy_apply', '적용'))}</button>
  `;

  document.body.appendChild(panel);

  panel.querySelector('.permission-copy-apply').addEventListener('click', () => {
    const targetIds = Array.from(panel.querySelectorAll('.permission-copy-target:checked')).map(chk => chk.value);
    closeCopyPermissionPanel();
    if (!targetIds.length) return;
    applyPermissionCopy(table, sourceUserId, targetIds);
  });
}

function applyPermissionCopy(table, sourceUserId, targetUserIds) {
  const sourceCheckboxes = table.querySelectorAll(`.permission-chk-category[data-user-id="${sourceUserId}"]`);
  const entries = [];

  sourceCheckboxes.forEach(sourceChk => {
    const libraryId = sourceChk.getAttribute('data-library-id');
    const dbType = sourceChk.getAttribute('data-db-type');
    const hasAccess = sourceChk.checked;

    targetUserIds.forEach(targetUserId => {
      const targetChk = table.querySelector(
        `.permission-chk-category[data-user-id="${targetUserId}"][data-library-id="${libraryId}"][data-db-type="${dbType}"]`
      );
      if (!targetChk || targetChk.disabled || targetChk.checked === hasAccess) return;
      entries.push({ chk: targetChk, hasAccess, prevChecked: targetChk.checked });
      targetChk.checked = hasAccess;
    });
  });

  if (entries.length) {
    sendBulkPermissionChanges(entries);
  } else {
    alert(permText('settings.perm_no_change', '바꿀 항목이 없습니다. 이미 같은 권한입니다.'));
  }
}

function applyPermissionUserFilter(input) {
  const panel = input.closest('.permission-session-panel');
  const table = panel && panel.querySelector('table');
  if (!table) return;
  const term = input.value.trim().toLowerCase();

  table.querySelectorAll('th[data-username], td[data-username]').forEach(cell => {
    const match = !term || (cell.getAttribute('data-username') || '').toLowerCase().includes(term);
    cell.style.display = match ? '' : 'none';
  });
}

function applyPermissionCategoryFilter(input) {
  const panel = input.closest('.permission-session-panel');
  const table = panel && panel.querySelector('table');
  if (!table) return;
  const term = input.value.trim().toLowerCase();

  table.querySelectorAll('tbody tr[data-category-name]').forEach(row => {
    const match = !term || (row.getAttribute('data-category-name') || '').toLowerCase().includes(term);
    row.style.display = match ? '' : 'none';
  });
}

function initPermissionDelegation() {
  if (window.__permissionDelegationBound) return;

  document.addEventListener('click', (event) => {
    const tabButton = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('.permission-session-tab[data-permission-session]')
      : null;
    if (!tabButton) return;

    event.preventDefault();
    const sessionId = tabButton.getAttribute('data-permission-session') || 'general';
    switchPermissionSessionTab(sessionId);
  }, true);

  document.addEventListener('click', (event) => {
    const colToggleBtn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('.permission-col-toggle-all')
      : null;
    if (colToggleBtn) {
      event.preventDefault();
      const userId = colToggleBtn.getAttribute('data-user-id');
      const table = colToggleBtn.closest('table');
      if (table) {
        togglePermissionCheckboxGroup(table.querySelectorAll(`.permission-chk-category[data-user-id="${userId}"]:not(:disabled)`));
      }
      return;
    }

    const rowToggleBtn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('.permission-row-toggle-all')
      : null;
    if (rowToggleBtn) {
      event.preventDefault();
      const libraryId = rowToggleBtn.getAttribute('data-library-id');
      const dbType = rowToggleBtn.getAttribute('data-db-type');
      const table = rowToggleBtn.closest('table');
      if (table) {
        togglePermissionCheckboxGroup(table.querySelectorAll(`.permission-chk-category[data-library-id="${libraryId}"][data-db-type="${dbType}"]:not(:disabled)`));
      }
      return;
    }

    const copyBtn = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('.permission-copy-btn')
      : null;
    if (copyBtn) {
      event.preventDefault();
      event.stopPropagation();
      openCopyPermissionPanel(copyBtn);
      return;
    }

    const openPanel = document.querySelector('.permission-copy-panel');
    if (openPanel && !openPanel.contains(event.target)) {
      closeCopyPermissionPanel();
    }
  }, true);

  // 언어를 바꾸면 그려 둔 표(역할 이름, 등급 이름, 버튼 문구)를 새 언어로 다시 그린다. 체크 상태가 바뀌었을 수 있으므로 다시 조회한다.
  window.addEventListener('bookoasis_language_changed', () => {
    if (permissionSessionData && document.getElementById('permissions-table-body')) loadPermissionsMatrix();
  });

  document.addEventListener('input', (event) => {
    if (event.target && event.target.classList && event.target.classList.contains('permission-user-filter')) {
      applyPermissionUserFilter(event.target);
    } else if (event.target && event.target.classList && event.target.classList.contains('permission-category-filter')) {
      applyPermissionCategoryFilter(event.target);
    }
  }, true);

  window.__permissionDelegationBound = true;
}

export async function loadPermissionsMatrix() {
  initPermissionDelegation();
  const generalHeaderRow = document.getElementById('permissions-table-header');
  const generalBody = document.getElementById('permissions-table-body');
  const adultBody = document.getElementById('permissions-adult-table-body');
  const audiobookHeaderRow = document.getElementById('permissions-audiobook-table-header');
  const audiobookBody = document.getElementById('permissions-audiobook-table-body');
  const videoHeaderRow = document.getElementById('permissions-video-table-header');
  const videoBody = document.getElementById('permissions-video-table-body');
  const downloadBody = document.getElementById('permissions-download-table-body');
  const audiobookAccessBody = document.getElementById('permissions-audiobook-access-table-body');
  const videoAccessBody = document.getElementById('permissions-video-access-table-body');
  const contentRatingBody = document.getElementById('permissions-content-rating-table-body');
  if (!generalHeaderRow || !generalBody || !adultBody || !audiobookHeaderRow || !audiobookBody || !videoHeaderRow || !videoBody || !downloadBody || !contentRatingBody) return;

  const tLoading = escapeMenuAccessText(permText('common.loading', '불러오는 중...'));
  const tError = permText('common.error', '오류');

  generalHeaderRow.innerHTML = `<th style="padding:1rem; text-align:center;">${tLoading}</th>`;
  audiobookHeaderRow.innerHTML = `<th style="padding:1rem; text-align:center;">${tLoading}</th>`;
  videoHeaderRow.innerHTML = `<th style="padding:1rem; text-align:center;">${tLoading}</th>`;
  generalBody.innerHTML = '';
  adultBody.innerHTML = '';
  audiobookBody.innerHTML = '';
  videoBody.innerHTML = '';
  downloadBody.innerHTML = '';
  contentRatingBody.innerHTML = '';

  try {
    const res = await fetch('/api/admin/permissions');
    const data = await readPermissionJson(res);

    if (!data.success) {
      // 서버 문구는 이스케이프해서 넣고, 문의 번호는 문구 끝에서 떼어 한 번만 적는다.
      const reference = errorReference(data);
      const detail = escapeMenuAccessText(stripErrorReference(data.error, reference));
      const refLine = reference
        ? `<div class="app-state__ref">${escapeMenuAccessText(permText('common.error_reference_label', '문의 번호'))}: <span class="app-state__ref-id" translate="no">${escapeMenuAccessText(reference)}</span></div>`
        : '';
      const cell = `<th style="padding:1rem; color:var(--app-text-primary);" role="alert">${escapeMenuAccessText(tError)}: ${detail}${refLine}</th>`;
      generalHeaderRow.innerHTML = cell;
      audiobookHeaderRow.innerHTML = cell.replace(' role="alert"', '');
      videoHeaderRow.innerHTML = cell.replace(' role="alert"', '');
      return;
    }

    permissionSessionData = data;

    const users = data.users || [];
    const generalMatrix = data.matrices?.general || { categories: [], permissions: {} };
    const audiobookMatrix = data.matrices?.audiobook || { categories: [], permissions: {} };
    const videoMatrix = data.matrices?.video || { categories: [], permissions: {} };

    renderMatrixHeader(generalHeaderRow, users);
    renderMatrixHeader(audiobookHeaderRow, users);
    renderMatrixHeader(videoHeaderRow, users);
    generalBody.innerHTML = renderMatrixBody(users, generalMatrix.categories, generalMatrix.permissions, 'general');
    audiobookBody.innerHTML = renderMatrixBody(users, audiobookMatrix.categories, audiobookMatrix.permissions, 'audiobook');
    videoBody.innerHTML = renderMatrixBody(users, videoMatrix.categories, videoMatrix.permissions, 'video');
    adultBody.innerHTML = renderAdultBody(users);
    if (audiobookAccessBody) audiobookAccessBody.innerHTML = renderMenuAccessBody(users, 'has_audiobook_access', 'audiobook', 'settings.perm_col_audiobook_access');
    if (videoAccessBody) videoAccessBody.innerHTML = renderMenuAccessBody(users, 'has_video_access', 'video', 'settings.perm_col_video_access');
    downloadBody.innerHTML = renderDownloadBody(users);
    contentRatingBody.innerHTML = renderContentRatingBody(users);

    bindPermissionEvents();
    switchPermissionSessionTab(activePermissionSession);
  } catch (err) {
    const tServerErr = window.i18n ? window.i18n.t('settings.users_server_error') : '서버 요청 중 오류가 발생했습니다.';
    generalHeaderRow.innerHTML = `<th style="padding:1rem; color:#ef4444;">${tServerErr}</th>`;
    audiobookHeaderRow.innerHTML = `<th style="padding:1rem; color:#ef4444;">${tServerErr}</th>`;
    videoHeaderRow.innerHTML = `<th style="padding:1rem; color:#ef4444;">${tServerErr}</th>`;
    console.error(err);
  }
}

// 탭 이름은 템플릿의 data-i18n이 화면 언어로 정한다. 서버의 sessions[].title(한국어)은 쓰지 않는다.

// 머리 줄의 문구는 화면 언어로 그린다. 사용자 이름은 서버 값이므로 이스케이프한다.
function renderMatrixHeader(headerRow, users) {
  const toggleAll = escapeMenuAccessText(permText('settings.perm_toggle_all', '모두 켜기/끄기'));
  const copyTitle = permText('settings.perm_copy_title', '이 사용자의 권한을 다른 사용자에게 복사');
  let headerHTML = `<th class="permission-matrix-corner" style="padding:1rem; width:25%;">${escapeMenuAccessText(permText('settings.perm_col_category', '서재'))}</th>`;
  users.forEach(user => {
    const name = escapeMenuAccessText(user.username);
    headerHTML += `
      <th data-username="${name}" style="padding:1rem; text-align:center; min-width:100px;">
        <div style="font-weight:700; color: var(--app-text-primary);">${name}</div>
        <div style="font-size:0.75rem; color: var(--app-text-secondary); margin-bottom:0.4rem;">${escapeMenuAccessText(roleLabel(user.role))}</div>
        <div class="permission-user-tools" style="display:flex; gap:0.3rem; justify-content:center; flex-wrap:wrap;">
          <button type="button" class="permission-col-toggle-all" data-user-id="${escapeMenuAccessText(user.id)}"
                  aria-label="${toggleAll}: ${name}"
                  style="font-size:0.68rem; padding:0.15rem 0.5rem; border-radius:4px; border:1px solid rgba(255,255,255,0.15); background:rgba(255,255,255,0.05); color: var(--app-text-secondary); cursor:pointer;">${toggleAll}</button>
          <button type="button" class="permission-copy-btn" data-user-id="${escapeMenuAccessText(user.id)}" title="${escapeMenuAccessText(copyTitle)}"
                  aria-label="${escapeMenuAccessText(copyTitle)}: ${name}"
                  style="font-size:0.68rem; padding:0.15rem 0.5rem; border-radius:4px; border:1px solid rgba(255,255,255,0.15); background:rgba(255,255,255,0.05); color: var(--app-text-secondary); cursor:pointer;">
            <i class="fa-solid fa-copy" aria-hidden="true"></i>
          </button>
        </div>
      </th>
    `;
  });
  headerRow.innerHTML = headerHTML;
}

function renderMatrixBody(users, categories, permissions, targetDb) {
  const toggleAll = escapeMenuAccessText(permText('settings.perm_toggle_all', '모두 켜기/끄기'));
  return (categories || []).map(cat => {
    const catName = escapeMenuAccessText(cat.name);
    let rowHTML = `
      <tr style="border-bottom:1px solid rgba(255,255,255,0.05);" data-category-name="${catName}">
        <td class="permission-category-cell" style="padding:1rem; color: var(--app-text-primary);">
          <span class="permission-category-name"><i class="fa-solid fa-folder" style="color: var(--app-text-muted); margin-right:0.5rem;" aria-hidden="true"></i>${catName}</span>
          <button type="button" class="permission-row-toggle-all" data-library-id="${escapeMenuAccessText(cat.id)}" data-db-type="${escapeMenuAccessText(cat.db_type || targetDb)}"
                  aria-label="${toggleAll}: ${catName}"
                  style="margin-left:0.5rem; font-size:0.65rem; padding:0.1rem 0.4rem; border-radius:4px; border:1px solid rgba(255,255,255,0.15); background:rgba(255,255,255,0.05); color: var(--app-text-secondary); cursor:pointer;">${toggleAll}</button>
        </td>
    `;

    users.forEach(user => {
      const key = `${targetDb}_${cat.id}`;
      const permissionTargetDb = cat.db_type || targetDb;
      const hasPerm = permissions[user.id] && permissions[user.id][key] !== undefined
        ? permissions[user.id][key]
        : true;
      const accentColor = targetDb === 'audiobook' ? '#10b981' : '#10b981';

      rowHTML += `
        <td data-username="${escapeMenuAccessText(user.username)}" style="padding:1rem; text-align:center;">
          <label class="permission-check-hit">
            <span class="permission-check-user">${escapeMenuAccessText(user.username)}</span>
            <input type="checkbox" class="permission-chk-category"
                   data-user-id="${user.id}" data-library-id="${cat.id}" data-db-type="${permissionTargetDb}"
                   aria-label="${escapeMenuAccessText(`${cat.name} - ${user.username}`).replace(/"/g, '&quot;')}"
                   ${hasPerm ? 'checked' : ''}
                   style="cursor:pointer; width:1.1rem; height:1.1rem; accent-color:${accentColor};">
          </label>
        </td>
      `;
    });

    rowHTML += `</tr>`;
    return rowHTML;
  }).join('');
}

// 사용자 한 줄: 이름, 역할, 켜고 끄는 칸. 칸의 이름에 사용자 이름을 담아 좁은 화면에서도 무엇을 바꾸는지 알 수 있게 한다.
function renderSwitchRow(user, cellHtml) {
  return `
      <tr style="border-bottom:1px solid rgba(255,255,255,0.05);">
        <td style="padding:0.9rem 1rem; color: var(--app-text-primary); font-weight:700;">${escapeMenuAccessText(user.username)}</td>
        <td style="padding:0.9rem 1rem; text-align:center; color: var(--app-text-secondary);">${escapeMenuAccessText(roleLabel(user.role))}</td>
        <td style="padding:0.9rem 1rem; text-align:center;">${cellHtml}</td>
      </tr>
    `;
}

function renderSwitchCell(className, user, checked, labelText, extra = '') {
  return `
          <label class="permission-switch" style="display:inline-flex; align-items:center; gap:0.5rem; color:var(--app-text-primary); font-weight:700; cursor:pointer;">
            <input type="checkbox" class="${className}" data-user-id="${escapeMenuAccessText(user.id)}" ${checked ? 'checked' : ''} ${extra}
                   aria-label="${escapeMenuAccessText(`${labelText}: ${user.username}`)}"
                   style="cursor:pointer; width:1.2rem; height:1.2rem; accent-color:var(--app-accent);">
            <span>${escapeMenuAccessText(labelText)}</span>
          </label>`;
}

function renderAdultBody(users) {
  const label = permText('settings.perm_adult_allow', '성인 서재 열기 허용');
  return users.map(user => renderSwitchRow(user,
    renderSwitchCell('permission-chk-adult', user, Number(user.has_adult_access) === 1, label))).join('');
}

function escapeMenuAccessText(value) {
  const span = document.createElement('span');
  span.textContent = String(value ?? '');
  return span.innerHTML;
}

function renderMenuAccessBody(users, field, kind, labelKey) {
  const label = permText(labelKey, labelKey);
  // 관리자의 오디오북·영상 강좌 메뉴는 끌 수 없다. 사용자 추가 대화상자도 관리자를 두 메뉴가 켜진 채로 만든다.
  return users.map(user => renderSwitchRow(user,
    renderSwitchCell('permission-chk-menu-access', user, Number(user[field]) === 1, label,
      `data-kind="${escapeMenuAccessText(kind)}" ${user.role === 'admin' ? 'disabled' : ''}`))).join('');
}

function renderDownloadBody(users) {
  const label = permText('settings.perm_download_allow', '원본 파일 다운로드 허용');
  return users.map(user => renderSwitchRow(user,
    renderSwitchCell('permission-chk-download', user, Number(user.has_download_access) === 1, label))).join('');
}

// 서버가 받는 등급 값(services/content_rating_service.py SUPPORTED_CONTENT_RATING_LEVELS)과 화면 이름.
const CONTENT_RATING_OPTIONS = [
  [0, 'settings.perm_rating_0', '전체 이용가'],
  [15, 'settings.perm_rating_15', '15세 이상'],
  [18, 'settings.perm_rating_18', '18세 이상(성인)'],
  [19, 'settings.perm_rating_19', '성인 만화 (R18)'],
  [20, 'settings.perm_rating_20', '포르노 (성인 전용)'],
];

function renderContentRatingBody(users) {
  const label = permText('settings.perm_col_rating_max', '콘텐츠 등급 상한');
  return users.map(user => {
    const currentLevel = Number(user.content_rating_max !== undefined && user.content_rating_max !== null ? user.content_rating_max : 18);
    const options = CONTENT_RATING_OPTIONS.map(([value, key, fallback]) =>
      `<option value="${value}" ${currentLevel === value ? 'selected' : ''}>${escapeMenuAccessText(permText(key, fallback))}</option>`).join('');
    return renderSwitchRow(user, `
          <select class="permission-select-content-rating" data-user-id="${escapeMenuAccessText(user.id)}" data-prev-value="${currentLevel}"
                  aria-label="${escapeMenuAccessText(`${label}: ${user.username}`)}"
                  style="cursor:pointer; padding:0.4rem 0.7rem; border-radius:6px; border:1px solid rgba(255,255,255,0.15); background: rgba(var(--app-panel-rgb), 0.6); color: var(--app-text-primary); font-weight:700;">
            ${options}
          </select>`);
  }).join('');
}

export function switchPermissionSessionTab(sessionId) {
  activePermissionSession = sessionId || 'general';

  document.querySelectorAll('.permission-session-tab').forEach(btn => {
    const isActive = btn.getAttribute('data-permission-session') === activePermissionSession;
    btn.classList.toggle('active', isActive);
    btn.setAttribute('aria-pressed', String(isActive));
    btn.style.background = isActive ? 'rgba(168,85,247,0.18)' : 'rgba(255,255,255,0.03)';
    // 테마 색을 따른다(고정된 흰색은 밝은 테마에서 글자가 보이지 않았다).
    btn.style.color = isActive ? 'var(--app-text-primary)' : 'var(--app-text-secondary)';
  });

  document.querySelectorAll('.permission-session-panel').forEach(panel => {
    panel.style.display = panel.id === `permission-session-${activePermissionSession}` ? 'block' : 'none';
  });
}

function bindPermissionEvents() {
  document.querySelectorAll('.permission-chk-adult').forEach(chk => {
    chk.addEventListener('change', async (e) => {
      const userId = e.target.getAttribute('data-user-id');
      const hasAdultAccess = e.target.checked;

      try {
        const res = await fetch('/api/admin/permissions/update-adult', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ user_id: parseInt(userId), has_adult_access: hasAdultAccess })
        });
        const data = await readPermissionJson(res);
        if (!res.ok || !data.success) {
          e.target.checked = !hasAdultAccess;
          alertPermissionFailure(data);
        } else {
          syncCurrentUserPermission(userId, 'has_adult_access', hasAdultAccess ? 1 : 0);
        }
      } catch (err) {
        e.target.checked = !hasAdultAccess;
        alertPermissionNetworkError();
      }
    });
  });

  document.querySelectorAll('.permission-chk-menu-access').forEach(chk => {
    chk.addEventListener('change', async (e) => {
      const userId = e.target.getAttribute('data-user-id');
      const kind = e.target.getAttribute('data-kind');
      const allowed = e.target.checked;
      const field = kind === 'video' ? 'has_video_access' : 'has_audiobook_access';

      try {
        const res = await fetch(`/api/admin/permissions/update-${kind}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ user_id: parseInt(userId), [field]: allowed })
        });
        const data = await readPermissionJson(res);
        if (!res.ok || !data.success) {
          e.target.checked = !allowed;
          alertPermissionFailure(data);
        } else {
          syncCurrentUserPermission(userId, field, allowed ? 1 : 0);
        }
      } catch (err) {
        e.target.checked = !allowed;
        alertPermissionNetworkError();
      }
    });
  });

  document.querySelectorAll('.permission-chk-download').forEach(chk => {
    chk.addEventListener('change', async (e) => {
      const userId = e.target.getAttribute('data-user-id');
      const hasDownloadAccess = e.target.checked;

      try {
        const res = await fetch('/api/admin/permissions/update-download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ user_id: parseInt(userId), has_download_access: hasDownloadAccess })
        });
        const data = await readPermissionJson(res);
        if (!res.ok || !data.success) {
          e.target.checked = !hasDownloadAccess;
          alertPermissionFailure(data);
        } else {
          syncCurrentUserPermission(userId, 'has_download_access', hasDownloadAccess ? 1 : 0);
        }
      } catch (err) {
        e.target.checked = !hasDownloadAccess;
        alertPermissionNetworkError();
      }
    });
  });

  document.querySelectorAll('.permission-select-content-rating').forEach(sel => {
    sel.addEventListener('change', async (e) => {
      const userId = e.target.getAttribute('data-user-id');
      const newLevel = e.target.value;
      const prevLevel = e.target.dataset.prevValue !== undefined ? e.target.dataset.prevValue : newLevel;

      try {
        const res = await fetch('/api/admin/permissions/update-content-rating', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ user_id: parseInt(userId), content_rating_max: parseInt(newLevel) })
        });
        const data = await readPermissionJson(res);
        if (!res.ok || !data.success) {
          e.target.value = prevLevel;
          alertPermissionFailure(data);
        } else {
          e.target.dataset.prevValue = newLevel;
          syncCurrentUserPermission(userId, 'content_rating_max', parseInt(newLevel));
        }
      } catch (err) {
        e.target.value = prevLevel;
        alertPermissionNetworkError();
      }
    });
  });

  document.querySelectorAll('.permission-chk-category').forEach(chk => {
    chk.addEventListener('change', async (e) => {
      const userIdRaw = e.target.getAttribute('data-user-id');
      const libraryIdRaw = e.target.getAttribute('data-library-id');
      const dbType = e.target.getAttribute('data-db-type');
      const hasAccess = e.target.checked;

      const parsedUserId = parseInt(userIdRaw, 10);
      if (!Number.isFinite(parsedUserId)) {
        e.target.checked = !hasAccess;
        alert(permText('settings.perm_invalid_user', '사용자 정보가 올바르지 않아 바꾸지 못했습니다.'));
        return;
      }

      let payloadLibraryId;
      if (dbType === 'plugin') {
        payloadLibraryId = (libraryIdRaw || '').trim();
      } else {
        const parsedLibraryId = parseInt(libraryIdRaw, 10);
        payloadLibraryId = Number.isFinite(parsedLibraryId) ? parsedLibraryId : null;
      }

      try {
        const res = await fetch('/api/admin/permissions/update', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            user_id: parsedUserId,
            library_id: payloadLibraryId,
            has_access: hasAccess,
            target_db: dbType
          })
        });
        const data = await readPermissionJson(res);
        if (!res.ok || !data.success) {
          e.target.checked = !hasAccess;
          alertPermissionFailure(data);
        }
      } catch (err) {
        e.target.checked = !hasAccess;
        alertPermissionNetworkError();
      }
    });
  });
}

window.loadPermissionsMatrix = loadPermissionsMatrix;
window.switchPermissionSessionTab = switchPermissionSessionTab;
