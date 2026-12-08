// settings/queue.js - 스캔 대기열(Queue) 상태 조회 및 관리 모듈
import { errorReference, stripErrorReference } from '../app_state.js';
import { requestJson } from '../api.js';

window.queueRefreshInterval = null;
const escapeQueueText = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Category deletes and moves (services/category_service.py): never cancelled, and a failed one can be retried.
const CATEGORY_TASK_TYPES = new Set(['library_delete', 'library_transfer']);

// 실패 알림: 앞말(queue.*_fail) 뒤에 서버가 번역한 문장을 붙이고, 문의 번호는 한 번만 따로 적는다.
function queueFailureText(prefixKey, prefixFallback, data) {
    const t = (key, fallback) => (window.i18n ? window.i18n.t(key, {}, fallback) : fallback);
    const reference = errorReference(data);
    const detail = stripErrorReference(String(data?.error || ''), reference);
    const message = `${t(prefixKey, prefixFallback)}${detail}`;
    return reference ? `${message}
${t('common.error_reference_label', '문의 번호')}: ${reference}` : message;
}

function initQueueDelegation() {
    if (window.__queueDelegationBound) return;

    document.addEventListener('click', (event) => {
        const target = event && event.target && typeof event.target.closest === 'function'
            ? event.target.closest('[data-role="queue-clear"], [data-role="queue-refresh"], [data-role="queue-cancel-running"], [data-role="queue-cancel-waiting"], [data-role="queue-cancel-running-task"], [data-role="queue-retry-category"]')
            : null;
        if (!target) return;

        event.preventDefault();

        const role = target.getAttribute('data-role');
        if (role === 'queue-clear') {
            clearQueue();
            return;
        }
        if (role === 'queue-refresh') {
            loadQueueStatus();
            return;
        }
        if (role === 'queue-cancel-running') {
            const libId = Number.parseInt(target.getAttribute('data-library-id') || '', 10);
            if (!Number.isFinite(libId) || libId <= 0) return;
            cancelRunningScan(libId, String(target.getAttribute('data-db-type') || 'general'));
            return;
        }
        if (role === 'queue-cancel-waiting') {
            const taskId = String(target.getAttribute('data-task-id') || '').trim();
            if (!taskId) return;
            cancelWaitingScan(taskId);
            return;
        }
        if (role === 'queue-cancel-running-task') {
            const taskId = String(target.getAttribute('data-task-id') || '').trim();
            if (!taskId) return;
            cancelRunningTask(taskId);
            return;
        }
        if (role === 'queue-retry-category') {
            const taskKey = String(target.getAttribute('data-task-key') || '').trim();
            if (taskKey) retryCategoryOperation(taskKey, target);
        }
    }, true);

    window.__queueDelegationBound = true;
}

export async function loadQueueStatus() {
    initQueueDelegation();
    try {
        const response = await fetch(`/api/media/system/queue?_ts=${Date.now()}`, { cache: 'no-store' });
        if (!response.ok) throw new Error('API Response Error');
        const data = await response.json();
        
        if (data.success && data.queue) {
            renderQueueTable(data.queue);
        } else {
            console.error("Queue data load failed:", data.error);
        }
    } catch (error) {
        console.error("Failed to fetch queue status", error);
        const tbody = document.getElementById('queue-table-body');
        if (tbody) {
            tbody.innerHTML = `<tr role="row" data-queue-error="true"><td role="cell" colspan="5" style="padding: 2rem; text-align: center; color: #ef4444;"><i aria-hidden="true" class="fa-solid fa-triangle-exclamation"></i> ${window.i18n ? window.i18n.t('queue.load_error') : '대기열 정보를 불러오지 못했습니다.'}</td></tr>`;
        }
    }
}
window.loadQueueStatus = loadQueueStatus;

