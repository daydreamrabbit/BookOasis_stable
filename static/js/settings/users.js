// static/js/settings/users.js – 사용자 관리 탭 모듈
import { state } from '../state.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

const MAX_USERNAME_LENGTH = 128;
const MAX_PASSWORD_LENGTH = 256;
const MIN_PASSWORD_LENGTH = 4;
const userText = (key, fallback, values = {}) => window.i18n?.t(key, values, fallback) || fallback;

export function formatLastAccess(value, now = Date.now(), timeZone = state.systemSettings?.TIMEZONE || 'Asia/Seoul') {
  if (!value) return null;
  let raw = String(value).trim();
  if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(raw)) raw = raw.replace(' ', 'T') + 'Z';
  const date = new Date(raw);
  if (!Number.isFinite(date.getTime())) return null;
  let formatter;
  const locale = window.i18n?.currentLang || 'ko';
  try {
    formatter = new Intl.DateTimeFormat(locale, { timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  } catch (_) {
    timeZone = 'Asia/Seoul';
    formatter = new Intl.DateTimeFormat('ko-KR', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  }
  const seconds = Math.max(0, Math.floor((now - date.getTime()) / 1000));
  const minutes = Math.floor(seconds / 60), hours = Math.floor(seconds / 3600), days = Math.floor(seconds / 86400);
  const relative = seconds < 60 ? userText('settings.user_last_access_now', '방금 전')
    : seconds < 3600 ? userText('settings.user_last_access_minutes', `${minutes}분 전`, {count: minutes})
    : seconds < 86400 ? userText('settings.user_last_access_hours', `${hours}시간 전`, {count: hours})
    : userText('settings.user_last_access_days', `${days}일 전`, {count: days});
  return { relative, absolute: formatter.format(date), iso: date.toISOString(), timeZone };
}

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function initUsersDelegation() {
  if (window.__usersDelegationBound) return;

  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="users-add"], [data-role="user-delete"], [data-role="user-reset-password"], [data-role="user-change-password"], [data-role="user-role-save"], [data-role="user-modal-close"], [data-role="user-reset-modal-close"], [data-role="admin-pwd-modal-close"]')
      : null;
    if (!target) return;

    event.preventDefault();

    const role = target.getAttribute('data-role');
    if (role === 'users-add') {
      openAddUserModal();
      return;
    }
    if (role === 'user-modal-close') {
      closeUserModal();
      return;
    }
    if (role === 'user-reset-modal-close') {
      closeResetPwdModal();
      return;
    }
    if (role === 'admin-pwd-modal-close') {
      closeAdminChangePwdModal();
      return;
    }

    const userId = Number.parseInt(target.getAttribute('data-user-id') || '', 10);
    if (!Number.isFinite(userId) || userId <= 0) return;

    if (role === 'user-delete') {
      deleteUser(userId, String(target.getAttribute('data-username') || ''));
      return;
    }
    if (role === 'user-reset-password') {
      openResetPwdModal(userId);
      return;
    }
    if (role === 'user-change-password') {
      openAdminChangePwdModal(userId);
      return;
    }
    if (role === 'user-role-save') {
      updateUserRole(userId);
    }
  }, true);

  document.addEventListener('submit', (event) => {
    const form = event && event.target;
    if (!form) return;
    if (form.id === 'user-crud-form') {
      submitUserForm(event);
      return;
    }
    if (form.id === 'user-reset-pwd-form') {
      submitResetPwdForm(event);
      return;
    }
    if (form.id === 'admin-change-pwd-form') {
      submitAdminChangePwdForm(event);
    }
  }, true);

  document.addEventListener('change', (event) => {
    if (event?.target?.id === 'user-form-role') applyRoleToAccessChoices();
  }, true);

  window.__usersDelegationBound = true;
}

