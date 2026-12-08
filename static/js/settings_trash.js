// settings_trash.js - 휴지통 클라이언트 처리 로직
// 화면 문구는 settings.trash_* 키(언어팩)로 만들고, 언어를 바꾸면 마지막 목록을 새 언어로 다시 그린다.
// 서버 문구는 아직 한국어만 있으므로 성공 안내는 화면에서 만들고, 실패는 번역된 안내에 서버 사유를 붙인다.
let trashLibraryFilter = null;
let trashListSerial = 0;
let trashView = null;   // 마지막으로 그린 내용: { list } 또는 { failure }
// 문의 번호 표시는 다른 화면과 같은 공용 모듈을 쓴다(이 파일은 일반 스크립트라 동적으로 불러온다).
const trashAppState = import('./app_state.js').catch(() => null);
const TRASH_DB_LABEL_KEYS = {
    general: 'header.general_books',
    adult: 'header.adult_books',
    audiobook: 'header.audiobooks',
    video: 'header.videos'
};

function trashT(key, vars = {}) {
    const fullKey = key.includes('.') ? key : `settings.${key}`;
    return window.i18n ? window.i18n.t(fullKey, vars) : fullKey;
}
window.setTrashLibraryFilter = (type,id,name) => {
    document.getElementById('trash-db-type').value = type;
    trashLibraryFilter = {id:Number(id),name:String(name || '')};
};
function updateTrashFilterLabel() {
    const label = document.getElementById('trash-library-filter');
    if (!label) return;
    label.hidden = !trashLibraryFilter;
    label.style.display = trashLibraryFilter ? 'inline-flex' : 'none';
    label.textContent = trashLibraryFilter ? trashT('trash_filter_active', {name: trashLibraryFilter.name}) : '';
}
function refreshTrashSidebar() {
    window.refreshLibraryCounts?.()?.catch(error=>console.warn('휴지통 카테고리 표시 갱신 실패',error));
}

// ── 전체 화면 잠금 오버레이 제어 ────────────────────────────────
function _showTrashOverlay(msg) {
    const overlay = document.getElementById('trash-loading-overlay');
    const msgEl   = document.getElementById('trash-loading-overlay-msg');
    if (!overlay) return;
    if (msgEl && msg) msgEl.textContent = msg;
    overlay.style.display = 'flex';
}

function _hideTrashOverlay() {
    const overlay = document.getElementById('trash-loading-overlay');
    if (overlay) overlay.style.display = 'none';
}

// 외부(emptyTrashAll 등)에서 이미 호출하던 전역 함수도 연결
window.showGlobalLoadingSpinner = _showTrashOverlay;
window.hideGlobalLoadingSpinner = _hideTrashOverlay;

function initTrashDelegation() {
    if (window.__trashDelegationBound) return;

    document.addEventListener('click', (event) => {
        if (event.target.closest?.('[data-role="trash-clear-filter"]')) {
            trashLibraryFilter = null; loadTrashList(); return;
        }
        const target = event && event.target && typeof event.target.closest === 'function'
            ? event.target.closest('[data-role="trash-restore-selected"], [data-role="trash-delete-selected"], [data-role="trash-empty-all"], [data-role="trash-restore-single"], [data-role="trash-delete-single"]')
            : null;
        if (!target) return;

        event.preventDefault();

        const role = target.getAttribute('data-role');
        if (role === 'trash-restore-selected') return restoreSelectedTrash();
        if (role === 'trash-delete-selected') return deleteSelectedTrash();
        if (role === 'trash-empty-all') return emptyTrashAll();

        const bookId = Number.parseInt(target.getAttribute('data-book-id') || '', 10);
        if (!Number.isFinite(bookId) || bookId <= 0) return;
        if (role === 'trash-restore-single') return restoreSingleTrash(bookId);
        if (role === 'trash-delete-single') return deleteSingleTrash(bookId);
    }, true);

    document.addEventListener('change', (event) => {
        const target = event && event.target;
        if (!target) return;
        if (target.matches && target.matches('[data-role="trash-db-type"]')) {
            trashLibraryFilter = null;
            loadTrashList();
            return;
        }
        if (target.matches && target.matches('[data-role="trash-select-all"]')) {
            toggleAllTrashCheckboxes(target);
        }
    }, true);

    window.__trashDelegationBound = true;
}

