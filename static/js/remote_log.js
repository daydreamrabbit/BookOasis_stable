// A support session is enabled explicitly for this document and ends when the page is left.
let enabled = false;

const events = new Set([
  'audio-pause', 'audio-stalled', 'audio-suspend', 'audio-waiting', 'audio-error', 'audio-playing',
  'visibility-hidden', 'visibility-visible', 'lockscreen-heartbeat', 'playback-engine-init',
  'audiocontext-resume-attempt', 'mediasession-metadata-set', 'mediasession-action',
  'video-error', 'video-loadstart', 'video-loadedmetadata', 'video-canplay', 'video-stalled', 'video-suspend'
]);
const actions = new Set(['play', 'pause', 'seekbackward', 'seekforward', 'previoustrack', 'nexttrack', 'seekto']);

// TXT/EPUB layout diagnostics use the separate admin-controlled client_diag.log.
// Keep this channel distinct from the opt-in audio/video media diagnostics below.
const DIAG_STATE_URL = '/api/client-log/state';
const DIAG_LOG_URL = '/api/client-log';
const DIAG_START_BUFFER_MAX = 20;
const DIAG_BATCH_MAX_LINES = 20;
const DIAG_BATCH_MAX_BYTES = 32 * 1024;
const DIAG_FLUSH_DELAY_MS = 2000;
const DIAG_LINES_PER_SEC = 2;
const DIAG_BURST_LINES = 6;
const DIAG_STATE_TIMEOUT_MS = 5000;
let diagState = 'unknown';
let diagUntilMs = 0;
let diagStatePromise = null;
let diagSeq = 0;
let diagStartBuffer = [];
let diagQueue = [];
let diagFlushTimer = null;
let diagRateTokens = DIAG_BURST_LINES;
let diagRateRefillAt = 0;
let diagDroppedCount = 0;
let diagLifecycleBound = false;

const diagNowMs = () => Date.now();
const diagPerfNow = () => (typeof performance !== 'undefined' && performance.now ? Math.round(performance.now()) : 0);

export function isDiagOn() {
  return diagState === 'on' && diagNowMs() < diagUntilMs;
}

// The state starts unknown so the first layout snapshot can wait for the admin toggle response.
export function isDiagKnownOff() {
  return diagState === 'off' || (diagState === 'on' && diagNowMs() >= diagUntilMs);
}

function setDiagOff() {
  diagState = 'off';
  diagUntilMs = 0;
  diagStartBuffer = [];
  diagQueue = [];
  if (diagFlushTimer) { clearTimeout(diagFlushTimer); diagFlushTimer = null; }
}

export function refreshDiagState() {
  if (diagStatePromise) return diagStatePromise;
  diagStatePromise = (async () => {
    let timer = null;
    try {
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      if (controller) timer = setTimeout(() => controller.abort(), DIAG_STATE_TIMEOUT_MS);
      const response = await fetch(DIAG_STATE_URL, {
        credentials: 'same-origin', cache: 'no-store',
        signal: controller ? controller.signal : undefined,
      });
      if (!response.ok) throw new Error(`state ${response.status}`);
      const body = await response.json();
      const remaining = Number(body && body.remaining_sec) || 0;
      if (body && body.enabled && remaining > 0) {
        diagState = 'on';
        diagUntilMs = diagNowMs() + remaining * 1000;
        bindDiagLifecycle();
        if (diagStartBuffer.length) {
          diagQueue.push(...diagStartBuffer);
          diagStartBuffer = [];
          scheduleDiagFlush();
        }
      } else {
        setDiagOff();
      }
    } catch (error) {
      setDiagOff();
    } finally {
      if (timer) clearTimeout(timer);
      diagStatePromise = null;
    }
    return isDiagOn();
  })();
  return diagStatePromise;
}

export function isMediaDiagnosticsEnabled() {
  return enabled;
}

function setEnabled(value) {
  if (enabled === value) return;
  enabled = value;
  window.dispatchEvent(new Event('bookoasis:media-diagnostics-change'));
}

// In this tab's developer console, call BookOasisMediaDiagnostics.enable() or .disable().
window.BookOasisMediaDiagnostics = Object.freeze({
  enable: () => setEnabled(true),
  disable: () => setEnabled(false),
  isEnabled: isMediaDiagnosticsEnabled
});
window.addEventListener('pagehide', () => setEnabled(false));

