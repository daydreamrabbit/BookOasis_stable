// scan_activity_status.js – 백그라운드 스캔 상태 폴링 및 카테고리 스피너 제어 루틴 (ui.js에서 분리)
import { state } from './state.js';
import { notificationItemHtml } from './notification_render.js';
import { initNotificationCards, restoreCardExpansions } from './notification_cards.js';
import { parseServerDateTime, formatRelativeTime, formatScheduledRun } from './utils/time.js';
import { evaluateScanPollingState, scanScopesAffectView } from './scan_status_polling_policy.js';

let statusIntervalId = null;
let wasScanningPrevious = false;
let activeScanScopes = new Set();
const activeLazyScanTargets = new Map();
let lastActiveLibIds = new Set();
let lastIsHeaderScanning = false;
let scanLatchTimerMap = new Map();
let latestSystemStatus = null;
let refreshStatusPoll = null;
let lastStatusErrorSignature = '';
let lastStatusErrorAt = 0;
let seenRecentBatchScanIds = null;
let seenRecentLibraryScanIds = null;
let pendingDetailRefreshKey = '';
let pendingDetailRefreshTimer = null;
let pollingScanType = null;
let pollingStartedAt = 0;
let observedActiveScan = false;
let consecutiveIdlePolls = 0;
let statusPollGeneration = 0;
let pollingProbe = false;
let activityTab = 'all';
let activityDetails = { history: [], upcoming: [] };
let activityDetailsLoading = false;
let activityHistoryExpanded = false;
let activityUpcomingExpanded = false;
let renderedUpcoming = { el: null, html: '' };
let dismissedActivity = new Set();
let currentActivityTasks = [];
// Category deletes and moves (services/category_service.py), named only by the language packs.
const CATEGORY_TASK_TYPES = new Set(['library_delete', 'library_transfer']);
// Collections whose library list can differ from the sidebar when a category step ends: a move's receiver, its source
// if the move is put back, and a delete's collection for a sidebar drawn before the delete was queued.
// Taken from steps seen waiting or running and from moves this page queued; checked when the queue is idle.
let listCheckCollections = new Set();
// Moves go between General and Adult only. Another account's copy of the task leaves out to_type.
const MOVE_RECEIVER = { general: 'adult', adult: 'general' };

function activityIdentity(task) {
  return JSON.stringify([task.type || task.task_type, task.id ?? task.key ?? task.run_id,
    task.finished_at || task.started_at || task.enqueued_at || '']);
}

function lazyScanAffectsOpenDetail(task) {
  const target = task.kwargs || {};
  if (String(target.db_type || 'general') !== String(state.currentLibraryType)) return false;
  if (Array.isArray(target.book_ids) && target.book_ids.length) {
    const ids = new Set((state.detailBookIds || []).map(String));
    return target.book_ids.some(id => ids.has(String(id)));
  }
  if (target.library_id != null && String(target.library_id) !== String(state.detailLibraryId)) return false;
  if (target.series_name != null) return String(target.series_name) === String(state.detailSeriesName);
  // The server leaves out the name of a series this account cannot see; that scan is not of the open series.
  if (String(task.key || '').startsWith('lazy_scan_series_')) return false;
  return true;
}

function currentDetailRefreshKey() {
  if (!state.detailSeriesName) return '';
  return JSON.stringify([
    state.currentLibraryType || 'general',
    String(state.detailLibraryId ?? ''),
    String(state.detailSeriesName),
    String(state.detailRepresentativeBookId ?? ''),
  ]);
}

function clearPendingDetailRefreshTimer() {
  if (pendingDetailRefreshTimer !== null) {
    clearTimeout(pendingDetailRefreshTimer);
    pendingDetailRefreshTimer = null;
  }
}

function queuePendingDetailRefresh(active = false) {
  const key = currentDetailRefreshKey();
  if (!key) return;
  pendingDetailRefreshKey = key;
  clearPendingDetailRefreshTimer();
  if (active) return;

  // Fast scans can start and finish between status polls. Coalesce their
  // completion notices so one series detail is reopened after the burst.
  pendingDetailRefreshTimer = setTimeout(() => {
    pendingDetailRefreshTimer = null;
    if (wasScanningPrevious) return;
    if (pendingDetailRefreshKey !== currentDetailRefreshKey()) {
      pendingDetailRefreshKey = '';
      return;
    }
    const detailView = document.getElementById('book-detail-view');
    if (!detailView || detailView.style.display === 'none'
        || !state.detailBookIds?.length || typeof window.openBookDetail !== 'function') {
      pendingDetailRefreshKey = '';
      return;
    }
    pendingDetailRefreshKey = '';
    window.openBookDetail(
      null,
      state.detailSeriesName,
      state.detailLibraryId,
      state.detailRepresentativeBookId,
      state.detailDisplayTitle
    );
  }, STATUS_POLL_INTERVAL_MS + 500);
}

function activityStorageKey() {
  return `kiwiki:scan-activity:hidden:${window.currentUser?.id ?? window.currentUser?.username ?? document.getElementById('session-username-display')?.textContent ?? 'session'}`;
}

function hideActivityItems(ids) {
  ids.forEach(id => dismissedActivity.add(id));
  dismissedActivity = new Set([...dismissedActivity].slice(-400));
  try { localStorage.setItem(activityStorageKey(), JSON.stringify([...dismissedActivity])); } catch { /* Storage can be disabled. */ }
  if (latestSystemStatus) renderScanActivity(latestSystemStatus);
}

function activityNotice(message = '') {
  const el = document.getElementById('scan-activity-notice');
  if (el) { el.textContent = message; el.hidden = !message; }
}

async function loadActivityDetails() {
  if (window.currentUser?.role !== 'admin' || activityDetailsLoading) return;
  activityDetailsLoading = true;
  try {
    const response = await fetch('/api/system/scan-activity', { cache: 'no-store' });
    if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw new Error();
    const data = await response.json();
    if (!data.success || !Array.isArray(data.history) || !Array.isArray(data.upcoming)) throw new Error();
    activityDetails = data;
    activityNotice(data.unavailable?.length
      ? activityText('scheduler.upcoming_partial', '일부 예약을 조회하지 못했습니다. 설정의 스캔 일정 화면에서 확인해 주세요.',
        { tab: activityText('settings.tab_schedule', '스캔 일정') }) : '');
    if (latestSystemStatus) renderScanActivity(latestSystemStatus);
  } catch {
    activityNotice(activityText('scheduler.activity_refresh_failed', '기록과 예약을 새로 고치지 못했습니다. 지금 보이는 내용을 그대로 두었으니 패널을 다시 열어 주세요.'));
  } finally { activityDetailsLoading = false; }
}

// 번역이 없으면(키를 그대로 돌려주는 경우 포함) 기본 문구를 쓴다.
function activityText(key, fallback, values = {}) {
  const text = window.i18n?.t(key, values, fallback);
  return text && text !== key ? text : fallback;
}

// 보관함 종류 코드(general/adult/audiobook/video)를 화면 언어의 이름으로 바꾼다.
const LIBRARY_TYPE_KEYS = { general: 'header.general_books', adult: 'header.adult_books', audiobook: 'header.audiobooks', video: 'header.videos' };
function libraryTypeName(dbType) {
  const key = LIBRARY_TYPE_KEYS[dbType];
  return key ? activityText(key, String(dbType)) : String(dbType ?? '');
}

