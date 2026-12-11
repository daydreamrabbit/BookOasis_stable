// crud_controller.js – 카테고리 생성/수정/삭제, 스캔/중단, 보관함 이관 및 폼 UI 조작
import { state } from '../state.js';
import * as api from '../api.js';
import { selectCategory } from '../category_navigation.js';
import { currentTargetLibrary } from './context_menu.js';
import { updateRemoteWarning, enableVFSCheckForRemote, loadGdriveCopyRemotes, detectGdriveMountRoot } from './path_browser.js';
import { buildKindOptionsHtml, isSelectableLibraryKind } from './kind_options.js';
import { coverRatioAttr, normalizeCoverAspectRatio } from '../utils/cover_ratio.js';
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

// 사이드바 안에서 초점이 있던 항목을 다시 그린 뒤에도 찾을 수 있는 선택자(서재·그룹은 종류와 번호, 버튼은 역할).
function sidebarFocusSelector(element) {
  if (!element?.closest?.('.library-sidebar')) return '';
  const item = element.closest('[data-type][data-id], [data-role]');
  if (!item) return '';
  if (item.dataset.type && item.dataset.id) {
    return `[data-type="${CSS.escape(item.dataset.type)}"][data-id="${CSS.escape(item.dataset.id)}"]`;
  }
  return `[data-role="${CSS.escape(item.dataset.role)}"]`;
}

// 서재 목록을 다시 그리면 초점이 있던 사이드바 항목이 새 항목으로 바뀌어 초점이 사라진다.
// 같은 항목(지운 서재면 지금 고른 항목)으로 돌려준다. 그사이 사용자가 다른 곳으로 옮겼으면 건드리지 않는다.
// selector: 요청을 보내기 전에 잡아 둔 선택자(요청 중에 화면이 바뀌어 초점이 먼저 사라질 수 있다).
async function reloadLibrarySidebar(selector = sidebarFocusSelector(document.activeElement)) {
  await window.loadLibraries?.();
  const active = document.activeElement;
  if (!selector || (active && active !== document.body && active.isConnected)) return;
  const sidebar = document.querySelector('.library-sidebar');
  const target = sidebar?.querySelector(selector) || sidebar?.querySelector('.menu-item.active');
  target?.focus({ preventScroll: true });
}

// 언어팩이 없거나 키가 빠졌을 때는 우리말 문구를 쓴다.
function tr(key, fallback, values = {}) {
  const value = window.i18n?.t?.(key, values, fallback);
  return value && value !== key ? value : fallback;
}

// 서버 오류 문구는 "<번역된 안내> [<문의 번호>]" 모양이다(utils/http_errors.py, 번호는 12자리 16진수).
// api.deleteLibrary처럼 error_id를 넘기지 않는 응답도 문구 끝에서 같은 번호를 찾는다.
const TRAILING_REFERENCE = /\s\[([0-9a-f]{12})\]$/;

// 연결 실패·시간 초과·읽을 수 없는 응답. api.js가 예외 대신 이런 실패 객체를 돌려줄 수도 있다.
const CONNECTION_FAILURES = new Set(['network_error', 'timeout', 'invalid_response']);

// 실패 응답에서 보여 줄 안내(번호를 뗀 서버 문구, 없으면 fallbackKey 문구)와 문의 번호를 꺼낸다.
function failureParts(result, fallbackKey, fallback) {
  const raw = String(result?.error ?? '').trim();
  const reference = errorReference(result) || TRAILING_REFERENCE.exec(raw)?.[1] || '';
  return { reference, message: stripErrorReference(raw, reference) || tr(fallbackKey, fallback) };
}

// alert/confirm은 글자만 보이므로 문의 번호는 "문의 번호: …" 한 줄로 덧붙인다(scheduler.js와 같은 모양).
function withReference(text, reference) {
  return reference ? `${text}\n${tr('common.error_reference_label', '문의 번호')}: ${reference}` : text;
}

function notify(message, type) {
  if (typeof window.showToast === 'function') window.showToast(message, type);
  else alert(message);
}

// api.js의 safeFetch는 로그인이 풀린 응답(401)이면 로그인 화면으로 옮기면서 이 오류를 던진다.
// 그때는 연결 오류 창을 띄워 이동을 막지 않는다.
function isLoginRedirect(error) {
  return error?.message === 'Unauthorized';
}

