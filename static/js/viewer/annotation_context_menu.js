// annotation_context_menu.js — 하이라이트(주석) 우클릭/롱프레스 컨텍스트 메뉴.
// static/js/book_context_menu.js의 플러그인 항목 로드/렌더/실행 패턴을 그대로 따르되,
// 도서 카드 대신 개별 하이라이트(annotation)를 대상으로 한다. 플러그인은
// get_annotation_context_menu_items()/run_annotation_context_menu_action()을 구현해서
// (docs/guide_plugins.md 참고) 옵시디언/노션 등으로의 내보내기 같은 기능을 자유롭게
// 붙일 수 있다 — 이 프로젝트는 훅과 API만 제공하고 실제 연동은 커뮤니티 플러그인에 맡긴다.
import { state } from '../state.js';
import * as api from '../api.js';
import { positionMenuAtPoint, hideFloatingMenu, isFloatingMenuOpen, enableMenuDrag } from '../context_menu_manager.js';
import { setAnnotationMarker } from './annotation_anchor.js';
import { updateAnnotationLocal } from './annotation_state.js';
import { vt, translateViewerChrome } from './viewer_i18n.js';
import { errorReference, stripErrorReference } from '../app_state.js';

const MENU_ID = 'annotation-context-menu';
let currentTarget = null; // 현재 메뉴가 열려 있는 annotation 객체
let contextMenuLoadSeq = 0;
let deleteHandler = null;

export function configureAnnotationContextMenu({ onDelete }) {
  deleteHandler = onDelete;
}

function getPluginAccentColor(pluginId) {
  const text = String(pluginId || 'plugin');
  let hash = 0;
  for (let i = 0; i < text.length; i += 1) {
    hash = ((hash << 5) - hash) + text.charCodeAt(i);
    hash |= 0;
  }
  const hue = Math.abs(hash) % 360;
  return `hsl(${hue} 72% 60%)`;
}

function getModalRoot() {
  return document.getElementById('media-viewer-modal') || document.body;
}

function ensureMenu() {
  let menu = document.getElementById(MENU_ID);
  if (menu) return menu;

  menu = document.createElement('div');
  menu.id = MENU_ID;
  menu.className = 'context-menu';
  menu.style.display = 'none';
  menu.innerHTML = `
    <div class="context-menu-header">
      <span class="context-menu-header-left">
        <span class="context-menu-drag-handle" data-role="annotation-context-drag" data-i18n-title="viewer.highlight.move_menu" title="메뉴 위치 이동" aria-hidden="true"><i aria-hidden="true" class="fa-solid fa-grip-lines"></i></span>
        <span class="context-menu-title" data-i18n="viewer.highlight.menu_title">하이라이트 메뉴</span>
      </span>
      <button type="button" class="context-menu-close-btn" data-role="annotation-context-close" data-i18n-aria-label="common.close" aria-label="닫기"><span class="context-menu-close-icon">&times;</span><span class="context-menu-close-text" data-i18n="common.close">닫기</span></button>
    </div>
    <ul class="context-menu-list">
      <li class="context-menu-item" data-role="annotation-context-delete"><i aria-hidden="true" class="fa-solid fa-trash" style="color: #f87171;"></i> <span data-i18n="viewer.highlight.delete">하이라이트 삭제</span></li>
      <li class="context-menu-item context-menu-close-item" data-role="annotation-context-close"><i aria-hidden="true" class="fa-solid fa-xmark" style="color: #f87171;"></i> <span data-i18n="common.close">닫기</span></li>
    </ul>
  `;
  translateViewerChrome(menu);
  getModalRoot().appendChild(menu);

  menu.querySelectorAll('[data-role="annotation-context-close"]').forEach((el) => {
    el.addEventListener('click', hideAnnotationContextMenu);
  });
  menu.querySelector('[data-role="annotation-context-delete"]').addEventListener('click', () => {
    const target = currentTarget;
    hideAnnotationContextMenu();
    if (target && typeof deleteHandler === 'function') deleteHandler(target.id);
  });

  enableMenuDrag(menu, menu.querySelector('[data-role="annotation-context-drag"]'));

  return menu;
}

function clearPluginItems() {
  const menu = document.getElementById(MENU_ID);
  const listEl = menu ? menu.querySelector('.context-menu-list') : null;
  if (!listEl) return;
  listEl.querySelectorAll('.plugin-context-menu-item, .plugin-context-menu-group-title, .plugin-context-menu-separator').forEach((el) => el.remove());
}

// 플러그인 메뉴 항목의 아이콘과 이름. 서버가 준 값은 HTML로 해석하지 않는다.
function pluginItemIcon(iconClass) {
  const icon = document.createElement('i');
  icon.className = `${iconClass} plugin-context-menu-icon`;
  icon.setAttribute('aria-hidden', 'true');
  return icon;
}

