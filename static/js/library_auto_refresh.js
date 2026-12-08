import { state } from './state.js';
import { createRevisionTracker } from './library_revision_tracker.js';

const tracker = createRevisionTracker();
let busy = false;
// A change announced while a check runs is handled right after it, not after the retry backoff.
let recheck = false;
let lastInputAt = 0;
let deferred = null;
let events = null;
let reconnect = null;
const refreshedViews = new Map();
let retryDelay = 3000;
document.addEventListener('input', () => { lastInputAt = Date.now(); }, true);

export async function checkLibraryChanges() {
  if (document.hidden) return;
  if (busy) { recheck = true; return; }
  busy = true;
  try {
    const type = state.currentLibraryType || 'general';
    if (!tracker.has(type)) return;
    let revision = tracker.revision(type);
    const viewer = document.getElementById('media-viewer-modal');
    if (viewer && getComputedStyle(viewer).display !== 'none') return;
    // Do not interrupt typing, text selection, or an open modal dialog.
    if (Date.now() - lastInputAt < 2000 || document.querySelector('dialog[open]')) return;
    const category = String(state.currentLibraryId || '');
    if (['settings', 'plugins'].includes(category) || category.startsWith('plugin_')) return;
    if (typeof window.invalidateBookListAfterScan !== 'function') return;
    const viewKeyFor = rev => JSON.stringify([rev, String(state.currentLibraryId || ''), state.detailSeriesName || '', state.detailLibraryId ?? null]);
    if (refreshedViews.get(type) !== viewKeyFor(revision)) {
      // The list refresh is coalesced and may wait for the scan interval; it covers every revision
      // seen before it actually starts, so those need no second refresh.
      const listRefresh = window.invalidateBookListAfterScan({ onStart: () => { revision = tracker.revision(type); } });
      window.invalidateDashboardData?.();
      if (category === 'home') {
        await window.loadDashboardData?.({ force: true });
      } else if (category === 'history') {
        await window.loadReadingHistory?.();
      } else {
        const detail = document.getElementById('book-detail-view');
        if (detail && getComputedStyle(detail).display !== 'none' && state.detailSeriesName) {
          await window.openBookDetail?.(null, state.detailSeriesName, state.detailLibraryId,
            state.detailRepresentativeBookId, state.detailDisplayTitle);
        } else if (await listRefresh === false) {
          return; // A busy/failed list must not consume the revision notification.
        }
      }
      refreshedViews.set(type, viewKeyFor(revision));
    }
    if (typeof window.refreshLibraryCounts !== 'function'
        || await window.refreshLibraryCounts(type) === false) return;
    tracker.acknowledge(type, revision);
    refreshedViews.delete(type);
    retryDelay = 3000;
  } catch (error) {
    // Keep pending changes and retry; never reload the page or steal input focus.
    console.debug('[LibraryRefresh] 변경 확인 재시도 대기', error);
  } finally {
    busy = false;
    clearTimeout(deferred);
    const announcedMeanwhile = recheck;
    recheck = false;
    // Retry only a known pending change, locally; never poll the revision API.
    if (!document.hidden && tracker.has(state.currentLibraryType || 'general')) {
      if (announcedMeanwhile) {
        // The list refresh itself is coalesced and throttled while a scan runs (refresh_coalescer.js).
        deferred = setTimeout(checkLibraryChanges, 0);
      } else {
        deferred = setTimeout(checkLibraryChanges, retryDelay);
        retryDelay = Math.min(retryDelay * 2, 30000);
      }
    }
  }
}

function connectLibraryEvents() {
  if (document.hidden || events) return;
  events = new EventSource('/api/system/library-events');
  events.addEventListener('snapshot', event => {
    tracker.observe(JSON.parse(event.data));
    checkLibraryChanges();
    window.dispatchEvent(new Event('kiwiki:system-health-changed'));
  });
  events.addEventListener('system-health', () => {
    window.dispatchEvent(new Event('kiwiki:system-health-changed'));
  });
  events.addEventListener('changed', event => {
    const change = JSON.parse(event.data);
    tracker.observe({ [change.type]: change.revision });
    // Lists other modules keep for a while (advanced search choices) follow the same change.
    window.dispatchEvent(new CustomEvent('kiwiki:books-changed', { detail: { type: change.type } }));
    checkLibraryChanges();
  });
  events.onerror = () => {
    events?.close(); events = null;
    clearTimeout(reconnect);
    reconnect = setTimeout(connectLibraryEvents, 30000);
  };
}
document.addEventListener('visibilitychange', () => {
  clearTimeout(reconnect);
  if (document.hidden) { events?.close(); events = null; clearTimeout(deferred); }
  else { connectLibraryEvents(); checkLibraryChanges(); }
});
window.addEventListener('focus', checkLibraryChanges);
window.addEventListener('library:categories-rendered', checkLibraryChanges);
connectLibraryEvents();