// 전역 탭 변경 감지기 등에서 호출될 수 있도록 로드 함수 노출
function loadTrashList() {
    initTrashDelegation();
    const dbType = document.getElementById('trash-db-type').value;
    const serial = ++trashListSerial;
    updateTrashFilterLabel();
    const params = new URLSearchParams({db_type:dbType});
    if (trashLibraryFilter) params.set('library_id',trashLibraryFilter.id);
    const body = document.getElementById('trash-list-body');
    const emptyState = document.getElementById('trash-empty-state');
    const selectAllCheckbox = document.getElementById('trash-select-all');
    
    if (selectAllCheckbox) {
        selectAllCheckbox.checked = false;
    }
    
    trashView = null;
    body.innerHTML = `<tr><td colspan="6" style="text-align: center; padding: 2rem; color: var(--app-text-muted);"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${escapeHtml(trashT('trash_loading'))}</td></tr>`;
    emptyState.style.display = 'none';

    return fetch('/api/admin/trash?'+params,{cache:'no-store',headers:{Accept:'application/json'}})
        .then(readTrashResponse)
        .then(data => {
            if (serial !== trashListSerial) return;
            renderTrashList(data[dbType] || []);
        })
        .catch(failure => {
            if (serial !== trashListSerial) return;
            return renderTrashFailure(failure);
        });
}

// JSON 응답이면 본문을, 실패면 { status, data } 모양의 실패를 던진다(연결 실패는 status 없음).
function readTrashResponse(res) {
    const json = res.headers.get('content-type')?.includes('application/json');
    return (json ? res.json().catch(() => null) : Promise.resolve(null)).then(data => {
        if (res.ok && data && data.success !== false) return data;
        throw { status: res.status, data: data || {} };
    });
}

// 실패 사유 한 줄과 문의 번호. 문의 번호도 오류 코드도 없는 5xx 문구는 번역되지 않은 예전 형식이므로
// 공통 안내로 바꾼다. 연결 실패도 공통 안내를 쓴다.
async function describeTrashFailure(failure) {
    const helpers = await trashAppState;
    const data = failure?.data || {};
    const reference = helpers ? helpers.errorReference(data) : '';
    let message = helpers ? helpers.stripErrorReference(data.error, reference) : String(data.error || '');
    if (!failure?.status || (failure.status >= 500 && !data.error_code && !reference) || !message) {
        message = trashT('common.try_again_later');
    }
    return { message, reference, helpers };
}

// 알림 창처럼 글만 쓸 수 있는 곳: 문의 번호를 이름표와 함께 한 번 붙인다.
async function trashFailureText(failure) {
    const { message, reference } = await describeTrashFailure(failure);
    return reference ? `${message} · ${trashT('common.error_reference_label')}: ${reference}` : message;
}

function renderTrashList(list) {
    const body = document.getElementById('trash-list-body');
    const emptyState = document.getElementById('trash-empty-state');
    trashView = { list };
    if (list.length === 0) {
        body.innerHTML = '';
        emptyState.style.display = 'block';
        return;
    }
    emptyState.style.display = 'none';
    const checked = new Set(getSelectedTrashIds());
    // 좁은 화면의 카드 배치에서 머리글 대신 시각 앞에 보여 줄 이름표(머리글 글자를 그대로 쓴다).
    const dateLabel = escapeHtml(document.querySelector('.trash-table thead th:nth-child(5)')?.textContent.trim() || '');
    const restore = escapeHtml(trashT('trash_restore'));
    const remove = escapeHtml(trashT('trash_delete'));
    body.innerHTML = list.map(item => `
        <tr>
            <td class="trash-select-cell"><label class="trash-select-hit"><input type="checkbox" class="trash-item-checkbox" value="${item.id}"${checked.has(Number(item.id)) ? ' checked' : ''} aria-label="${escapeHtml(trashT('trash_select_item', {title: item.title || ''}))}"></label></td>
            <td class="trash-title-cell">${escapeHtml(item.title)}</td>
            <td class="trash-path-cell">${escapeHtml(item.file_path)}</td>
            <td class="trash-library-cell"><span class="trash-library-badge">${escapeHtml(item.library_name)}</span></td>
            <td class="trash-date-cell" data-label="${dateLabel}">${escapeHtml(item.deleted_at) || '-'}</td>
            <td class="trash-actions-cell"><div class="trash-row-actions">
                <button type="button" class="trash-button" data-role="trash-restore-single" data-book-id="${item.id}">${restore}</button>
                <button type="button" class="trash-button trash-button-danger-outline" data-role="trash-delete-single" data-book-id="${item.id}">${remove}</button>
            </div></td>
        </tr>
    `).join('');
}