function escapeOptionText(value) {
  return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function updateCoverRatioRowVisibility() {
  // 영상강좌 카테고리는 이미 16:9로 강제 고정되어 있어 이 토글이 무의미하므로 숨긴다.
  const row = document.getElementById('library-form-cover-ratio-row');
  if (row) row.style.display = state.currentLibraryType === 'video' ? 'none' : '';
}

function updateHideTitleRowVisibility() {
  // 제목 감추기(넷플릭스 스타일)는 일반/성인 도서 그리드 전용 기능이다.
  const row = document.getElementById('library-form-hide-title-row');
  const isBookSession = state.currentLibraryType === 'general' || state.currentLibraryType === 'adult';
  if (row) row.style.display = isBookSession ? '' : 'none';
}

function updateFolderCoverRowVisibility() {
  const row = document.getElementById('library-form-folder-cover-row');
  const isBookSession = state.currentLibraryType === 'general' || state.currentLibraryType === 'adult';
  if (row) row.style.display = isBookSession ? '' : 'none';
}

const MAX_LIBRARY_NAME_LENGTH = 25;
// 서버가 경로와 서재 종류가 맞지 않아 보인다며 확인을 구할 때(needs_confirmation)의 종류별 문구.
const MEDIA_MISMATCH_CONFIRM_KEYS = {
  audiobook_in_book_category: 'category.mismatch_audiobook_confirm',
  book_in_audiobook_category: 'category.mismatch_book_confirm',
};
const MAX_LIBRARY_PATHS = 20;
const MAX_LIBRARY_PATH_LINE_LENGTH = 1024;
const MAX_LIBRARY_PATH_TEXT_LENGTH = 8192;

function populateLibraryGroupSelect(selectedGroupId = '') {
  const select = document.getElementById('library-form-group-id');
  if (!select) return;
  const selected = selectedGroupId == null ? '' : String(selectedGroupId);
  select.innerHTML = `<option value="" data-i18n="modal.group_none">${escapeOptionText(tr('modal.group_none', '미분류'))}</option>` + (state.libraryGroups || []).map((group) => {
    const groupId = String(group.id);
    const safeName = String(group.name || '')
      .replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    return `<option value="${groupId}"${groupId === selected ? ' selected' : ''}>${safeName}</option>`;
  }).join('');
  select.value = selected;
}

// 카테고리 속성(content_kind) 선택지. 저장된 코드가 목록에 없으면 원문으로 보여 값이 바뀌지 않게 한다.
function populateContentKindSelect(selectedCode = '') {
  const select = document.getElementById('library-form-content-kind');
  if (!select) return;
  const translated = window.i18n?.t?.('modal.content_kind_unspecified');
  const unspecifiedLabel = translated && translated !== 'modal.content_kind_unspecified' ? translated : '미지정';
  select.innerHTML = buildKindOptionsHtml(state.libraryKinds, selectedCode, unspecifiedLabel);
  // 첫 항목('미지정')은 언어를 바꾸면 translateDOM이 다시 번역한다.
  if (select.options[0]) select.options[0].dataset.i18n = 'modal.content_kind_unspecified';
  select.value = !selectedCode || selectedCode === 'unspecified' ? '' : String(selectedCode);
}

// 속성 관리 모달에서 종류를 추가/변경/삭제하면 열려 있는 라이브러리 모달의 선택지도 새로 채운다.
window.addEventListener('library:kinds-changed', () => {
  populateContentKindSelect(document.getElementById('library-form-content-kind')?.value || '');
});

const MAX_LIBRARY_GROUP_NAME_LENGTH = 25;

// 그룹 이름 입력값을 확인한다. 쓸 수 없으면 안내를 띄우고 null을 돌려준다(서버도 같은 규칙으로 막는다).
function cleanGroupName(name) {
  const cleanName = String(name ?? '').trim();
  if (cleanName && cleanName.length <= MAX_LIBRARY_GROUP_NAME_LENGTH) return cleanName;
  alert(tr('category.group_name_invalid', `그룹 이름은 1~${MAX_LIBRARY_GROUP_NAME_LENGTH}자로 입력해 주세요.`,
    { count: MAX_LIBRARY_GROUP_NAME_LENGTH }));
  return null;
}

// 그룹 추가·이름 변경·삭제 요청. 실패하면 서버 안내와 문의 번호를 알리고 false를 돌려준다.
async function sendLibraryGroupRequest(request, formData, fallbackKey, fallback) {
  let result;
  try {
    result = await request(formData);
  } catch (error) {
    console.error('[Category-CRUD] 그룹 요청 실패:', error);
    if (!isLoginRedirect(error) && error?.name !== 'AbortError') alert(tr('category.server_error', '서버 연결 중 오류가 발생했습니다.'));
    return false;
  }
  if (result?.success) return true;
  if (CONNECTION_FAILURES.has(result?.error_code)) {
    alert(tr('category.server_error', '서버 연결 중 오류가 발생했습니다.'));
    return false;
  }
  const failure = failureParts(result, fallbackKey, fallback);
  alert(withReference(failure.message, failure.reference));
  return false;
}

export async function triggerAddLibraryGroup() {
  const focusSelector = sidebarFocusSelector(document.activeElement);
  const name = prompt(tr('category.group_add_prompt', '새 그룹 이름을 입력하세요.'));
  if (name === null) return;
  const cleanName = cleanGroupName(name);
  if (cleanName === null) return;
  const formData = new FormData();
  formData.append('type', state.currentLibraryType);
  formData.append('name', cleanName);
  if (!await sendLibraryGroupRequest(api.addLibraryGroup, formData, 'category.group_add_failed', '그룹을 추가하지 못했습니다.')) return;
  await reloadLibrarySidebar(focusSelector);
}

export async function triggerEditLibraryGroup(group) {
  const focusSelector = sidebarFocusSelector(document.activeElement);
  const name = prompt(tr('category.group_rename_prompt', '그룹 이름을 입력하세요.'), group?.name || '');
  if (name === null) return;
  const cleanName = cleanGroupName(name);
  if (cleanName === null) return;
  const formData = new FormData();
  formData.append('type', state.currentLibraryType);
  formData.append('id', group.id);
  formData.append('name', cleanName);
  if (!await sendLibraryGroupRequest(api.editLibraryGroup, formData, 'category.group_rename_failed', '그룹 이름을 바꾸지 못했습니다.')) return;
  await reloadLibrarySidebar(focusSelector);
}

export async function triggerDeleteLibraryGroup(group) {
  const focusSelector = sidebarFocusSelector(document.activeElement);
  const name = group?.name || '';
  if (!confirm(tr('category.group_delete_confirm', `'${name}' 그룹을 삭제할까요? 그룹 안의 서재는 미분류로 옮겨집니다.`, { name }))) return;
  const formData = new FormData();
  formData.append('type', state.currentLibraryType);
  formData.append('id', group.id);
  if (!await sendLibraryGroupRequest(api.deleteLibraryGroup, formData, 'category.group_delete_failed', '그룹을 삭제하지 못했습니다.')) return;
  await reloadLibrarySidebar(focusSelector);
}

let formRevision = 0;
// ── 서재 추가·수정 창의 오류 표시 ─────────────────────────────────────────────
// 예전에는 입력 오류를 alert 창으로 띄웠고, 창을 닫으면 초점이 저장 단추에 남아 어느 입력란인지 알 수 없었다.
// 이제 입력 오류는 그 입력란 바로 아래에 화면 언어로 보여 주고
// aria-invalid·aria-describedby로 이은 뒤 입력란에 초점을 둔다. 서버가 어느 입력란의 문제인지 알려 준 거절
// (error_code)도 그 입력란 아래에, 그 밖의 저장 실패는 저장 단추 위 상자에 문의 번호와 함께 보여 준다
// (초점은 저장 단추). 입력란을 고치기 시작하면 그 안내를 지우고, 창을 다시 열면 모두 지운다.
// 화면 언어를 바꾸면 앱 문구는 새 언어로 다시 쓴다(서버가 보낸 문구는 그대로).
const LIBRARY_FIELD_BY_ERROR_CODE = {
  invalid_library_path: 'library-form-path',
  library_name_required: 'library-form-name',
  library_name_too_long: 'library-form-name',
  library_name_exists: 'library-form-name',
  invalid_content_kind: 'library-form-content-kind',
};
// 보이는 오류 상자 → 지금 화면 언어로 { text, reference }를 만드는 함수
const libraryErrorTexts = new Map();

function libraryErrorBox(field) {
  return document.getElementById(field ? `${field.id}-error` : 'library-form-error');
}

function setDescribedBy(field, id, linked) {
  const ids = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(value => value && value !== id);
  if (linked) ids.push(id);
  if (ids.length) field.setAttribute('aria-describedby', ids.join(' '));
  else field.removeAttribute('aria-describedby');
}

function hideLibraryError(box) {
  if (!box) return;
  box.hidden = true;
  box.replaceChildren();
  libraryErrorTexts.delete(box);
}

function clearLibraryFieldError(field) {
  const box = libraryErrorBox(field);
  field.removeAttribute('aria-invalid');
  if (box) setDescribedBy(field, box.id, false);
  hideLibraryError(box);
}

function clearLibraryFormErrors(form) {
  form?.querySelectorAll('[aria-invalid="true"]').forEach(clearLibraryFieldError);
  hideLibraryError(libraryErrorBox(null));
}

function renderLibraryError(box) {
  const { text, reference } = libraryErrorTexts.get(box)();
  const line = document.createElement('p');
  line.textContent = text;
  const referenceLine = createErrorReference(reference);
  box.replaceChildren(...(referenceLine ? [line, referenceLine] : [line]));
}

// message: 지금 화면 언어의 문구를 돌려주는 함수. 상자가 없는 화면(예전 템플릿)에서는 예전처럼 alert로 알린다.
function showLibraryFormError(form, message, { field = null, reference = '' } = {}) {
  clearLibraryFormErrors(form);
  const box = libraryErrorBox(field);
  if (!box) {
    alert(withReference(message(), reference));
    field?.focus();
    return;
  }
  libraryErrorTexts.set(box, () => ({ text: message(), reference }));
  renderLibraryError(box);
  box.hidden = false;
  if (field) {
    field.setAttribute('aria-invalid', 'true');
    setDescribedBy(field, box.id, true);
    field.focus();
  }
}

window.addEventListener('kiwiki_language_changed', () => {
  for (const box of libraryErrorTexts.keys()) {
    if (box.isConnected && !box.hidden) renderLibraryError(box);
  }
});

function beginLibraryForm(form, libraryType, librarySectionId = null) {
  formRevision++;
  clearTimeout(gdriveMountRootAutoDetectTimer);
  form.dataset.libraryType = libraryType;
  form.dataset.librarySectionId = librarySectionId ?? '';
  clearLibraryFormErrors(form);
  if (!form.dataset.errorListenerBound) {
    form.dataset.errorListenerBound = 'true';
    const fixing = (event) => {
      if (event.target?.getAttribute?.('aria-invalid') === 'true') clearLibraryFieldError(event.target);
    };
    form.addEventListener('input', fixing);
    form.addEventListener('change', fixing);
  }
  const submit = document.getElementById('library-form-submit-btn');
  if (submit?.disabled) {
    submit.disabled = false;
    submit.innerText = i18n.t('category.save');
  }
}

export function triggerAddLibrary() {
  console.log('[Category-CRUD] triggerAddLibrary() 진입');
  const modal = document.getElementById('library-form-modal');
  const title = document.getElementById('library-modal-title');
  const form = document.getElementById('library-crud-form');
  
  console.log('[Category-CRUD] modal 검색 결과:', modal, 'form 검색 결과:', form);
  if (!modal || !form) {
    console.error('[Category-CRUD] Error: library-form-modal 또는 library-crud-form 엘리먼트를 찾을 수 없습니다.');
    return;
  }
  form.reset();
  beginLibraryForm(form, state.currentLibraryType, state.currentLibrarySectionId);
  document.getElementById('library-form-id').value = '';
  populateLibraryGroupSelect('');
  populateContentKindSelect('');
  const remoteEl = document.getElementById('library-form-remote');
  if (remoteEl) {
    remoteEl.checked = false;
    remoteEl.dispatchEvent(new Event('change'));
  }
  updateAdvancedStatusDot(false);
  const advancedDetailsEl = document.getElementById('library-form-advanced-details');
  if (advancedDetailsEl) advancedDetailsEl.open = false;
  const gdriveCopyDetailsEl = document.getElementById('library-form-gdrive-copy-details');
  if (gdriveCopyDetailsEl) gdriveCopyDetailsEl.open = false;

  // 이동 버튼 숨김
  const moveBtn = document.getElementById('library-form-move-btn');
  if (moveBtn) moveBtn.style.display = 'none';

  // Rclone RC URL 초기화 및 숨김
  const rcloneUrlEl = document.getElementById('library-form-rclone-url');
  if (rcloneUrlEl) rcloneUrlEl.value = '';
  const rcloneGroup = document.getElementById('library-form-rclone-url-group');
  if (rcloneGroup) rcloneGroup.style.display = 'none';

  // 아이콘 및 컬러 칩 초기화
  const iconInput = document.getElementById('library-form-icon');
  if (iconInput) iconInput.value = 'fa-book';
  document.querySelectorAll('.category-icon-selector .icon-option').forEach(el => {
    if (el.dataset.icon === 'fa-book') el.classList.add('active');
    else el.classList.remove('active');
  });
  const colorInput = document.getElementById('library-form-color');
  if (colorInput) colorInput.value = '#94a3b8';
  document.querySelectorAll('.category-color-selector .color-option').forEach(el => {
    if (el.dataset.color === '#94a3b8') el.classList.add('active');
    else el.classList.remove('active');
  });
  updateAppearancePreview('fa-book', '#94a3b8');

  const hideCoverEl = document.getElementById('library-form-hide-cover');
  if (hideCoverEl) hideCoverEl.checked = false;

  const coverRatio43El = document.getElementById('library-form-cover-ratio-4-3');
  if (coverRatio43El) coverRatio43El.checked = true;
  updateCoverRatioRowVisibility();

  const hideTitleEl = document.getElementById('library-form-hide-title');
  if (hideTitleEl) hideTitleEl.checked = false;
  updateHideTitleRowVisibility();
  const folderCoverEl = document.getElementById('library-form-use-folder-cover');
  if (folderCoverEl) folderCoverEl.checked = false;
  updateFolderCoverRowVisibility();

  const useFolderCoverEl = document.getElementById('library-form-use-folder-cover');
  if (useFolderCoverEl) useFolderCoverEl.checked = false;

  const gdriveViewMirrorEl = document.getElementById('library-form-gdrive-view-mirror-path');
  if (gdriveViewMirrorEl) gdriveViewMirrorEl.value = '';
  // loadGdriveCopyRemotes()는 비동기라 <select>가 직전에 연 카테고리의 값을 그대로
  // 들고 있을 수 있다 — updateGdriveSectionVisibility()가 그 값을 읽기 전에 먼저
  // 동기적으로 비워서, 새 카테고리 모달이 항상 접힌 상태로 열리게 한다.
  const gdriveCopyRemoteSelectEl = document.getElementById('library-form-gdrive-copy-remote');
  if (gdriveCopyRemoteSelectEl) gdriveCopyRemoteSelectEl.value = '';
  loadGdriveCopyRemotes('');

  updateGdriveSectionVisibility();

  // 체크박스 변경 감지 바인딩 (최초 1회)
  if (remoteEl && !remoteEl.dataset.listenerBound) {
    remoteEl.dataset.listenerBound = 'true';
    remoteEl.addEventListener('change', (e) => {
      updateRemoteWarning();
      updateGdriveSectionVisibility();
      if (e.target.checked) {
        enableVFSCheckForRemote();
      }
    });
  }

  // 물리 경로 입력 변경 감지 바인딩 (최초 1회) — 공유 링크 유무에 따라 복사 설정 섹션 갱신
  const pathTextarea = document.getElementById('library-form-path');
  if (pathTextarea && !pathTextarea.dataset.gdriveListenerBound) {
    pathTextarea.dataset.gdriveListenerBound = 'true';
    pathTextarea.addEventListener('input', updateGdriveSectionVisibility);
  }
  // 리모트 선택 변경 감지 바인딩 (최초 1회) — loadGdriveCopyRemotes()가 매번 innerHTML만
  // 바꾸므로 <select> 엘리먼트 자체는 재사용됨, 리스너는 한 번만 걸면 계속 유효하다.
  const gdriveCopyRemoteEl = document.getElementById('library-form-gdrive-copy-remote');
  if (gdriveCopyRemoteEl && !gdriveCopyRemoteEl.dataset.gdriveListenerBound) {
    gdriveCopyRemoteEl.dataset.gdriveListenerBound = 'true';
    gdriveCopyRemoteEl.addEventListener('change', updateGdriveSectionVisibility);
  }

  if (title) {
    // 수정 모드에서 떼어 낸 번역 키를 되돌린다. 언어를 바꾸면 translateDOM이 다시 번역한다.
    const folders = state.librarySectionsEnabled;
    const label = folders ? 'settings.library_folders_add' : 'modal.add_category';
    title.dataset.i18n = label;
    delete title.dataset.editId;
    title.textContent = tr(label, folders ? '자료 폴더 추가' : '서재 추가');
  }
  console.log('[Category-CRUD] modal.style.display를 flex로 변경합니다. (이전값: ' + modal.style.display + ')');
  modal.style.display = 'flex';
}

export async function triggerEditLibrary() {
  if (!currentTargetLibrary || currentTargetLibrary.type === 'system') return;
  if (currentTargetLibrary.type === 'group') {
    await triggerEditLibraryGroup(currentTargetLibrary);
    return;
  }
  
  const modal = document.getElementById('library-form-modal');
  const title = document.getElementById('library-modal-title');
  const form = document.getElementById('library-crud-form');
  
  if (!modal || !form) return;

  // 이동 버튼 노출 및 텍스트 갱신
  const moveBtn = document.getElementById('library-form-move-btn');
  const libraryType = currentTargetLibrary.libraryType || state.currentLibraryType;
  if (moveBtn) {
    // Only General and Adult libraries move, into each other (POST /api/media/libraries/transfer).
    moveBtn.style.display = libraryType === 'general' || libraryType === 'adult' ? 'block' : 'none';
    const moveKey = libraryType === 'general' ? 'modal.move_to_adult' : 'modal.move_to_general';
    moveBtn.dataset.i18n = moveKey;
    moveBtn.textContent = tr(moveKey, libraryType === 'general' ? '성인 도서로 이동' : '일반 도서로 이동');
  }
  
  const id = currentTargetLibrary.id;
  const name = currentTargetLibrary.name;
  const item = [...document.querySelectorAll('[data-type="custom"][data-id]')]
    .filter(el => String(el.dataset.id) === String(id));
  const sidebarValues = (item.find(el => el.dataset.libraryType === libraryType)
    || item.find(el => !el.dataset.libraryType))?.dataset || {};
  // Settings has the library record even if this sidebar item has not rendered.
  const record = currentTargetLibrary.record;
  const value = (key, sidebarKey = key) => record ? record[key] : sidebarValues[sidebarKey];

  beginLibraryForm(form, libraryType);
  document.getElementById('library-form-id').value = id;
  document.getElementById('library-form-name').value = name;
  const groupIdVal = value('group_id', 'groupId') || '';
  populateLibraryGroupSelect(groupIdVal);
  populateContentKindSelect(value('content_kind', 'contentKind') || '');
  
  const pathVal = value('physical_path', 'path') || '';
  document.getElementById('library-form-path').value = pathVal;
  const isRemoteVal = String(value('is_remote', 'remote') || 0);
  const remoteEl = document.getElementById('library-form-remote');
  if (remoteEl) remoteEl.checked = (isRemoteVal === '1');
  updateAdvancedStatusDot(isRemoteVal === '1');
  const advancedDetailsEl = document.getElementById('library-form-advanced-details');
  if (advancedDetailsEl) advancedDetailsEl.open = (isRemoteVal === '1');

  // Rclone RC URL 값 바인딩 (노출 여부는 updateGdriveSectionVisibility()가 일괄 처리)
  const rcloneUrlVal = value('rclone_rc_url', 'rcloneUrl') || '';
  const rcloneUrlEl = document.getElementById('library-form-rclone-url');
  if (rcloneUrlEl) rcloneUrlEl.value = rcloneUrlVal;

  // 구글 드라이브 자동 복사 리모트/마운트 루트 바인딩
  const gdriveCopyRemoteVal = value('gdrive_copy_remote', 'gdriveCopyRemote') || '';
  const gdriveViewMirrorVal = value('gdrive_view_local_mirror_path', 'gdriveViewLocalMirrorPath') || '';
  const gdriveViewMirrorEl = document.getElementById('library-form-gdrive-view-mirror-path');
  if (gdriveViewMirrorEl) gdriveViewMirrorEl.value = gdriveViewMirrorVal;
  // 이미 리모트가 연결된 카테고리는 열자마자 섹션을 펼쳐서 설정을 바로 보여준다.
  const gdriveCopyDetailsEl = document.getElementById('library-form-gdrive-copy-details');
  if (gdriveCopyDetailsEl) gdriveCopyDetailsEl.open = !!gdriveCopyRemoteVal;
  const gdriveCopyStatusDotEl = document.getElementById('library-form-gdrive-copy-status-dot');
  if (gdriveCopyStatusDotEl) gdriveCopyStatusDotEl.classList.toggle('active', !!gdriveCopyRemoteVal);
  loadGdriveCopyRemotes(gdriveCopyRemoteVal);

  // 물리 경로/원격 체크박스 값이 모두 채워진 뒤 복사 설정 섹션 노출 여부 갱신
  updateGdriveSectionVisibility();
  const pathTextarea = document.getElementById('library-form-path');
  if (pathTextarea && !pathTextarea.dataset.gdriveListenerBound) {
    pathTextarea.dataset.gdriveListenerBound = 'true';
    pathTextarea.addEventListener('input', updateGdriveSectionVisibility);
  }
  const gdriveCopyRemoteEl2 = document.getElementById('library-form-gdrive-copy-remote');
  if (gdriveCopyRemoteEl2 && !gdriveCopyRemoteEl2.dataset.gdriveListenerBound) {
    gdriveCopyRemoteEl2.dataset.gdriveListenerBound = 'true';
    gdriveCopyRemoteEl2.addEventListener('change', updateGdriveSectionVisibility);
  }

  // 아이콘 및 컬러 칩 데이터 바인딩
  const iconVal = value('icon') || 'fa-book';
  const colorVal = value('color') || '#94a3b8';
  
  const iconInput = document.getElementById('library-form-icon');
  if (iconInput) iconInput.value = iconVal;
  document.querySelectorAll('.category-icon-selector .icon-option').forEach(el => {
    if (el.dataset.icon === iconVal) el.classList.add('active');
    else el.classList.remove('active');
  });

  const colorInput = document.getElementById('library-form-color');
  if (colorInput) colorInput.value = colorVal;
  document.querySelectorAll('.category-color-selector .color-option').forEach(el => {
    if (el.dataset.color === colorVal) el.classList.add('active');
    else el.classList.remove('active');
  });
  updateAppearancePreview(iconVal, colorVal);

  const hideCoverVal = String(value('hide_cover', 'hideCover') || 0);
  const hideCoverEl = document.getElementById('library-form-hide-cover');
  if (hideCoverEl) hideCoverEl.checked = (hideCoverVal === '1');

  const coverRatioVal = normalizeCoverAspectRatio(value('cover_aspect_ratio', 'coverAspectRatio'));
  const coverRatioEl = document.getElementById(`library-form-cover-ratio-${coverRatioAttr(coverRatioVal)}`);
  if (coverRatioEl) coverRatioEl.checked = true;
  updateCoverRatioRowVisibility();

  const hideTitleVal = String(value('hide_title', 'hideTitle') || 0);
  const hideTitleEl = document.getElementById('library-form-hide-title');
  if (hideTitleEl) hideTitleEl.checked = (hideTitleVal === '1');
  updateHideTitleRowVisibility();

  const useFolderCoverVal = String(value('use_folder_cover', 'useFolderCover') || 0);
  const folderCoverEl = document.getElementById('library-form-use-folder-cover');
  if (folderCoverEl) folderCoverEl.checked = (useFolderCoverVal === '1');
  updateFolderCoverRowVisibility();

  // 체크박스 변경 감지 바인딩 (최초 1회)
  if (remoteEl && !remoteEl.dataset.listenerBound) {
    remoteEl.dataset.listenerBound = 'true';
    remoteEl.addEventListener('change', (e) => {
      updateRemoteWarning();
      updateGdriveSectionVisibility();
      if (e.target.checked) {
        enableVFSCheckForRemote();
      }
    });
  }

  updateRemoteWarning();

  // 제목에는 ID가 들어가므로 translateDOM 대신 언어 변경 이벤트에서 다시 쓴다.
  title.removeAttribute('data-i18n');
  title.dataset.editId = String(id);
  title.textContent = tr('category.edit_title', `서재 편집 (ID: ${id})`, { id });
  modal.style.display = 'flex';
}

export async function triggerDeleteLibrary() {
  if (!currentTargetLibrary || currentTargetLibrary.type === 'system') return;
  if (currentTargetLibrary.type === 'group') {
    await triggerDeleteLibraryGroup(currentTargetLibrary);
    return;
  }
  const libraryName = currentTargetLibrary.name;
  const focusSelector = sidebarFocusSelector(document.activeElement);
  const confirmKey = document.getElementById('library-sections') ? 'category.hide_confirm' : 'category.delete_confirm';
  const confirmDel = confirm(i18n.t(confirmKey, {name: libraryName}));
  if (!confirmDel) return;

  const formData = new FormData();
  const libraryType = currentTargetLibrary.libraryType || state.currentLibraryType;
  formData.set('type', libraryType);
  formData.append('id', currentTargetLibrary.id);

  // 로딩 창 구현에 따라 문구가 innerHTML로 들어갈 수 있어 서재 이름(사용자 입력)은 넣지 않는다.
  if (typeof window.showGlobalLoadingSpinner === 'function') {
    window.showGlobalLoadingSpinner(tr('category.deleting', '서재와 관련 도서 정보를 삭제하는 중입니다…'));
  }

  try {
    const data = await api.deleteLibrary(formData);
    if (data.success) {
      if (typeof window.hideGlobalLoadingSpinner === 'function') {
        window.hideGlobalLoadingSpinner();
      }
      notify(data.queued === false ? data.message : i18n.t('category.delete_queued', { name: libraryName }), 'success');
      // Deletion is a navigation boundary, including details opened from Home
      // or search where currentLibraryId is not the deleted library's ID.
      const { goBackToList } = await import('../detail/index.js');
      goBackToList(false);
      state.detailLibraryId = null;
      state.detailSeriesName = '';
      state.detailRepresentativeBookId = null;
      state.detailBookIds = [];
      state.detailMeta = null;
      const detailView = document.getElementById('book-detail-view');
      if (detailView) detailView.replaceChildren();
      await selectCategory('home');
      await reloadLibrarySidebar(focusSelector);
      // Follow the queue so the scan activity shows the delete and the view is read again when it ends.
      window.dispatchEvent(new CustomEvent('kiwiki:scan-queued', { detail: { type: libraryType } }));
    } else {
      if (typeof window.hideGlobalLoadingSpinner === 'function') {
        window.hideGlobalLoadingSpinner();
      }
      const failure = failureParts(data, 'category.request_failed', '요청을 처리하지 못했습니다.');
      alert(withReference(tr('category.delete_fail', `서재를 삭제하지 못했습니다: ${failure.message}`, { error: failure.message }), failure.reference));
      // A proxy timeout does not prove the server rolled back the deletion.
      await reloadLibrarySidebar(focusSelector);
    }
  } catch (e) {
    if (typeof window.hideGlobalLoadingSpinner === 'function') {
      window.hideGlobalLoadingSpinner();
    }
    console.error('삭제 API 호출 오류:', e);
    if (!isLoginRedirect(e)) alert(tr('category.server_error', '서버 연결 중 오류가 발생했습니다.'));
    await reloadLibrarySidebar(focusSelector);
  }
}

function isScanAlreadyQueued(data) {
  return data?.already_queued === true || data?.error_code === 'scan_already_queued';
}

// 스캔 요청이 거절된 경우. 같은 서재가 이미 스캔 중이거나 기다리는 중(already_queued)이면 오류가 아니므로
// 짧은 안내로 알리고, 그 밖의 실패는 서버 안내(문의 번호를 뗀 것)와 문의 번호를 창으로 알린다.
function reportScanFailure(data) {
  if (isScanAlreadyQueued(data)) {
    notify(tr('category.scan_already_queued', '이 서재는 이미 스캔 중이거나 스캔을 기다리고 있습니다.'), 'info');
    return;
  }
  if (CONNECTION_FAILURES.has(data?.error_code)) {
    alert(tr('category.server_error', '서버 연결 중 오류가 발생했습니다.'));
    return;
  }
  const failure = failureParts(data, 'category.request_failed', '요청을 처리하지 못했습니다.');
  alert(withReference(tr('category.scan_fail', `스캔 요청 실패: ${failure.message}`, { error: failure.message }), failure.reference));
}

// 요청이 예외로 끝난 경우. 로그인 화면으로 옮기는 중이거나 사용자가 그만둔 요청(AbortError)은 알리지 않는다.
function reportScanException(error) {
  if (isLoginRedirect(error) || error?.name === 'AbortError') return;
  alert(tr('category.server_error', '서버 연결 중 오류가 발생했습니다.'));
}

// 그룹 스캔이 대기열 저장 실패(503)로 중간에 멈춘 경우. 실패 전까지 등록한 수(queued_count)와 이미 대기 중이라
// 건너뛴 수(skipped_count)를 알리고 다시 시도할지 묻는다. 다시 보내도 이미 등록된 서재는 건너뛴다(scan_routes.py).
function isPartialGroupScan(data) {
  return data?.success === false && (Number.isFinite(Number(data?.queued_count)) || Number.isFinite(Number(data?.skipped_count)))
    && (data.error_code === 'scan_queue_unavailable' || Number(data?.http_status) === 503);
}

function confirmGroupScanRetry(data) {
  const failure = failureParts(data, 'category.request_failed', '요청을 처리하지 못했습니다.');
  const queued = Math.max(0, Number(data.queued_count) || 0);
  const skipped = Math.max(0, Number(data.skipped_count) || 0);
  const summary = tr('category.scan_group_partial',
    `그룹의 서재 스캔을 모두 등록하지 못했습니다. 멈추기 전에 등록한 서재: ${queued}개, 이미 대기 중이던 서재: ${skipped}개.`,
    { queued, skipped });
  const question = tr('category.scan_group_retry', '다시 시도할까요? 이미 등록된 서재는 다시 넣지 않습니다.');
  return confirm(`${withReference(`${summary}\n${failure.message}`, failure.reference)}\n\n${question}`);
}

export async function triggerScanLibrary(force = false) {
  if (!currentTargetLibrary || currentTargetLibrary.type === 'system') return;
  const id = currentTargetLibrary.id;
  const name = currentTargetLibrary.name;
  const modeText = force ? i18n.t('category.force_scan_started', {name: name}) : i18n.t('category.scan_started', {name: name});

  try {
    const data = await api.triggerLibraryScan(state.currentLibraryType, id, force);
    if (data.success) {
      notify(modeText, 'success');
    } else {
      reportScanFailure(data);
    }
  } catch (e) {
    console.error('스캔 요청 중 오류 발생:', e);
    reportScanException(e);
  }
}

export async function triggerScanLibraryGroup() {
  if (!currentTargetLibrary || currentTargetLibrary.type !== 'group') return;
  const groupId = currentTargetLibrary.id;
  const name = currentTargetLibrary.name;

  try {
    for (;;) {
      const data = await api.triggerAllLibrariesScan(state.currentLibraryType, false, groupId);
      if (data.success) {
        // 모두 이미 스캔 중이거나 대기 중이면(등록 0, 건너뜀 1 이상) 새로 시작한 것이 아니므로 안내로 알린다.
        if (Number(data.queued_count) === 0 && Number(data.skipped_count) > 0) {
          notify(tr('category.scan_group_already_queued', `"${name}" 그룹의 서재는 이미 모두 스캔 중이거나 대기 중입니다.`, { name }), 'info');
        } else {
          notify(i18n.t('category.scan_group_started', {name: name}), 'success');
        }
        return;
      }
      if (!isPartialGroupScan(data)) {
        reportScanFailure(data);
        return;
      }
      if (!confirmGroupScanRetry(data)) return;
    }
  } catch (e) {
    console.error('그룹 일괄 스캔 요청 중 오류 발생:', e);
    reportScanException(e);
  }
}

export async function triggerScanLibraryCovers() {
  if (!currentTargetLibrary || currentTargetLibrary.type === 'system') return;
  const id = currentTargetLibrary.id;
  const name = currentTargetLibrary.name;

  try {
    const data = await api.triggerLibraryCoversScan(state.currentLibraryType, id);
    if (data.success) {
      notify(i18n.t('category.cover_scan_started', {name: name}), 'success');
    } else {
      reportScanFailure(data);
    }
  } catch (e) {
    console.error('스캔 요청 중 오류 발생:', e);
    reportScanException(e);
  }
}

export async function triggerLazyScanLibrary() {
  if (!currentTargetLibrary || currentTargetLibrary.type === 'system' || currentTargetLibrary.type === 'group') return;
  if (!['general', 'adult', 'audiobook'].includes(String(state.currentLibraryType || '').toLowerCase())) return;

  const id = currentTargetLibrary.id;
  const name = currentTargetLibrary.name;
  try {
    const data = await api.triggerLibraryLazyScan(state.currentLibraryType, id);
    // 완료는 화면 언어 문구로 알린다. 이미 등록된 같은 작업을 다시 쓰는 경우(200, already_queued)는 새로 등록한
    // 것이 아니므로 안내로 알린다. 실패는 서버 안내와 문의 번호를 알린다.
    if (data.success && (data.already_queued === true || data.scan_queued === false)) {
      notify(tr('category.lazy_scan_reused', `'${name}' 서재의 누락 표지 보완은 이미 등록된 작업에서 처리합니다.`, { name }), 'info');
    } else if (data.success) {
      notify(tr('category.lazy_scan_started', `'${name}' 서재의 누락 표지 보완을 대기열에 추가했습니다.`, { name }), 'success');
    } else {
      reportScanFailure(data);
    }
  } catch (e) {
    console.error('라이브러리 Lazy-Scanner 요청 중 오류 발생:', e);
    reportScanException(e);
  }
}

export async function triggerCancelScanLibrary() {
  if (!currentTargetLibrary || currentTargetLibrary.type === 'system') return;
  const id = currentTargetLibrary.id;
  const name = currentTargetLibrary.name;

  try {
    const data = await api.cancelLibraryScan(state.currentLibraryType, id);
    if (data.success) {
      notify(i18n.t('category.cancel_scan_req', {name: name}), 'info');
    } else if (CONNECTION_FAILURES.has(data?.error_code)) {
      alert(tr('category.server_error', '서버 연결 중 오류가 발생했습니다.'));
    } else {
      const failure = failureParts(data, 'category.request_failed', '요청을 처리하지 못했습니다.');
      alert(withReference(tr('category.cancel_fail', `중단 요청 실패: ${failure.message}`, { error: failure.message }), failure.reference));
    }
  } catch (e) {
    console.error('중단 요청 중 오류 발생:', e);
    reportScanException(e);
  }
}

export function closeLibraryModal() {
  formRevision++;
  clearTimeout(gdriveMountRootAutoDetectTimer);
  const modal = document.getElementById('library-form-modal');
  if (modal) modal.style.display = 'none';
}

export async function submitLibraryForm(event) {
  if (event) {
    event.preventDefault();
    if (typeof event.stopPropagation === 'function') event.stopPropagation();
  }
  console.log('[Category-CRUD] submitLibraryForm() 진입 완료. (페이지 새로고침 방지 적용)');
  const form = document.getElementById('library-crud-form');
  const revision = formRevision;
  const formData = new FormData(form);

  const name = String(formData.get('name') || '').trim();
  const physicalPathRaw = String(formData.get('physical_path') || '').replace(/\r/g, '');
  const targetPaths = physicalPathRaw.split('\n').map(p => p.trim()).filter(Boolean);

  // 입력 오류는 그 입력란 아래에 보여 주고 입력란에 초점을 둔다(서버 검사와 같은 한도).
  const invalid = (fieldId, key, fallback, values) =>
    showLibraryFormError(form, () => tr(key, fallback, values), { field: document.getElementById(fieldId) });
  if (!name) {
    return invalid('library-form-name', 'category.name_required', '서재 이름을 입력해 주세요.');
  }
  if (name.length > MAX_LIBRARY_NAME_LENGTH) {
    return invalid('library-form-name', 'category.name_too_long', `서재 이름은 ${MAX_LIBRARY_NAME_LENGTH}자까지 입력할 수 있습니다.`, { count: MAX_LIBRARY_NAME_LENGTH });
  }
  if (physicalPathRaw.length > MAX_LIBRARY_PATH_TEXT_LENGTH) {
    return invalid('library-form-path', 'category.paths_too_long', `경로는 모두 합쳐 ${MAX_LIBRARY_PATH_TEXT_LENGTH}자까지 입력할 수 있습니다.`, { count: MAX_LIBRARY_PATH_TEXT_LENGTH });
  }
  // 경로가 비면 서버도 거절한다(api.err_physical_path_required). 같은 문구를 저장 요청 없이 바로 보여 준다.
  if (!targetPaths.length) {
    return invalid('library-form-path', 'api.err_physical_path_required', '물리 경로를 최소 1개 이상 입력해야 합니다.');
  }
  if (targetPaths.length > MAX_LIBRARY_PATHS) {
    return invalid('library-form-path', 'category.paths_too_many', `경로는 ${MAX_LIBRARY_PATHS}개까지 입력할 수 있습니다.`, { count: MAX_LIBRARY_PATHS });
  }
  if (targetPaths.some(p => p.length > MAX_LIBRARY_PATH_LINE_LENGTH)) {
    return invalid('library-form-path', 'category.path_too_long', `경로 하나는 ${MAX_LIBRARY_PATH_LINE_LENGTH}자까지 입력할 수 있습니다.`, { count: MAX_LIBRARY_PATH_LINE_LENGTH });
  }

  const libraryType = form.dataset.libraryType || state.currentLibraryType;
  formData.set('type', libraryType);
  
  const isRemoteChecked = document.getElementById('library-form-remote')?.checked;
  formData.set('is_remote', isRemoteChecked ? '1' : '0');
  const hideCoverChecked = document.getElementById('library-form-hide-cover')?.checked;
  formData.set('hide_cover', hideCoverChecked ? '1' : '0');
  const hideTitleChecked = document.getElementById('library-form-hide-title')?.checked;
  formData.set('hide_title', hideTitleChecked ? '1' : '0');
  const useFolderCoverChecked = document.getElementById('library-form-use-folder-cover')?.checked;
  formData.set('use_folder_cover', useFolderCoverChecked ? '1' : '0');
  const id = formData.get('id');
  const isEdit = !!id;
  if (!isEdit && form.dataset.librarySectionId) formData.set('section_id', form.dataset.librarySectionId);
  const contentKind = String(formData.get('content_kind') || '').trim();
  const isBookSession = libraryType === 'general' || libraryType === 'adult';
  if (isBookSession && !isSelectableLibraryKind(state.libraryKinds, contentKind, true)) {
    return invalid('library-form-content-kind', 'modal.content_kind_required', '등록된 작품 유형 중에서 선택해 주세요.');
  }
  clearLibraryFormErrors(form);
  formData.set('content_kind', contentKind || 'unspecified');

  try {
    const submitBtn = document.getElementById('library-form-submit-btn');
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.innerText = i18n.t('category.processing');
    }

    const submitRequest = async (payload) => {
      if (isEdit) {
        return api.editLibrary(payload);
      }
      return api.addLibrary(payload);
    };

    let result = await submitRequest(formData);
    console.log('[Category-CRUD] API 저장 응답 결과:', result);

    if (result && result.needs_confirmation) {
      if (revision !== formRevision) return;
      // 서버 확인 문구는 한국어만 있어, 알려진 종류(mismatch_kind)는 화면 언어 문구로 묻는다.
      const mismatchKey = MEDIA_MISMATCH_CONFIRM_KEYS[result.mismatch_kind];
      const serverConfirm = result.confirm_message || result.error || i18n.t('category.save_error', {error: ''});
      const confirmMsg = mismatchKey ? tr(mismatchKey, serverConfirm) : serverConfirm;
      if (!confirm(confirmMsg)) {
        return;
      }
      formData.set('confirm_media_mismatch', '1');
      result = await submitRequest(formData);
      console.log('[Category-CRUD] 미디어 미스매치 확정 후 API 재요청 결과:', result);
    }

    if (result.success) {
      console.log('[Category-CRUD] 카테고리 저장 성공! 모달을 즉시 닫고 목록을 새로고침합니다.');
      if (revision === formRevision) closeLibraryModal();
      if (typeof showToast === 'function') {
        showToast(result.message, 'success');
      } else {
        alert(result.message);
      }
      window.dispatchEvent(new CustomEvent('kiwiki:libraries-changed', { detail: { type: libraryType } }));
      if (state.currentLibraryType !== libraryType) return;
      await reloadLibrarySidebar();
      if (isEdit && state.currentLibraryType === libraryType && String(state.currentLibraryId) === String(id)) {
        selectCategory(String(id), true);
      }
    } else {
      console.error('[Category-CRUD] 카테고리 저장 실패:', result ? result.error : '알 수 없는 오류');
      const failure = failureParts(result, 'category.save_server_error', '서버 연결 오류가 발생했습니다.');
      const field = document.getElementById(LIBRARY_FIELD_BY_ERROR_CODE[result?.error_code] || '') || null;
      // 어느 입력란의 문제인지 알면 그 아래에 서버 문구만, 아니면 저장 단추 위에 "저장하지 못했습니다" 문구와 함께 보인다.
      const message = field
        ? () => failure.message
        : () => tr('category.save_failed', `서재를 저장하지 못했습니다.\n${failure.message}`, { error: failure.message });
      // 그사이 창을 닫았거나 다시 열었으면 예전처럼 알림 창으로 알린다.
      if (revision === formRevision) showLibraryFormError(form, message, { field, reference: failure.reference });
      else alert(withReference(message(), failure.reference));
    }
  } catch (e) {
    console.error('라이브러리 저장 예외 발생:', e);
    if (!isLoginRedirect(e)) {
      const message = () => tr('category.save_server_error', '서버 연결 오류가 발생했습니다.');
      const reference = errorReference(e);
      if (revision === formRevision) showLibraryFormError(form, message, { reference });
      else alert(withReference(message(), reference));
    }
  } finally {
    const submitBtn = document.getElementById('library-form-submit-btn');
    if (submitBtn && revision === formRevision) {
      submitBtn.disabled = false;
      submitBtn.innerText = i18n.t('category.save');
      // 처리하는 동안 버튼을 잠그면 초점이 사라진다. 서재 창이 아직 열려 있으면(취소·실패) 저장 버튼으로 돌려준다.
      const active = document.activeElement;
      if ((!active || active === document.body) && submitBtn.getClientRects().length > 0) submitBtn.focus();
    }
  }
}