function getQueueTaskTypeName(type, t) {
    if (type === 'library_scan') return `<span style="color: #60a5fa;"><i aria-hidden="true" class="fa-solid fa-folder-tree"></i> ${t('queue.type_lib')}</span>`;
    if (type === 'cover_scan') return `<span style="color: #4ade80;"><i aria-hidden="true" class="fa-solid fa-image"></i> ${t('queue.type_cover')}</span>`;
    if (type === 'lazy_scan') return `<span style="color: var(--app-accent-text);"><i aria-hidden="true" class="fa-solid fa-moon"></i> ${t('queue.type_lazy')}</span>`;
    if (type === 'batch_book_scan') return `<span style="color: #fbbf24;"><i aria-hidden="true" class="fa-solid fa-book-open"></i> ${t('queue.type_batch_book_scan')}</span>`;
    if (type === 'library_delete') return `<span style="color: #f87171;"><i aria-hidden="true" class="fa-solid fa-trash-can"></i> ${t('queue.type_library_delete')}</span>`;
    if (type === 'library_transfer') return `<span style="color: #fbbf24;"><i aria-hidden="true" class="fa-solid fa-right-left"></i> ${t('queue.type_library_transfer')}</span>`;
    return type;
}

function getQueueStageBadge(task, t) {
    if (task.role === 'failed') {
        // A failed category step: the server sends a translated reason and a reference, never the cause.
        const reference = task.error_id
            ? `<span style="font-size: 0.72rem; font-weight: 500; opacity: 0.85;">${escapeQueueText(t('common.error_reference_label'))}: ${escapeQueueText(task.error_id)}</span>`
            : '';
        return `
            <span style="display: inline-flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; padding: 6px 12px; border-radius: 6px; background-color: rgba(239, 68, 68, 0.12); color: var(--app-danger-text, #fca5a5); font-size: 0.82rem; font-weight: 600; line-height: 1.3; text-align: center; width: 100%; box-sizing: border-box; overflow-wrap: anywhere;">
                <span><i aria-hidden="true" class="fa-solid fa-circle-exclamation"></i> ${t('queue.status_failed')}</span>
                <span style="font-size: 0.72rem; font-weight: 500;">${escapeQueueText(task.error || '')}</span>
                ${reference}
            </span>
        `;
    }

    if (CATEGORY_TASK_TYPES.has(task.type) && task.stage) {
        // The progress line of a category step, already in the screen language (api/routes/system_routes.py).
        const running = task.role === 'running';
        return `
            <span style="display: inline-flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; padding: 6px 12px; border-radius: 6px; background-color: ${running ? 'rgba(59, 130, 246, 0.15)' : 'rgba(255, 255, 255, 0.1)'}; color: ${running ? '#60a5fa' : 'var(--app-text-secondary)'}; font-size: 0.82rem; font-weight: 600; line-height: 1.3; text-align: center; width: 100%; box-sizing: border-box; overflow-wrap: anywhere;">
                <span><i aria-hidden="true" class="fa-solid ${running ? 'fa-spinner fa-spin' : 'fa-hourglass-half'}"></i> ${t(running ? 'queue.status_running' : 'queue.status_pending')}</span>
                <span style="font-size: 0.72rem; opacity: 0.85;">${escapeQueueText(task.stage)}</span>
            </span>
        `;
    }

    if (task.role === 'pending') {
        return `
            <span style="display: inline-flex; align-items: center; gap: 6px; padding: 4px 8px; border-radius: 4px; background-color: rgba(255, 255, 255, 0.1); color: var(--app-text-secondary); font-size: 0.85rem;">
                <i aria-hidden="true" class="fa-solid fa-hourglass-half"></i> ${t('queue.status_pending')}
            </span>
        `;
    }

    if (task.stage === 'vfs_refresh') {
        return `
            <span style="display: inline-flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; padding: 6px 12px; border-radius: 6px; background-color: rgba(59, 130, 246, 0.15); color: #60a5fa; font-size: 0.82rem; font-weight: 600; line-height: 1.3; text-align: center; width: 100%; box-sizing: border-box;">
                <span><i aria-hidden="true" class="fa-solid fa-spinner fa-spin"></i> ${t('queue.status_running')}</span>
                <span style="font-size: 0.72rem; opacity: 0.85;">(${t('queue.status_vfs') || 'VFS 갱신'})</span>
            </span>
        `;
    }

    if (task.stage === 'book_scan' || task.stage === 'db_scan') {
        return `
            <span style="display: inline-flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; padding: 6px 12px; border-radius: 6px; background-color: color-mix(in srgb, var(--app-accent) 15%, transparent); color: var(--app-accent-text); font-size: 0.82rem; font-weight: 600; line-height: 1.3; text-align: center; width: 100%; box-sizing: border-box;">
                <span><i aria-hidden="true" class="fa-solid fa-spinner fa-spin"></i> ${t('queue.status_running')}</span>
                <span style="font-size: 0.72rem; opacity: 0.85;">(${t('queue.status_books') || t('queue.status_scan') || '도서 스캔'})</span>
            </span>
        `;
    }

    return `
        <span style="display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 6px; background-color: rgba(59, 130, 246, 0.15); color: #60a5fa; font-size: 0.82rem; font-weight: 600; justify-content: center; width: 100%; box-sizing: border-box;">
            <i aria-hidden="true" class="fa-solid fa-spinner fa-spin"></i> ${t('queue.status_running')}
        </span>
    `;
}

