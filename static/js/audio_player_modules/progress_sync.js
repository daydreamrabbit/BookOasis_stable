// progress_sync.js - 오디오 진행도 저장/자동 저장/라이프사이클 플러시 전담

export function createAudioProgressSync(deps) {
  const {
    getAudioInstance,
    getAudiobookData,
    getCurrentTrackIndex,
    getPlaybackRate,
    onProgressSaved
  } = deps;

  const AUTO_SAVE_MS = 10000;
  let lastObservedProgressKey = '';
  let lastFlushedProgressKey = '';
  let lastAutoSaveAtMs = 0;
  // 지난 저장 뒤 실제로 재생한 초(재생 위치 기준). 탐색(seek)으로 건너뛴 구간은 넣지 않는다.
  // 서버는 이 값과 위치 차이, 흐른 시간 중 작은 값만 들은 시간으로 센다.
  let playedSinceSave = 0;
  let lastPlaybackPosition = null;

  function resetProgressTracking() {
    lastObservedProgressKey = '';
    lastFlushedProgressKey = '';
    lastAutoSaveAtMs = 0;
    playedSinceSave = 0;
    lastPlaybackPosition = null;
  }

  // timeupdate마다 부른다. 화면이 꺼져 이벤트가 멈췄던 동안 재생된 만큼도 다음 호출에서 더해진다.
  function notePlaybackPosition() {
    const audioInstance = getAudioInstance();
    if (!audioInstance) return;
    const position = Number(audioInstance.currentTime);
    if (!Number.isFinite(position) || audioInstance.seeking) {
      lastPlaybackPosition = null;
      return;
    }
    if (lastPlaybackPosition !== null && position > lastPlaybackPosition) {
      playedSinceSave += position - lastPlaybackPosition;
    }
    lastPlaybackPosition = position;
  }

  // 탐색·트랙 전환처럼 재생 없이 위치가 바뀌는 순간에 부른다. 다음 timeupdate부터 다시 잰다.
  function forgetPlaybackPosition() {
    lastPlaybackPosition = null;
  }

  function buildProgressPayload(isCompleted = false) {
    const audioInstance = getAudioInstance();
    const audiobookData = getAudiobookData();
    if (!audiobookData || !audiobookData.meta || !audioInstance) return null;

    const tracks = audiobookData.tracks || [];
    const track = tracks[getCurrentTrackIndex()];
    if (!track) return null;

    return {
      current_track_id: track.id,
      current_time: audioInstance.currentTime || 0,
      playback_rate: getPlaybackRate(),
      is_completed: isCompleted,
      played_seconds: Math.round(playedSinceSave * 1000) / 1000
    };
  }

  function buildProgressKey(payload) {
    const seconds = Math.floor(Number(payload.current_time || 0));
    return [payload.current_track_id, seconds, payload.playback_rate, payload.is_completed ? 1 : 0].join(':');
  }

  function saveProgressInternal(isCompleted = false, options = {}) {
    // 마지막 timeupdate 뒤 재생된 만큼(백그라운드에서 이벤트가 뜸했던 경우 포함)도 이번 저장에 넣는다.
    notePlaybackPosition();
    const payload = buildProgressPayload(isCompleted);
    if (!payload) return Promise.resolve(null);

    const { useBeacon = false, force = false } = options;
    const progressKey = buildProgressKey(payload);

    if (!force && progressKey === lastFlushedProgressKey) {
      return Promise.resolve(true);
    }

    lastObservedProgressKey = progressKey;
    lastFlushedProgressKey = progressKey;
    // 한 번 보낸 재생 시간은 다시 보내지 않는다(일시정지·닫기에서 같은 저장이 여러 번 나가도 한 번만 센다).
    playedSinceSave = 0;

    const audiobookData = getAudiobookData();
    const meta = audiobookData.meta;
    const url = `/api/media/audiobooks/${meta.id}/progress`;

    if (useBeacon && typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
      try {
        const blob = new Blob([JSON.stringify(payload)], { type: 'application/json' });
        const sent = navigator.sendBeacon(url, blob);
        if (sent) {
          return Promise.resolve(true);
        }
      } catch (e) {
        console.warn('[AudioPlayer] Progress beacon failed, falling back to fetch:', e);
      }
    }

    return fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true
    }).then(async (response) => {
      if (response.ok) {
        try {
          const result = await response.clone().json();
          if (typeof onProgressSaved === 'function') {
            onProgressSaved(result, payload);
          }
          if (Number(result.track_is_completed) === 1 && result.track_id) {
            document.dispatchEvent(new CustomEvent('audiobook-track-completed', {
              detail: { trackId: Number(result.track_id) }
            }));
          }
        } catch (e) {
          // 진행 저장 성공 자체에는 영향을 주지 않는다.
        }
      }
      return response;
    }).catch(e => console.warn('[AudioPlayer] Progress save failed:', e));
  }

  function saveProgress(isCompleted = false, options = {}) {
    const merged = {
      useBeacon: false,
      force: false,
      ...(options || {})
    };
    return saveProgressInternal(isCompleted, merged);
  }

  function scheduleProgressSnapshot() {
    const payload = buildProgressPayload(false);
    if (!payload) return;
    lastObservedProgressKey = buildProgressKey(payload);
  }

  function maybeAutoSaveProgress() {
    const audioInstance = getAudioInstance();
    if (!audioInstance || audioInstance.paused || audioInstance.ended) return;

    const now = Date.now();
    if ((now - lastAutoSaveAtMs) < AUTO_SAVE_MS) return;

    lastAutoSaveAtMs = now;
    saveProgressInternal(false, { useBeacon: false, force: false });
  }

  function flushAudioProgressForLifecycle(useBeacon = false) {
    const audioInstance = getAudioInstance();
    const audiobookData = getAudiobookData();
    if (!audioInstance || !audiobookData) return;
    saveProgressInternal(false, { useBeacon, force: true });
  }

  return {
    resetProgressTracking,
    notePlaybackPosition,
    forgetPlaybackPosition,
    saveProgress,
    saveProgressInternal,
    scheduleProgressSnapshot,
    maybeAutoSaveProgress,
    flushAudioProgressForLifecycle
  };
}