async function renderTrashFailure(failure) {
    const serial = trashListSerial;
    const { message, reference, helpers } = await describeTrashFailure(failure);
    if (serial !== trashListSerial) return;
    trashView = { failure };
    const body = document.getElementById('trash-list-body');
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.colSpan = 6;
    cell.setAttribute('role', 'alert');
    cell.style.cssText = 'text-align: center; padding: 2rem; color: var(--trash-danger-text);';
    const text = document.createElement('p');
    text.style.margin = '0';
    text.textContent = `${trashT('trash_load_failed')} ${message}`;
    cell.append(text);
    const line = reference && helpers ? helpers.createErrorReference(reference) : null;
    if (line) cell.append(line);
    row.append(cell);
    body.replaceChildren(row);
    document.getElementById('trash-empty-state').style.display = 'none';
}

// 작업 뒤 목록을 다시 그리면 누른 줄의 버튼이 사라진다. 그때는 초점을 목록 영역으로 옮긴다.
function keepTrashFocus(previous) {
    if (previous && previous.isConnected && previous !== document.body) return;
    document.querySelector('#settings-tab-trash .trash-table-scroll')?.focus({preventScroll: true});
}

function reloadTrashAfterChange(message, previous) {
    alert(message);
    return Promise.resolve(loadTrashList()).then(() => {
        keepTrashFocus(previous);
        refreshTrashSidebar();
    });
}

function toggleAllTrashCheckboxes(master) {
    const checkboxes = document.querySelectorAll('.trash-item-checkbox');
    checkboxes.forEach(cb => cb.checked = master.checked);
}

function getSelectedTrashIds() {
    const checkboxes = document.querySelectorAll('.trash-item-checkbox:checked');
    return Array.from(checkboxes).map(cb => parseInt(cb.value));
}

function restoreSingleTrash(bookId) {
    restoreTrashBooks([bookId]);
}

function restoreSelectedTrash() {
    const ids = getSelectedTrashIds();
    if (ids.length === 0) {
        alert(trashT('trash_restore_none'));
        return;
    }
    restoreTrashBooks(ids);
}

function restoreTrashBooks(bookIds) {
    const dbType = document.getElementById('trash-db-type').value;
    const previous = document.activeElement;
    
    if (!confirm(trashT('trash_restore_confirm', {count: bookIds.length}))) {
        return;
    }
    
    fetch('/api/admin/trash/restore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ db_type: dbType, book_ids: bookIds })
    })
    .then(readTrashResponse)
    .then(() => reloadTrashAfterChange(trashT('trash_restore_done', {count: bookIds.length}), previous))
    .catch(async failure => alert(trashT('trash_restore_failed', {error: await trashFailureText(failure)})));
}

function deleteSingleTrash(bookId) {
    deleteTrashBooks([bookId]);
}

function deleteSelectedTrash() {
    const ids = getSelectedTrashIds();
    if (ids.length === 0) {
        alert(trashT('trash_delete_none'));
        return;
    }
    deleteTrashBooks(ids);
}