function getQueueCancelButton(task, t) {
    if (CATEGORY_TASK_TYPES.has(task.type)) {
        // Its library already waits for it, so it runs to the end; a failed one can be queued again.
        if (task.role !== 'failed' || !task.key) return '';
        return `
            <button type="button" class="action-btn" data-role="queue-retry-category" data-task-key="${escapeQueueText(task.key)}" style="margin-left: 8px; padding: 2px 6px; background-color: rgba(59, 130, 246, 0.2); border: 1px solid rgba(59, 130, 246, 0.4); border-radius: 4px; color: #93c5fd; font-size: 0.75rem; cursor: pointer; transition: all 0.2s; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px;">
                <i aria-hidden="true" class="fa-solid fa-rotate-right"></i> ${t('queue.btn_retry')}
            </button>
        `;
    }

    if (task.role === 'running' && task.type === 'library_scan' && task.kwargs && task.kwargs.library_id) {
        const libId = task.kwargs.library_id;
        const dbType = task.kwargs.db_type || 'general';
        return `
            <button class="action-btn" data-role="queue-cancel-running" data-library-id="${libId}" data-db-type="${dbType}" style="margin-left: 8px; padding: 2px 6px; background-color: rgba(239, 68, 68, 0.2); border: 1px solid rgba(239, 68, 68, 0.4); border-radius: 4px; color: #fca5a5; font-size: 0.75rem; cursor: pointer; transition: all 0.2s; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px;">
                <i aria-hidden="true" class="fa-solid fa-circle-stop"></i> ${t('queue.btn_cancel') || '취소'}
            </button>
        `;
    }

    if (task.role === 'running' && task.type === 'lazy_scan' && task.key) {
        return `
            <button class="action-btn" data-role="queue-cancel-running-task" data-task-id="${String(task.key).replace(/"/g, '&quot;')}" style="margin-left: 8px; padding: 2px 6px; background-color: rgba(239, 68, 68, 0.2); border: 1px solid rgba(239, 68, 68, 0.4); border-radius: 4px; color: #fca5a5; font-size: 0.75rem; cursor: pointer; transition: all 0.2s; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px;">
                <i aria-hidden="true" class="fa-solid fa-circle-stop"></i> ${t('queue.btn_cancel') || '중지'}
            </button>
        `;
    }

    if (task.role === 'pending' && task.key) {
        return `
            <button class="action-btn" data-role="queue-cancel-waiting" data-task-id="${String(task.key).replace(/"/g, '&quot;')}" style="margin-left: 8px; padding: 2px 6px; background-color: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.3); border-radius: 4px; color: #fca5a5; font-size: 0.72rem; cursor: pointer; transition: all 0.2s; white-space: nowrap;">
                ${t('queue.btn_cancel') || '취소'}
            </button>
        `;
    }

    return '';
}

