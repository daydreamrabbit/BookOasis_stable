import { formatClockDuration } from '../utils/time.js';
import { escapeHtml } from '../category/kind_options.js';

// 언어팩(window.i18n)의 문구. 키가 없거나 언어팩이 아직 없으면 한국어를 쓴다.
const uiText = (key, fallback) => {
  const value = globalThis.i18n?.t?.(key, {}, '');
  return value && value !== key ? value : fallback;
};

export function renderAudiobookVolumes(orderedBooks, detailMeta = null) {
  const books = Array.isArray(orderedBooks) ? [...orderedBooks] : [];

  const toClock = (totalSec) => formatClockDuration(totalSec);

  const toSizeMB = (bytes) => {
    const n = Number(bytes) || 0;
    if (n <= 0) return '-';
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  };

  books.sort((left, right) => {
    const trackLeft = Number(left.track_number) || 0;
    const trackRight = Number(right.track_number) || 0;
    if (trackLeft !== trackRight) return trackLeft - trackRight;
    return (left.title || '').localeCompare(right.title || '', undefined, { numeric: true });
  });

  let chapterRowsHtml = '';
  let trackRowsHtml = '';
  let runningStartSec = 0;
  let totalBytes = 0;
  const audiobookId = books[0]?.audiobook_id || detailMeta?.id || books[0]?.id;
  // 음악 카테고리: 첫 탭은 곡 목록(제목·아티스트), 시작 시각/완료 표시 없음
  const isMusic = !!detailMeta?.is_music;
  const playText = escapeHtml(uiText('detail.play', '재생'));

  books.forEach((book, idx) => {
    // 트랙 제목은 파일명/곡 태그(파일 안의 임의 문자열)라 innerHTML 전에 이스케이프한다
    const rawTitle = escapeHtml(String(book.title || ''));
    const playLabel = rawTitle ? `${playText} · ${rawTitle}` : playText;
    const playButton = `<button type="button" class="ab-play-mini" data-role="detail-audio-play"
      data-audiobook-id="${audiobookId}" data-track-id="${book.id}" title="${playLabel}"><i class="fa-solid fa-play" aria-hidden="true"></i></button>`;
    const cleanTitle = rawTitle.replace(/^\s*\[\s*\d+\s*\]\s*/, '').trim() || rawTitle;
    const durationSec = Number(book.duration) || 0;
    const durationText = book.time_str || toClock(durationSec);
    const startText = toClock(runningStartSec);
    runningStartSec += durationSec;

    const fileSize = Number(book.file_size) || 0;
    totalBytes += fileSize;
    const codec = String(book.file_format || '-').toLowerCase();
    const kbps = durationSec > 0 ? Math.round((fileSize * 8 / 1000) / durationSec) : 0;
    const isTrackCompleted = Number(book.is_track_completed) === 1 || Number(book.track_progress_pct || 0) >= 95;
    const trackCompletedDotHtml = isMusic ? '' : `<span class="ab-track-completed-dot${isTrackCompleted ? ' is-visible' : ''}"
      data-audiobook-track-completed="${book.id}"
      title="${i18n.t('detail.audiobook_completed')}"
      aria-label="${i18n.t('detail.audiobook_completed')}"></span>`;

    chapterRowsHtml += isMusic ? `
      <tr data-role="detail-audio-open" data-audiobook-id="${audiobookId}" data-track-id="${book.id}">
        <td class="ab-col-play">${playButton}</td>
        <td class="ab-col-id">${idx + 1}</td>
        <td class="ab-col-title"><span class="ab-track-title-text">${rawTitle}</span></td>
        <td class="ab-col-artist">${escapeHtml(book.artist || '')}</td>
        <td class="ab-col-time">${durationText}</td>
      </tr>
    ` : `
      <tr data-role="detail-audio-open" data-audiobook-id="${audiobookId}" data-track-id="${book.id}">
        <td class="ab-col-play">${playButton}</td>
        <td class="ab-col-id">${idx}</td>
        <td class="ab-col-title"><span class="ab-track-title-text">${cleanTitle}</span>${trackCompletedDotHtml}</td>
        <td class="ab-col-time">${startText}</td>
        <td class="ab-col-time">${durationText}</td>
      </tr>
    `;

    trackRowsHtml += `
      <tr data-role="detail-audio-open" data-audiobook-id="${audiobookId}" data-track-id="${book.id}">
        <td class="ab-col-play">${playButton}</td>
        <td class="ab-col-id">${idx + 1}</td>
        <td class="ab-col-title"><span class="ab-track-title-text">${rawTitle}</span>${trackCompletedDotHtml}</td>
        <td class="ab-col-codec">${codec}</td>
        <td class="ab-col-time">${kbps > 0 ? `${kbps} KB` : '-'}</td>
        <td class="ab-col-size">${toSizeMB(fileSize)}</td>
        <td class="ab-col-time">${durationText}</td>
      </tr>
    `;
  });

  const totalDurationText = toClock(runningStartSec);
  const isCompleted = Number(detailMeta?.is_completed) === 1;
  const completedBadgeHtml = isMusic ? '' : `
    <span class="audiobook-completed-badge audiobook-completed-badge-compact${isCompleted ? ' is-visible' : ''}" data-audiobook-completed="${audiobookId || ''}">
      <i class="fa-solid fa-headphones"></i> ${i18n.t('detail.audiobook_completed')}
    </span>
  `;

  return `
    <div class="volumes-section ab-volumes-shell" style="margin-top: 1.2rem;">
      <div class="ab-tab-header">
        <button class="ab-tab-btn active" data-role="detail-audio-tab" data-target="chapters">${escapeHtml(isMusic ? uiText('detail.tab_tracks', '트랙') : uiText('detail.tab_chapters', '챕터'))} <span>${books.length}</span></button>
        <button class="ab-tab-btn" data-role="detail-audio-tab" data-target="tracks">${escapeHtml(uiText('detail.tab_audio_tracks', '오디오 트랙'))} <span>${books.length}</span></button>
        <button class="ab-tab-btn" data-role="detail-audio-tab" data-target="detail">${escapeHtml(uiText('detail.tab_details', '세부사항'))}</button>
        ${completedBadgeHtml}
      </div>

      <div class="ab-tab-pane active" data-pane="chapters">
        <div class="ab-table-wrap">
          <table class="ab-detail-table">
            <thead>
              <tr>
                <th class="ab-col-play"></th>
                <th class="ab-col-id">${isMusic ? '#' : 'Id'}</th>
                <th>${escapeHtml(uiText('detail.col_title', '제목'))}</th>
                ${isMusic ? `<th class="ab-col-artist">${escapeHtml(uiText('detail.col_artist', '아티스트'))}</th>` : `<th class="ab-col-time">${escapeHtml(uiText('detail.col_start', '시작'))}</th>`}
                <th class="ab-col-time">${escapeHtml(uiText('detail.col_duration', '기간'))}</th>
              </tr>
            </thead>
            <tbody>${chapterRowsHtml}</tbody>
          </table>
        </div>
      </div>

      <div class="ab-tab-pane" data-pane="tracks">
        <div class="ab-table-wrap">
          <table class="ab-detail-table">
            <thead>
              <tr>
                <th class="ab-col-play"></th>
                <th class="ab-col-id">#</th>
                <th>${escapeHtml(uiText('detail.col_file_name', '파일 이름'))}</th>
                <th class="ab-col-codec">${escapeHtml(uiText('detail.col_codec', '코덱'))}</th>
                <th class="ab-col-time">${escapeHtml(uiText('detail.col_bitrate', '비트레이트'))}</th>
                <th class="ab-col-size">${escapeHtml(uiText('detail.col_size', '크기'))}</th>
                <th class="ab-col-time">${escapeHtml(uiText('detail.col_duration', '기간'))}</th>
              </tr>
            </thead>
            <tbody>${trackRowsHtml}</tbody>
          </table>
        </div>
      </div>

      <div class="ab-tab-pane" data-pane="detail">
        <div class="ab-stats-grid">
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_total_tracks', '총 트랙'))}</span><strong>${books.length}</strong></div>
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_total_duration', '총 재생시간'))}</span><strong>${totalDurationText}</strong></div>
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_total_size', '총 크기'))}</span><strong>${toSizeMB(totalBytes)}</strong></div>
          <div class="ab-stat-card"><span class="k">${escapeHtml(uiText('detail.stat_average_length', '평균 길이'))}</span><strong>${books.length > 0 ? toClock(Math.round(runningStartSec / books.length)) : '-'}</strong></div>
        </div>
      </div>
    </div>
  `;
}
