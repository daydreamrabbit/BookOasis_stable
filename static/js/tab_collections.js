/* tab_collections.js - 사용자별 컬렉션(Collection) UI 렌더러 및 이벤트 매니저 */
import { state } from './state.js';
import { createBookCard } from './ui.js';
import { openBookDetail } from './modal.js';
import { resumeSeries } from './book_list.js';
import { openReader } from './reader_loader.js';
import { activateFocusTrap } from './utils/focus_trap.js';
import {
  escapeHtml, safeCssColor, renderState, focusStateAction, isSessionEnded, sessionEndedState, errorReference,
  stripErrorReference,
} from './app_state.js';

// 컬렉션은 서재 종류(일반/성인/오디오북/영상)마다 따로 저장되고, 번호(id)도 종류마다 따로 매겨진다.
// 요청을 보내는 순간의 종류를 읽으면 종류를 바꾼 뒤에 다른 종류의 같은 번호 컬렉션을 건드릴 수 있으므로,
// 화면이나 대화상자를 연 순간의 종류를 기억해 두고 그 화면의 요청에는 그 종류만 쓴다.
const currentDbType = () => state.currentLibraryType || 'general';
const collectionsUrl = (dbType, path = '') => `/api/v1/collections${path}?db_type=${dbType}`;

// ── 글자 ──
// 화면과 대화상자의 글자는 언어 팩(collections 절)에서 고른다. 언어를 바꾸면(bookoasis_language_changed) 다시 번역할 수
// 있도록 요소에 키를 적어 둔다: data-coll-label(키), data-coll-label-attr(글자 대신 채울 속성들, 띄어 써서 여럿.
// 예: "title aria-label"). 컬렉션·작품 이름 같은 값은 글자나 속성으로만 들어간다.
// 값은 마크업에서 data-coll-label-vars(JSON)로 건네받아 labelValues로 옮기고 속성은 지운다. 속성에 남겨 두면
// 대화상자를 닫을 때 다시 그려진 열기 버튼을 data-* 속성으로 찾는 utils/focus_trap.js가 이름을 바꾼 뒤 그 버튼을 찾지 못한다.
const labelValues = new WeakMap();

function tr(key, values = {}) {
  return window.i18n?.t?.(key, values) ?? key;
}

function labelAttrs(key, values = null, attrs = '') {
  let html = ` data-coll-label="${escapeHtml(key)}"`;
  if (values) html += ` data-coll-label-vars="${escapeHtml(JSON.stringify(values))}"`;
  if (attrs) html += ` data-coll-label-attr="${escapeHtml(attrs)}"`;
  return html;
}

function applyLabel(el) {
  if (el.hasAttribute('data-coll-label-vars')) {
    let values = {};
    try {
      values = JSON.parse(el.getAttribute('data-coll-label-vars')) || {};
    } catch {
      values = {};
    }
    labelValues.set(el, values);
    el.removeAttribute('data-coll-label-vars');
  }
  const text = tr(el.dataset.collLabel, labelValues.get(el) || {});
  const attrs = String(el.dataset.collLabelAttr || '').split(/\s+/).filter(Boolean);
  if (attrs.length > 0) attrs.forEach(attr => el.setAttribute(attr, text));
  else el.textContent = text;
}

function setLabel(el, key, values = null, attrs = '') {
  el.dataset.collLabel = key;
  if (values) labelValues.set(el, values);
  if (attrs) el.dataset.collLabelAttr = attrs;
  applyLabel(el);
}

function applyCollectionLabels(root = document) {
  root?.querySelectorAll?.('[data-coll-label]').forEach(applyLabel);
}

// 화면 위 제목(#current-category-indicator)과 개수(#library-total-count)는 다른 화면과 함께 쓰는 자리라서 표시를 달지 않고,
// 무엇을 보여 주는지만 기억했다가 언어가 바뀌면 다시 쓴다. count가 undefined이면 개수 자리는 건드리지 않고, null이면 비운다.
let collectionsHeader = { kind: 'list', name: '', count: undefined };

function setCollectionsHeader(next) {
  collectionsHeader = { ...collectionsHeader, ...next };
  applyCollectionsHeader();
}

function applyCollectionsHeader() {
  if (state.currentLibraryId !== 'collection') return;
  const { kind, name, count } = collectionsHeader;
  const indicator = document.getElementById('current-category-indicator');
  const countBadge = document.getElementById('library-total-count');
  if (indicator) indicator.innerText = kind === 'detail' ? tr('collections.detail_indicator', { name }) : tr('collections.indicator');
  if (countBadge && count !== undefined) {
    countBadge.innerText = count === null ? '' : tr(kind === 'detail' ? 'collections.item_total' : 'collections.collection_total', { count });
  }
}

window.addEventListener('bookoasis_language_changed', () => {
  applyCollectionLabels(document);
  applyCollectionsHeader();
});

// 결과 알림. 앱의 알림(view_manager.js의 showToast)으로 보이고, 그것이 없을 때만 알림 상자를 쓴다.
function notify(message, type = 'success', reference = '') {
  if (typeof window.showToast === 'function') {
    window.showToast(message, type, { reference });
    return;
  }
  window.alert(reference ? `${message}\n${tr('common.error_reference_label')}: ${reference}` : message);
}

// 가장 최근에 그리기 시작한 컬렉션 화면. 그 뒤에 도착한 예전 화면의 응답은 버린다.
let collectionsViewSerial = 0;
let collectionsViewController = null;

// 새 화면을 열면 앞 화면이 아직 기다리던 요청은 끊는다. 끊긴 요청과 늦게 온 응답은
// isCurrentCollectionsView가 걸러 내므로 안내를 띄우지 않는다.
function beginCollectionsView() {
  collectionsViewSerial += 1;
  collectionsViewController?.abort();
  collectionsViewController = typeof AbortController === 'function' ? new AbortController() : null;
  return { serial: collectionsViewSerial, dbType: currentDbType(), signal: collectionsViewController?.signal };
}

// 응답이 돌아왔을 때 그 화면이 아직 보여 줄 화면인지: 더 새로 연 컬렉션 화면이 없고,
// 사용자가 컬렉션 메뉴에 머물러 있으며, 서재 종류도 화면을 열 때와 같아야 한다.
// host를 주면 그 자리(목록 칸, 화면 틀)가 아직 문서에 붙어 있는지도 본다. 다른 화면이 그 자리를
// 바꿔 그렸다면 떨어져 나간 요소에 그리지 않는다.
function isCurrentCollectionsView(view, host = null) {
  return view.serial === collectionsViewSerial
    && state.currentLibraryId === 'collection'
    && currentDbType() === view.dbType
    && (!host || host.isConnected);
}

