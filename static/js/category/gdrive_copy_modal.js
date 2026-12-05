// gdrive_copy_modal.js – 구글 드라이브 "복사해오기" 전용 모달 (실험적)
// 카테고리와 무관한 독립 동작이다 — 리모트 + 저장할 로컬 폴더만 있으면 실행된다.
// 복사해온 파일을 카테고리로 등록할지는 완료 후 사용자가 별도로 정한다
// (2026-08-23, "복사 전용 카테고리를 미리 만들어두게 강제할 이유가 없다"는 판단).
//
// 고정 문구는 템플릿의 data-i18n(modal.gdrive_copy_*), 여기서 띄우는 안내는 같은 키로 화면 언어를 따른다.
// 서버 안내(error)는 글자 그대로, 끝의 문의 번호는 떼어 알림 아래 줄로 둔다. 연결 실패의 예외 글은 보이지 않는다.
import { state } from '../state.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

function tr(key, fallback, vars = {}) {
  const value = window.i18n?.t?.(key, vars, fallback);
  if (typeof value === 'string' && value && value !== key && value !== fallback) return value;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match));
}

function toast(msg, type = 'info', reference = '') {
  if (typeof window.showToast === 'function') {
    window.showToast(msg, type, reference ? { reference } : undefined);
  } else {
    alert(reference ? `${msg}\n${tr('common.error_reference_label', '문의 번호')}: ${reference}` : msg);
  }
}

function requestFailedText() {
  return tr('modal.gdrive_request_failed', '요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
}

// 응답 본문(JSON이 아니면 빈 객체)과 문의 번호(error_id, 없으면 5xx의 X-Request-ID).
async function readResponse(res) {
  const parsed = await res.json().catch(() => null);
  const data = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  const reference = errorReference(data)
    || (res.status >= 500 ? errorReference({ error_id: res.headers?.get?.('X-Request-ID') }) : '');
  return { ok: res.ok && data.success === true, status: res.status, data, reference };
}

async function loadRemotes() {
  const selectEl = document.getElementById('gdrive-copy-form-remote');
  const emptyEl = document.getElementById('gdrive-copy-form-remote-empty');
  if (!selectEl) return;

  let result;
  try {
    result = await readResponse(await fetch('/api/gdrive-copy/remotes'));
  } catch (error) {
    if (error?.name === 'AbortError') return;
    console.error('[GdriveCopyModal] 리모트 목록 조회 오류:', error);
    result = { ok: false, data: {}, reference: '' };
  }
  const remotes = result.ok && Array.isArray(result.data.remotes) ? result.data.remotes.filter(r => r.usable) : [];

  // 리모트 이름은 서버 값이라 글자로만 넣는다.
  selectEl.replaceChildren(new Option(tr('modal.gdrive_copy_remote_none', '사용 안 함'), ''),
    ...remotes.map(r => new Option(r.name, r.name)));

  if (!emptyEl) return;
  if (!result.ok) {
    const server = stripErrorReference(result.data.error, result.reference);
    emptyEl.replaceChildren(document.createTextNode(server
      ? tr('modal.gdrive_remotes_failed', '리모트 목록을 불러오지 못했습니다: {error}', { error: server })
      : requestFailedText()));
    const line = createErrorReference(result.reference);
    if (line) emptyEl.append(line);
    emptyEl.style.display = 'block';
    return;
  }
  emptyEl.textContent = tr('modal.gdrive_copy_remote_empty', '쓰기 가능한 rclone Drive 리모트를 찾지 못했습니다.');
  emptyEl.style.display = remotes.length === 0 ? 'block' : 'none';
}

async function detectMountRootForCopyModal() {
  const remoteEl = document.getElementById('gdrive-copy-form-remote');
  const destPathEl = document.getElementById('gdrive-copy-form-dest-path');
  const rcloneUrlEl = document.getElementById('gdrive-copy-form-rclone-url');
  const hintEl = document.getElementById('gdrive-copy-form-dest-path-hint');
  if (!remoteEl || !remoteEl.value) {
    toast(tr('modal.gdrive_remote_first', '먼저 연결할 리모트를 선택해 주세요.'), 'warning');
    return;
  }
  if (!destPathEl || !destPathEl.value.trim()) {
    toast(tr('modal.gdrive_copy_dest_first', '먼저 저장할 로컬 폴더 경로를 입력해 주세요.'), 'warning');
    return;
  }

  toast(tr('modal.gdrive_copy_checking', '마운트 루트 확인 중...'), 'info');
  let result;
  try {
    result = await readResponse(await fetch('/api/gdrive-copy/detect-mount-root', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        type: state.currentLibraryType,
        physical_path: destPathEl.value.trim(),
        rclone_rc_url: rcloneUrlEl ? rcloneUrlEl.value : '',
        remote: remoteEl.value,
      }),
    }));
  } catch (err) {
    if (err?.name !== 'AbortError') toast(requestFailedText(), 'error');
    return;
  }
  const { ok, status, data, reference } = result;
  if (ok && data.mount_root) {
    toast(tr('modal.gdrive_copy_root_found', '마운트 루트를 확인했습니다: {path}', { path: data.mount_root }), 'success');
    if (hintEl) {
      hintEl.removeAttribute('data-i18n');
      hintEl.textContent = tr('modal.gdrive_copy_root_hint', '마운트 루트: {path}. Drive 쪽 목적지는 이 아래 상대경로로 자동 생성됩니다.', { path: data.mount_root });
    }
    return;
  }
  // 200으로 온 "찾지 못함"은 화면 언어 안내로, 그 밖의 실패는 서버 안내(없으면 연결 안내)로 알린다.
  const message = status === 200
    ? tr('modal.gdrive_copy_root_missing', '마운트 루트를 찾지 못했습니다. 아래 "마운트 루트 직접 입력"에 실제 마운트 경로를 입력해 주세요.')
    : stripErrorReference(data.error, reference) || requestFailedText();
  toast(message, 'error', reference);
  const overrideGroup = document.getElementById('gdrive-copy-form-mount-root-override-group');
  if (overrideGroup) overrideGroup.style.display = 'block';
}