// 다음 예약은 서버 시간으로 적고 머리글에 그 시간대(UTC 오프셋)를 밝힌다. 이 기기의 시간대가 다르면
// 행마다 기기 시각을 한 줄 더 적는다. 첫 행과 오프셋이 다른 행(서머타임 경계 등)은 그 행에 오프셋을 붙인다.
function renderUpcomingActivity() {
  const el = document.getElementById('scan-activity-upcoming');
  if (!el) return;
  el.hidden = activityTab === 'attention' || window.currentUser?.role !== 'admin';
  const lang = window.i18n?.currentLang || 'ko';
  const upcoming = activityDetails.upcoming.filter(item => new Date(item.next_run_at).getTime() >= Date.now());
  const shown = upcoming.slice(0, activityUpcomingExpanded ? undefined : 2).map(item => ({ item, when: formatScheduledRun(item.next_run_at, lang) }));
  const headingOffset = shown.find(({ when }) => when.valid)?.when.offsetLabel || '';
  const heading = headingOffset
    ? `${activityText('scheduler.next_runs_title', '다음 예약')} · ${activityText('scheduler.server_time_zone', `서버 시간 (${headingOffset})`, { offset: headingOffset })}`
    : activityText('scheduler.next_runs_title', '다음 예약');
  const more = upcoming.length > 2
    ? `<button type="button" data-scan-upcoming-more aria-expanded="${activityUpcomingExpanded}">${escapeActivityText(activityUpcomingExpanded
      ? activityText('scheduler.collapse', '접기')
      : activityText('scheduler.more_upcoming', `${upcoming.length - 2}개 더 보기`, { count: upcoming.length - 2 }))}</button>`
    : '';
  const rows = shown.length ? shown.map(({ item, when }) => {
    const serverText = when.valid && when.offsetLabel !== headingOffset ? `${when.text} (${when.offsetLabel})` : when.text;
    const deviceText = when.deviceText ? activityText('scheduler.device_time', `내 기기: ${when.deviceText}`, { time: when.deviceText }) : '';
    const title = when.valid ? `${when.text} (${when.offsetLabel})${deviceText ? ` · ${deviceText}` : ''}` : when.text;
    const cron = activityText('scheduler.cron_label', `예약식 ${item.cron}`, { cron: item.cron });
    // 백그라운드 보완 스캔(LAZY_SCAN_CRON)은 서버가 이름을 한국어로만 주므로 대기열과 같은 이름으로 적는다.
    // 서버가 kind('library_scan' | 'lazy_scan')를 주면 그것으로, 없는 예전 응답이면 서재가 없는 예약으로 알아본다.
    const isLazyScan = item.kind ? item.kind === 'lazy_scan' : item.library_id == null;
    const name = isLazyScan ? activityText('queue.type_lazy', item.name || '') : item.name;
    return `<div class="scan-activity-upcoming-row"><time datetime="${escapeActivityAttribute(item.next_run_at)}" title="${escapeActivityAttribute(title)}">${escapeActivityText(serverText)}${deviceText ? `<small class="scan-activity-device-time">${escapeActivityText(deviceText)}</small>` : ''}</time><div><strong>${escapeActivityText(name)}</strong><small>${escapeActivityText(libraryTypeName(item.db_type))} · ${escapeActivityText(cron)}</small></div></div>`;
  }).join('') : `<p class="scan-activity-note">${escapeActivityText(activityText('scheduler.no_upcoming', '등록된 다음 예약이 없습니다.'))}</p>`;
  const html = `<div class="scan-activity-section-heading"><strong>${escapeActivityText(heading)}</strong>${more}</div>${rows}`;
  // 상태를 2초마다 다시 그린다. 내용이 같으면 그대로 두어 '더 보기' 버튼의 포커스가 빠지지 않게 한다.
  if (renderedUpcoming.el === el && renderedUpcoming.html === html) return;
  const hadFocus = el.contains(document.activeElement) && document.activeElement.matches('[data-scan-upcoming-more]');
  el.innerHTML = html;
  renderedUpcoming = { el, html };
  if (hadFocus) el.querySelector('[data-scan-upcoming-more]')?.focus({ preventScroll: true });
}

const STATUS_POLL_INTERVAL_MS = 2000;
const QUEUE_VISIBILITY_GRACE_MS = 8000;

export function refreshSystemStatus() {
  return refreshStatusPoll ? refreshStatusPoll() : startSystemStatusPolling(undefined, { probe: true });
}

export function stopSystemStatusPolling() {
  statusPollGeneration++;
  if (statusIntervalId) clearInterval(statusIntervalId);
  statusIntervalId = null;
  refreshStatusPoll = null;
  pollingScanType = null;
  pollingStartedAt = 0;
  observedActiveScan = false;
  consecutiveIdlePolls = 0;
}

function escapeActivityText(value) {
  const node = document.createElement('div');
  node.textContent = String(value ?? '');
  return node.innerHTML;
}