export function remoteLog(tag, data = {}) {
  if (tag === 'txt-layout') {
    remoteTxtLayoutLog(tag, data);
    return;
  }
  if (!enabled || !events.has(tag) || !data || typeof data !== 'object') return;
  const fields = {};
  for (const key of ['paused', 'ended', 'isMobile', 'advancing']) {
    if (typeof data[key] === 'boolean') fields[key] = data[key];
  }
  for (const [key, min, max] of [['code', 1, 4], ['readyState', 0, 4], ['networkState', 0, 3]]) {
    if (Number.isInteger(data[key]) && data[key] >= min && data[key] <= max) fields[key] = data[key];
  }
  if (data.hidden === 'visible' || data.hidden === 'hidden') fields.hidden = data.hidden;
  if (actions.has(data.action)) fields.action = data.action;

  fetch('/api/client-log', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'same-origin',
    referrerPolicy: 'no-referrer',
    keepalive: true,
    body: JSON.stringify({ diagnostics: true, tag, fields })
  }).catch(() => {});
}

function takeDiagRate() {
  const now = diagNowMs();
  if (!diagRateRefillAt) diagRateRefillAt = now;
  diagRateTokens = Math.min(DIAG_BURST_LINES, diagRateTokens + ((now - diagRateRefillAt) / 1000) * DIAG_LINES_PER_SEC);
  diagRateRefillAt = now;
  if (diagRateTokens < 1) {
    diagDroppedCount += 1;
    return false;
  }
  diagRateTokens -= 1;
  return true;
}

function remoteTxtLayoutLog(tag, data) {
  try {
    if (isDiagKnownOff()) return;
    const payload = data && typeof data === 'object' ? data : { msg: String(data) };
    if (!takeDiagRate()) return;
    diagSeq += 1;
    const head = { seq: diagSeq, t: diagPerfNow() };
    if (diagDroppedCount) { head.dropped = diagDroppedCount; diagDroppedCount = 0; }
    const line = { tag: String(tag), message: JSON.stringify({ ...head, ...payload }) };
    if (diagState === 'unknown') {
      if (diagStartBuffer.length < DIAG_START_BUFFER_MAX) diagStartBuffer.push(line);
      refreshDiagState();
      return;
    }
    diagQueue.push(line);
    scheduleDiagFlush();
  } catch (error) {
    // Diagnostics must never interfere with opening or reading a book.
  }
}

function scheduleDiagFlush() {
  if (diagFlushTimer || !diagQueue.length) return;
  diagFlushTimer = setTimeout(() => {
    diagFlushTimer = null;
    flushDiag(false);
  }, DIAG_FLUSH_DELAY_MS);
}

function takeDiagBatch() {
  const batch = [];
  let bytes = 2;
  while (diagQueue.length && batch.length < DIAG_BATCH_MAX_LINES) {
    const line = diagQueue[0];
    const size = line.tag.length + line.message.length + 32;
    if (batch.length && bytes + size > DIAG_BATCH_MAX_BYTES) break;
    batch.push(diagQueue.shift());
    bytes += size;
  }
  return batch;
}

export function flushDiag(useBeacon) {
  try {
    if (!isDiagOn()) { if (isDiagKnownOff()) setDiagOff(); return; }
    do {
      const batch = takeDiagBatch();
      if (!batch.length) break;
      const body = JSON.stringify({ lines: batch });
      if (useBeacon && typeof navigator !== 'undefined' && navigator.sendBeacon) {
        navigator.sendBeacon(DIAG_LOG_URL, new Blob([body], { type: 'application/json' }));
      } else {
        fetch(DIAG_LOG_URL, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body,
          credentials: 'same-origin', keepalive: true,
        }).catch(() => {});
        break;
      }
    } while (diagQueue.length);
    scheduleDiagFlush();
  } catch (error) {
    // Ignore diagnostic transport failures.
  }
}

function bindDiagLifecycle() {
  if (diagLifecycleBound || typeof window === 'undefined' || typeof document === 'undefined') return;
  diagLifecycleBound = true;
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushDiag(true);
  });
  window.addEventListener('pagehide', () => flushDiag(true));
}
