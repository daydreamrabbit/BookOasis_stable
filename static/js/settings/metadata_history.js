import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';

const historyText = (key, values) => i18n.t('metadata_history.' + key, values);
const runStatuses = ['running', 'completed', 'retry_pending', 'failed', 'interrupted'];
const entryStatuses = ['searching', 'applied', 'not_matched', 'skipped', 'failed', 'interrupted'];
function statusText(status) {
  return runStatuses.includes(status) || entryStatuses.includes(status) ? historyText(status) : status;
}
let page = 1, runId = '', timer, controller, generation = 0, bound = false;
// 작품별 결과로 들어가기 전 작업 목록의 위치: 쪽, 검색어, 상태, 들어간 작업, 목록의 스크롤.
let listPosition, deleting = false;
const deletable = status => ['completed','failed','interrupted','retry_pending'].includes(status);

async function removeHistory(id) {
  if (deleting || !confirm(historyText(id ? 'delete_confirm_one' : 'delete_confirm_all'))) return;
  deleting = true;
  el('delete-finished').disabled = true;
  stopMetadataHistory();
  const feedback = el('feedback');
  feedback.textContent = '';
  try {
    const response = await fetch('/api/system/metadata-history', {
      method: 'DELETE', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(id ? {run_id: id} : {all_finished: true}),
    });
    const data = await response.json();
    feedback.textContent = data.success && response.ok
      ? historyText('deleted', {count: data.deleted})
      : data.error || historyText('delete_error');
    if (response.ok && data.success && id === runId) {
      runId = '';
      statuses();
    }
    page = 1;
  } catch {
    feedback.textContent = historyText('delete_error');
  } finally {
    deleting = false;
    el('delete-finished').disabled = false;
    void refresh();
  }
}
const el = id => document.getElementById(`metadata-history-${id}`);
const scroller = () => el('rows').closest('.metadata-history-scroll');
const runButton = run => Array.from(el('rows').querySelectorAll('button[data-run]'))
  .find(button => button.dataset.run === String(run));

// 행을 다시 그린 뒤 포커스를 둘 곳.
// - 작품별 결과로 들어갔을 때(back): 눌렀던 버튼이 사라지므로 '작업 목록' 버튼으로 옮긴다.
// - 작업 목록으로 돌아왔을 때(run): 들어갔던 작업의 버튼과 목록의 스크롤 위치로 되돌린다.
// - 5초 자동 갱신·언어 변경(request 없음): 포커스가 있던 작업의 버튼을 다시 잡을 뿐 다른 곳에서 가져오지 않는다.
function restoreFocus(request, focusedRun) {
  if (request?.back) {
    if (scroller()) scroller().scrollTop = 0;
    el('back').focus();
    return;
  }
  const run = request?.run ?? focusedRun;
  if (run == null) return;
  if (request && scroller()) scroller().scrollTop = request.scrollTop || 0;
  const target = runButton(run) || (request ? el('filters').querySelector('[type="submit"]') : null);
  target?.focus({preventScroll: true});
}
const visible = () => !!document.getElementById('settings-tab-metadata-history')?.getClientRects().length;
const date = value => new Date(value * 1000).toLocaleString(i18n.currentLang);
function libraryCaption(item) {
  const typeOptions = el('filters').elements.type.options;
  const type = Array.from(typeOptions).find(option => option.value === item.db_type)?.text || item.db_type;
  const name = item.library_id == null ? historyText('all_categories')
    : `${item.library_name || historyText('category')} (#${item.library_id})`;
  return `${name} · ${type}`;
}

function statuses() {
  const select = el('filters').elements.status;
  select.replaceChildren(new Option(historyText('all_statuses'), ''));
  (runId ? entryStatuses : runStatuses).forEach(key => select.add(new Option(historyText(key), key)));
  el('back').hidden = !runId;
  el('delete-current').hidden = true;
  el('delete-finished').hidden = !!runId;
  for (const key of ['type','library_id']) el('filters').elements[key].disabled = !!runId;
}
export function stopMetadataHistory() {
  clearTimeout(timer); controller?.abort(); generation++;
}