function normalizeQueueRows(queueData) {
    const rows = [];
    if (queueData.running) {
        rows.push({ ...queueData.running, role: 'running', domKey: `running:${queueData.running.key || 'active'}` });
    }
    (queueData.pending || []).forEach((task, idx) => {
        rows.push({ ...task, role: 'pending', domKey: `pending:${task.key || idx}` });
    });
    // Failed category steps stay listed until they are retried or no longer apply.
    (queueData.failed_category_operations || []).forEach((task, idx) => {
        rows.push({ ...task, role: 'failed', domKey: `failed:${task.key || idx}` });
    });
    return rows;
}

// 칸의 순서(순번, 상태, 작업 종류, 대상, 시각)는 좁은 화면 배치(css/settings_operations.css)가 nth-child로 쓴다.
// role="cell": 좁은 화면에서 행을 카드로 쌓아도 화면 낭독기가 표의 칸으로 읽게 한다. 이 표는 stacked_table.js가
// 건드리지 않으므로(아래 renderQueueTable이 innerHTML을 비교한다) 여기에 직접 적는다.
function buildQueueRowInnerHtml(task, index, t) {
    const statusHtml = getQueueStageBadge(task, t);
    const cancelButton = getQueueCancelButton(task, t);

    if (task.role === 'running') {
        return `
            <td role="cell" style="padding: 1rem; color: var(--app-text-primary);">${index}</td>
            <td role="cell" style="padding: 1rem;">${statusHtml}</td>
            <td role="cell" style="padding: 1rem; color: var(--app-text-primary);">${getQueueTaskTypeName(task.type, t)}</td>
            <td role="cell" style="padding: 1rem; color: var(--app-text-primary); font-weight: 500;">${escapeQueueText(task.library_name || t('queue.system'))}</td>
            <td role="cell" style="padding: 1rem; color: var(--app-text-secondary); font-size: 0.85rem;"><div class="queue-row-layout queue-row-meta">
                <span>${escapeQueueText(t('queue.started_at', { time: task.started_at || '-' }, `시작: ${task.started_at || '-'}`))}</span>
                ${cancelButton}
            </div></td>
        `;
    }

    if (task.role === 'failed') {
        return `
        <td role="cell" style="padding: 1rem; color: var(--app-text-secondary);">${index}</td>
        <td role="cell" style="padding: 1rem;"><div class="queue-row-layout">${statusHtml}${cancelButton}</div></td>
        <td role="cell" style="padding: 1rem; color: var(--app-text-primary);">${getQueueTaskTypeName(task.type, t)}</td>
        <td role="cell" style="padding: 1rem; color: var(--app-text-primary);">${escapeQueueText(task.library_name || t('queue.system'))}</td>
        <td role="cell" style="padding: 1rem; color: var(--app-text-secondary); font-size: 0.85rem;">${escapeQueueText(t('queue.failed_at', { time: task.finished_at || '-' }))}</td>
    `;
    }

    return `
        <td role="cell" style="padding: 1rem; color: var(--app-text-secondary);">${index}</td>
        <td role="cell" style="padding: 1rem;"><div class="queue-row-layout">${statusHtml}${cancelButton}</div></td>
        <td role="cell" style="padding: 1rem; color: var(--app-text-primary);">${getQueueTaskTypeName(task.type, t)}</td>
        <td role="cell" style="padding: 1rem; color: var(--app-text-primary);">${escapeQueueText(task.library_name || t('queue.system'))}</td>
        <td role="cell" style="padding: 1rem; color: var(--app-text-secondary); font-size: 0.85rem;">${escapeQueueText(t('queue.enqueued_at', { time: task.enqueued_at || '-' }, `등록: ${task.enqueued_at || '-'}`))}</td>
    `;
}

