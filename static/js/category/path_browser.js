// path_browser.js – 서버 물리 경로 탐색 모달 및 원격 경로/GDrive 연결 테스트
//
// 문구는 화면 언어(modal.path_browser_*, modal.gdrive_*)로 보인다. 서버 안내(error)는 번역하지 않고 글자 그대로,
// 끝의 " [문의 번호]"는 떼어 따로 한 줄(또는 알림 아래 줄)로 둔다. 연결 실패의 예외 글은 보이지 않는다.
import { state } from '../state.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

const MAX_LIBRARY_PATHS = 20;
const MAX_LIBRARY_PATH_LINE_LENGTH = 1024;
const MAX_LIBRARY_PATH_TEXT_LENGTH = 8192;
const MAX_PATH_BROWSER_INPUT_LENGTH = 1024;

let pathBrowserCurrentPath = '';
let pathRequest = 0;
let pathConfirmed = false;
let remoteListGeneration = 0;
let mountDetectionGeneration = 0;

function tr(key, fallback, vars = {}) {
  const value = window.i18n?.t?.(key, vars, fallback);
  if (typeof value === 'string' && value && value !== key && value !== fallback) return value;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match));
}

function notify(message, type = 'info', reference = '') {
  if (typeof window.showToast === 'function') {
    window.showToast(message, type, reference ? { reference } : undefined);
  } else {
    alert(reference ? `${message}\n${tr('common.error_reference_label', '문의 번호')}: ${reference}` : message);
  }
}

// 응답 본문(JSON이 아니면 빈 객체)과 문의 번호(error_id, 없으면 5xx의 X-Request-ID).
async function readResponse(res) {
  const parsed = await res.json().catch(() => null);
  const data = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  const reference = errorReference(data)
    || (res.status >= 500 ? errorReference({ error_id: res.headers?.get?.('X-Request-ID') }) : '');
  return { ok: res.ok && data.success === true, data, reference };
}

// 실패 알림: 서버 안내가 있으면 "<안내 앞말>: <서버 안내>", 없으면 연결 안내.
function failureText(data, reference, key, fallback) {
  const server = stripErrorReference(data?.error, reference);
  return server
    ? tr(key, `${fallback}: {error}`, { error: server })
    : tr('modal.gdrive_request_failed', '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
}

function connectionFailureText() {
  return tr('modal.gdrive_request_failed', '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
}

export function testGDriveLinks() {
  const pathEl = document.getElementById('library-form-path');
  const linksStr = pathEl ? pathEl.value : '';
  if (!linksStr.trim()) {
    notify(tr('modal.gdrive_link_required', '테스트할 구글 드라이브 공유 링크를 입력해 주세요.'), 'warning');
    return;
  }
  if (typeof window.showToast === 'function') {
    window.showToast(tr('modal.gdrive_link_testing', '구글 드라이브 링크 연결 테스트 중...'), 'info');
  }
  fetch('/api/category/test-gdrive-links', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ links: linksStr }),
  })
    .then(readResponse)
    .then(({ ok, data, reference }) => {
      if (ok) {
        notify(tr('modal.gdrive_link_ok', '구글 드라이브 공유 폴더 링크를 확인했습니다.'), 'success');
      } else {
        notify(failureText(data, reference, 'modal.gdrive_link_failed', '링크를 확인하지 못했습니다'), 'error', reference);
      }
    })
    .catch((error) => {
      if (error?.name !== 'AbortError') notify(connectionFailureText(), 'error');
    });
}

export async function loadGdriveCopyRemotes(selectedRemote = '') {
  const selectEl = document.getElementById('library-form-gdrive-copy-remote');
  const emptyEl = document.getElementById('library-form-gdrive-copy-remote-empty');
  if (!selectEl) return;

  const generation = ++remoteListGeneration;
  selectEl.replaceChildren(new Option(tr('modal.gdrive_copy_remote_none', '사용 안 함'), ''));
  if (selectedRemote) selectEl.add(new Option(selectedRemote, selectedRemote, true, true));
  if (emptyEl) emptyEl.style.display = 'none';

  let result;
  try {
    result = await readResponse(await fetch('/api/gdrive-copy/remotes'));
  } catch (error) {
    if (generation !== remoteListGeneration || error?.name === 'AbortError') return;
    console.error('[GdriveCopy] 리모트 목록 조회 오류:', error);
    result = { ok: false, data: {}, reference: '' };
  }
  if (generation !== remoteListGeneration) return;
  if (!result.ok || !Array.isArray(result.data.remotes)) {
    if (emptyEl) {
      emptyEl.replaceChildren(document.createTextNode(failureText(result.data, result.reference,
        'modal.gdrive_remotes_failed', '리모트 목록을 불러오지 못했습니다')));
      const line = createErrorReference(result.reference);
      if (line) emptyEl.append(line);
      emptyEl.style.display = 'block';
    }
    return;
  }
  const remotes = result.data.remotes.filter(remote => remote.usable);
  // The stored option remains valid even when discovery temporarily omits it.
  for (const remote of remotes) {
    if (remote.name !== selectedRemote) selectEl.add(new Option(remote.name, remote.name));
  }
  if (emptyEl) {
    emptyEl.textContent = tr('modal.gdrive_copy_remote_empty', '쓰기 가능한 rclone Drive 리모트를 찾지 못했습니다.');
    emptyEl.style.display = remotes.length ? 'none' : 'block';
  }
}