function isAbortError(error) {
  return error?.name === 'AbortError';
}

// 서버에 닿지 못한 실패: fetch가 던진 TypeError, 또는 공통 요청 함수가 돌려줄 network_error·timeout.
function isNetworkFailure(failure) {
  if (!failure || typeof failure !== 'object') return false;
  if (failure instanceof TypeError) return true;
  return failure.error_code === 'network_error' || failure.error_code === 'timeout';
}

// 서버가 보낸 번역된 안내(끝의 문의 번호는 뗀다). 던져진 오류(Error)의 메시지는 번역되지 않은
// 브라우저 문구라서 보여 주지 않는다.
function serverFailureText(failure, reference) {
  if (!failure || typeof failure !== 'object' || failure instanceof Error) return '';
  return typeof failure.error === 'string' ? stripErrorReference(failure.error, reference) : '';
}

// 실패 알림 한 줄: 무엇을 못 했는지(번역 문구) 뒤에 서버가 보낸 번역된 까닭(문의 번호를 뗀 것)이나 연결 안내를 붙인다.
// 문의 번호는 알림 아래 줄에 따로 보인다. 로그인이 풀렸으면 다시 로그인하라고만 알린다. 끊긴 요청은 알리지 않는다.
function notifyFailure(titleKey, failure, values = {}, type = 'error') {
  if (isAbortError(failure)) return;
  if (isSessionEnded(failure)) {
    notify(`${tr('common.session_ended_title')}. ${tr('common.session_ended_desc')}`, type);
    return;
  }
  const reference = errorReference(failure);
  const reason = isNetworkFailure(failure) ? tr('collections.network_failed') : serverFailureText(failure, reference);
  const title = tr(titleKey, values);
  notify(reason ? `${title} ${reason}` : title, type, reference);
}

// 다시 그리면서 초점이 있던 버튼이 사라졌을 때만, 이어서 쓸 수 있는 자리로 초점을 옮긴다.
function focusIfLost(target) {
  const active = document.activeElement;
  if (target?.isConnected && (!active || active === document.body || !active.isConnected)) {
    target.focus({ preventScroll: true });
  }
}

// 대화상자가 닫히며 열었던 버튼으로 초점을 돌려주는 처리(focus_trap.js)가 먼저 끝나도록 한 박자 늦춘다.
function focusIfLostLater(target) {
  setTimeout(() => focusIfLost(target), 0);
}

// 컬렉션 요청의 응답. 실패하면 HTTP 상태(로그인 만료 구분)와 서버 문의 번호를 본문에 붙인다.
// 서버 오류 문구는 화면에 넣지 않고(번역되지 않은 문구일 수 있다) 콘솔에만 남긴다.
async function readCollectionsResponse(res) {
  let data;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!data || typeof data !== 'object') data = { success: false };
  if (!res.ok) {
    if (data.http_status === undefined) data.http_status = res.status;
    if (!data.error_id && res.status >= 500) data.error_id = res.headers.get('X-Request-ID') || '';
  }
  if (!data.success && data.error) console.warn('[Collections] 컬렉션 요청 실패:', data.error);
  return data;
}

// 실패 안내: 무슨 일인지(번역된 문구), 문의 번호, '다시 시도'. 로그인이 풀렸으면 '다시 로그인'만 준다.
function collectionsFailureState(failure, { titleKey, retry, back = null, compact = false }) {
  if (isSessionEnded(failure)) return sessionEndedState({ compact });
  return {
    kind: 'error',
    compact,
    titleKey,
    descKey: 'common.try_again_later',
    reference: errorReference(failure),
    actions: [
      { id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true, onClick: retry },
      ...(back ? [{ id: 'back', labelKey: back.labelKey, icon: 'fa-arrow-left', onClick: back.onClick }] : []),
    ],
  };
}

const COLLECTIONS_SHELL_HTML = `
    <div style="grid-column: 1 / -1; display: flex; justify-content: space-between; align-items: center; margin-bottom: 1rem;">
      <h3 style="margin:0; font-size:1.1rem; color: var(--app-text-primary); display:flex; align-items:center; gap:0.5rem;">
        <i class="fa-solid fa-bookmark" aria-hidden="true" style="color: var(--app-accent);"></i> <span${labelAttrs('collections.list_heading')}></span>
      </h3>
      <button type="button" id="btn-create-collection-main" class="btn-toggle active" style="padding: 0.4rem 0.9rem; font-size: 0.88rem; background: var(--color-accent); color: var(--app-text-primary); border:none; border-radius:6px; cursor:pointer;">
        <i class="fa-solid fa-plus" aria-hidden="true"></i> <span${labelAttrs('collections.create_new')}></span>
      </button>
    </div>
    <div id="collections-state-host" style="grid-column: 1 / -1;"></div>
    <div id="collections-grid-list" style="grid-column: 1 / -1; display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 1.2rem;"></div>
  `;