export function openGdriveCopyModal() {
  const modal = document.getElementById('gdrive-copy-modal');
  const form = document.getElementById('gdrive-copy-form');
  if (!modal || !form) return;

  form.reset();
  loadRemotes();

  const overrideGroup = document.getElementById('gdrive-copy-form-mount-root-override-group');
  if (overrideGroup) overrideGroup.style.display = 'none';
  const hintEl = document.getElementById('gdrive-copy-form-dest-path-hint');
  if (hintEl) {
    hintEl.setAttribute('data-i18n', 'modal.gdrive_copy_dest_hint');
    hintEl.textContent = tr('modal.gdrive_copy_dest_hint', '폴더가 아직 없어도 괜찮습니다. Drive 쪽 목적지 폴더는 이 경로에서 마운트 루트를 뺀 나머지로 자동 생성됩니다.');
  }

  const detectBtn = document.querySelector('[data-role="gdrive-copy-detect-mount-root"]');
  if (detectBtn && !detectBtn.dataset.listenerBound) {
    detectBtn.dataset.listenerBound = 'true';
    detectBtn.addEventListener('click', detectMountRootForCopyModal);
  }

  modal.style.display = 'flex';
}

export function closeGdriveCopyModal() {
  const modal = document.getElementById('gdrive-copy-modal');
  if (modal) modal.style.display = 'none';
}

export async function submitGdriveCopyForm(event) {
  if (event) {
    event.preventDefault();
    if (typeof event.stopPropagation === 'function') event.stopPropagation();
  }

  const remote = document.getElementById('gdrive-copy-form-remote')?.value || '';
  const destLocalPath = document.getElementById('gdrive-copy-form-dest-path')?.value.trim() || '';
  const rcloneRcUrl = document.getElementById('gdrive-copy-form-rclone-url')?.value.trim() || '';
  const sourceLinks = document.getElementById('gdrive-copy-form-links')?.value.trim() || '';
  const mountRootOverride = document.getElementById('gdrive-copy-form-mount-root-override')?.value.trim() || '';

  if (!remote) {
    toast(tr('modal.gdrive_copy_remote_required', '연결할 리모트를 선택해 주세요.'), 'warning');
    return;
  }
  if (!destLocalPath) {
    toast(tr('modal.gdrive_copy_dest_required', '저장할 로컬 폴더 경로를 입력해 주세요.'), 'warning');
    return;
  }
  if (!sourceLinks) {
    toast(tr('modal.gdrive_copy_links_required', '구글 드라이브 공유 폴더 링크를 입력해 주세요.'), 'warning');
    return;
  }

  const submitBtn = document.querySelector('#gdrive-copy-form [data-role="gdrive-copy-submit"]');
  const startLabel = () => tr('modal.gdrive_copy_start', '복사 시작');
  try {
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = tr('modal.gdrive_copy_requesting', '요청 중...');
    }

    const { ok, data, reference } = await readResponse(await fetch('/api/gdrive-copy/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        type: state.currentLibraryType,
        remote,
        dest_local_path: destLocalPath,
        rclone_rc_url: rcloneRcUrl,
        source_links: sourceLinks,
        mount_root_override: mountRootOverride,
      }),
    }));

    if (ok) {
      closeGdriveCopyModal();
      toast(tr('modal.gdrive_copy_started', '복사를 시작했습니다. 진행 상황은 스캔 활동에서 볼 수 있습니다.'), 'success');
    } else {
      const server = stripErrorReference(data.error, reference);
      toast(server ? tr('modal.gdrive_copy_start_failed', '복사를 시작하지 못했습니다: {error}', { error: server }) : requestFailedText(),
        'error', reference);
    }
  } catch (e) {
    if (e?.name !== 'AbortError') toast(requestFailedText(), 'error');
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = startLabel();
    }
  }
}

export function triggerAddGdriveCopy() {
  openGdriveCopyModal();
}