function escapeActivityAttribute(value) {
  return escapeActivityText(value).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function isRecentlyFinishedScan(task) {
  const finishedAt = parseServerDateTime(task?.finished_at);
  if (!finishedAt) return false;
  const age = Date.now() - finishedAt.getTime();
  return age >= -60000 && age <= 120000;
}

function getScanActivityTaskInfo(task, isPending = false, isRecent = false) {
  const taskType = task?.type || task?.task_type || 'background';
  const kwargs = task?.kwargs || {};
  const libraryId = kwargs.library_id;
  const dbType = kwargs.db_type || state.currentLibraryType || 'general';
  const rawStage = String(task?.stage || '').trim();
  // 예전 서버 버전이 저장한 내부 enum은 사용자에게 그대로 노출하지 않는다.
  const stage = rawStage === 'book_scan' ? activityText('notify.activity_stage_book_scan', '도서 파일 처리 중') : rawStage;
  // 작업 이름·진행·대기 문구는 알림 카드와 같은 키(notify.scan.*)를 쓴다. 서버 단계 글(stage)은 그대로 둔다.
  const names = {
    library_scan: '서재 스캔',
    metadata_auto_collect: '자동 메타데이터 수집',
    folder_watch: '폴더 감시 스캔',
    cover_scan: '표지 스캔',
    lazy_scan: '미디어 검색',
    batch_book_scan: '선택 도서 스캔',
    gdrive_copy: 'Drive 복사',
  };
  const known = Object.hasOwn(names, taskType) || CATEGORY_TASK_TYPES.has(taskType);
  const batchCount = Array.isArray(kwargs.book_ids) ? kwargs.book_ids.length : 0;
  const isSingleBookScan = taskType === 'batch_book_scan' && batchCount === 1;
  const selectedBooks = count => activityText('notify.scan.selected_books', `선택 도서 ${count}권`, { count });
  const singleBookLabel = isRecent && isSingleBookScan && kwargs.book_title
    ? String(kwargs.book_title)
    : activityText('notify.activity_one_book', '도서 1권');
  // 서재가 없는 미디어 검색: 도서 번호로 건 검색은 선택 도서, 나머지는 전체 시스템(서버는 이름을 주지 않는다).
  const lazyBooksLabel = taskType === 'lazy_scan' && libraryId == null && batchCount ? selectedBooks(batchCount) : '';
  const title = taskType === 'batch_book_scan'
    ? `${task?.library_name ? `${task.library_name} · ` : ''}${isSingleBookScan ? singleBookLabel : selectedBooks(batchCount)}`
    : task?.library_name
      || (taskType === 'lazy_scan' ? lazyBooksLabel || activityText('notify.scan.whole_system', '전체 시스템')
        : libraryId != null ? activityText('notify.scan.library_fallback', `서재 #${libraryId} (${dbType})`, { id: libraryId, db_type: libraryTypeName(dbType) })
          : activityText('notify.scan.background', '백그라운드 작업'));
  const taskName = isSingleBookScan ? activityText('notify.activity_book_scan', '도서 스캔')
    : known ? activityText(`notify.scan.task.${taskType}`, names[taskType]) : activityText('notify.scan.background', '백그라운드 작업');
  const statusKey = task?.status === 'failed' ? 'failed' : task?.status === 'cancelled' ? 'cancelled' : 'completed';
  const recentDetail = { completed: ['notify.activity_scan_completed', '스캔 완료'], failed: ['notify.activity_scan_failed', '스캔 실패'],
    cancelled: ['notify.activity_scan_cancelled', '스캔 취소'] }[statusKey];
  const phase = isPending ? 'pending' : 'running';
  const phaseFallback = `${taskName} ${isPending ? '대기 중' : '진행 중'}`;
  const phaseText = isSingleBookScan ? activityText(`notify.activity_book_scan_${phase}`, phaseFallback)
    : activityText(`notify.scan.${phase}.${known ? taskType : 'default'}`, phaseFallback);
  let detail = isRecent
    ? (stage || activityText(recentDetail[0], recentDetail[1]))
    : stage || phaseText;
  if (taskType === 'lazy_scan' && !isRecent) {
    const target = String(kwargs.series_name || '').trim()
      || (Array.isArray(kwargs.book_ids) && kwargs.book_ids.length ? selectedBooks(kwargs.book_ids.length) : '');
    if (target && target !== title && !detail.includes(target)) detail += ` · ${target}`;
  }
  if (task?.status === 'retry_pending') {
    detail = activityText('notify.activity_metadata_waiting', '자동 메타데이터 재시도 대기');
  }
  return { title, detail };
}

function formatScanActivityElapsed(task) {
  let elapsedSeconds = null;
  if (task?.elapsed_seconds !== null && task?.elapsed_seconds !== undefined
      && Number.isFinite(Number(task.elapsed_seconds))) {
    elapsedSeconds = Math.max(0, Math.floor(Number(task.elapsed_seconds)));
  } else {
    const startedAt = task?.started_at || task?.enqueued_at;
    if (!startedAt) return '';
    const started = parseServerDateTime(startedAt);
    if (!started) return '';
    elapsedSeconds = Math.max(0, Math.floor((Date.now() - started.getTime()) / 1000));
  }
  if (elapsedSeconds < 60) return activityText('notify.elapsed.seconds', `${elapsedSeconds}초`, { n: elapsedSeconds });
  const minutes = Math.floor(elapsedSeconds / 60);
  if (minutes < 60) return activityText('notify.elapsed.minutes', `${minutes}분`, { n: minutes });
  return activityText('notify.elapsed.hours', `${Math.floor(minutes / 60)}시간 ${minutes % 60}분`, { h: Math.floor(minutes / 60), m: minutes % 60 });
}

function systemWarningItemHtml(warning) {
  const count = Number(warning?.fail_count || 0);
  const since = warning?.last_ok_at
    ? activityText('notify.system.last_ok', `마지막 성공 ${formatRelativeTime(warning.last_ok_at)}`, { when: formatRelativeTime(warning.last_ok_at) })
    : activityText('notify.system.first_failed', `첫 실패 ${formatRelativeTime(warning?.first_failed_at)}`, { when: formatRelativeTime(warning?.first_failed_at) });
  const failures = activityText('notify.system.fail_count', `연속 ${count}회 실패`, { count });
  const detail = `${since} · ${failures} · ${warning?.message || ''}`;
  const titleText = activityText('notify.activity_warning_title', `${warning?.label ?? ''} 실패 중`, { label: warning?.label ?? '' });
  return `<div class="scan-activity-item is-failed is-system-warning" data-role="system-warning">
    <span class="scan-activity-item-icon"><i class="fa-solid fa-triangle-exclamation" aria-hidden="true"></i></span>
    <div class="scan-activity-item-copy">
      <div class="scan-activity-item-title">${escapeActivityText(titleText)}</div>
      <div class="scan-activity-item-detail" title="${escapeActivityAttribute(detail)}">${escapeActivityText(detail)}</div>
    </div><span class="scan-activity-item-time">${escapeActivityText(activityText('notify.activity_warning', '경고'))}</span></div>`;
}

// Keep queue history intact; root outages have a dedicated problem card with a grace period.
function isRootUnavailableFailure(task) {
  return task?.status === 'failed' && String(task.stage || '').includes('[root_unreachable]');
}

function drawScanActivity(data) {
  latestSystemStatus = data;
  const button = document.getElementById('btn-scan-activity');
  const summary = document.getElementById('scan-activity-summary');
  const list = document.getElementById('scan-activity-list');
  if (!button || !summary || !list) return;

  const running = data?.raw_status?.running || null;
  const pending = Array.isArray(data?.raw_status?.pending) ? data.raw_status.pending : [];
  const recentBookScans = Array.isArray(data?.raw_status?.recent_book_scans)
    ? data.raw_status.recent_book_scans
    : [];
  const recentLibraryScans = Array.isArray(data?.raw_status?.recent_library_scans)
    ? data.raw_status.recent_library_scans.filter(task => !isRootUnavailableFailure(task))
    : [];
  const metadataActivities = Array.isArray(data?.raw_status?.metadata_activities)
    ? data.raw_status.metadata_activities.map(task => task?.failure_code === 'retry_pending'
        ? { ...task, status: 'retry_pending' } : task)
    : [];
  const isActive = Boolean(data?.success && data?.is_active);
  const systemWarnings = Array.isArray(data?.system_warnings) ? data.system_warnings : [];
  const problemCards = Array.isArray(data?.problem_cards) ? data.problem_cards : [];
  const warningCount = systemWarnings.length + problemCards.length;
  const hasWarning = warningCount > 0;
  initNotificationCards(list, { refresh: refreshSystemStatus });
  button.classList.toggle('is-active', isActive);
  button.classList.toggle('has-warning', hasWarning);
  document.querySelectorAll('[data-role="scan-activity-mirror"]').forEach(el => {
    el.classList.toggle('is-active', isActive);
    el.classList.toggle('has-warning', hasWarning);
  });

  const tasks = [];
  if (running) tasks.push({ task: running, pending: false });
  pending.forEach(task => tasks.push({ task, pending: true }));
  recentLibraryScans.forEach(task => tasks.push({ task, pending: false, recent: true }));
  recentBookScans.forEach(task => tasks.push({ task, pending: false, recent: true }));
  metadataActivities.forEach(task => tasks.push({
    task,
    pending: false,
    recent: task?.status !== 'running',
  }));
  if (tasks.length === 0 && isActive && Array.isArray(data?.tasks)) {
    data.tasks.forEach(detail => tasks.push({
      task: { type: 'background', library_name: activityText('notify.system.maintenance', '시스템 유지보수'), stage: detail },
      pending: false,
    }));
  }
  // The queue status intentionally exposes only a short completion window.
  // Panel history is read separately; do not feed old history into list-refresh logic.
  const present = new Set(tasks.map(({task}) => activityIdentity(task)));
  activityDetails.history.forEach(task => {
    if (!present.has(activityIdentity(task))) {
      present.add(activityIdentity(task));
      tasks.push({task, pending:false, recent:true});
    }
  });
  tasks.sort((a,b) => Number(Boolean(a.recent)) - Number(Boolean(b.recent))
    || (a.recent && b.recent ? (parseServerDateTime(b.task.finished_at)?.getTime() || 0) - (parseServerDateTime(a.task.finished_at)?.getTime() || 0) : 0));
  const visible = tasks.filter(({task,recent}) => !recent || !dismissedActivity.has(activityIdentity(task)));
  currentActivityTasks = visible;
  const attention = visible.filter(({task,recent}) => recent && ['failed','cancelled'].includes(task.status));
  const jobs = visible.filter(item => !item.recent);
  const counts = { all: visible.length + warningCount, attention: attention.length + warningCount, jobs: jobs.length };
  const labels = { all: activityText('notify.activity_tab_all', '전체'), attention: activityText('notify.activity_tab_attention', '확인 필요'),
    jobs: activityText('notify.activity_tab_jobs', '작업') };
  document.querySelectorAll('[data-scan-tab]').forEach(el => {
    const tab = el.dataset.scanTab;
    el.textContent = `${labels[tab]} ${counts[tab]}`;
    el.setAttribute('aria-pressed', String(tab === activityTab));
  });
  const clear = document.getElementById('btn-clear-scan-activity');
  if (clear) clear.disabled = !visible.some(({task,recent}) => recent && task.status === 'completed');
  const indicator = document.getElementById('scan-activity-indicator');
  if (indicator) { indicator.textContent = counts.attention || jobs.length || ''; indicator.classList.toggle('has-count', Boolean(counts.attention || jobs.length)); }
  button.classList.toggle('has-warning', counts.attention > 0);
  renderUpcomingActivity();
  const attentionText = activityText('notify.activity_attention_count', `확인 필요 ${counts.attention}건`, { count: counts.attention });
  button.title = counts.all > 0
    ? activityText('notify.activity_button_count', `스캔 활동 ${counts.all}건`, { count: counts.all })
    : activityText('header.scan_activity', '스캔 활동');
  if (counts.attention) button.title += ` · ${attentionText}`;
  document.querySelectorAll('[data-role="scan-activity-mirror"]').forEach(el=>el.classList.toggle('has-warning',counts.attention>0));
  const activeMetadataCount = metadataActivities.filter(task => task?.status === 'running').length;
  const recentMetadataCount = metadataActivities.filter(task => task?.status === 'completed').length;
  const retryMetadataCount = metadataActivities.filter(task => task?.status === 'retry_pending').length;
  const failedMetadataCount = metadataActivities.filter(task => task?.status === 'failed').length;
  const countText = (key, fallback, count) => activityText(key, fallback, { count });
  summary.textContent = running
    ? countText('notify.activity_summary_running', `실행 중 · 대기열 ${pending.length}건`, pending.length)
    : activeMetadataCount ? countText('notify.activity_summary_metadata', `자동 메타데이터 수집 ${activeMetadataCount}건`, activeMetadataCount)
    : pending.length ? countText('notify.activity_summary_queue', `대기열 ${pending.length}건`, pending.length)
      : failedMetadataCount ? countText('notify.activity_summary_metadata_failed', `자동 메타데이터 수집 실패 ${failedMetadataCount}건`, failedMetadataCount)
        : retryMetadataCount ? countText('notify.activity_summary_metadata_retry', `자동 메타데이터 재시도 대기 ${retryMetadataCount}건`, retryMetadataCount)
          : recentMetadataCount ? countText('notify.activity_summary_metadata_done', `자동 메타데이터 수집 완료 ${recentMetadataCount}건`, recentMetadataCount)
        : recentLibraryScans.length ? countText('notify.activity_summary_recent_library', `최근 서재 스캔 ${recentLibraryScans.length}건`, recentLibraryScans.length)
          : recentBookScans.length ? countText('notify.activity_summary_recent_book', `최근 도서 스캔 ${recentBookScans.length}건`, recentBookScans.length)
            : jobs.length ? activityText('notify.activity_summary_running_only', '실행 중')
              : visible.length ? countText('notify.activity_summary_history', `최근 이력 ${visible.length}건`, visible.length)
                : activityText('notify.summary.idle', '대기 중');
  if (counts.attention) summary.textContent += ` · ${attentionText}`;
  const warningsHtml = activityTab === 'jobs' ? '' : systemWarnings.map(systemWarningItemHtml).join('') + problemCards.map(card => notificationItemHtml({
    id: card.group_key, kind: 'problem', tone: card.severity === 'action_required' ? 'error' : 'notice',
    source: card.source, title_key: card.title_key,
    raw_detail: activityText('notify.activity_problem_detail', `${card.db_type} · 서재 ${card.library_id ?? '-'} · ${card.open_count}건`,
      { type: libraryTypeName(card.db_type), id: card.library_id ?? '-', count: card.open_count }),
    updated_at: card.last_seen_at, card, actions: card.actions,
  })).join('');
  let filtered = activityTab === 'jobs' ? jobs : activityTab === 'attention' ? attention : visible;
  const more = activityTab === 'all' && !activityHistoryExpanded && filtered.filter(item => item.recent).length > 3;
  if (more) { let recentCount=0; filtered=filtered.filter(item => !item.recent || ++recentCount<=3); }
  if (filtered.length === 0) {
    list.innerHTML = warningsHtml || `
      <div class="scan-activity-empty">
        <i class="fa-regular fa-circle-check" aria-hidden="true"></i>
        <span>${escapeActivityText(activityTab === 'attention' ? activityText('notify.activity_empty_attention', '확인이 필요한 항목이 없습니다.')
          : activityTab === 'jobs' ? activityText('notify.activity_empty_jobs', '진행·대기 중인 작업이 없습니다.')
            : activityText('notify.activity_empty_all', '표시할 스캔 활동이 없습니다.'))}</span>
      </div>`;
    restoreCardExpansions(list);
    return;
  }

  list.innerHTML = warningsHtml + filtered.map(({ task, pending: isPending, recent: isRecent }) => {
    const info = getScanActivityTaskInfo(task, isPending, isRecent);
    // failure_code: a known state the server names without text (shown to every user, translated here).
    const failureReason = task.failure_code === 'retry_pending'
      ? activityText('notify.activity_metadata_retry_pending', '일부 시리즈를 수집하지 못해 나중에 다시 시도합니다.')
      : task.failure_reason || activityDetails.history.find(item => activityIdentity(item) === activityIdentity(task))?.failure_reason || '';
    const recentStatus = task?.status || 'completed';
    const itemStateClass = isPending || recentStatus === 'retry_pending' ? ' is-pending'
      : isRecent ? ` is-${recentStatus}`
        : '';
    const iconClass = isPending || recentStatus === 'retry_pending'
      ? 'fa-clock'
      : isRecent
        ? (recentStatus === 'completed' ? 'fa-circle-check' : 'fa-circle-exclamation')
        : 'fa-circle-notch fa-spin';
    const started = parseServerDateTime(task.started_at)?.getTime();
    const finished = parseServerDateTime(task.finished_at)?.getTime();
    const duration = Number.isFinite(started) && Number.isFinite(finished) && finished >= started
      ? formatScanActivityElapsed({elapsed_seconds:(finished-started)/1000}) : '';
    const elapsed = isRecent
      ? `${recentStatus === 'failed' ? activityText('notify.activity_state_failed', '실패')
        : recentStatus === 'cancelled' ? activityText('notify.activity_state_cancelled', '중단')
          : recentStatus === 'retry_pending' ? activityText('metadata_history.retry_pending', '재시도 대기')
          : activityText('notify.activity_state_completed', '완료')}${duration ? ` · ${duration}` : ''}`
      : isPending ? '' : formatScanActivityElapsed(task);
    const libId=task.kwargs?.library_id,dbType=task.kwargs?.db_type || 'general';
    // Other accounts get a library's name only when they can open it (api/routes/system_routes.py).
    // A library being deleted or moved stays closed until its step ends.
    const canOpenLibrary = libId != null && !CATEGORY_TASK_TYPES.has(task.type)
      && (window.currentUser?.role === 'admin' || Boolean(task.library_name));
    const actions = canOpenLibrary ? `<div class="scan-activity-item-actions"><button type="button" data-scan-open="${escapeActivityAttribute(libId)}" data-db-type="${escapeActivityAttribute(dbType)}">${escapeActivityText(activityText('notify.activity_open_library', '서재 열기'))}</button>${isRecent && recentStatus !== 'completed' && task.type === 'library_scan' && window.currentUser?.role === 'admin' ? `<button type="button" data-notify-action="rescan_library" data-library-id="${escapeActivityAttribute(libId)}" data-db-type="${escapeActivityAttribute(dbType)}">${escapeActivityText(activityText('notify.activity_rescan', '재스캔'))}</button>` : ''}</div>` : '';
    return `
      <div class="scan-activity-item${itemStateClass}">
        <span class="scan-activity-item-icon">
          <i class="fa-solid ${iconClass}" aria-hidden="true"></i>
        </span>
        <div class="scan-activity-item-copy">
          <div class="scan-activity-item-title" title="${escapeActivityAttribute(info.title)}">${escapeActivityText(info.title)}</div>
          <div class="scan-activity-item-detail" title="${escapeActivityAttribute(info.detail)}">${escapeActivityText(info.detail)}</div>
          ${isRecent && task.finished_at ? `<div class="scan-activity-item-date">${escapeActivityText(formatRelativeTime(task.finished_at, {fallback:''}))}</div>` : ''}
          ${(isRecent || recentStatus === 'retry_pending') && ['failed','cancelled','retry_pending'].includes(recentStatus) && failureReason ? `<div class="scan-activity-failure-reason" style="white-space:pre-wrap;overflow-wrap:anywhere;font-size:.78rem;color:var(--app-text-secondary)">${escapeActivityText(recentStatus === 'retry_pending' ? failureReason : activityText('notify.activity_cause', `원인: ${failureReason}`, { reason: failureReason }))}</div>` : ''}
          ${actions}
        </div>
        <span class="scan-activity-item-side"><span class="scan-activity-item-time">${escapeActivityText(elapsed)}</span>${isRecent ? `<button type="button" class="scan-activity-dismiss" data-scan-dismiss="${escapeActivityAttribute(activityIdentity(task))}" aria-label="${escapeActivityAttribute(activityText('notify.activity_dismiss', '이 활동 숨기기'))}" title="${escapeActivityAttribute(activityText('notify.activity_dismiss_title', '표시만 숨깁니다. 서버 이력은 유지됩니다.'))}">×</button>` : ''}</span>
      </div>`;
  }).join('') + (more ? `<button type="button" class="scan-activity-more" data-scan-history-more>${escapeActivityText(activityText('notify.activity_more_history', '최근 이력 더 보기'))}</button>` : '');
  restoreCardExpansions(list);
}

function positionScanActivityPopover() {
  const button = document.getElementById('btn-scan-activity');
  const popover = document.getElementById('scan-activity-popover');
  if (!button || !popover || popover.hidden) return;
  const rect = button.getBoundingClientRect();
  const top = Math.min(Math.max(8, rect.bottom + 8), Math.max(8, innerHeight - 160));
  const width = Math.min(410, innerWidth - 16);
  Object.assign(popover.style, {
    position: 'fixed', width: `${width}px`,
    top: `${top}px`, bottom: 'auto', right: 'auto',
    left: `${Math.max(8, Math.min(rect.right - width, innerWidth - width - 8))}px`,
    maxHeight: `${Math.max(0, Math.min(620, innerHeight - top - 8))}px`, overflowY: 'hidden',
  });
}

// restoreFocus: 팝오버 안에 키보드 초점이 있을 때 닫히면(Esc, 닫기 단추) 연 단추로 돌려준다.
// 초점이 밖에 있으면(바깥 클릭 등) 옮기지 않는다.
function setScanActivityPopoverOpen(open, { restoreFocus = false } = {}) {
  const button = document.getElementById('btn-scan-activity');
  const popover = document.getElementById('scan-activity-popover');
  if (!button || !popover) return;
  const focusInside = !open && !popover.hidden && popover.contains(document.activeElement);
  popover.hidden = !open;
  button.setAttribute('aria-expanded', open ? 'true' : 'false');
  if (restoreFocus && focusInside) button.focus();
  if (open && latestSystemStatus) renderScanActivity(latestSystemStatus);
  if (open) {
    positionScanActivityPopover();
    refreshSystemStatus();
    loadActivityDetails();
  }
}

const TABBABLE = 'a[href], button, input:not([type="hidden"]), select, textarea, [tabindex]';
function tabbableIn(root) {
  return [...root.querySelectorAll(TABBABLE)].filter(el => el.tabIndex >= 0 && !el.disabled
    && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
}

// 다시 그린 뒤 '같은 단추'를 찾는 표식: 태그와 data-*·class 속성(문구·시각 같은 바뀌는 글자는 넣지 않는다).
function focusSignature(el) {
  return el.tagName + [...el.attributes].filter(a => a.name.startsWith('data-') || a.name === 'class')
    .map(a => `${a.name}=${a.value}`).sort().join('|');
}

// 목록은 상태 감시(작업이 진행 중이면 2초마다)와 탭·더 보기·숨기기 때마다 innerHTML로 통째로 다시 그린다.
// 그 안의 단추에 키보드 초점이 있었으면 다시 그린 뒤 같은 단추로, 없어졌으면 같은 순서 자리로, 그것도 없으면 선택된 탭으로 돌려준다.
// 그냥 두면 초점이 문서(body)로 빠진다. 초점이 팝오버 밖이면 아무것도 하지 않는다.
function keepScanActivityFocus(popover, render) {
  const active = document.activeElement;
  if (!popover || !active || active === popover || !popover.contains(active)) {
    render();
    return;
  }
  const before = tabbableIn(popover);
  const signature = focusSignature(active);
  const nth = before.filter(el => focusSignature(el) === signature).indexOf(active);
  const index = before.indexOf(active);
  render();
  if (popover.hidden) return;
  const after = tabbableIn(popover);
  if (after.includes(active)) return;
  const same = after.filter(el => focusSignature(el) === signature);
  const target = (nth >= 0 && same[Math.min(nth, same.length - 1)])
    || (index >= 0 && after[Math.min(index, after.length - 1)])
    || popover.querySelector('[data-scan-tab][aria-pressed="true"]');
  target?.focus();
}

function renderScanActivity(data) {
  keepScanActivityFocus(document.getElementById('scan-activity-popover'), () => drawScanActivity(data));
}

// 팝오버는 머리말 고정 배치 때문에 body 끝으로 옮겨져 있어서, 그대로 두면 키보드로는 페이지 맨 끝에서야 닿는다.
// 열려 있는 동안 Tab 순서를 단추 바로 뒤로 이어 준다: 단추 → 팝오버 첫 항목 … 마지막 항목 → 단추 다음 항목(팝오버는 닫는다).
function bridgeScanActivityTabOrder(button, popover) {
  button.addEventListener('keydown', event => {
    if (event.key !== 'Tab' || event.shiftKey || popover.hidden) return;
    const first = tabbableIn(popover)[0];
    if (!first) return;
    event.preventDefault();
    first.focus();
  });
  popover.addEventListener('keydown', event => {
    if (event.key !== 'Tab' || popover.hidden) return;
    const items = tabbableIn(popover);
    if (!items.length) return;
    if (event.shiftKey && document.activeElement === items[0]) {
      event.preventDefault();
      button.focus();
      return;
    }
    if (event.shiftKey || document.activeElement !== items[items.length - 1]) return;
    const page = tabbableIn(document.body).filter(el => !popover.contains(el));
    const at = page.indexOf(button);
    const next = at >= 0 ? page[at + 1] : null;
    if (!next) return;
    event.preventDefault();
    setScanActivityPopoverOpen(false);
    next.focus();
  });
}

// 패널의 고정 글자 중 data-i18n으로 바꿀 수 없는 것(닫기 이름, 필터 이름, 횟수가 붙는 탭)과 목록을 화면 언어로 다시 쓴다.
function relabelScanActivity() {
  const close = document.getElementById('btn-close-scan-activity');
  if (close) {
    const label = activityText('common.close', '닫기');
    close.setAttribute('aria-label', label);
    close.title = label;
  }
  document.querySelector('#scan-activity-popover .scan-activity-tabs')
    ?.setAttribute('aria-label', activityText('notify.activity_filter', '스캔 활동 필터'));
  if (latestSystemStatus) {
    renderScanActivity(latestSystemStatus);
    return;
  }
  const labels = { all: ['notify.activity_tab_all', '전체'], attention: ['notify.activity_tab_attention', '확인 필요'], jobs: ['notify.activity_tab_jobs', '작업'] };
  document.querySelectorAll('[data-scan-tab]').forEach((el) => {
    const label = labels[el.dataset.scanTab];
    if (label) el.textContent = activityText(label[0], label[1]);
  });
  const summary = document.getElementById('scan-activity-summary');
  if (summary) summary.textContent = activityText('notify.summary.idle', '대기 중');
}

function initScanActivityPopover() {
  const button = document.getElementById('btn-scan-activity');
  const closeButton = document.getElementById('btn-close-scan-activity');
  const popover = document.getElementById('scan-activity-popover');
  if (!button || !closeButton || !popover || button.dataset.bound === '1') return;
  button.dataset.bound = '1';
  try {
    const ids=JSON.parse(localStorage.getItem(activityStorageKey()) || '[]');
    if(Array.isArray(ids))dismissedActivity=new Set(ids.filter(id=>typeof id==='string').slice(-400));
  } catch { /* Ignore unavailable or corrupt browser storage. */ }
  // Sticky headers can establish a containing block for fixed descendants.
  document.body.appendChild(popover);
  window.addEventListener('resize', positionScanActivityPopover);
  button.addEventListener('click', event => {
    event.stopPropagation();
    setScanActivityPopoverOpen(popover.hidden);
  });
  closeButton.addEventListener('click', () => setScanActivityPopoverOpen(false, { restoreFocus: true }));
  bridgeScanActivityTabOrder(button, popover);
  const footer=document.querySelector('.scan-activity-footer');
  if(footer)footer.hidden=window.currentUser?.role !== 'admin';
  popover.addEventListener('click', async event => {
    const tab=event.target.closest('[data-scan-tab]');
    if(tab){activityTab=tab.dataset.scanTab;if(latestSystemStatus)renderScanActivity(latestSystemStatus);}
    const dismiss=event.target.closest('[data-scan-dismiss]');
    if(dismiss)hideActivityItems([dismiss.dataset.scanDismiss]);
    if(event.target.closest('#btn-clear-scan-activity'))hideActivityItems(currentActivityTasks.filter(({task,recent})=>recent&&task.status==='completed').map(({task})=>activityIdentity(task)));
    if(event.target.closest('[data-scan-history-more]')){activityHistoryExpanded=true;if(latestSystemStatus)renderScanActivity(latestSystemStatus);}
    if(event.target.closest('[data-scan-upcoming-more]')){activityUpcomingExpanded=!activityUpcomingExpanded;renderUpcomingActivity();}
    const open=event.target.closest('[data-scan-open]');
    if(open){
      setScanActivityPopoverOpen(false);
      if(open.dataset.dbType!==state.currentLibraryType)await window.switchLibraryType?.(open.dataset.dbType);
      // A refused or failed switch leaves the other type showing, where the same id is another library.
      if(open.dataset.dbType!==state.currentLibraryType)return;
      window.selectCategory?.(String(open.dataset.scanOpen));
    }
    if(event.target.closest('#btn-scan-activity-settings')){
      setScanActivityPopoverOpen(false);
      window.selectCategory?.('settings', false, {settingsTab: 'schedule'});
    }
  });
  popover.addEventListener('click', event => event.stopPropagation());
  relabelScanActivity();
  document.addEventListener('i18nReady', relabelScanActivity);
  window.addEventListener('kiwiki_language_changed', relabelScanActivity);
  document.addEventListener('click', event => {
    if (popover.hidden) return;
    const path = event.composedPath();
    if (!path.includes(button) && !path.includes(popover)) {
      setScanActivityPopoverOpen(false);
    }
  }, { capture: true });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') setScanActivityPopoverOpen(false, { restoreFocus: true });
  });
}

