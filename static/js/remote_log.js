// A support session is enabled explicitly for this document and ends when the page is left.
let enabled = false;

const events = new Set([
  'audio-pause', 'audio-stalled', 'audio-suspend', 'audio-waiting', 'audio-error', 'audio-playing',
  'visibility-hidden', 'visibility-visible', 'lockscreen-heartbeat', 'playback-engine-init',
  'audiocontext-resume-attempt', 'mediasession-metadata-set', 'mediasession-action',
  'video-error', 'video-loadstart', 'video-loadedmetadata', 'video-canplay', 'video-stalled', 'video-suspend'
]);
const actions = new Set(['play', 'pause', 'seekbackward', 'seekforward', 'previoustrack', 'nexttrack', 'seekto']);

export function isMediaDiagnosticsEnabled() {
  return enabled;
}

function setEnabled(value) {
  if (enabled === value) return;
  enabled = value;
  window.dispatchEvent(new Event('kiwiki:media-diagnostics-change'));
}

// In this tab's developer console, call KiwikiMediaDiagnostics.enable() or .disable().
const mediaDiagnostics = Object.freeze({
  enable: () => setEnabled(true),
  disable: () => setEnabled(false),
  isEnabled: isMediaDiagnosticsEnabled
});
window.KiwikiMediaDiagnostics = mediaDiagnostics;
window.addEventListener('pagehide', () => setEnabled(false));

export function remoteLog(tag, data = {}) {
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