function applyQueueRowStyle(row, task) {
    if (task.role === 'running') {
        row.style.borderBottom = '1px solid rgba(255, 255, 255, 0.05)';
        row.style.backgroundColor = 'rgba(59, 130, 246, 0.05)';
    } else if (task.role === 'failed') {
        row.style.borderBottom = '1px solid rgba(255, 255, 255, 0.05)';
        row.style.backgroundColor = 'rgba(239, 68, 68, 0.05)';
    } else {
        row.style.borderBottom = '1px solid rgba(255, 255, 255, 0.05)';
        row.style.backgroundColor = '';
    }
}

function renderQueueTable(queueData) {
    const tbody = document.getElementById('queue-table-body');
    if (!tbody) return;

    const t = window.i18n ? window.i18n.t.bind(window.i18n) : (key) => key;

    const rows = normalizeQueueRows(queueData);
    if (rows.length === 0) {
        tbody.innerHTML = `<tr role="row" data-queue-empty="true"><td role="cell" colspan="5" style="padding: 3rem; text-align: center; color: var(--app-text-secondary);"><i aria-hidden="true" class="fa-solid fa-check-circle" style="font-size: 2rem; margin-bottom: 1rem; display: block; color: #22c55e;"></i>${t('queue.empty')}</td></tr>`;
        return;
    }

    // 이전 로딩/오류 행처럼 관리 대상이 아닌 고정 행은 먼저 제거한다.
    tbody.querySelectorAll('tr:not([data-queue-key]):not([data-queue-empty])').forEach(row => row.remove());

    const existingRows = new Map();
    tbody.querySelectorAll('tr[data-queue-key]').forEach(row => {
        existingRows.set(row.dataset.queueKey, row);
    });

    tbody.querySelectorAll('tr[data-queue-empty]').forEach(row => row.remove());

    const activeKeys = new Set();
    rows.forEach((task, idx) => {
        activeKeys.add(task.domKey);

        let row = existingRows.get(task.domKey);
        if (!row) {
            row = document.createElement('tr');
            row.setAttribute('role', 'row');
            row.dataset.queueKey = task.domKey;
        }

        applyQueueRowStyle(row, task);

        const nextInnerHtml = buildQueueRowInnerHtml(task, idx + 1, t);
        if (row.innerHTML !== nextInnerHtml) {
            row.innerHTML = nextInnerHtml;
        }

        const currentRowAtIndex = tbody.children[idx];
        if (currentRowAtIndex !== row) {
            tbody.insertBefore(row, currentRowAtIndex || null);
        }
    });

    Array.from(tbody.querySelectorAll('tr[data-queue-key]')).forEach(row => {
        if (!activeKeys.has(row.dataset.queueKey)) {
            row.remove();
        }
    });
}

export async function cancelRunningScan(libraryId, dbType) {
    const confirmMsg = window.i18n ? window.i18n.t('queue.cancel_confirm') : "진행 중인 스캔 작업을 강제 중단하시겠습니까?";
    if (!confirm(confirmMsg)) return;

    try {
        const formData = new FormData();
        formData.append('type', dbType);
        
        const response = await fetch(`/api/media/libraries/${libraryId}/cancel-scan`, {
            method: 'POST',
            body: formData
        });
        const data = await response.json();
        if (data.success) {
            alert(data.message);
            loadQueueStatus();
        } else {
            alert(queueFailureText('queue.cancel_fail', '취소 실패: ', data));
        }
    } catch (error) {
        console.error("Scan cancel error", error);
        alert(window.i18n ? window.i18n.t('queue.cancel_error') : "취소 요청 중 오류가 발생했습니다.");
    }
}
window.cancelRunningScan = cancelRunningScan;

export async function cancelWaitingScan(taskId) {
    const confirmMsg = window.i18n ? window.i18n.t('queue.cancel_waiting_confirm') : "대기열의 작업을 취소하시겠습니까?";
    if (!confirm(confirmMsg)) return;

    try {
        const response = await fetch(`/api/media/system/queue/cancel?task_id=${encodeURIComponent(taskId)}`, { method: 'POST' });
        const data = await response.json();
        if (data.success) {
            alert(data.message);
            loadQueueStatus();
        } else {
            alert(queueFailureText('queue.cancel_fail', '취소 실패: ', data));
        }
    } catch (error) {
        console.error("Cancel waiting scan error", error);
        alert(window.i18n ? window.i18n.t('queue.cancel_error') : "작업 취소 요청 중 오류가 발생했습니다.");
    }
}
window.cancelWaitingScan = cancelWaitingScan;