export async function triggerMoveLibrary() {
  const form = document.getElementById('library-crud-form');
  const libraryId = form?.elements.namedItem('id')?.value;
  if (!libraryId) return;
  const fromType = form.dataset.libraryType || state.currentLibraryType;
  // Only General and Adult libraries move, into each other; the server refuses any other pair too.
  if (fromType !== 'general' && fromType !== 'adult') return;
  const toType = (fromType === 'general') ? 'adult' : 'general';
  
  const targetLabel = (toType === 'general')
    ? tr('header.general_books', '일반 도서')
    : tr('header.adult_books', '성인 도서');
  if (!confirm(i18n.t('category.move_confirm', { target: targetLabel }))) return;
  
  closeLibraryModal();

  const formData = new FormData();
  formData.append('id', libraryId);
  formData.append('from_type', fromType);
  formData.append('to_type', toType);
  
  // The scan queue moves the library; this request only queues the move, so the page stays usable.
  try {
    const data = await api.transferLibrary(formData);
    
    if (data.success) {
      notify(i18n.t('category.move_queued', { target: targetLabel }), 'success');
      // Both collections hide the library until the move finishes.
      if (state.currentLibraryType === fromType && String(state.currentLibraryId) === String(libraryId)) {
        await selectCategory('home');
      }
      if (state.currentLibraryType === fromType) {
        window.dispatchEvent(new CustomEvent('kiwiki:libraries-changed', { detail: { type: fromType } }));
        await reloadLibrarySidebar();
      }
      // Follow the queue (scan_activity_status.js). When it is idle, the collection on screen checks its library list:
      // the library shows up where it went, or back in the source if the move was put back.
      window.dispatchEvent(new CustomEvent('kiwiki:scan-queued', { detail: { type: fromType, libraryLists: [fromType, toType] } }));
    } else if (data.error) {
      const failure = failureParts(data, 'category.request_failed', '요청을 처리하지 못했습니다.');
      alert(withReference(tr('category.move_failed', `서재를 옮기지 못했습니다: ${failure.message}`, { error: failure.message }), failure.reference));
    } else {
      alert(tr('category.move_network_failed', '서버와 통신하지 못했거나 시간이 초과되었습니다.'));
    }
  } catch (e) {
    console.error('이관 API 오류:', e);
    alert(tr('category.move_network_failed', '서버와 통신하지 못했거나 시간이 초과되었습니다.'));
  }
}