// 조회 실패 안내. 서버 문구에서 끝의 "[문의 번호]"를 떼고, 번호는 그 아래 "문의 번호: …" 한 줄로 한 번만 보인다.
// 400·404는 문구에 번호가 없고 503·500은 문구 끝에 있다(utils/http_errors.py). 본문에 번호가 없으면 X-Request-ID를 쓴다.
// JSON이 아닌 응답이나 연결 실패처럼 서버 문구가 없으면 번역된 '불러오지 못함' 문구를 쓴다.
function showError(failure) {
  const reference = errorReference(failure);
  const text = stripErrorReference(failure.error, reference) || historyText('load_error');
  el('summary').replaceChildren(text, ...[createErrorReference(reference)].filter(Boolean));
  el('summary').dataset.state = 'error';
}
// 새로 불러오기를 시작할 때 떠 있던 오류를 지운다. 탭을 옮겼다 돌아오거나 다시 검색하는 동안 지난 오류가 남지 않는다.
// 진행 상황 문구는 자동 갱신마다 깜박이지 않게 새 응답이 올 때까지 둔다.
function clearError() {
  if (el('summary').dataset.state !== 'error') return;
  el('summary').replaceChildren();
  delete el('summary').dataset.state;
}
// focusRequest: 사용자가 방금 화면을 옮긴 경우에만 준다(restoreFocus 참고). 이 조회가 끝까지 그려질 때만 쓰인다.
async function refresh(focusRequest = null) {
  stopMetadataHistory();
  if (!visible() || deleting) return;
  clearError();
  const serial = generation;
  controller = new AbortController();
  const form = el('filters');
  const params = new URLSearchParams(new FormData(form));
  const typeFilter = form.elements.type.value;
  const library = form.elements.library_id.selectedOptions[0];
  if (!runId && library?.dataset.type) {
    params.set('type', library.dataset.type);
    params.set('library_id', library.dataset.id);
  }
  params.set('page', page); if (runId) params.set('run_id', runId);
  try {
    const response = await fetch(`/api/system/metadata-history?${params}`, {signal:controller.signal, cache:'no-store'});
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) {
      const failure = {...data, error_id: data.error_id ?? response.headers.get('X-Request-ID')};
      throw Object.assign(new Error('metadata history request failed'), {failure});
    }
    if (serial !== generation || !visible()) return;
    if (data.libraries) {
      const select = el('filters').elements.library_id, selected = select.value;
      select.replaceChildren(new Option(historyText('all_categories'), ''));
      const seen = new Set();
      data.libraries.filter(item => !typeFilter || item.db_type === typeFilter).forEach(item => {
        const key = `${item.db_type}:${item.library_id}`;
        if (seen.has(key)) return;
        seen.add(key);
        const option = new Option(libraryCaption(item), key);
        option.dataset.type = item.db_type;
        option.dataset.id = item.library_id;
        select.add(option);
      });
      select.value = selected;
    }
    const statusHeader = i18n.t('settings.col_status');
    // [열 이름, 머리글]. 열 이름(data-col)은 좁은 화면 배치(css/settings_operations.css)가 칸을 찾는 데 쓴다.
    const headers = runId
      ? [['title', historyText('title')], ['status', statusHeader], ['source', historyText('source')],
         ['reason', historyText('reason')], ['updated', historyText('updated')]]
      : [['started', historyText('started')], ['category', historyText('category')], ['status', statusHeader],
         ['counts', historyText('counts')], ['details', historyText('details')]];
    const head = document.createElement('tr');
    headers.forEach(([col, text]) => {
      const cell = document.createElement('th');
      cell.dataset.col = col;
      cell.textContent = text;
      head.append(cell);
    });
    const focusedRun = el('rows').contains(document.activeElement) ? document.activeElement.dataset.run : null;
    el('head').replaceChildren(head);
    el('rows').replaceChildren();
    data.items.forEach(item => {
      const row = document.createElement('tr');
      const values = runId
        ? [item.title, statusText(item.status), item.sources === 'local_file' ? historyText('source_local_file') : item.sources,
          item.reason, date(item.updated)]
        : [date(item.started), libraryCaption(item), statusText(item.status),
          `${item.processed}/${item.total} · ${item.matched} · ${item.applied}`];
      // 칸의 열 이름과 라벨을 여기서 바로 적는다(stacked_table.js는 그린 뒤에 채운다). 아래 restoreFocus가
      // 스크롤 위치를 되돌리는 시점에 좁은 화면 카드의 높이가 이미 정해져 있어야 같은 작업이 같은 자리에 온다.
      const label = (cell, index) => { [cell.dataset.col, cell.dataset.label] = headers[index]; };
      values.forEach((text, index) => {
        const cell = document.createElement('td');
        label(cell, index); cell.textContent = text || '—'; cell.style.padding = '.6rem'; row.append(cell);
      });
      if (!runId) {
        const cell = document.createElement('td'), button = document.createElement('button');
        label(cell, values.length);
        button.className = 'btn-toggle';
        button.type = 'button'; button.textContent = historyText('entries'); button.dataset.run = item.id; cell.append(button);
        if (deletable(item.status)) {
          const remove = document.createElement('button');
          remove.className = 'btn-toggle settings-operation-danger';
          remove.type = 'button';
          remove.textContent = i18n.t('common.delete');
          remove.dataset.deleteRun = item.id;
          cell.append(' ', remove);
        }
        row.append(cell);
      }
      el('rows').append(row);
    });
    restoreFocus(focusRequest, focusedRun);
    if (data.run) {
      el('delete-current').hidden = !deletable(data.run.status);
      const {status, processed, total, matched, applied} = data.run;
      const progress = historyText('progress', {status: statusText(status), processed, total, matched, applied});
      const summary = data.run.current_title ? `${progress} · ${historyText('current')}: ${data.run.current_title}` : progress;
      el('summary').textContent = data.sampled ? `${summary} · ${historyText('sampled', {count: data.sample_limit})}` : summary;
    } else {
      el('summary').textContent = historyText(data.total ? 'select_run' : 'empty');
    }
    el('page').textContent = historyText('page', {page, pages: Math.max(1, Math.ceil(data.total / 50)), count: data.total});
    el('prev').disabled = page <= 1; el('next').disabled = page * 50 >= data.total;
    if (data.run?.status === 'running' || data.items.some(item => item.status === 'running')) {
      timer = setTimeout(() => { if (!document.hidden && visible()) refresh(); }, 5000);
    }
  } catch (error) {
    // 탭을 옮기거나 다시 불러와 버려진 조회(중단·세대 바뀜)와 숨은 탭의 늦은 응답은 그리지 않는다.
    if (error.name === 'AbortError' || serial !== generation || !visible()) return;
    showError(error.failure || {});
  }
}
export function openMetadataHistory() {
  if (!bound) {
    bound = true; statuses();
    el('delete-finished').addEventListener('click', () => removeHistory());
    el('delete-current').addEventListener('click', () => { if (runId) void removeHistory(runId); });
    el('filters').elements.type.addEventListener('change', () => { el('filters').elements.library_id.value = ''; page = 1; refresh(); });
    el('filters').addEventListener('submit', event => { event.preventDefault(); page = 1; refresh(); });
    el('rows').addEventListener('click', event => {
      const remove = event.target.closest('button[data-delete-run]');
      if (remove) { void removeHistory(remove.dataset.deleteRun); return; }
      const button = event.target.closest('button[data-run]'); if (!button) return;
      const fields = el('filters').elements;
      listPosition = {page, query: fields.q.value, status: fields.status.value,
        run: button.dataset.run, scrollTop: scroller()?.scrollTop || 0};
      runId = button.dataset.run; page = 1; fields.q.value = ''; statuses(); refresh({back: true});
    });
    el('back').addEventListener('click', () => {
      if (!runId) return;
      runId = '';
      page = listPosition.page;
      statuses();
      el('filters').elements.q.value = listPosition.query;
      el('filters').elements.status.value = listPosition.status;
      refresh({run: listPosition.run, scrollTop: listPosition.scrollTop});
    });
    el('prev').addEventListener('click', () => { if(page > 1) { page--; refresh(); } });
    el('next').addEventListener('click', () => { page++; refresh(); });
    window.addEventListener('kiwiki_language_changed', () => {
      const status = el('filters').elements.status;
      const selected = status.value;
      statuses();
      status.value = selected;
      if (visible() && !document.hidden) refresh();
    });
    document.addEventListener('visibilitychange', () => { if (!document.hidden && visible()) refresh(); else stopMetadataHistory(); });
  }
  refresh();
}