// focus: 목록을 다시 그린 뒤 포커스를 돌려줄 버튼의 선택자. 역할 저장·삭제처럼 대화상자 없이 목록이 바뀌는 동작에서
// 누른 버튼이 새 행으로 바뀌어도 포커스가 body로 빠지지 않게 한다(포커스가 다른 곳에 있으면 건드리지 않는다).
function restoreListFocus(selector) {
  if (!selector) return;
  const active = document.activeElement;
  if (active && active !== document.body && active.isConnected && active.getClientRects().length > 0) return;
  const target = document.querySelector(selector) || document.querySelector('[data-role="users-add"]');
  target?.focus({ preventScroll: true });
}

export async function loadUsersList({ focus = '' } = {}) {
  initUsersDelegation();
  const tbody = document.getElementById('settings-users-list');
  if (!tbody) return;

  tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding:2rem; color: var(--app-text-secondary);"><i aria-hidden="true" class="fa-solid fa-circle-notch fa-spin"></i> ${escapeHtml(userText('common.loading', '사용자 목록 로드 중...'))}</td></tr>`;

  try {
    const res = await fetch(`/api/admin/users?type=${state.currentLibraryType}`);
    const data = await res.json();

    if (data.success) {
      if (data.users.length === 0) {
        tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding:2rem; color: var(--app-text-secondary);">${window.i18n ? window.i18n.t('settings.user_no_users') : '등록된 사용자가 없습니다.'}</td></tr>`;
        return;
      }

      tbody.innerHTML = data.users.map(user => {
        const isDefault = user.is_default_password === 1 
          ? `<span style="color:#f97316; font-weight:700;"><i aria-hidden="true" class="fa-solid fa-triangle-exclamation"></i> ${window.i18n ? window.i18n.t('settings.user_pwd_not_changed') : '초기 비밀번호'}</span>`
          : `<span style="color:#22c55e;"><i aria-hidden="true" class="fa-solid fa-circle-check"></i> ${window.i18n ? window.i18n.t('settings.user_pwd_changed') : '변경완료'}</span>`;

        const myUserId = Number(window.currentUser?.id || 0);
        const isSelf = Number(user.id) === myUserId;
        const safeUsernameAttr = escapeHtml(user.username || '');
        const deleteBtn = isSelf
          ? `<span style="color: var(--app-text-secondary); font-size:0.8rem; display:inline-flex; align-items:center; justify-content:center; height:32px; padding:0 0.5rem;">${window.i18n ? window.i18n.t('settings.user_cannot_delete') : '삭제불가'}</span>`
          : `<button data-role="user-delete" data-user-id="${user.id}" data-username="${safeUsernameAttr}" class="btn-settings-action" style="background:#ef4444; color: #fff; border:none; padding:0.4rem 0.75rem; border-radius:6px; font-weight:600; cursor:pointer; display:inline-flex; align-items:center; gap:0.3rem; height:32px; white-space:nowrap;"><i aria-hidden="true" class="fa-solid fa-trash-can"></i> ${window.i18n ? window.i18n.t('settings.user_delete') : '삭제'}</button>`;

        const resetPwdBtn = user.role === 'admin'
          ? `<button data-role="user-change-password" data-user-id="${user.id}" class="btn-settings-action" style="background:#3b82f6; color: #fff; border:none; padding:0.4rem 0.75rem; border-radius:6px; font-weight:600; cursor:pointer; display:inline-flex; align-items:center; gap:0.3rem; height:32px; white-space:nowrap;"><i aria-hidden="true" class="fa-solid fa-key"></i> ${window.i18n ? window.i18n.t('settings.admin_change_pwd') : '비번 변경'}</button>`
          : `<button data-role="user-reset-password" data-user-id="${user.id}" class="btn-settings-action" style="background:#f59e0b; color: #fff; border:none; padding:0.4rem 0.75rem; border-radius:6px; font-weight:600; cursor:pointer; display:inline-flex; align-items:center; gap:0.3rem; height:32px; white-space:nowrap;"><i aria-hidden="true" class="fa-solid fa-unlock-keyhole"></i> ${window.i18n ? window.i18n.t('settings.user_reset_pwd') : '초기 비번 재설정'}</button>`;

        return `
          <tr style="border-bottom:1px solid rgba(255,255,255,0.05);">
            <td class="user-cell-id" style="padding:0.8rem 1rem;">${user.id}</td>
            <td class="user-cell-name" style="padding:0.8rem 1rem; font-weight:700; color: var(--app-text-primary);">${escapeHtml(user.username)}</td>
            <td class="user-cell-role" data-label="${escapeHtml(userText('settings.user_col_role', '역할'))}" style="padding:0.8rem 1rem;">
              <select id="user-role-${user.id}" data-current-role="${escapeHtml(user.role)}" aria-label="${escapeHtml(user.username)} ${userText('settings.user_col_role', '역할')}" style="min-width:105px; padding:0.4rem 0.55rem; border-radius:6px; border:1px solid rgba(var(--app-panel-border-rgb),0.18); background:var(--app-panel-bg, #222); color:var(--app-text-primary);">
                <option value="user" ${user.role === 'user' ? 'selected' : ''} ${isSelf && user.role === 'admin' ? 'disabled' : ''}>${escapeHtml(userText('settings.user_role_user', '일반 사용자'))}</option>
                <option value="admin" ${user.role === 'admin' ? 'selected' : ''}>${escapeHtml(userText('settings.user_role_admin', '관리자'))}</option>
              </select>
            </td>
            <td class="user-cell-default" data-label="${escapeHtml(userText('settings.user_col_is_default_pwd', '비밀번호 상태'))}" style="padding:0.8rem 1rem; text-align:center;">${isDefault}</td>
            <td class="user-last-access" data-label="${escapeHtml(userText('settings.user_col_last_access', '마지막 접속'))}" style="padding:0.8rem 1rem; white-space:nowrap;">${renderLastAccess(user.last_seen_at)}</td>
            <td class="user-cell-actions" style="padding:0.8rem 1rem; text-align:right;">
              <div class="user-row-actions" style="display:inline-flex; align-items:center; justify-content:flex-end; gap:0.5rem; width:100%;">
                <button data-role="user-role-save" data-user-id="${user.id}" class="btn-settings-action" style="background:#0ea5e9; color:#fff; border:none; padding:0.4rem 0.65rem; border-radius:6px; font-weight:600; cursor:pointer; display:inline-flex; align-items:center; gap:0.3rem; height:32px; white-space:nowrap;">${escapeHtml(userText('settings.user_role_save', '역할 저장'))}</button>
                ${resetPwdBtn}${deleteBtn}
              </div>
            </td>
          </tr>
        `;
      }).join('');
    } else {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding:2rem; color:#ef4444;">${window.i18n ? window.i18n.t('settings.user_fetch_failed') : '조회 실패: '} ${escapeHtml(data.error)}</td></tr>`;
    }
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding:2rem; color:#ef4444;">${window.i18n ? window.i18n.t('settings.users_server_error') : '서버 요청 중 오류가 발생했습니다.'}</td></tr>`;
    console.error(err);
  }
  restoreListFocus(focus);
}