function applyCategoryScanSpinnersState() {
  const headerSpinner = document.getElementById('header-category-scan-spinner');
  if (headerSpinner) {
    headerSpinner.style.display = lastIsHeaderScanning ? 'inline-block' : 'none';
  }

  document.querySelectorAll('li[data-role="sidebar-category-dynamic"]').forEach(li => {
    const libId = li.getAttribute('data-category-id') || li.getAttribute('data-id');
    const sp = li.querySelector('.category-scan-spinner');
    if (sp) {
      // 사이드바에는 항상 현재 세션 타입(state.currentLibraryType)의 카테고리만 렌더링되므로,
      // 그 타입 기준으로 복합키를 만들어야 다른 타입의 동일 id 스캔과 섞이지 않는다.
      const isScanning = libId && lastActiveLibIds.has(`${state.currentLibraryType}:${libId}`);
      sp.style.display = isScanning ? 'inline-block' : 'none';
    }
  });
}

function announceScanActivity(active) {
  // refresh_coalescer.js가 스캔 중에는 목록 갱신 간격을 늘리고, 끝나면 마지막 갱신을 곧 실행한다.
  window.dispatchEvent(new CustomEvent('kiwiki:scan-activity', { detail: { active } }));
}

// Any idle reply checks the library list of the collection on screen, also when the step ended before a poll saw it.
// The counts reply carries the list, and the sidebar is drawn again only if its libraries differ (category/index.js).
function checkLibraryLists() {
  if (!listCheckCollections.size) return;
  const type = String(state.currentLibraryType || 'general');
  const affected = listCheckCollections.has(type);
  listCheckCollections = new Set();
  if (!affected || typeof window.refreshLibraryCounts !== 'function') return;
  // A list that cannot be checked (busy or failed) is read again.
  const reload = () => {
    window.dispatchEvent(new CustomEvent('kiwiki:libraries-changed', { detail: { type } }));
    window.loadLibraries?.();
  };
  Promise.resolve(window.refreshLibraryCounts(type))
    .then(result => { if (result === 'degraded') reload(); }, reload);
}