/**
 * 서버의 OS 마운트 테이블(/proc/mounts, 우선) 또는 rclone RC의 mount/listmounts(폴백)로
 * 이 리모트가 실제로 마운트된 로컬 루트를 자동 감지해 "이 리모트의 로컬 마운트 루트"
 * 입력칸을 채운다. 관리자가 이미 아는 정보(서버가 스스로 알아낼 수 있는 정보)를 다시
 * 타이핑하지 않게 하려는 목적 — 실패하면 조용히 넘어가거나(silent=true, 자동 트리거 시)
 * 토스트로 알려준다(silent=false, 버튼 클릭 시).
 */
export function detectGdriveMountRoot(silent = false) {
  const mirrorInput = document.getElementById('library-form-gdrive-view-mirror-path');
  const rcloneUrlInput = document.getElementById('library-form-rclone-url');
  const remoteInput = document.getElementById('library-form-gdrive-copy-remote');
  if (!mirrorInput) return Promise.resolve(false);

  if (!remoteInput || !remoteInput.value) {
    if (!silent) notify(tr('modal.gdrive_remote_first', '먼저 연결할 리모트를 선택해 주세요.'), 'warning');
    return Promise.resolve(false);
  }

  // 카테고리 모달의 물리 경로는 공유 소스 링크라 매칭 기준으로 쓸 수 없다 — remote_name만
  // 으로 /proc/mounts를 조회하므로 물리 경로 없이도 감지가 가능하다.
  if (!silent && typeof window.showToast === 'function') {
    window.showToast(tr('modal.gdrive_detecting', '마운트 루트 감지 중...'), 'info');
  }

  const generation = ++mountDetectionGeneration;
  const editor = remoteListGeneration;
  const remote = remoteInput.value;
  const rcUrl = rcloneUrlInput?.value || '';
  const priorPath = mirrorInput.value;
  const isCurrent = () => generation === mountDetectionGeneration && editor === remoteListGeneration
    && remoteInput.value === remote && (rcloneUrlInput?.value || '') === rcUrl && mirrorInput.value === priorPath;

  return fetch('/api/gdrive-copy/detect-mount-root', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      type: state.currentLibraryType,
      rclone_rc_url: rcUrl,
      remote,
    }),
  })
    .then(readResponse)
    .then(({ ok, data, reference }) => {
      if (!isCurrent()) return false;
      if (ok && data.mount_root) {
        mirrorInput.value = data.mount_root;
        mirrorInput.dispatchEvent(new Event('input', { bubbles: true }));
        if (!silent) notify(tr('modal.gdrive_detected', '마운트 루트를 찾았습니다: {path}', { path: data.mount_root }), 'success');
        return true;
      }
      if (!silent) {
        notify(stripErrorReference(data.error, reference) || tr('modal.gdrive_detect_failed', '마운트 루트를 찾지 못했습니다. 직접 입력해 주세요.'),
          'error', reference);
      }
      return false;
    })
    .catch((error) => {
      if (!isCurrent() || error?.name === 'AbortError') return false;
      if (!silent) notify(connectionFailureText(), 'error');
      return false;
    });
}

export function validateGdriveCopyTarget() {
  const remoteEl = document.getElementById('library-form-gdrive-copy-remote');
  const destPathEl = document.getElementById('library-form-gdrive-copy-dest-path');
  const remote = remoteEl ? remoteEl.value : '';
  const destPath = destPathEl ? destPathEl.value.trim() : '';

  if (!remote) {
    notify(tr('modal.gdrive_remote_to_validate', '검증할 리모트를 선택해 주세요.'), 'warning');
    return;
  }

  if (typeof window.showToast === 'function') {
    window.showToast(tr('modal.gdrive_validating', '대상 리모트/경로 검증 중...'), 'info');
  }

  fetch('/api/gdrive-copy/validate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ remote, dest_path: destPath }),
  })
    .then(readResponse)
    .then(({ ok, data, reference }) => {
      if (ok) {
        notify(data.account_email
          ? tr('modal.gdrive_validated_account', '검증했습니다. 계정: {account}', { account: data.account_email })
          : tr('modal.gdrive_validated', '검증했습니다.'), 'success');
      } else {
        notify(failureText(data, reference, 'modal.gdrive_validate_failed', '검증하지 못했습니다'), 'error', reference);
      }
    })
    .catch((error) => {
      if (error?.name !== 'AbortError') notify(connectionFailureText(), 'error');
    });
}