function pathTextHasGdriveShareLine(text) {
  return String(text || '').split('\n').some(line => /drive\.google\.com|^gdrive:/i.test(line.trim()));
}

/**
 * 물리 경로 텍스트에 구글 드라이브 공유 링크가 한 줄이라도 있는지를 매번 다시 읽어
 * 복사 설정 섹션(리모트/로컬 마운트 루트)의 노출·필수 여부를 갱신한다. 공유 링크가
 * 있는 카테고리는 항상 "책을 열 때 그 1권만 복사"하는 뷰어 용도이므로(폴더 전체를
 * 미리 복사해두는 일괄 복사는 카테고리와 무관한 별개 기능으로 분리됨, 2026-08-23)
 * 역할을 고를 필요 없이 리모트 선택 즉시 마운트 루트 자동 감지를 시도한다.
 */
export function updateGdriveSectionVisibility() {
  const pathTextarea = document.getElementById('library-form-path');
  const hasGdriveLine = pathTextHasGdriveShareLine(pathTextarea ? pathTextarea.value : '');

  const rcloneGroup = document.getElementById('library-form-rclone-url-group');
  const gdriveCopyGroup = document.getElementById('library-form-gdrive-copy-group');
  const gdriveCopyRemoteLabel = document.getElementById('library-form-gdrive-copy-remote-label');
  const gdriveCopyRemoteSelect = document.getElementById('library-form-gdrive-copy-remote');
  const gdriveViewMirrorGroup = document.getElementById('library-form-gdrive-view-mirror-group');
  const gdriveViewMirrorInput = document.getElementById('library-form-gdrive-view-mirror-path');
  const remoteEl = document.getElementById('library-form-remote');
  const isRemoteChecked = !!(remoteEl && remoteEl.checked);

  // gdrive-copy-group 자체는 develop_mode가 꺼져 있으면 템플릿에서 아예 렌더링 안 되므로
  // (요소 없음) 매번 null 체크로 안전하게 넘어간다.
  if (rcloneGroup) rcloneGroup.style.display = (isRemoteChecked || hasGdriveLine) ? 'block' : 'none';
  updateAdvancedStatusDot(isRemoteChecked);
  if (!gdriveCopyGroup) return;

  // 이 섹션은 원격(rclone) 설정과 별개 개념이라 기본은 접혀 있다 — 공유 링크가 있어
  // 필수가 된 경우에만 여기서 자동으로 펼친다. (이미 리모트가 연결된 카테고리를 열 때
  // 펼치는 처리는 loadGdriveCopyRemotes()가 비동기라 이 함수 호출 시점엔 select 값이
  // 아직 반영 전일 수 있어, 그 경우는 openLibraryEditModal()이 별도로 직접 처리한다.)
  const gdriveCopyDetailsEl = document.getElementById('library-form-gdrive-copy-details');
  const gdriveCopyStatusDotEl = document.getElementById('library-form-gdrive-copy-status-dot');
  const hasConfiguredRemote = !!(gdriveCopyRemoteSelect && gdriveCopyRemoteSelect.value);
  if (gdriveCopyDetailsEl && (hasGdriveLine || hasConfiguredRemote)) gdriveCopyDetailsEl.open = true;
  if (gdriveCopyStatusDotEl) gdriveCopyStatusDotEl.classList.toggle('active', hasGdriveLine || hasConfiguredRemote);

  if (hasGdriveLine) {
      // 개인 rclone Drive 리모트 없이는 공유 링크가 포함된 카테고리를 저장할 수 없다
      // (하드 게이트) — 더 이상 "선택/실험적" 부가 기능이 아니라 필수 설정이라 항상 노출/필수화.
      setGdriveRemoteLabel(gdriveCopyRemoteLabel, 'modal.gdrive_copy_remote_label_required', '연결할 내 구글 드라이브 리모트 (필수)');
      if (gdriveCopyRemoteSelect) gdriveCopyRemoteSelect.required = true;
      if (gdriveViewMirrorGroup) gdriveViewMirrorGroup.style.display = 'block';
      if (gdriveViewMirrorInput) gdriveViewMirrorInput.required = true;
      maybeAutoDetectGdriveMountRoot();
  } else {
      setGdriveRemoteLabel(gdriveCopyRemoteLabel, 'modal.gdrive_copy_remote_label', '연결할 내 구글 드라이브 리모트 (선택, 실험적)');
      if (gdriveCopyRemoteSelect) gdriveCopyRemoteSelect.required = false;
      if (gdriveViewMirrorGroup) gdriveViewMirrorGroup.style.display = 'none';
      if (gdriveViewMirrorInput) gdriveViewMirrorInput.required = false;
  }
}