function updateCategoryScanSpinners(data, scanRefresh = {}) {
  const now = Date.now();
  const currentActiveLibIds = new Set();
  let isGlobalOrCurrentLibScanning = false;

  if (data && data.success && data.is_active) {
    clearPendingDetailRefreshTimer();
    if (!wasScanningPrevious) announceScanActivity(true);
    wasScanningPrevious = true;

    const checkTask = (t) => {
      if (!t) return;
      const taskType = t.type || t.task_type;
      const kwargs = t.kwargs || {};
      const libId = kwargs.library_id;
      activeScanScopes.add(`${kwargs.db_type || '*'}:${libId ?? '*'}`);
      if (taskType === 'library_transfer') {
        const source = String(kwargs.db_type || 'general');
        const receiver = kwargs.to_type || MOVE_RECEIVER[source];
        // The moved library appears in the receiving collection when the step ends, or back in the source.
        listCheckCollections.add(source);
        if (receiver) {
          activeScanScopes.add(`${receiver}:*`);
          listCheckCollections.add(String(receiver));
        }
      } else if (taskType === 'library_delete') {
        // The library left the lists when the delete was queued; a sidebar drawn before that still shows it.
        listCheckCollections.add(String(kwargs.db_type || 'general'));
      }
      // library_id는 물리 DB(db_type)마다 별도 시퀀스라, 타입 없이 숫자만 비교하면
      // 서로 다른 세션의 라이브러리가 우연히 같은 id를 가질 때 스캔 스피너가 엉뚱한
      // 카테고리 옆에도 뜨는 버그가 생긴다 - 반드시 "dbType:libId" 복합키로 구분한다.
      const taskDbType = kwargs.db_type || 'general';

      if (taskType === 'lazy_scan') {
        if (t === data.raw_status?.running) {
          const identity = String(t.id ?? t.key ?? JSON.stringify(kwargs));
          activeLazyScanTargets.set(identity, t);
        }
        isGlobalOrCurrentLibScanning = true;
      } else if (libId !== undefined && libId !== null) {
        currentActiveLibIds.add(`${taskDbType}:${libId}`);
        if (taskDbType === state.currentLibraryType && String(state.currentLibraryId) === String(libId)) {
          isGlobalOrCurrentLibScanning = true;
        }
      } else {
        isGlobalOrCurrentLibScanning = true;
      }
    };

    if (data.raw_status) {
      if (data.raw_status.running) checkTask(data.raw_status.running);
      if (Array.isArray(data.raw_status.pending)) {
        data.raw_status.pending.forEach(checkTask);
      }
    }
    // 작업 내용을 알 수 없는 스캔은 모든 화면과 관계있는 것으로 본다.
    if (!data.raw_status?.running && !(data.raw_status?.pending || []).length) activeScanScopes.add('*:*');

    if (currentActiveLibIds.size === 0 && data.tasks && data.tasks.length > 0) {
      isGlobalOrCurrentLibScanning = true;
    }

    currentActiveLibIds.forEach(libId => {
      scanLatchTimerMap.set(libId, now);
    });
  } else {
    if (wasScanningPrevious) {
      wasScanningPrevious = false;
      // Lazy 작업의 실제 대상이 열린 시리즈와 일치할 때만 갱신한다.
      const detailView = document.getElementById('book-detail-view');
      const shouldRefreshDetail = Boolean(
        !scanRefresh.detailRefreshed
        && detailView
        && detailView.style.display !== 'none'
        && state.detailSeriesName
        && state.detailBookIds?.length
        && [...activeLazyScanTargets.values()].some(lazyScanAffectsOpenDetail)
      );
      activeLazyScanTargets.clear();
      scanLatchTimerMap.clear();
      const affectsView = scanScopesAffectView(activeScanScopes, state.currentLibraryType, state.currentLibraryId);
      activeScanScopes = new Set();
      // 먼저 스캔이 끝났다고 알려야 아래 마지막 목록 갱신이 스캔 중 간격을 기다리지 않는다.
      announceScanActivity(false);
      console.log('[ScanSpinner] 🏁 백그라운드 스캔 완수. 리스트 자동 갱신');
      if (!scanRefresh.dashboardInvalidated && typeof window.invalidateDashboardData === 'function') {
        window.invalidateDashboardData();
      }
      if (!affectsView) {
        // 다른 종류·다른 서재의 스캔이었다 - 지금 화면은 다시 불러오지 않는다.
      } else if (state.currentLibraryId === 'home' && !scanRefresh.handledBatchScans) {
        if (typeof window.loadDashboardData === 'function') window.loadDashboardData({ force: true });
      } else if (state.currentLibraryId === 'history') {
        if (typeof window.loadReadingHistory === 'function') window.loadReadingHistory();
      } else if (state.currentLibraryId !== 'settings') {
        if (scanRefresh.listInvalidated) {
          // 같은 폴링에서 완료된 도서 스캔이 이미 이 목록을 무효화했다 - 이중 갱신하지 않는다.
        } else if (typeof window.invalidateBookListAfterScan === 'function') {
          window.invalidateBookListAfterScan();
        } else if (typeof window.loadBooksList === 'function') {
          window.loadBooksList(false);
        }
      }
      if (shouldRefreshDetail && typeof window.openBookDetail === 'function') {
        clearPendingDetailRefreshTimer();
        pendingDetailRefreshKey = '';
        window.openBookDetail(
          null,
          state.detailSeriesName,
          state.detailLibraryId,
          state.detailRepresentativeBookId,
          state.detailDisplayTitle
        );
      }
      if (!shouldRefreshDetail && pendingDetailRefreshKey) {
        if (pendingDetailRefreshKey === currentDetailRefreshKey()) {
          queuePendingDetailRefresh(false);
        } else {
          clearPendingDetailRefreshTimer();
          pendingDetailRefreshKey = '';
        }
      }
    }
    checkLibraryLists();
  }

  // 3초 유예(Latch) 타임 이내 항목 유지하여 태스크 전환 순간 미세 깜빡임 완벽 방지
  const effectiveActiveLibIds = new Set();
  scanLatchTimerMap.forEach((ts, libId) => {
    if (now - ts < 3000) {
      effectiveActiveLibIds.add(libId);
    } else {
      scanLatchTimerMap.delete(libId);
    }
  });

  lastActiveLibIds = effectiveActiveLibIds;
  lastIsHeaderScanning = isGlobalOrCurrentLibScanning || effectiveActiveLibIds.has(`${state.currentLibraryType}:${state.currentLibraryId}`);

  applyCategoryScanSpinnersState();
}