export function openPathBrowser() {
  const modal = document.getElementById('path-browser-modal');
  if (!modal) return;

  // 초기 경로 설정
  pathBrowserCurrentPath = '';

  modal.style.display = 'flex';
  refreshPathBrowser();
}

export function closePathBrowser() {
  pathRequest++;
  pathConfirmed = false;
  const modal = document.getElementById('path-browser-modal');
  if (modal) modal.style.display = 'none';
}

export async function refreshPathBrowser() {
  const inputEl = document.getElementById('path-browser-input');
  if (inputEl) {
    const candidatePath = inputEl.value.trim();
    if (candidatePath.length > MAX_PATH_BROWSER_INPUT_LENGTH) {
      alert(tr('modal.path_browser_input_too_long', '경로 입력은 최대 {max}자까지 허용됩니다.', { max: MAX_PATH_BROWSER_INPUT_LENGTH }));
      return;
    }
    pathBrowserCurrentPath = candidatePath;
  }

  return loadPathBrowserItems();
}

// 목록 칸의 안내 한 줄(불러오는 중, 하위 폴더 없음, 오류). 글자로만 넣는다.
function pathBrowserNote(text, { error = false } = {}) {
  const note = document.createElement('div');
  note.className = error ? 'path-browser-note is-error' : 'path-browser-note';
  if (error) note.setAttribute('role', 'alert');
  note.textContent = text;
  return note;
}

// 목록을 다시 그리면 눌렀던 항목이 사라진다. 초점이 목록 안(또는 사라진 항목)에 있었으면 새 목록의 첫 항목,
// 항목이 없으면 경로 입력칸으로 옮겨 대화상자 안에 남긴다.
function keepFocusInBrowser(listEl, hadFocus) {
  if (!hadFocus) return;
  const target = listEl.querySelector('button') || document.getElementById('path-browser-input');
  target?.focus({ preventScroll: true });
}

export async function loadPathBrowserItems() {
  const listEl = document.getElementById('path-browser-list');
  const inputEl = document.getElementById('path-browser-input');

  if (!listEl) return false;
  const request = ++pathRequest;
  const requestedPath = pathBrowserCurrentPath;
  pathConfirmed = false;
  const active = document.activeElement;
  const hadFocus = !!active && (listEl.contains(active) || active === document.body);

  // UI 업데이트
  if (inputEl) inputEl.value = pathBrowserCurrentPath;
  listEl.setAttribute('aria-busy', 'true');
  listEl.replaceChildren(pathBrowserNote(tr('common.loading', '불러오는 중...')));

  let result;
  try {
    const params = new URLSearchParams();
    params.append('path', pathBrowserCurrentPath);
    result = await readResponse(await fetch(`/api/media/browse-paths?${params.toString()}`));
  } catch (error) {
    if (request !== pathRequest || error?.name === 'AbortError') return false;
    console.error('[PathBrowser] 경로 탐색 오류:', error);
    result = { ok: false, data: {}, reference: '' };
  }
  if (request !== pathRequest) return false;
  listEl.removeAttribute('aria-busy');

  if (!result.ok) {
    // 서버 안내(번호를 뗀 것)와 문의 번호 한 줄. 입력칸과 버튼은 그대로 쓸 수 있다.
    const server = stripErrorReference(result.data.error, result.reference);
    listEl.replaceChildren(pathBrowserNote(server
      ? tr('modal.path_browser_failed_with', '폴더 목록을 불러오지 못했습니다: {error}', { error: server })
      : tr('modal.path_browser_failed', '폴더 목록을 불러오지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.'), { error: true }));
    const line = createErrorReference(result.reference);
    if (line) listEl.append(line);
    keepFocusInBrowser(listEl, hadFocus);
    return false;
  }

  const items = Array.isArray(result.data.items) ? result.data.items : [];
  pathBrowserCurrentPath = result.data.currentPath || '';
  pathConfirmed = true;
  if (inputEl && inputEl.value === requestedPath) inputEl.value = pathBrowserCurrentPath;

  if (items.length === 0) {
    listEl.replaceChildren(pathBrowserNote(tr('modal.path_browser_empty', '하위 폴더가 없습니다.')));
    keepFocusInBrowser(listEl, hadFocus);
    return true;
  }

  // 디렉토리 목록: 키보드로도 고를 수 있게 버튼으로 그린다. 폴더 이름은 글자로만 넣는다.
  listEl.replaceChildren();
  items.forEach(item => {
    const itemEl = document.createElement('button');
    itemEl.type = 'button';
    itemEl.className = 'path-browser-item';
    itemEl.dataset.path = item.path;
    itemEl.addEventListener('click', () => {
      pathBrowserCurrentPath = item.path;
      loadPathBrowserItems();
    });
    const up = item.name === '..';
    const icon = document.createElement('i');
    icon.className = `fa-solid ${up ? 'fa-arrow-up' : 'fa-folder'}`;
    icon.setAttribute('aria-hidden', 'true');
    const name = document.createElement('span');
    name.className = 'path-browser-item-name';
    name.textContent = up ? tr('modal.path_browser_up', '상위 폴더') : item.name;
    if (!up) name.setAttribute('translate', 'no');
    itemEl.append(icon, name);
    listEl.appendChild(itemEl);
  });
  keepFocusInBrowser(listEl, hadFocus);
  return true;
}