async function updateUserRole(userId) {
  const select = document.getElementById(`user-role-${userId}`);
  if (!select) return;
  const oldRole = String(select.dataset.currentRole || '');
  const newRole = String(select.value || '');
  if (newRole === oldRole) return;

  const roleName = newRole === 'admin'
    ? userText('settings.user_role_admin', '관리자')
    : userText('settings.user_role_user', '일반 사용자');
  if (!confirm(userText('settings.user_role_confirm', `이 사용자의 역할을 ${roleName}(으)로 변경할까요?`, {role: roleName}))) return;

  try {
    const res = await fetch(`/api/admin/users/${userId}/role`, {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({role: newRole})
    });
    const data = await res.json();
    const focus = `[data-role="user-role-save"][data-user-id="${userId}"]`;
    if (!res.ok || !data.success) {
      alert(failureText(data, 'settings.user_role_failed', '역할 변경에 실패했습니다.'));
      await loadUsersList({ focus });
      return;
    }
    await loadUsersList({ focus });
    alert(userText('settings.user_role_changed', '사용자 역할을 변경했습니다.'));
  } catch (error) {
    console.error('사용자 역할 변경 실패:', error);
    alert(userText('settings.user_role_failed', '역할 변경에 실패했습니다.'));
    await loadUsersList({ focus: `[data-role="user-role-save"][data-user-id="${userId}"]` });
  }
}

