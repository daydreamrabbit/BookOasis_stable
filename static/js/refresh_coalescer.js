// refresh_coalescer.js – 백그라운드 갱신 요청을 한 번의 실행으로 모은다.
// 스캔이 끝났다는 상태 폴링, 최근 완료 스캔 ID, 서버의 'changed' 알림(SSE)이 같은 변경을 거의 동시에,
// 그리고 스캔하는 동안에는 계속 알린다. 요청마다 목록을 다시 받으면 화면이 계속 바뀌고 서버도 바빠지므로
// - 같은 때 들어온 요청은 debounceMs 뒤 한 번만 실행하고,
// - 직전 실행 뒤 interval 안에 들어온 요청은 그 간격이 지날 때 한 번 더 실행한다(스캔 중 5초, 평소 3초).
//   이 탭이 스캔을 모르는 경우(다른 기기·예약 스캔)에도 서버 알림이 연달아 오면 3초에 한 번으로 줄어든다.
// - 스캔이 끝났다는 신호(setScanActive(false))나 사용자 동작(urgent)은 간격을 기다리지 않고 곧 실행해
//   마지막 상태를 한 번 더 받는다. 실행 중에 들어온 요청은 버리지 않고 그다음 실행에 넣는다.
// - onStart: 요청한 쪽이 실제 실행이 시작되는 순간을 알 수 있게 한다. 간격 때문에 기다리는 동안 들어온
//   변경도 그 실행이 받아 오므로, 서버 알림을 처리하는 쪽(library_auto_refresh.js)이 그 시점의 리비전까지
//   처리된 것으로 보고 같은 변경으로 한 번 더 갱신하지 않는다.

export const SCAN_ACTIVITY_EVENT = 'kiwiki:scan-activity';

let scanActive = false;
const coalescers = new Set();

export function isScanActive() {
  return scanActive;
}

export function setScanActive(active) {
  const next = !!active;
  if (next === scanActive) return;
  scanActive = next;
  coalescers.forEach((coalescer) => coalescer.onScanActivity(next));
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener(SCAN_ACTIVITY_EVENT, (event) => setScanActive(event?.detail?.active));
}

export function createRefreshCoalescer({
  run,
  debounceMs = 300,
  idleIntervalMs = 3000,
  activeIntervalMs = 5000,
  now = () => Date.now(),
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  scanActiveSource = isScanActive,
} = {}) {
  let timer = null;
  let dueAt = 0;
  let pending = null;
  let running = false;
  let urgentPending = false;
  let lastRunAt = -Infinity;
  let runs = 0;

  function delayFor() {
    if (urgentPending) return debounceMs;
    const interval = scanActiveSource() ? activeIntervalMs : idleIntervalMs;
    return Math.max(debounceMs, lastRunAt + interval - now());
  }

  function schedule(delay = delayFor()) {
    if (timer !== null) clearTimer(timer);
    dueAt = now() + delay;
    timer = setTimer(fire, delay);
  }

  async function fire() {
    timer = null;
    if (running || !pending) return;
    const batch = pending;
    pending = null;
    urgentPending = false;
    running = true;
    lastRunAt = now();
    runs += 1;
    let result = false;
    try {
      batch.starts.forEach((onStart) => onStart());
      result = await run();
    } catch (error) {
      console.warn('[RefreshCoalescer] 갱신 실패', error);
      result = false;
    } finally {
      running = false;
    }
    batch.resolve(result === true);
    // 실행하는 동안 들어온 변경은 같은 간격 규칙으로 한 번 더 받는다.
    if (pending) schedule();
  }

  const coalescer = {
    request({ urgent = false, onStart = null } = {}) {
      if (!pending) {
        let resolve;
        const promise = new Promise((done) => { resolve = done; });
        pending = { promise, resolve, starts: [] };
      }
      if (typeof onStart === 'function') pending.starts.push(onStart);
      if (urgent) urgentPending = true;
      if (!running) {
        const delay = delayFor();
        if (timer === null || now() + delay < dueAt) schedule(delay);
      }
      return pending.promise;
    },
    onScanActivity(active) {
      // 스캔이 끝났으면 남은 간격을 기다리지 않고 마지막 갱신을 곧 실행한다.
      if (!active && pending && !running && timer !== null && dueAt - now() > debounceMs) schedule(debounceMs);
    },
    get runs() { return runs; },
    get pending() { return !!pending; },
  };
  coalescers.add(coalescer);
  return coalescer;
}