function pluginItemLabel(label) {
  const text = document.createElement('span');
  text.className = 'plugin-context-menu-label';
  text.textContent = label;
  return text;
}

function renderPluginItems(items) {
  const menu = document.getElementById(MENU_ID);
  const listEl = menu ? menu.querySelector('.context-menu-list') : null;
  if (!listEl) return;

  clearPluginItems();
  if (!Array.isArray(items) || items.length === 0) return;

  const closeItem = listEl.querySelector('.context-menu-close-item');
  const groups = new Map();
  items.forEach((item) => {
    const pluginId = String(item.plugin_id || '').trim();
    if (!pluginId) return;
    const pluginName = String(item.plugin_name || pluginId).trim();
    if (!groups.has(pluginId)) groups.set(pluginId, { pluginId, pluginName, items: [] });
    groups.get(pluginId).items.push(item);
  });

  Array.from(groups.values()).forEach((group, groupIdx) => {
    const accentColor = getPluginAccentColor(group.pluginId);

    if (groupIdx > 0) {
      const sep = document.createElement('li');
      sep.className = 'plugin-context-menu-separator';
      listEl.insertBefore(sep, closeItem);
    }

    const titleEl = document.createElement('li');
    titleEl.className = 'plugin-context-menu-group-title';
    titleEl.style.setProperty('--plugin-accent', accentColor);
    titleEl.textContent = group.pluginName;
    listEl.insertBefore(titleEl, closeItem);

    group.items.forEach((item) => {
      const pluginId = String(item.plugin_id || '').trim();
      const actionId = String(item.id || '').trim();
      const label = String(item.label || '').trim();
      const iconClass = String(item.icon || 'fa-solid fa-puzzle-piece').trim();
      if (!pluginId || !actionId || !label) return;

      const li = document.createElement('li');
      li.className = 'context-menu-item plugin-context-menu-item';
      li.style.setProperty('--plugin-accent', accentColor);
      // 플러그인이 정한 이름에는 인용문·도서 제목처럼 꺾쇠·&가 든 글이 올 수 있다. 글자로만 넣는다.
      li.append(pluginItemIcon(iconClass), ' ', pluginItemLabel(label));
      li.addEventListener('click', () => triggerAnnotationPluginAction(pluginId, actionId));
      listEl.insertBefore(li, closeItem);
    });
  });
}

function buildContext(annotation) {
  const titleEl = document.getElementById('viewer-title-text');
  return {
    annotation_id: annotation.id,
    book_id: state.activeBookId,
    book_title: titleEl ? titleEl.textContent.trim() : '',
    format: annotation.format,
    chapter_idx: annotation.chapter_idx,
    quote: annotation.quote,
    note: annotation.note,
    color: annotation.color,
  };
}

async function loadPluginItems() {
  if (!currentTarget) {
    clearPluginItems();
    return;
  }
  const seq = ++contextMenuLoadSeq;
  try {
    const res = await api.fetchAnnotationContextMenuPluginItems(state.currentLibraryType, buildContext(currentTarget));
    if (seq !== contextMenuLoadSeq) return;
    if (res && res.success) {
      renderPluginItems(res.items || []);
      return;
    }
    clearPluginItems();
  } catch (err) {
    console.error('[Annotation-ContextMenu] plugin item load failed:', err);
    if (seq === contextMenuLoadSeq) clearPluginItems();
  }
}

export function showAnnotationContextMenu(x, y, annotation) {
  if (!annotation) return;
  currentTarget = annotation;
  const menu = ensureMenu();
  positionMenuAtPoint(menu, x, y, { zIndex: 20060 });
  loadPluginItems();
}

export function hideAnnotationContextMenu() {
  hideFloatingMenu(MENU_ID);
  currentTarget = null;
  contextMenuLoadSeq += 1;
  clearPluginItems();
}

export function isAnnotationContextMenuOpen() {
  return isFloatingMenuOpen(MENU_ID);
}