// 서버 실패 응답을 알림 한 덩어리로 만든다. 서버가 번역해 보낸 문구에서 끝의 문의 번호를 떼고, 번호는 따로 한 줄로 적는다.
function failureText(data, fallbackKey, fallback) {
  const reference = errorReference(data);
  const message = stripErrorReference(data?.error, reference) || userText(fallbackKey, fallback);
  return reference
    ? `${message}\n${userText('common.error_reference_label', '문의 번호')}: ${reference}`
    : message;
}

function renderLastAccess(value) {
  const seen = formatLastAccess(value);
  if (!seen) return `<span style="color:var(--app-text-secondary);">${escapeHtml(userText('settings.user_last_access_unknown', '기록 없음'))}</span>`;
  return `<time datetime="${seen.iso}" title="${escapeHtml(seen.absolute + ' (' + seen.timeZone + ')')}"><span>${seen.relative}</span><small style="display:block; margin-top:4px; color:var(--app-text-secondary); font-size:0.75rem;">${escapeHtml(seen.absolute)}</small></time>`;
}

// ── 사용자 추가·비밀번호 대화상자의 오류 표시 ─────────────────────────────────────
// 입력 오류는 해당 입력란에 포커스를 두고 aria-invalid와 설명으로 잇는다. 서버 오류는 서버가 번역해 보낸 문구와
// 문의 번호를 한 번씩만 보여 주고, 포커스는 사용자가 누른 컨트롤에 그대로 둔다.
function formErrorBox(form) {
  return form?.querySelector('[data-role="user-form-error"]') || null;
}

function clearFormError(form) {
  const box = formErrorBox(form);
  if (box) {
    box.hidden = true;
    box.replaceChildren();
  }
  form?.querySelectorAll('[aria-invalid="true"]').forEach((field) => {
    field.removeAttribute('aria-invalid');
    const ids = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(id => id && id !== box?.id);
    if (ids.length) field.setAttribute('aria-describedby', ids.join(' '));
    else field.removeAttribute('aria-describedby');
  });
}

let formErrorSerial = 0;
function showFormError(form, message, { field = null, reference = '' } = {}) {
  const box = formErrorBox(form);
  if (!box) {
    alert(reference ? `${message}\n${userText('common.error_reference_label', '문의 번호')}: ${reference}` : message);
    field?.focus();
    return;
  }
  if (!box.id) box.id = `user-form-error-${++formErrorSerial}`;
  const text = document.createElement('p');
  text.textContent = message;
  const parts = [text];
  const referenceLine = createErrorReference(reference);
  if (referenceLine) parts.push(referenceLine);
  box.replaceChildren(...parts);
  box.hidden = false;
  if (field) {
    field.setAttribute('aria-invalid', 'true');
    const ids = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
    if (!ids.includes(box.id)) field.setAttribute('aria-describedby', [...ids, box.id].join(' '));
    field.focus();
  }
}

function serverFailure(form, data, wrapKey, wrapFallback) {
  const reference = errorReference(data);
  const detail = stripErrorReference(data?.error, reference);
  const message = detail
    ? userText(wrapKey, `${wrapFallback}: ${detail}`, { error: detail })
    : userText('settings.users_server_error', '서버 요청 중 오류가 발생했습니다.');
  showFormError(form, message, { reference });
}

async function readJson(res) {
  try {
    return await res.json();
  } catch (_) {
    return { success: false, error: '', http_status: res.status };
  }
}