export async function cancelRunningTask(taskId) {
    const confirmMsg = window.i18n ? window.i18n.t('queue.cancel_running_task_confirm') : "실행 중인 작업을 중지하시겠습니까?\n(현재 진행 중인 배치가 끝나는 즉시 안전하게 중단됩니다.)";
    if (!confirm(confirmMsg)) return;

    try {
        const response = await fetch(`/api/media/system/queue/cancel?task_id=${encodeURIComponent(taskId)}`, { method: 'POST' });
        const data = await response.json();
        if (data.success) {
            alert(data.message);
            loadQueueStatus();
        } else {
            alert(queueFailureText('queue.cancel_fail', '취소 실패: ', data));
        }
    } catch (error) {
        console.error("Cancel running task error", error);
        alert(window.i18n ? window.i18n.t('queue.cancel_error') : "작업 중지 요청 중 오류가 발생했습니다.");
    }
}
window.cancelRunningTask = cancelRunningTask;

// A toast when the page has one, alert() otherwise.
function notifyQueue(message, type) {
    if (typeof window.showToast === 'function') window.showToast(message, type);
    else alert(message);
}

// Queue keys of category steps, as the retry route checks them (api/routes/library_routes.py).
const CATEGORY_TASK_KEY = /^library_(delete|transfer)_(general|adult|audiobook|video)_\d+$/;

// Follow the queue as after a delete or move from the library editor (category/crud_controller.js): the scan
// activity shows the step, and when the queue is idle the collection on screen checks its library list. A move goes
// between General and Adult, and either list can change: the receiver, or the source when the move is put back.
function followRetriedStep(taskKey) {
    const [, action, collection] = CATEGORY_TASK_KEY.exec(taskKey) || [];
    const detail = {};
    if (collection) detail.type = collection;
    if (action === 'transfer') detail.libraryLists = ['general', 'adult'];
    window.dispatchEvent(new CustomEvent('kiwiki:scan-queued', { detail }));
}

// Queues a failed category delete or move again (POST /api/media/libraries/operations/retry). The server drops
// a step that already finished or no longer applies (409), so the list is read again after every answer.
export async function retryCategoryOperation(taskKey, button = null) {
    const t = key => (window.i18n ? window.i18n.t(key) : key);
    if (button) button.disabled = true;
    try {
        const data = await requestJson('/api/media/libraries/operations/retry', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ task_key: taskKey }),
        }, { redirectOnUnauthorized: true });
        if (data?.success) {
            notifyQueue(t('queue.retry_queued'), 'success');
            followRetriedStep(taskKey);
        } else {
            alert(queueFailureText('queue.retry_fail', '', data));
        }
    } catch (error) {
        // A signed-out session is already on its way to the login page.
        if (error?.error_code === 'login_required') return;
        console.error('Category operation retry error', error);
        alert(t('queue.retry_error'));
    } finally {
        if (button?.isConnected) button.disabled = false;
    }
    await loadQueueStatus();
}

export async function clearQueue() {
    const msg = window.i18n ? window.i18n.t('queue.clear_confirm') : "대기 중인 모든 스캔 작업을 삭제하시겠습니까?\n(현재 실행 중인 작업은 중단되지 않습니다.)";
    
    if (!confirm(msg)) return;
    
    try {
        const response = await fetch('/api/media/system/queue/clear', { method: 'POST' });
        const data = await response.json();
        if (data.success) {
            alert(data.message);
            loadQueueStatus();
        } else {
            alert(queueFailureText('queue.clear_fail', '삭제 실패: ', data));
        }
    } catch (error) {
        console.error("Queue clear error", error);
        alert(window.i18n ? window.i18n.t('queue.clear_error') : "삭제 요청 중 오류가 발생했습니다.");
    }
}
window.clearQueue = clearQueue;