// 실제 액션 1회 호출. extraContext는 프롬프트 왕복 시 사용자가 입력한 값(prompt_value)을
// 실어 보내기 위한 것 — 플러그인은 이 값의 유무로 "처음 호출"과 "입력 받은 뒤 재호출"을 구분한다.
//
// [popup 프리오픈 안 쓰는 이유] book_context_menu.js는 모든 호출이 곧바로 최종 실행이라
// window.open('', '_blank')로 미리 빈 창을 띄워두는 팝업 차단 회피 트릭이 안전하다. 하지만
// 여기서는 클릭 한 번이 'prompt' 요청(입력창만 띄우고 끝, open_url 없음)으로 끝나는 경우가
// 흔해서(예: 이미 메모가 있는 하이라이트 우클릭 → "메모 보기·수정") 그 트릭을 그대로 쓰면
// 빈 탭이 열렸다가 곧바로 닫히는 게 매번 눈에 보이는 문제가 있었다. 그래서 open_url이 실제로
// 온 뒤에만 새 탭을 연다 — 아주 느린 플러그인 액션에서는 브라우저 팝업 차단에 걸릴 수 있지만
// (동일 출처 fetch 응답을 기다리는 짧은 시간 안에는 대부분 문제 없음), 매번 깜빡이는 탭보다는
// 훨씬 나은 절충이다.
// 플러그인 작업 실패: 무엇을 못 했는지, 서버 안내(끝의 " [문의 번호]"를 뗀 것), 문의 번호.
// 연결·시간 초과로 api.js가 던진 오류면 그 번역된 안내를 까닭으로 쓴다.
function showAnnotationActionFailure(vm, result) {
  const reference = errorReference(result);
  const reason = stripErrorReference(result?.error || result?.message || '', reference);
  const message = [vt('viewer.highlight.plugin_failed', '플러그인 작업 실행에 실패했습니다.'), reason].filter(Boolean).join(' ');
  vm.showToast(message, 'error', reference ? { reference } : undefined);
}

async function executeAnnotationAction(pluginId, actionId, target, extraContext) {
  try {
    const context = { ...buildContext(target), ...extraContext };
    const res = await api.runAnnotationContextMenuPluginAction(state.currentLibraryType, pluginId, actionId, context);

    const vm = await import('../view_manager.js');
    if (!res || !res.success) {
      showAnnotationActionFailure(vm, res);
      return;
    }

    // 플러그인이 사용자 입력이 더 필요하다고 응답한 경우: 모달로 입력을 받아 같은 액션을
    // prompt_value와 함께 재호출한다.
    if (res.prompt) {
      const { showPluginPromptModal } = await import('./plugin_prompt_modal.js');
      const value = await showPluginPromptModal(res.prompt);
      if (value === null) return; // 사용자가 취소
      await executeAnnotationAction(pluginId, actionId, target, { ...extraContext, prompt_value: value });
      return;
    }

    if (res.open_url) {
      // 프리오픈 트릭 없이 응답 직후 바로 여는 구조라, 아주 느린 플러그인 액션(외부 API 호출 등)
      // 에서는 브라우저가 "클릭과 무관한 팝업"으로 판단해 차단할 수 있다. 그 경우 아무 반응도
      // 없이 조용히 실패하지 않도록 최소한 에러 토스트로는 알려준다.
      const opened = window.open(res.open_url, '_blank');
      if (!opened) {
        vm.showToast(vt('viewer.highlight.popup_blocked', '팝업이 차단되어 새 탭을 열지 못했습니다. 브라우저의 팝업 차단 설정을 확인해주세요.'), 'error');
      }
    }

    // 플러그인 작업은 끝났지만 서버가 표시를 저장하지 못했으면(marker_save) 화면에도 그리지 않는다.
    // 그려 두면 다시 열 때 사라진다. 알림은 한 번에 하나만 보이므로 플러그인 안내와 저장 실패를 한 경고로 묶는다.
    if (res.marker_save) {
      const reference = errorReference(res.marker_save);
      const warning = stripErrorReference(res.marker_save.error || '', reference)
        || vt('viewer.highlight.marker_save_failed', '플러그인 작업은 끝났지만 하이라이트 표시를 저장하지 못했습니다.');
      vm.showToast([String(res.message || '').trim(), warning].filter(Boolean).join(' '), 'warning', reference ? { reference } : undefined);
      return;
    }

    // 플러그인이 응답에 'marker' 키를 넣었으면(코어가 이미 DB에 영속화한 뒤이므로)
    // 화면도 즉시 반영한다 — 새로고침/페이지 재진입 없이 방금 저장한 표시가 바로 보이게.
    if ('marker' in res) {
      updateAnnotationLocal(target.id, { plugin_marker: res.marker || null });
      setAnnotationMarker(document, target.id, res.marker);
    }

    if (res.message) vm.showToast(res.message, 'success');
  } catch (e) {
    console.error('[Annotation-ContextMenu] plugin action failed', e);
    // 요청이 닿지 않았으면(연결·시간 초과) 알린다. 그 밖의 예외 원문은 콘솔에만 남긴다.
    if (e?.name !== 'AbortError' && e?.error_code) {
      const vm = await import('../view_manager.js');
      showAnnotationActionFailure(vm, e);
    }
  }
}

async function triggerAnnotationPluginAction(pluginId, actionId) {
  if (!pluginId || !actionId || !currentTarget) return;
  const target = currentTarget;
  hideAnnotationContextMenu(); // 항목을 고른 순간 메뉴는 바로 닫는다 (프롬프트 모달은 별개 레이어)
  await executeAnnotationAction(pluginId, actionId, target, {});
}