const ACCESS_FIELDS = [
  ['has_adult_access', 'user-form-adult-access'],
  ['has_audiobook_access', 'user-form-audiobook-access'],
  ['has_video_access', 'user-form-video-access'],
  ['has_download_access', 'user-form-download-access'],
];
// 관리자 계정은 오디오북·영상 강좌 메뉴를 켠 채로 만든다(권한 관리 탭이 관리자의 두 메뉴를 끌 수 없게 한다).
const ADMIN_FORCED_ACCESS = ['user-form-audiobook-access', 'user-form-video-access'];

function applyRoleToAccessChoices() {
  const role = document.getElementById('user-form-role')?.value;
  const note = document.getElementById('user-form-admin-note');
  const isAdmin = role === 'admin';
  ADMIN_FORCED_ACCESS.forEach((id) => {
    const box = document.getElementById(id);
    if (!box) return;
    if (isAdmin && !box.disabled) {
      box.dataset.userChoice = box.checked ? '1' : '0';
      box.checked = true;
      box.disabled = true;
    } else if (!isAdmin && box.disabled) {
      box.disabled = false;
      box.checked = box.dataset.userChoice !== '0';
      delete box.dataset.userChoice;
    }
    // 잠긴 이유를 체크박스의 설명으로 읽어 준다. 숨긴 안내를 설명으로 남겨 두면 일반 사용자에게도 읽히므로 그때는 뗀다.
    if (isAdmin) box.setAttribute('aria-describedby', 'user-form-admin-note');
    else box.removeAttribute('aria-describedby');
  });
  if (note) note.hidden = !isAdmin;
}

let userFormPending = false;

export function openAddUserModal() {
  const modal = document.getElementById('user-form-modal');
  if (modal) {
    const form = document.getElementById('user-crud-form');
    clearFormError(form);
    for (const id of ['user-form-username', 'user-form-display-name', 'user-form-email', 'user-form-password']) {
      const input = document.getElementById(id);
      if (input) input.value = '';
    }
    document.getElementById('user-form-role').value = 'user';
    // 서버는 보내지 않은 권한을 '허용'으로 저장한다. 같은 기본값에서 시작한다.
    ACCESS_FIELDS.forEach(([, id]) => {
      const box = document.getElementById(id);
      if (!box) return;
      box.disabled = false;
      box.checked = true;
      delete box.dataset.userChoice;
    });
    applyRoleToAccessChoices();
    modal.style.display = 'flex';
  }
}

export function closeUserModal() {
  const modal = document.getElementById('user-form-modal');
  if (modal) {
    modal.style.display = 'none';
  }
}