// 2초 폴링 사이에 끝나 is_active 전환을 못 본 빠른 도서 스캔(단일/시리즈 즉시 스캔)도
// 서버가 내려주는 recent_book_scans로 감지해서 현재 목록과 열려 있는 상세를 갱신한다.
function refreshDetailAfterBookScan(data) {
  const none = { listInvalidated: false, detailRefreshed: false };
  const recentScans = (Array.isArray(data?.raw_status?.recent_book_scans)
    ? data.raw_status.recent_book_scans
    : []).filter(task => task?.type === 'batch_book_scan');
  const currentIds = new Set(recentScans.map(task => String(task.id ?? task.key ?? '')));

  const isInitialStatus = seenRecentBatchScanIds === null;
  const newlyFinished = recentScans.filter(task =>
    ['completed', 'failed', 'cancelled'].includes(task?.status)
    && (isInitialStatus
      ? isRecentlyFinishedScan(task)
      : !seenRecentBatchScanIds.has(String(task.id ?? task.key ?? '')))
  );
  seenRecentBatchScanIds = currentIds;
  if (!newlyFinished.length) return none;

  const currentType = String(state.currentLibraryType || 'general');
  const currentLibraryId = String(state.currentLibraryId || '');
  const affectsList = newlyFinished.some(task => {
    const kwargs = task.kwargs || {};
    const taskLibraryId = kwargs.library_id;
    return String(kwargs.db_type || 'general') === currentType
      && (
        taskLibraryId == null
        || currentLibraryId === 'all'
        || currentLibraryId === 'favorite'
        || String(taskLibraryId) === currentLibraryId
      );
  });
  let listInvalidated = false;
  if (affectsList && typeof window.invalidateBookListAfterScan === 'function') {
    window.invalidateBookListAfterScan();
    listInvalidated = true;
  }

  const detailView = document.getElementById('book-detail-view');
  if (typeof window.openBookDetail !== 'function'
      || !detailView || detailView.style.display === 'none'
      || !state.detailBookIds?.length) {
    return { listInvalidated, detailRefreshed: false };
  }

  const detailBookIds = new Set(state.detailBookIds.map(id => String(id)));
  const affectsDetail = newlyFinished.some(task => {
    const kwargs = task.kwargs || {};
    if (String(kwargs.db_type || 'general') !== currentType) return false;
    const scannedIds = Array.isArray(kwargs.book_ids) ? kwargs.book_ids : [];
    return scannedIds.some(id => detailBookIds.has(String(id)));
  });
  if (!affectsDetail) return { listInvalidated, detailRefreshed: false };

  queuePendingDetailRefresh(data?.is_active === true);
  return { listInvalidated, detailRefreshed: false };
}

