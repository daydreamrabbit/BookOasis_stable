import { formatClockDuration } from '../utils/time.js';
import { escapeHtml } from '../app_state.js';

// 언어팩(window.i18n)의 문구. 키가 없거나 언어팩이 아직 없으면 한국어를 쓴다.
const uiText = (key, fallback) => {
  const value = globalThis.i18n?.t?.(key, {}, '');
  return value && value !== key ? value : fallback;
};

export function renderVideoVolumes(orderedBooks, detailMeta = null) {
  const episodes = Array.isArray(orderedBooks) ? [...orderedBooks] : [];

  const toClock = (totalSec) => formatClockDuration(totalSec, { emptyLabel: uiText('detail.not_analyzed', '분석전') });

  episodes.sort((left, right) => {
    const numLeft = Number(left.episode_number) || 0;
    const numRight = Number(right.episode_number) || 0;
    if (numLeft !== numRight) return numLeft - numRight;
    return (left.title || '').localeCompare(right.title || '', undefined, { numeric: true });
  });

  let rowsHtml = '';
  const watchedLabel = uiText('detail.watched', '시청 완료');
  const playText = escapeHtml(uiText('detail.play', '재생'));
  let totalDurationSec = 0;
  const videoId = episodes[0]?.video_id || detailMeta?.id || episodes[0]?.id;

  episodes.forEach((ep) => {
    const title = escapeHtml(ep.title || '');
    const playLabel = title ? `${playText} · ${title}` : playText;
    const durationSec = Number(ep.duration) || 0;
    const durationText = ep.time_str && durationSec > 0 ? ep.time_str : toClock(durationSec);
    totalDurationSec += durationSec;

    const isEpCompleted = Number(ep.is_episode_completed) === 1 || Number(ep.episode_progress_pct || 0) >= 95;
    const completedDotHtml = `<span class="ab-track-completed-dot${isEpCompleted ? ' is-visible' : ''}"
      title="${escapeHtml(watchedLabel)}" aria-label="${escapeHtml(watchedLabel)}"></span>`;

    rowsHtml += `
      <tr data-role="detail-video-open" data-video-id="${videoId}" data-episode-id="${ep.id}">
        <td class="ab-col-play"><button type="button" class="ab-play-mini" data-role="detail-video-play" data-video-id="${videoId}" data-episode-id="${ep.id}" title="${playLabel}"><i class="fa-solid fa-play" aria-hidden="true"></i></button></td>
        <td class="ab-col-id">${ep.episode_number}</td>
        <td class="ab-col-title"><span class="ab-track-title-text">${title}</span>${completedDotHtml}</td>
        <td class="ab-col-time">${escapeHtml(ep.premiered || '')}</td>
        <td class="ab-col-time">${durationText}</td>
      </tr>
    `;
  });

  const totalDurationText = toClock(totalDurationSec);

  return `
    <div class="volumes-section ab-volumes-shell" style="margin-top: 1.2rem;">
      <div class="ab-tab-header">
        <button class="ab-tab-btn active" data-role="detail-audio-tab" data-target="episodes">${escapeHtml(uiText('detail.tab_episodes', '에피소드'))} <span>${episodes.length}</span></button>
        <button class="ab-tab-btn" data-role="detail-audio-tab" data-target="detail">${escapeHtml(uiText('detail.tab_details', '세부사항'))}</button>
      </div>

      <div class="ab-tab-pane active" data-pane="episodes">
        <div class="ab-table-wrap">
          <table class="ab-detail-table">
            <thead>
              <tr>
                <th class="ab-col-play"></th>
                <th class="ab-col-id">#</th>
                <th>${escapeHtml(uiText('detail.col_title', '제목'))}</th>
                <th class="ab-col-time">${escapeHtml(uiText('detail.col_air_date', '방영일'))}</th>
                <th class="ab-col-time">${escapeHtml(uiText('detail.col_runtime', '재생시간'))}</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      </div>

      <div class="ab-tab-pane" data-pane="detail">
        <div class="ab-stats-grid">
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_total_episodes', '총 에피소드'))}</span><strong>${episodes.length}</strong></div>
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_total_duration', '총 재생시간'))}</span><strong>${totalDurationText}</strong></div>
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_average_length', '평균 길이'))}</span><strong>${episodes.length > 0 ? toClock(Math.round(totalDurationSec / episodes.length)) : '-'}</strong></div>
        </div>
      </div>
    </div>
  `;
}