export async function submitUserForm(e) {
  e.preventDefault();
  if (userFormPending) return;
  const form = document.getElementById('user-crud-form');
  const usernameInput = document.getElementById('user-form-username');
  const passwordInput = document.getElementById('user-form-password');
  const username = usernameInput.value.trim();
  const password = passwordInput.value.trim();
  const role = document.getElementById('user-form-role').value;
  clearFormError(form);

  if (!username) {
    showFormError(form, userText('modal.username_required', '사용자 아이디를 입력해 주세요.'), { field: usernameInput });
    return;
  }
  if (username.length > MAX_USERNAME_LENGTH) {
    showFormError(form, userText('modal.username_too_long', `사용자 아이디는 최대 ${MAX_USERNAME_LENGTH}자까지 입력할 수 있습니다.`, { max: MAX_USERNAME_LENGTH }), { field: usernameInput });
    return;
  }
  if (password.length < MIN_PASSWORD_LENGTH) {
    showFormError(form, userText('settings.password_too_short', `비밀번호는 ${MIN_PASSWORD_LENGTH}자 이상이어야 합니다.`, { count: MIN_PASSWORD_LENGTH }), { field: passwordInput });
    return;
  }
  if (password.length > MAX_PASSWORD_LENGTH) {
    showFormError(form, userText('settings.password_too_long', `비밀번호는 ${MAX_PASSWORD_LENGTH}자까지 쓸 수 있습니다.`, { count: MAX_PASSWORD_LENGTH }), { field: passwordInput });
    return;
  }

  const body = { username, password, role };
  const displayNameInput = document.getElementById('user-form-display-name');
  const emailInput = document.getElementById('user-form-email');
  if (displayNameInput && emailInput) {
    body.display_name = displayNameInput.value.trim();
    body.email = emailInput.value.trim();
    if (!body.display_name || !displayNameInput.validity.valid) {
      showFormError(form, userText('api.invalid_account_display_name', '표시 이름을 1~40자로 입력해 주세요.'), { field: displayNameInput });
      return;
    }
    if (!body.email || !emailInput.validity.valid) {
      showFormError(form, userText('api.invalid_account_email', '이메일 주소를 확인해 주세요.'), { field: emailInput });
      return;
    }
  }

  applyRoleToAccessChoices();
  // 네 권한을 모두 JSON 참/거짓으로 보낸다. 비활성화된 칸(관리자의 오디오북·영상)도 표시된 값 그대로 보낸다.
  ACCESS_FIELDS.forEach(([key, id]) => { body[key] = Boolean(document.getElementById(id)?.checked); });

  userFormPending = true;
  form.setAttribute('aria-busy', 'true');
  try {
    const res = await fetch(`/api/admin/users?type=${state.currentLibraryType}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const data = await readJson(res);

    if (res.ok && data.success) {
      closeUserModal();
      loadUsersList();
    } else {
      const invalidInput = data.field_errors?.display_name ? displayNameInput
        : (data.field_errors?.email || data.error_code === 'email_exists') ? emailInput : null;
      if (invalidInput && data.error) showFormError(form, data.error, { field: invalidInput });
      else serverFailure(form, data, 'settings.users_add_fail', '사용자 등록 실패');
    }
  } catch (err) {
    showFormError(form, userText('settings.users_server_error', '서버 요청 중 오류가 발생했습니다.'));
    console.error(err);
  } finally {
    userFormPending = false;
    form.removeAttribute('aria-busy');
  }
}

export async function deleteUser(userId, username) {
  if (!confirm(i18n.t('settings.users_del_confirm', {username: username}))) return;

  try {
    const res = await fetch(`/api/admin/users/${userId}?type=${state.currentLibraryType}`, {
      method: 'DELETE'
    });
    const data = await readJson(res);

    if (res.ok && data.success) {
      // 지운 행의 버튼은 사라진다. 포커스는 '사용자 추가' 버튼으로 옮긴다.
      loadUsersList({ focus: '[data-role="users-add"]' });
    } else {
      const reference = errorReference(data);
      const detail = stripErrorReference(data.error, reference);
      const message = userText('settings.users_del_fail', `사용자 삭제 실패: ${detail}`, { error: detail });
      alert(reference ? `${message}\n${userText('common.error_reference_label', '문의 번호')}: ${reference}` : message);
    }
  } catch (err) {
    alert(userText('settings.users_server_error', '서버 요청 중 오류가 발생했습니다.'));
    console.error(err);
  }
}

// 글로벌 등록 (인라인 핸들러 바인딩)
window.openAddUserModal = openAddUserModal;
window.closeUserModal = closeUserModal;
window.submitUserForm = submitUserForm;
window.deleteUser = deleteUser;

export function openResetPwdModal(userId) {
  const modal = document.getElementById('user-reset-pwd-modal');
  if (modal) {
    clearFormError(document.getElementById('user-reset-pwd-form'));
    document.getElementById('reset-pwd-user-id').value = userId;
    document.getElementById('reset-pwd-new').value = '';
    modal.style.display = 'flex';
  }
}

export function closeResetPwdModal() {
  const modal = document.getElementById('user-reset-pwd-modal');
  if (modal) modal.style.display = 'none';
}

// 새 비밀번호 길이 확인. 문제가 있으면 그 입력란에 오류를 잇고 포커스를 둔다.
function rejectPasswordLength(form, input, value) {
  if (value.length < MIN_PASSWORD_LENGTH) {
    showFormError(form, userText('settings.password_too_short', `비밀번호는 ${MIN_PASSWORD_LENGTH}자 이상이어야 합니다.`, { count: MIN_PASSWORD_LENGTH }), { field: input });
    return true;
  }
  if (value.length > MAX_PASSWORD_LENGTH) {
    showFormError(form, userText('settings.password_too_long', `비밀번호는 ${MAX_PASSWORD_LENGTH}자까지 쓸 수 있습니다.`, { count: MAX_PASSWORD_LENGTH }), { field: input });
    return true;
  }
  return false;
}

async function submitPasswordChange(form, userId, body, close) {
  if (form.getAttribute('aria-busy') === 'true') return;
  form.setAttribute('aria-busy', 'true');
  try {
    const res = await fetch(`/api/admin/users/${userId}/password`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const data = await readJson(res);
    if (res.ok && data.success) {
      alert(data.message || userText('api.password_changed_success', '비밀번호가 변경되었습니다.'));
      close();
      // 대화상자를 연 행의 버튼이 새로 그려지면 focus_trap.js가 같은 자리의 새 버튼으로 포커스를 옮긴다.
      loadUsersList();
    } else {
      serverFailure(form, data, 'api.password_change_failed', '비밀번호 변경 실패');
    }
  } catch (err) {
    showFormError(form, userText('settings.users_server_error', '서버 요청 중 오류가 발생했습니다.'));
    console.error(err);
  } finally {
    form.removeAttribute('aria-busy');
  }
}

export async function submitResetPwdForm(e) {
  e.preventDefault();
  const form = document.getElementById('user-reset-pwd-form');
  const userId = document.getElementById('reset-pwd-user-id').value;
  const input = document.getElementById('reset-pwd-new');
  const newPassword = input.value.trim();
  clearFormError(form);
  if (rejectPasswordLength(form, input, newPassword)) return;
  await submitPasswordChange(form, userId, { new_password: newPassword }, closeResetPwdModal);
}

export function openAdminChangePwdModal(userId) {
  const modal = document.getElementById('admin-change-pwd-modal');
  if (modal) {
    clearFormError(document.getElementById('admin-change-pwd-form'));
    document.getElementById('change-pwd-admin-id').value = userId;
    document.getElementById('change-pwd-current').value = '';
    document.getElementById('change-pwd-new').value = '';
    modal.style.display = 'flex';
  }
}

export function closeAdminChangePwdModal() {
  const modal = document.getElementById('admin-change-pwd-modal');
  if (modal) modal.style.display = 'none';
}

export async function submitAdminChangePwdForm(e) {
  e.preventDefault();
  const form = document.getElementById('admin-change-pwd-form');
  const userId = document.getElementById('change-pwd-admin-id').value;
  const currentInput = document.getElementById('change-pwd-current');
  const newInput = document.getElementById('change-pwd-new');
  const currentPassword = currentInput.value.trim();
  const newPassword = newInput.value.trim();
  clearFormError(form);

  if (!currentPassword) {
    showFormError(form, userText('api.current_password_required', '현재 비밀번호를 입력해 주세요.'), { field: currentInput });
    return;
  }
  if (currentPassword.length > MAX_PASSWORD_LENGTH) {
    showFormError(form, userText('settings.password_too_long', `비밀번호는 ${MAX_PASSWORD_LENGTH}자까지 쓸 수 있습니다.`, { count: MAX_PASSWORD_LENGTH }), { field: currentInput });
    return;
  }
  if (rejectPasswordLength(form, newInput, newPassword)) return;
  await submitPasswordChange(form, userId, { current_password: currentPassword, new_password: newPassword }, closeAdminChangePwdModal);
}

window.openResetPwdModal = openResetPwdModal;
window.closeResetPwdModal = closeResetPwdModal;
window.submitResetPwdForm = submitResetPwdForm;
window.openAdminChangePwdModal = openAdminChangePwdModal;
window.closeAdminChangePwdModal = closeAdminChangePwdModal;
window.submitAdminChangePwdForm = submitAdminChangePwdForm;