// 카테고리 스캔은 파일 수가 적으면 2초 상태 폴링 사이에 끝날 수 있다.
// 최근 완료 이력을 이용해 running -> idle 전환을 놓쳐도 현재 목록/상세/홈을 갱신한다.
function refreshAfterLibraryScan(data) {
  const none = {
    listInvalidated: false,
    detailRefreshed: false,
    dashboardInvalidated: false,
  };
  const recentScans = (Array.isArray(data?.raw_status?.recent_library_scans)
    ? data.raw_status.recent_library_scans
    : []).filter(task => ['library_scan', 'cover_scan'].includes(task?.type));
  const currentIds = new Set(recentScans.map(task => String(task.id ?? task.key ?? '')));
  const isInitialStatus = seenRecentLibraryScanIds === null;
  const newlyFinished = recentScans.filter(task =>
    ['completed', 'failed', 'cancelled'].includes(task?.status)
    && (isInitialStatus
      ? isRecentlyFinishedScan(task)
      : !seenRecentLibraryScanIds.has(String(task.id ?? task.key ?? '')))
  );
  seenRecentLibraryScanIds = currentIds;
  if (!newlyFinished.length) return none;

  const currentType = String(state.currentLibraryType || 'general');
  const currentLibraryId = String(state.currentLibraryId || '');
  const affectsCurrentView = newlyFinished.some(task => {
    const kwargs = task.kwargs || {};
    const taskLibraryId = kwargs.library_id;
    return String(kwargs.db_type || 'general') === currentType
      && (currentLibraryId === 'home'
        || currentLibraryId === 'history'
        || taskLibraryId == null
        || currentLibraryId === 'all'
        || currentLibraryId === 'favorite'
        || String(taskLibraryId) === currentLibraryId);
  });
  if (!affectsCurrentView) return none;

  if (currentLibraryId === 'home') {
    window.invalidateDashboardData?.();
    window.loadDashboardData?.({ force: true });
    return { ...none, dashboardInvalidated: true };
  }
  if (currentLibraryId === 'history') {
    window.loadReadingHistory?.();
    return { ...none, listInvalidated: true };
  }
  if (!['settings', 'plugins'].includes(currentLibraryId)
      && !currentLibraryId.startsWith('plugin_')) {
    window.invalidateBookListAfterScan?.();
  }

  const detailView = document.getElementById('book-detail-view');
  const detailLibraryId = String(state.detailLibraryId ?? '');
  const affectsDetail = Boolean(
    detailView
    && detailView.style.display !== 'none'
    && state.detailSeriesName
    && state.detailBookIds?.length
    && newlyFinished.some(task => {
      const kwargs = task.kwargs || {};
      return String(kwargs.db_type || 'general') === currentType
        && kwargs.library_id != null
        && String(kwargs.library_id) === detailLibraryId;
    })
  );
  if (affectsDetail && typeof window.openBookDetail === 'function') {
    queuePendingDetailRefresh(data?.is_active === true);
    return { listInvalidated: true, detailRefreshed: false, dashboardInvalidated: false };
  }
  return { ...none, listInvalidated: true };
}