function deleteTrashBooks(bookIds) {
    const dbType = document.getElementById('trash-db-type').value;
    const previous = document.activeElement;
    
    if (!confirm(trashT('trash_delete_confirm', {count: bookIds.length}))) {
        return;
    }

    // 오버레이 표시 — 삭제 완료 전 다른 클릭 차단
    _showTrashOverlay(trashT('trash_deleting', {count: bookIds.length}));
    
    fetch('/api/admin/trash/empty', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ db_type: dbType, book_ids: bookIds })
    })
    .then(readTrashResponse)
    .then(() => {
        _hideTrashOverlay();
        return reloadTrashAfterChange(trashT('trash_delete_done', {count: bookIds.length}), previous);
    })
    .catch(async failure => {
        _hideTrashOverlay();
        alert(trashT('trash_delete_failed', {error: await trashFailureText(failure)}));
    });
}

function showTrashResult(message) {
    const dialog = document.createElement('dialog');
    dialog.className = 'trash-result-dialog';
    dialog.setAttribute('aria-labelledby', 'trash-result-title');
    const title = document.createElement('h3');
    title.id = 'trash-result-title';
    title.textContent = trashT('trash_empty_all');
    const body = document.createElement('p');
    body.textContent = message;
    const form = document.createElement('form');
    form.method = 'dialog';
    const button = document.createElement('button');
    button.className = 'btn-toggle active';
    button.textContent = trashT('common.confirm');
    form.append(button);
    dialog.append(title, body, form);
    document.body.append(dialog);
    dialog.addEventListener('close', () => dialog.remove(), {once: true});
    dialog.showModal();
}

function emptyTrashAll() {
    const dbType = document.getElementById('trash-db-type').value;
    const dbLabel = trashT(TRASH_DB_LABEL_KEYS[dbType] || TRASH_DB_LABEL_KEYS.general);
    const libraryId = trashLibraryFilter?.id;
    const scopeLabel = trashLibraryFilter ? trashT('trash_scope_library', {type: dbLabel, name: trashLibraryFilter.name}) : dbLabel;
    const previous = document.activeElement;
    
    if (!confirm(trashT('trash_empty_confirm', {scope: scopeLabel}))) {
        return;
    }

    // 오버레이 표시 — 비우기 완료 전 다른 클릭 차단
    _showTrashOverlay(trashT('trash_emptying'));

    fetch('/api/admin/trash/empty', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ db_type: dbType, ...(libraryId ? {library_id:libraryId} : {}) })
    })
    .then(readTrashResponse)
    .then(() => {
        _hideTrashOverlay();
        showTrashResult(trashT('trash_empty_done'));
        return Promise.resolve(loadTrashList()).then(() => {
            keepTrashFocus(previous);
            refreshTrashSidebar();
        });
    })
    .catch(async failure => {
        _hideTrashOverlay();
        showTrashResult(trashT('trash_empty_failed', {error: await trashFailureText(failure)}));
    });
}

// 언어를 바꾸면 이미 그린 줄(버튼 이름, 체크박스 이름, 실패 안내)과 서재 필터 안내를 새 언어로 다시 그린다.
window.addEventListener('kiwiki_language_changed', () => {
    if (!document.getElementById('trash-list-body')) return;
    updateTrashFilterLabel();
    if (trashView?.list) renderTrashList(trashView.list);
    else if (trashView?.failure) renderTrashFailure(trashView.failure);
});

function escapeHtml(text) {
    if (text === null || text === undefined || text === '') return '';
    text = String(text);
    const map = {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#039;'
    };
    return text.replace(/[&<>"']/g, m => map[m]);
}

// 전역 노출 바인딩
window.loadTrashList = loadTrashList;
window.toggleAllTrashCheckboxes = toggleAllTrashCheckboxes;
window.restoreSingleTrash = restoreSingleTrash;
window.restoreSelectedTrash = restoreSelectedTrash;
window.deleteSingleTrash = deleteSingleTrash;
window.deleteSelectedTrash = deleteSelectedTrash;
window.emptyTrashAll = emptyTrashAll;

// 탭 스위처 바인딩 확인 및 초기화 지원
document.addEventListener('DOMContentLoaded', () => {
    if (typeof window.switchSettingsTab === 'function') {
        const originalSwitchTab = window.switchSettingsTab;
        window.switchSettingsTab = function(tabName) {
            originalSwitchTab(tabName);
            if (tabName === 'trash') {
                loadTrashList();
            }
        };
    }
});