// 라벨에 번역 키도 함께 달아 두어 언어를 바꾸면 translateDOM이 지금 상태(필수/선택)의 문구로 다시 쓴다.
function setGdriveRemoteLabel(label, key, fallback) {
  if (!label) return;
  label.dataset.i18n = key;
  label.textContent = tr(key, fallback);
}

let gdriveMountRootAutoDetectTimer = null;

// 마운트 루트는 리모트 이름만으로 /proc/mounts를 조회해 감지되므로(물리 경로는 공유
// 소스 링크라 계산 기준으로 쓸 수 없음) 리모트가 선택되는 즉시(300ms 디바운스)
// 시도한다. 이미 값이 있으면(이전 감지 결과나 관리자가 직접 입력) 건드리지 않는다.
function maybeAutoDetectGdriveMountRoot() {
  const mirrorInput = document.getElementById('library-form-gdrive-view-mirror-path');
  const remoteEl = document.getElementById('library-form-gdrive-copy-remote');
  if (!mirrorInput || mirrorInput.value.trim()) return;
  if (!remoteEl || !remoteEl.value) return;

  if (gdriveMountRootAutoDetectTimer) clearTimeout(gdriveMountRootAutoDetectTimer);
  gdriveMountRootAutoDetectTimer = setTimeout(() => {
    gdriveMountRootAutoDetectTimer = null;
    if (mirrorInput.value.trim() || !pathTextHasGdriveShareLine(document.getElementById('library-form-path')?.value)) return;
    detectGdriveMountRoot(true);
  }, 300);
}