export async function selectPathFromBrowser() {
  const pathEl = document.getElementById('library-form-path');
  if (!pathEl) return;
  const input = document.getElementById('path-browser-input');
  if (!pathConfirmed || (input && input.value.trim() !== pathBrowserCurrentPath)) {
    if (!await refreshPathBrowser() || (input && input.value.trim() !== pathBrowserCurrentPath)) return;
  }

  if (!pathBrowserCurrentPath) {
    alert(tr('modal.path_browser_choose', '경로를 선택하세요.'));
    return;
  }

  // 기존 경로 가져오기
  const existing = pathEl.value.trim();
  let newPaths = existing ? existing.split('\n').map(p => p.trim()).filter(p => p) : [];

  // 중복 체크
  if (!newPaths.includes(pathBrowserCurrentPath)) {
    newPaths.push(pathBrowserCurrentPath);
  }

  if (newPaths.length > MAX_LIBRARY_PATHS) {
    alert(tr('modal.path_browser_too_many', '경로는 최대 {max}개까지 입력할 수 있습니다.', { max: MAX_LIBRARY_PATHS }));
    return;
  }
  if (newPaths.some(p => p.length > MAX_LIBRARY_PATH_LINE_LENGTH)) {
    alert(tr('modal.path_browser_line_too_long', '각 경로는 최대 {max}자까지 허용됩니다.', { max: MAX_LIBRARY_PATH_LINE_LENGTH }));
    return;
  }
  const joined = newPaths.join('\n');
  if (joined.length > MAX_LIBRARY_PATH_TEXT_LENGTH) {
    alert(tr('modal.path_browser_text_too_long', '경로 입력 길이는 최대 {max}자까지 허용됩니다.', { max: MAX_LIBRARY_PATH_TEXT_LENGTH }));
    return;
  }

  pathEl.value = joined;

  // 경로가 rclone/원격 마운트인지 자동 감지하여 is_remote 체크박스 업데이트
  detectAndUpdateRemoteFlag(pathBrowserCurrentPath);

  closePathBrowser();
}

export function detectAndUpdateRemoteFlag(path) {
  const isRemoteCheckbox = document.getElementById('library-form-remote');
  if (!isRemoteCheckbox) return;

  const pathLower = path.toLowerCase();
  const isLikelyRemote =
    pathLower.includes('rclone') ||
    pathLower.includes('gdrive') ||
    pathLower.includes('onedrive') ||
    pathLower.includes('nas') ||
    pathLower.includes('network') ||
    pathLower.includes('vfs') ||
    /^[a-z]:\\\\?rclone/i.test(path) ||  // Windows: C:\rclone
    /^\/mnt\/(rclone|gdrive)/i.test(path); // Linux: /mnt/rclone

  isRemoteCheckbox.checked = isLikelyRemote;
  isRemoteCheckbox.dispatchEvent(new Event('change'));
}

export function updateRemoteWarning() {
  const remoteCheckbox = document.getElementById('library-form-remote');
  const warningEl = document.getElementById('library-form-remote-warning');
  if (!warningEl || !remoteCheckbox) return;

  if (remoteCheckbox.checked) {
    warningEl.style.display = 'block';
  } else {
    warningEl.style.display = 'none';
  }
}

export function enableVFSCheckForRemote() {
  console.log('[VFS] Remote path selected - VFS should be enabled in scan settings');
}