export async function renderCollectionsView(options = {}) {
  const view = beginCollectionsView();
  const container = document.getElementById('books-list-container');

  const scrollSpinner = document.getElementById('infinite-scroll-spinner');
  if (scrollSpinner) scrollSpinner.style.display = 'none';

  // 개수 자리는 목록을 읽을 때까지 그대로 둔다.
  setCollectionsHeader({ kind: 'list', name: '', count: undefined });

  if (!container) return;
  // 제목 줄과 '새 컬렉션 만들기'는 불러오지 못해도 남는다. 이미 그려져 있으면 다시 만들지 않는다.
  if (!container.querySelector('#collections-grid-list')) {
    container.innerHTML = COLLECTIONS_SHELL_HTML;
    applyCollectionLabels(container);
    container.querySelector('#btn-create-collection-main')?.addEventListener('click', () => {
      openCreateCollectionModal();
    });
  }
  const createButton = document.getElementById('btn-create-collection-main');
  const gridList = document.getElementById('collections-grid-list');
  const stateHost = document.getElementById('collections-state-host');
  // 저장·삭제 뒤 같은 목록을 다시 읽을 때는 보이던 카드를 지우지 않는다. 초점을 둔 카드가 그대로 남고,
  // 실패하면 카드는 둔 채 그 위에 안내만 띄운다. 처음 열거나 컬렉션에서 돌아올 때는 '불러오는 중'을 보여 준다.
  const refreshInPlace = !!options.keepFocus && !options.focusCollectionId && gridList.dataset.dbType === view.dbType;
  if (!refreshInPlace) {
    delete gridList.dataset.dbType;
    stateHost.replaceChildren();
    renderState(gridList, { kind: 'loading', titleKey: 'collections.loading' });
  }

  const showFailure = (failure) => {
    if (!refreshInPlace) setCollectionsHeader({ count: null });
    const block = renderState(refreshInPlace ? stateHost : gridList, collectionsFailureState(failure, {
      titleKey: 'collections.load_failed_title',
      compact: refreshInPlace,
      retry: () => renderCollectionsView({ ...options, keepFocus: true }),
      // 컬렉션에서 '목록으로'를 눌렀는데 목록을 못 읽었으면, 보던 컬렉션으로 돌아갈 수 있다.
      back: options.focusCollectionId
        ? { labelKey: 'common.back', onClick: () => renderCollectionDetail(options.focusCollectionId) }
        : null,
    }));
    focusStateAction(block);
  };

  try {
    const res = await fetch(collectionsUrl(view.dbType), { signal: view.signal });
    const data = await readCollectionsResponse(res);
    if (!isCurrentCollectionsView(view, gridList)) return;
    if (!data.success) {
      showFailure(data);
      return;
    }

    stateHost.replaceChildren();
    gridList.dataset.dbType = view.dbType;
    const collections = data.collections || [];
    setCollectionsHeader({ count: collections.length });

    if (collections.length === 0) {
      gridList.innerHTML = `
        <div style="grid-column: 1 / -1; text-align: center; padding: 4rem 1rem; background: rgba(255,255,255,0.02); border: 1px dashed rgba(255,255,255,0.1); border-radius: 12px;">
          <i aria-hidden="true" class="fa-solid fa-bookmark" style="font-size: 3rem; color: #475569; margin-bottom: 1rem;"></i>
          <h4 style="margin: 0 0 0.5rem 0; color: var(--app-text-muted);"${labelAttrs('collections.empty_title')}></h4>
          <p style="color: var(--app-text-muted); font-size: 0.9rem; margin-bottom: 1.5rem;"${labelAttrs('collections.empty_desc')}></p>
          <button type="button" data-role="create-first-collection" class="btn-toggle active" style="padding: 0.5rem 1.2rem; font-size: 0.9rem; background: var(--color-accent); border:none; border-radius:6px; color: var(--app-text-primary); cursor:pointer;">
            <i class="fa-solid fa-plus" aria-hidden="true"></i> <span${labelAttrs('collections.create_first')}></span>
          </button>
        </div>
      `;
      applyCollectionLabels(gridList);
      gridList.querySelector('[data-role="create-first-collection"]')?.addEventListener('click', () => openCreateCollectionModal());
      if (options.keepFocus) focusIfLostLater(createButton);
      return;
    }

    let html = '';
    collections.forEach(coll => {
      const color = safeCssColor(coll.color);
      const collId = escapeHtml(coll.id);
      // 카드 전체가 '열기'다. 키보드로도 초점을 받아 Enter로 열 수 있게 한다.
      html += `
        <div class="collection-card-item" data-coll-id="${collId}" tabindex="0" role="link" aria-label="${escapeHtml(coll.name)}" style="background: rgba(var(--app-panel-rgb), 0.7); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 12px; padding: 1.2rem; cursor: pointer; transition: all 0.2s ease; position: relative; display: flex; flex-direction: column; justify-content: space-between;">
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 0.8rem;">
            <span style="display: inline-block; width: 12px; height: 12px; border-radius: 50%; background: ${color};"></span>
            <div style="display: flex; gap: 0.4rem;">
              <button type="button" class="btn-edit-coll" data-coll-id="${collId}" data-coll-action="edit"${labelAttrs('collections.edit_named', { name: coll.name }, 'title aria-label')} style="background:transparent; border:none; color: var(--app-text-muted); cursor:pointer; font-size:0.85rem;"><i class="fa-solid fa-pen" aria-hidden="true"></i></button>
              <button type="button" class="btn-delete-coll" data-coll-id="${collId}" data-coll-action="delete"${labelAttrs('collections.delete_named', { name: coll.name }, 'title aria-label')} style="background:transparent; border:none; color:#ef4444; cursor:pointer; font-size:0.85rem;"><i class="fa-solid fa-trash-can" aria-hidden="true"></i></button>
            </div>
          </div>
          <div>
            <h4 style="margin: 0 0 0.4rem 0; color: var(--app-text-primary); font-size: 1.05rem; word-break: break-word;">${escapeHtml(coll.name)}</h4>
            <p style="margin: 0; color: var(--app-text-muted); font-size: 0.82rem; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;"${coll.description ? '' : labelAttrs('collections.no_description')}>${coll.description ? escapeHtml(coll.description) : ''}</p>
          </div>
          <div style="margin-top: 1.2rem; padding-top: 0.8rem; border-top: 1px solid rgba(255,255,255,0.05); display: flex; justify-content: space-between; align-items: center; font-size: 0.8rem; color: var(--app-text-muted);">
            <span><i class="fa-solid fa-book" aria-hidden="true" style="color:${color}; margin-right:0.3rem;"></i> <span${labelAttrs('collections.item_count', { count: Number(coll.item_count) || 0 })}></span></span>
            <span style="color: var(--color-accent); font-weight: 500;"><span${labelAttrs('collections.open')}></span> <i class="fa-solid fa-chevron-right" aria-hidden="true" style="font-size:0.75rem;"></i></span>
          </div>
        </div>
      `;
    });

    gridList.innerHTML = html;
    applyCollectionLabels(gridList);

    // Attach click events
    gridList.querySelectorAll('.collection-card-item').forEach(card => {
      const collId = card.getAttribute('data-coll-id');
      card.addEventListener('click', (e) => {
        if (e.target.closest('.btn-edit-coll') || e.target.closest('.btn-delete-coll')) return;
        renderCollectionDetail(collId);
      });
      card.addEventListener('keydown', (e) => {
        // 카드 안의 수정/삭제 버튼에서 누른 키는 그 버튼의 것이다.
        if (e.target !== card || e.key !== 'Enter' || e.repeat || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
        e.preventDefault();
        renderCollectionDetail(collId);
      });
    });

    gridList.querySelectorAll('.btn-edit-coll').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const collId = btn.getAttribute('data-coll-id');
        const coll = collections.find(c => String(c.id) === String(collId));
        if (coll) openEditCollectionModal(coll, view.dbType);
      });
    });

    gridList.querySelectorAll('.btn-delete-coll').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        // 지우는 동안 다시 눌러 같은 요청을 또 보내지 않는다(두 번째는 '없는 컬렉션'으로 실패한다).
        if (btn.getAttribute('aria-disabled') === 'true') return;
        const collId = btn.getAttribute('data-coll-id');
        const name = collections.find(c => String(c.id) === String(collId))?.name ?? '';
        if (confirm(tr('collections.delete_confirm', { name }))) {
          btn.setAttribute('aria-disabled', 'true');
          const deleted = await deleteCollection(collId, view.dbType, name);
          if (!deleted) btn.removeAttribute('aria-disabled');
        }
      });
    });

    if (options.keepFocus) {
      const returnCard = options.focusCollectionId
        ? [...gridList.querySelectorAll('.collection-card-item')].find(card => card.getAttribute('data-coll-id') === String(options.focusCollectionId))
        : null;
      // 컬렉션에서 '돌아가기'로 온 경우에는 그 카드가 돌아갈 자리다. 조금 전에 닫힌 대화상자의 버튼이
      // 다시 그려진 것을 focus_trap.js가 뒤늦게 찾아 초점을 가져가지 않도록 기다리지 않고 옮긴다.
      if (returnCard) focusIfLost(returnCard);
      else focusIfLostLater(createButton);
    }
  } catch (err) {
    if (isAbortError(err) || !isCurrentCollectionsView(view, gridList)) return;
    console.warn('[Collections] 컬렉션 목록 조회 오류:', err);
    showFailure(err);
  }
}