function updateAdvancedStatusDot(isRemoteChecked) {
  const dotEl = document.getElementById('library-form-advanced-status-dot');
  if (dotEl) dotEl.classList.toggle('active', !!isRemoteChecked);
}

function updateAppearancePreview(iconVal, colorVal) {
  const previewIconEl = document.getElementById('library-form-appearance-preview-icon');
  if (previewIconEl) previewIconEl.innerHTML = `<i class="fa-solid ${iconVal}" aria-hidden="true"></i>`;
  const previewColorEl = document.getElementById('library-form-appearance-preview-color');
  if (previewColorEl) previewColorEl.style.backgroundColor = colorVal;
}

export function selectIconOption(element) {
  document.querySelectorAll('.category-icon-selector .icon-option').forEach(el => el.classList.remove('active'));
  element.classList.add('active');
  const iconInput = document.getElementById('library-form-icon');
  if (iconInput) iconInput.value = element.dataset.icon;
  updateAppearancePreview(element.dataset.icon, document.getElementById('library-form-color')?.value || '#94a3b8');
}

export function selectColorOption(element) {
  document.querySelectorAll('.category-color-selector .color-option').forEach(el => el.classList.remove('active'));
  element.classList.add('active');
  const colorInput = document.getElementById('library-form-color');
  if (colorInput) colorInput.value = element.dataset.color;
  updateAppearancePreview(document.getElementById('library-form-icon')?.value || 'fa-book', element.dataset.color);
}

window.addEventListener('kiwiki_language_changed', () => {
  const title = document.getElementById('library-modal-title');
  const id = title?.dataset.editId;
  if (id) title.textContent = tr('category.edit_title', `서재 편집 (ID: ${id})`, { id });
});