window.addEventListener('library:categories-rendered', () => {
  applyCategoryScanSpinnersState();
});

export function startSystemStatusPolling(type = state.currentLibraryType || 'general', { probe = false } = {}) {
  if (!probe) pollingProbe = false;
  pollingScanType = String(type || state.currentLibraryType || 'general');
  pollingStartedAt = Date.now();
  observedActiveScan = false;
  consecutiveIdlePolls = 0;
  if (statusIntervalId) return refreshStatusPoll?.();
  pollingProbe = probe;
  const generation = ++statusPollGeneration;
  let inFlight = null;
  let queuedRefresh = null;

  const poll = () => {
    if (generation !== statusPollGeneration) return Promise.resolve();
    if (inFlight) return inFlight;
    inFlight = (async () => {
    try {
      const res = await fetch(`/api/system/status?type=${encodeURIComponent(pollingScanType || 'general')}`, { cache: 'no-store' });
      const body = await res.text();
      if (generation !== statusPollGeneration) return;
      let data;
      try {
        data = JSON.parse(body);
      } catch {
        // Reverse proxies can return an HTML 502/504 page while the app is
        // busy. Keep the last valid scan state and avoid a console error on
        // every two-second poll.
        const signature = `${res.status}:${body.slice(0, 80)}`;
        const now = Date.now();
        if (signature !== lastStatusErrorSignature || now - lastStatusErrorAt > 10000) {
          console.warn('[ScanSpinner] 상태 조회 응답이 JSON이 아닙니다.', res.status);
          lastStatusErrorSignature = signature;
          lastStatusErrorAt = now;
        }
        return;
      }
      if (!res.ok || !data?.success) return;
      lastStatusErrorSignature = '';
      const scanRefresh = refreshDetailAfterBookScan(data);
      const libraryRefresh = refreshAfterLibraryScan(data);
      updateCategoryScanSpinners(data, {
        ...scanRefresh,
        listInvalidated: scanRefresh.listInvalidated || libraryRefresh.listInvalidated,
        detailRefreshed: scanRefresh.detailRefreshed || libraryRefresh.detailRefreshed,
        dashboardInvalidated: scanRefresh.dashboardInvalidated || libraryRefresh.dashboardInvalidated,
      });
      renderScanActivity(data);

      // Initial load/open is a one-shot check when idle; queued requests retain
      // their visibility grace period. Active work always continues polling.
      if (pollingProbe && !data.is_active) {
        stopSystemStatusPolling();
        return;
      }

      const pollingState = evaluateScanPollingState({
        isActive: Boolean(data.is_active),
        observedActive: observedActiveScan,
        consecutiveIdlePolls,
        pollingStartedAt,
        now: Date.now(),
        graceMs: QUEUE_VISIBILITY_GRACE_MS,
      });
      observedActiveScan = pollingState.observedActive;
      consecutiveIdlePolls = pollingState.consecutiveIdlePolls;
      if (pollingState.shouldStop) stopSystemStatusPolling();
    } catch (err) {
      const now = Date.now();
      if (now - lastStatusErrorAt > 10000) {
        console.warn('[ScanSpinner] 상태 조회 실패:', err);
        lastStatusErrorAt = now;
      }
    }
    })().finally(() => { inFlight = null; });
    return inFlight;
  };

  refreshStatusPoll = () => {
    if (queuedRefresh) return queuedRefresh;
    if (!inFlight) return poll();
    // Timer ticks join the pending request; explicit refreshes share one
    // follow-up so a newly queued scan cannot be missed by an older response.
    queuedRefresh = inFlight.then(() => poll()).finally(() => { queuedRefresh = null; });
    return queuedRefresh;
  };
  // Reload/open checks resume existing work without enqueueing a scan.
  statusIntervalId = setInterval(poll, STATUS_POLL_INTERVAL_MS);
  return poll();
}

window.addEventListener('kiwiki:scan-queued', event => {
  // A move queued here names both collections, so it is checked even if it ends before the first poll.
  (event?.detail?.libraryLists || []).forEach(type => listCheckCollections.add(String(type)));
  startSystemStatusPolling(event?.detail?.type || state.currentLibraryType || 'general');
});
window.addEventListener('kiwiki:system-health-changed', refreshSystemStatus);

// Recover server-owned work after reload; idle pages do not keep polling.
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => {
    initScanActivityPopover();
    refreshSystemStatus();
  });
} else {
  initScanActivityPopover();
  refreshSystemStatus();
}