export async function renderCollectionDetail(collectionId) {
  const view = beginCollectionsView();
  const container = document.getElementById('books-list-container');

  const scrollSpinner = document.getElementById('infinite-scroll-spinner');
  if (scrollSpinner) scrollSpinner.style.display = 'none';

  if (!container) return;
  renderState(container, { kind: 'loading', titleKey: 'collections.detail_loading' });

  // 못 읽으면 '다시 시도'와 '컬렉션 목록으로'를 준다. 누른 카드는 사라졌으므로 초점은 '다시 시도'로 간다.
  const showFailure = (failure) => {
    setCollectionsHeader({ count: null });
    focusStateAction(renderState(container, collectionsFailureState(failure, {
      titleKey: 'collections.detail_failed_title',
      retry: () => renderCollectionDetail(collectionId),
      back: {
        labelKey: 'collections.back_to_list',
        onClick: () => renderCollectionsView({ keepFocus: true, focusCollectionId: collectionId }),
      },
    })));
  };

  try {
    const res = await fetch(collectionsUrl(view.dbType, `/${collectionId}`), { signal: view.signal });
    const data = await readCollectionsResponse(res);
    if (!isCurrentCollectionsView(view, container)) return;
    if (!data.success) {
      showFailure(data);
      return;
    }

    const coll = data.collection;
    const items = coll.items || [];
    const color = safeCssColor(coll.color);

    setCollectionsHeader({ kind: 'detail', name: coll.name, count: items.length });

    container.innerHTML = '';

    const headerCard = document.createElement('div');
    headerCard.style.cssText = 'grid-column: 1 / -1; background: rgba(var(--app-panel-rgb), 0.5); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 12px; padding: 1.2rem 1.5rem; margin-bottom: 1.2rem;';
    headerCard.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:0.5rem;">
        <button type="button" id="btn-back-to-collections" class="btn-toggle" style="padding:0.35rem 0.8rem; font-size:0.85rem; border-radius:6px; cursor:pointer;">
          <i class="fa-solid fa-arrow-left" aria-hidden="true"></i> <span${labelAttrs('collections.back_to_list')}></span>
        </button>
        <span style="font-size:0.8rem; color: var(--app-text-muted); background:rgba(255,255,255,0.05); padding:0.2rem 0.6rem; border-radius:12px;">
          <i class="fa-solid fa-circle" aria-hidden="true" style="color:${color}; font-size:0.6rem; margin-right:0.3rem;"></i> ${escapeHtml(coll.name)}
        </span>
      </div>
      <h2 style="margin:0.5rem 0 0.3rem 0; color: var(--app-text-primary);">${escapeHtml(coll.name)}</h2>
      <p style="margin:0; color: var(--app-text-muted); font-size:0.9rem;"${coll.description ? '' : labelAttrs('collections.no_description')}>${coll.description ? escapeHtml(coll.description) : ''}</p>
    `;

    const itemsGrid = document.createElement('div');
    itemsGrid.id = 'collection-items-grid';
    itemsGrid.style.cssText = 'grid-column: 1 / -1; display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 1rem;';

    if (items.length === 0) {
      itemsGrid.innerHTML = `
        <div style="grid-column: 1 / -1; text-align: center; padding: 3rem 1rem; color: var(--app-text-muted);">
          <i class="fa-solid fa-folder-open" aria-hidden="true" style="font-size: 2.5rem; color: #475569; margin-bottom: 0.8rem;"></i>
          <p style="margin:0;"${labelAttrs('collections.detail_empty')}></p>
        </div>
      `;
    } else {
      items.forEach(item => {
        const isSeries = item.type === 'series';
        const isAudiobook = item.type === 'audiobook';
        const isVideo = item.type === 'video';
        const itemTitle = item.title || item.series_name || tr('collections.untitled');

        const cardOptions = isSeries ? {
          showVolumeCount: true,
          actionTitle: tr('collections.action_resume'),
          onPrimaryClick: (e) => openBookDetail(e, itemTitle, 'all', item.book_id, itemTitle),
          onActionClick: (e) => resumeSeries(e, itemTitle, 'all', item.book_id)
        } : (isAudiobook ? {
          actionTitle: tr('collections.action_play'),
          onPrimaryClick: () => window.playAudiobook?.(item.audiobook_id),
          onActionClick: () => window.playAudiobook?.(item.audiobook_id)
        } : (isVideo ? {
          isVideo: true,
          actionTitle: tr('collections.action_details'),
          onPrimaryClick: (e) => openBookDetail(e, itemTitle, 'all', item.video_id, itemTitle),
          onActionClick: (e) => openBookDetail(e, itemTitle, 'all', item.video_id, itemTitle)
        } : {
          showProgress: true,
          actionTitle: tr('collections.action_read'),
          onPrimaryClick: (e) => openBookDetail(e, item.book_series || item.series_name || '', 'all', item.book_id, itemTitle),
          onActionClick: (e) => {
            if (window.openReader) window.openReader(item.book_id, item.file_format, itemTitle);
          }
        }));

        const card = createBookCard({
          id: item.video_id || item.audiobook_id || item.book_id || item.id,
          representative_book_id: item.book_id,
          title: itemTitle,
          series_name: isSeries ? itemTitle : (item.book_series || item.series_name || ''),
          series_alias: itemTitle,
          cover_image: item.cover_image,
          file_format: item.file_format,
          book_count: item.book_count || 1,
          pages_read: item.pages_read || 0,
          total_pages: item.total_pages || 1,
          metadata_locked: item.metadata_locked || 0,
          is_favorite: item.is_favorite || 0,
          total_tracks: item.total_tracks || 0
        }, cardOptions);

        // 컬렉션 제거 [X] 버튼을 카드 커버 우상단에 세련되게 추가
        const removeBtn = document.createElement('button');
        removeBtn.type = 'button';
        removeBtn.className = 'btn-remove-item-from-coll';
        setLabel(removeBtn, 'collections.remove_named', { title: itemTitle }, 'title aria-label');
        removeBtn.style.cssText = 'position: absolute; top: 6px; right: 6px; background: rgba(0,0,0,0.7); border: none; color: #ef4444; width: 26px; height: 26px; border-radius: 50%; cursor: pointer; display: flex; align-items: center; justify-content: center; font-size: 0.85rem; z-index: 10; transition: transform 0.15s ease;';
        removeBtn.innerHTML = '<i class="fa-solid fa-xmark" aria-hidden="true"></i>';
        // 카드는 pointerup에서 상세 화면을 연다(ui.js). 제거 버튼을 누른 것이 카드 열기로 번지지 않게 한다.
        ['pointerdown', 'pointerup'].forEach((type) => {
          removeBtn.addEventListener(type, (e) => e.stopPropagation());
        });
        removeBtn.onclick = async (e) => {
          e.stopPropagation();
          e.preventDefault();
          if (confirm(tr('collections.remove_confirm', { title: itemTitle }))) {
            removeBtn.disabled = true;
            const result = await removeItemFromCollection(collectionId, item.id, view.dbType);
            // 빼지 못했으면 그사이 다른 화면으로 옮겼더라도 알린다.
            if (!result?.success) notifyFailure('collections.remove_failed', result, { title: itemTitle });
            // 그사이 다른 화면이나 다른 서재 종류로 옮겼다면 이 컬렉션을 다시 그리지 않는다.
            if (!isCurrentCollectionsView(view)) return;
            if (result?.success) {
              renderCollectionDetail(collectionId);
              return;
            }
            // 항목은 그대로 남아 있다. 버튼을 다시 쓸 수 있게 하고, 초점이 빠졌으면 그 버튼에 둔다.
            removeBtn.disabled = false;
            focusIfLost(removeBtn);
          }
        };

        const coverWrap = card.querySelector('.book-card-cover') || card;
        coverWrap.style.position = 'relative';
        coverWrap.appendChild(removeBtn);

        itemsGrid.appendChild(card);
      });
    }

    container.appendChild(headerCard);
    container.appendChild(itemsGrid);
    applyCollectionLabels(container);

    const backButton = document.getElementById('btn-back-to-collections');
    backButton?.addEventListener('click', () => {
      renderCollectionsView({ keepFocus: true, focusCollectionId: collectionId });
    });
    // 카드를 눌러 들어오면 그 카드는 화면에서 사라진다. 초점이 갈 곳을 잃었으면 '돌아가기'에 둔다.
    focusIfLostLater(backButton);

  } catch (err) {
    if (isAbortError(err) || !isCurrentCollectionsView(view, container)) return;
    console.warn('[Collections] 컬렉션 조회 오류:', err);
    showFailure(err);
  }
}

// ── 컬렉션 대화상자 공통 ──
// 대화상자는 열릴 때의 서재 종류(dbType)에 묶인다. 열려 있는 동안 종류가 바뀌면
// 다른 종류의 같은 번호 컬렉션을 건드리지 않도록 아무것도 보내지 않고 닫는다.
const openCollectionDialogs = new Set();

window.addEventListener('bookoasis:session-change', (event) => {
  const libraryType = event.detail?.libraryType;
  [...openCollectionDialogs].forEach((dialog) => {
    if (dialog.dbType !== libraryType) dialog.close();
  });
});

const DIALOG_OVERLAY_STYLE = 'position: fixed; inset: 0; background: rgba(0,0,0,0.7); z-index: 10000; display: flex; align-items: center; justify-content: center; padding: 1rem; box-sizing: border-box; backdrop-filter: blur(4px);';
// 낮은 화면에서는 상자 안쪽이 스크롤되어 제목과 버튼에 모두 닿을 수 있다.
const DIALOG_PANEL_STYLE = 'background: rgba(var(--app-panel-rgb), 1); border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); border-radius: 12px; width: 100%; max-height: 100%; overflow-y: auto; box-sizing: border-box; padding: 1.5rem; color: var(--app-text-primary); box-shadow: 0 20px 25px -5px rgba(0,0,0,0.5);';

// html: 맨 바깥이 overlayId를 가진 요소이고 그 첫 자식이 대화상자 상자인 마크업.
// 초점을 안으로 옮기고 Tab을 가두며 Escape로 닫고, 닫으면 열기 전 자리로 초점을 돌려준다(utils/focus_trap.js).
function openCollectionDialog({ overlayId, html, dbType, titleId }) {
  [...openCollectionDialogs].find(dialog => dialog.overlay.id === overlayId)?.close();
  document.getElementById(overlayId)?.remove();

  document.body.insertAdjacentHTML('beforeend', html);
  const overlay = document.getElementById(overlayId);
  applyCollectionLabels(overlay);
  const dialog = { overlay, dbType, busy: false, closed: false, close: null };
  let releaseFocus = null;
  dialog.close = () => {
    if (dialog.closed) return;
    dialog.closed = true;
    openCollectionDialogs.delete(dialog);
    releaseFocus?.();
    overlay.remove();
  };
  openCollectionDialogs.add(dialog);
  releaseFocus = activateFocusTrap(overlay, {
    container: overlay.firstElementChild,
    labelledBy: titleId,
    onEscape: () => dialog.close(),
  });
  return dialog;
}

function collectionFormDialogHtml({ titleKey, icon, coll = null, saveLabelKey }) {
  const fieldStyle = 'width: 100%; box-sizing: border-box; padding: 0.6rem; background: rgba(var(--app-panel-rgb), 0.8); border: 1px solid rgba(var(--app-panel-border-rgb), 0.15); border-radius: 6px; color: var(--app-text-primary);';
  const labelStyle = 'display: block; font-size: 0.85rem; color: var(--app-text-muted); margin-bottom: 0.3rem;';
  return `
    <div id="modal-create-collection" style="${DIALOG_OVERLAY_STYLE}">
      <div style="${DIALOG_PANEL_STYLE} max-width: 470px;">
        <h3 id="modal-create-collection-title" style="margin: 0 0 1rem 0; font-size: 1.1rem; display: flex; align-items: center; gap: 0.5rem;">
          <i class="fa-solid ${icon}" aria-hidden="true" style="color: var(--app-accent);"></i> <span${labelAttrs(titleKey)}></span>
        </h3>
        <form id="form-coll-modal" novalidate>
          <div style="margin-bottom: 1rem;">
            <label for="input-coll-name" style="${labelStyle}"${labelAttrs('collections.name_label')}></label>
            <input type="text" id="input-coll-name" autocomplete="off" maxlength="50" ${coll ? `value="${escapeHtml(coll.name)}"` : labelAttrs('collections.name_placeholder', null, 'placeholder')} style="${fieldStyle}">
          </div>
          <div style="margin-bottom: 1rem;">
            <label for="input-coll-desc" style="${labelStyle}"${labelAttrs(coll ? 'collections.description_label' : 'collections.description_optional_label')}></label>
            <textarea id="input-coll-desc" ${coll ? '' : labelAttrs('collections.description_placeholder', null, 'placeholder')} style="${fieldStyle} resize: vertical; height: 60px;">${coll && coll.description ? escapeHtml(coll.description) : ''}</textarea>
          </div>
          <div style="margin-bottom: 1.5rem;">
            <label for="input-coll-color" style="${labelStyle}"${labelAttrs('collections.color_label')}></label>
            <input type="color" id="input-coll-color" value="${coll ? safeCssColor(coll.color) : '#7c3aed'}" style="width: 60px; height: 35px; border: none; background: transparent; cursor: pointer;">
          </div>
          <div id="coll-modal-error" data-role="coll-modal-error" style="margin-bottom: 1rem;" hidden></div>
          <div style="display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 0.6rem;">
            <button type="button" id="btn-cancel-coll-modal" style="padding: 0.5rem 1rem; background: rgba(255,255,255,0.08); border: none; border-radius: 6px; color: var(--app-text-muted); cursor: pointer;"${labelAttrs('common.cancel')}></button>
            <button type="submit" id="btn-save-coll-modal" style="padding: 0.5rem 1.2rem; background: var(--color-accent); border: none; border-radius: 6px; color: var(--app-text-primary); font-weight: 600; cursor: pointer;"${labelAttrs(saveLabelKey)}></button>
          </div>
        </form>
      </div>
    </div>
  `;
}

// 저장하지 못했을 때 대화상자 안에 남기는 안내: 무엇을 못 했는지(번역 키), 서버가 보낸 번역된 까닭
// (문의 번호를 뗀 것), 문의 번호. 서버에 닿지 못했으면 연결을 확인하라고 안내한다.
function renderSaveFailure(host, failure, titleKey) {
  host.hidden = false;
  if (isSessionEnded(failure)) return renderState(host, sessionEndedState({ compact: true }));
  const reference = errorReference(failure);
  const network = isNetworkFailure(failure);
  const detailText = network ? '' : serverFailureText(failure, reference);
  return renderState(host, {
    kind: 'error',
    compact: true,
    titleKey,
    detailText,
    descKey: network ? 'collections.network_failed' : (detailText ? '' : 'common.try_again_later'),
    reference,
  });
}

// 만들기와 수정이 함께 쓰는 대화상자. save(values, dbType)는 서버 응답 본문을 돌려준다.
function openCollectionFormDialog({ titleKey, icon, coll, saveLabelKey, dbType, failureTitleKey, save, onSaved }) {
  const dialog = openCollectionDialog({
    overlayId: 'modal-create-collection',
    html: collectionFormDialogHtml({ titleKey, icon, coll, saveLabelKey }),
    dbType,
    titleId: 'modal-create-collection-title',
  });
  const { overlay } = dialog;
  const form = overlay.querySelector('#form-coll-modal');
  const nameInput = overlay.querySelector('#input-coll-name');
  const saveButton = overlay.querySelector('#btn-save-coll-modal');
  const errorHost = overlay.querySelector('#coll-modal-error');

  overlay.querySelector('#btn-cancel-coll-modal').addEventListener('click', () => dialog.close());

  // 보내는 동안 저장 버튼은 눌리지 않는다고 알리되(aria-disabled) 초점은 그대로 둔다.
  // disabled로 끄면 초점이 버튼에서 빠져 화면 전체로 흩어진다.
  const setBusy = (busy) => {
    dialog.busy = busy;
    form.setAttribute('aria-busy', String(busy));
    if (busy) saveButton.setAttribute('aria-disabled', 'true');
    else saveButton.removeAttribute('aria-disabled');
    saveButton.style.opacity = busy ? '0.6' : '';
    saveButton.style.cursor = busy ? 'progress' : 'pointer';
  };

  // Enter와 저장 버튼이 같은 길로 온다. 요청이 끝날 때까지는 다시 눌러도 한 번만 보낸다.
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (dialog.busy || dialog.closed) return;
    const name = nameInput.value.trim();
    const description = overlay.querySelector('#input-coll-desc').value.trim();
    const color = overlay.querySelector('#input-coll-color').value;

    if (!name) {
      // 알림 상자 대신 대화상자 안에 안내를 남기고(role="alert"로 읽힌다) 이름 칸으로 돌아간다.
      errorHost.hidden = false;
      renderState(errorHost, { kind: 'error', compact: true, titleKey: 'collections.name_required' });
      nameInput.setAttribute('aria-invalid', 'true');
      nameInput.setAttribute('aria-describedby', errorHost.id);
      nameInput.focus();
      return;
    }
    nameInput.removeAttribute('aria-invalid');
    nameInput.removeAttribute('aria-describedby');

    errorHost.hidden = true;
    errorHost.replaceChildren();
    setBusy(true);
    let failure = null;
    try {
      const data = await save({ name, description, color }, dialog.dbType);
      if (data?.success) {
        dialog.close();
        onSaved(data, dialog.dbType);
        return;
      }
      failure = data || { success: false };
    } catch (error) {
      console.warn('[Collections] 컬렉션 저장 오류:', error);
      failure = error;
    } finally {
      setBusy(false);
    }
    // 그사이 대화상자가 닫혔으면(서재 종류가 바뀜) 안내할 곳이 없다.
    if (dialog.closed || isAbortError(failure)) return;
    const block = renderSaveFailure(errorHost, failure, failureTitleKey);
    // 안내는 role="alert"로 읽힌다. 초점이 대화상자 밖으로 빠졌다면 고칠 수 있는 이름 칸으로 돌려준다.
    if (!overlay.contains(document.activeElement)) (block?.querySelector('.app-state__action') || nameInput).focus();
  });
  return dialog;
}

// 컬렉션 화면이 같은 서재 종류로 아직 열려 있을 때만 목록을 다시 그린다.
function refreshCollectionsViewFor(dbType) {
  if (state.currentLibraryId === 'collection' && currentDbType() === dbType) {
    renderCollectionsView({ keepFocus: true });
  }
}

export function openCreateCollectionModal(onCreated, dbType = currentDbType()) {
  openCollectionFormDialog({
    titleKey: 'collections.create_title',
    icon: 'fa-bookmark',
    coll: null,
    saveLabelKey: 'collections.create_save',
    dbType,
    failureTitleKey: 'collections.create_failed_title',
    save: async (values, type) => {
      const res = await fetch(collectionsUrl(type), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(values)
      });
      return readCollectionsResponse(res);
    },
    onSaved: (data, type) => {
      if (onCreated) onCreated(data.collection_id);
      else refreshCollectionsViewFor(type);
    },
  });
}

// 컬렉션 고르기 목록의 버튼들
function collectionOptionsHtml(collections) {
  if (collections.length === 0) {
    return `<div style="text-align:center; padding:1.5rem; color: var(--app-text-muted);"${labelAttrs('collections.choices_empty')}></div>`;
  }
  return collections.map(c => `
            <button type="button" class="coll-select-option" data-coll-id="${escapeHtml(c.id)}" style="width: 100%; box-sizing: border-box; padding: 0.8rem; background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 8px; margin-bottom: 0.5rem; cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; font: inherit; text-align: left; color: inherit; transition: background 0.2s;">
              <span style="display:flex; align-items:center; gap:0.5rem; min-width: 0; color: var(--app-text-primary); font-size:0.95rem; overflow-wrap: anywhere;">
                <i class="fa-solid fa-circle" aria-hidden="true" style="color:${safeCssColor(c.color)}; font-size:0.6rem;"></i> ${escapeHtml(c.name)}
              </span>
              <span style="flex-shrink: 0; font-size:0.8rem; color: var(--app-text-muted);"${labelAttrs('collections.choice_count', { count: Number(c.item_count) || 0 })}></span>
            </button>
          `).join('');
}

function fetchCollectionChoices(dbType, signal) {
  return fetch(collectionsUrl(dbType), { signal })
    .then(readCollectionsResponse)
    .catch((error) => {
      if (!isAbortError(error)) console.warn('[Collections] 컬렉션 목록 조회 오류:', error);
      return error;
    });
}

// 가장 최근에 '컬렉션에 추가'를 누른 작품. 목록을 기다리는 동안 다른 작품에서 다시 누르면
// 앞 요청은 끊고, 늦게 온 앞 응답이 새 작품의 대화상자를 앞 작품의 것으로 바꾸지 못하게 한다.
let addDialogSerial = 0;
let addDialogController = null;

export function openAddToCollectionModal(itemInfo) {
  // 메뉴를 누른 순간의 서재 종류. 고른 항목의 id도 이 종류의 것이다.
  const dbType = currentDbType();
  addDialogSerial += 1;
  const serial = addDialogSerial;
  addDialogController?.abort();
  addDialogController = typeof AbortController === 'function' ? new AbortController() : null;
  const isBulkAdd = Array.isArray(itemInfo?.items);
  const collectionItems = isBulkAdd ? itemInfo.items : [itemInfo];
  const addToSelectedCollection = async (collectionId) => {
    if (isBulkAdd) await addItemsToCollection(collectionId, collectionItems, dbType);
    else await addItemToCollection(collectionId, itemInfo, { dbType });
  };

  fetchCollectionChoices(dbType, addDialogController?.signal).then(data => {
    if (serial !== addDialogSerial || isAbortError(data)) return;
    // 목록을 기다리는 동안 서재 종류가 바뀌었다면 예전 종류의 목록으로 대화상자를 열지 않는다.
    if (currentDbType() !== dbType) return;
    // 목록을 못 읽어도 대화상자는 연다. 목록 자리에 안내와 '다시 시도'를 두고, '새 컬렉션'은 그대로 쓸 수 있다.
    const loaded = !!data?.success;
    const modalHtml = `
      <div id="modal-add-to-collection" style="${DIALOG_OVERLAY_STYLE}">
        <div style="${DIALOG_PANEL_STYLE} max-width: 450px;">
          <h3 id="modal-add-to-collection-title" style="margin: 0 0 1rem 0; font-size: 1.1rem; display: flex; align-items: center; gap: 0.5rem;">
            <i class="fa-solid fa-plus-circle" aria-hidden="true" style="color: var(--app-accent);"></i> <span${itemInfo?.title ? labelAttrs('collections.add_title_named', { title: String(itemInfo.title) }) : labelAttrs('collections.add_title')}></span>
          </h3>
          <div id="add-coll-options" tabindex="-1" style="margin-bottom: 1rem; max-height: 240px; overflow-y: auto; padding: 3px;">
            ${loaded ? collectionOptionsHtml(data.collections || []) : ''}
          </div>
          <div style="display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 0.5rem; margin-top: 1rem; padding-top: 0.8rem; border-top: 1px solid rgba(255,255,255,0.08);">
            <button type="button" id="btn-new-coll-inside" style="padding: 0.4rem 0.8rem; background: color-mix(in srgb, var(--app-accent) 20%, transparent); border: 1px solid var(--app-accent); border-radius: 6px; color: var(--app-accent-text); cursor: pointer; font-size: 0.85rem;"><i class="fa-solid fa-plus" aria-hidden="true"></i> <span${labelAttrs('collections.new_short')}></span></button>
            <button type="button" id="btn-close-add-coll" style="padding: 0.4rem 1rem; background: rgba(255,255,255,0.08); border: none; border-radius: 6px; color: var(--app-text-muted); cursor: pointer; font-size: 0.85rem;"${labelAttrs('common.close')}></button>
          </div>
        </div>
      </div>
    `;
    const dialog = openCollectionDialog({
      overlayId: 'modal-add-to-collection',
      html: modalHtml,
      dbType,
      titleId: 'modal-add-to-collection-title',
    });
    const { overlay } = dialog;
    const optionsHost = overlay.querySelector('#add-coll-options');

    overlay.querySelector('#btn-close-add-coll').addEventListener('click', () => dialog.close());

    overlay.querySelector('#btn-new-coll-inside').addEventListener('click', () => {
      if (dialog.busy) return;
      dialog.close();
      openCreateCollectionModal((newCollId) => {
        addToSelectedCollection(newCollId);
      }, dbType);
    });

    // 고르는 버튼은 목록 자리에서 한 번만 받는다(다시 시도로 목록이 새로 그려져도 그대로 쓴다).
    optionsHost.addEventListener('click', async (event) => {
      const opt = event.target.closest('.coll-select-option');
      if (!opt) return;
      // 두 번 눌러도, 추가하는 동안 다른 컬렉션을 눌러도 요청은 한 번만 보낸다.
      if (dialog.busy || dialog.closed) return;
      dialog.busy = true;
      const collId = opt.getAttribute('data-coll-id');
      await addToSelectedCollection(collId);
      dialog.close();
    });

    const showChoicesFailure = (failure) => {
      const block = renderState(optionsHost, collectionsFailureState(failure, {
        titleKey: 'collections.load_failed_title',
        compact: true,
        retry: retryChoices,
      }));
      return block;
    };

    async function retryChoices() {
      // 누른 버튼이 사라지는 동안 초점은 목록 자리에 두고, 결과가 오면 첫 컬렉션이나 새 '다시 시도'로 옮긴다.
      optionsHost.focus({ preventScroll: true });
      renderState(optionsHost, { kind: 'loading', compact: true, titleKey: 'collections.loading' });
      const next = await fetchCollectionChoices(dialog.dbType);
      if (dialog.closed) return;
      if (next?.success) {
        optionsHost.innerHTML = collectionOptionsHtml(next.collections || []);
        applyCollectionLabels(optionsHost);
        (optionsHost.querySelector('.coll-select-option') || overlay.querySelector('#btn-new-coll-inside'))?.focus();
      } else {
        showChoicesFailure(next)?.querySelector('.app-state__action')?.focus();
      }
    }

    if (!loaded) {
      const block = showChoicesFailure(data);
      // 대화상자가 처음 초점을 줄 곳은 '다시 시도'다.
      block?.querySelector('.app-state__action')?.focus();
    }
  });
}

// 컬렉션을 바꾸는 요청 하나를 보낸다. 응답 본문(실패면 HTTP 상태·문의 번호를 붙인 것)을 돌려주고,
// 서버에 닿지 못했으면 던져진 오류를 그대로 돌려준다(성공 여부는 둘 다 result?.success로 본다).
async function sendCollectionChange(url, init, what) {
  try {
    return await readCollectionsResponse(await fetch(url, init));
  } catch (error) {
    if (!isAbortError(error)) console.warn(`[Collections] ${what} 오류:`, error);
    return error;
  }
}

function postCollectionItem(collectionId, itemInfo, dbType) {
  if (itemInfo.author_key) {
    return sendCollectionChange(collectionsUrl(dbType, `/${collectionId}/items/by-author`), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ author_key: itemInfo.author_key })
    }, '작가 항목 추가');
  }
  const payload = {};
  if (itemInfo.book_id) payload.book_id = itemInfo.book_id;
  if (itemInfo.series_name) payload.series_name = itemInfo.series_name;
  if (itemInfo.audiobook_id) payload.audiobook_id = itemInfo.audiobook_id;
  if (itemInfo.video_id) payload.video_id = itemInfo.video_id;
  return sendCollectionChange(collectionsUrl(dbType, `/${collectionId}/items`), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  }, '항목 추가');
}

// 작가로 넣으면 서버가 넣은 수와 이미 있어 건너뛴 수를 알려 준다.
function addedMessage(itemInfo, result) {
  if (!itemInfo.author_key) return tr('collections.added');
  const added = tr('collections.added_count', { count: Number(result.added_count) || 0 });
  const skipped = Number(result.skipped_count) || 0;
  return skipped > 0 ? `${added} ${tr('collections.skipped_count', { count: skipped })}` : added;
}

async function addItemToCollection(collectionId, itemInfo, { silent = false, dbType = currentDbType() } = {}) {
  const result = await postCollectionItem(collectionId, itemInfo, dbType);
  if (!silent) {
    if (result?.success) notify(addedMessage(itemInfo, result), 'success');
    else notifyFailure('collections.add_failed', result);
  }
  return result;
}

async function addItemsToCollection(collectionId, items, dbType) {
  const results = [];
  for (const item of items || []) {
    results.push(await addItemToCollection(collectionId, item, { silent: true, dbType }));
  }

  const addedCount = results.filter(result => result?.success).length;
  if (addedCount === results.length) {
    notify(tr('collections.bulk_added', { count: addedCount }), 'success');
    return;
  }
  // 일부만 들어갔으면 몇 개가 들어갔는지와 첫 실패의 까닭·문의 번호를 함께 알린다.
  const failure = results.find(result => !result?.success);
  notifyFailure('collections.bulk_partial', failure, { count: addedCount, total: results.length }, addedCount > 0 ? 'warning' : 'error');
}

function removeItemFromCollection(collectionId, itemId, dbType) {
  return sendCollectionChange(collectionsUrl(dbType, `/${collectionId}/items/${itemId}`), { method: 'DELETE' }, '항목 제거');
}

// 지웠으면 목록을 다시 그리고 true, 못 지웠으면 까닭과 문의 번호를 알리고 false를 돌려준다.
async function deleteCollection(collectionId, dbType, name = '') {
  const result = await sendCollectionChange(collectionsUrl(dbType, `/${collectionId}`), { method: 'DELETE' }, '컬렉션 삭제');
  if (result?.success) {
    refreshCollectionsViewFor(dbType);
    return true;
  }
  notifyFailure('collections.delete_failed', result, { name });
  return false;
}

function openEditCollectionModal(coll, dbType) {
  openCollectionFormDialog({
    titleKey: 'collections.edit_title',
    icon: 'fa-pen',
    coll,
    saveLabelKey: 'collections.edit_save',
    dbType,
    failureTitleKey: 'collections.update_failed_title',
    save: async (values, type) => {
      const res = await fetch(collectionsUrl(type, `/${coll.id}`), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(values)
      });
      return readCollectionsResponse(res);
    },
    onSaved: (data, type) => refreshCollectionsViewFor(type),
  });
}
