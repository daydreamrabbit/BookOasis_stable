// static/js/dashboard_insights.js - 대시보드 독서 동기부여 위젯 컨트롤러 (Compact & Slim)
import { getBookCoverSrc, buildFallbackCoverUrl } from './cover_fallback.js';
import { loadDashboardActivity } from './reading_activity.js';
import { state } from './state.js';
import { escapeHtml, safeCssColor } from './app_state.js';

// 서버 팔레트(api/dashboard_insights.py)의 색을 테마별 채움 색 변수로 바꾼다. 값은 dashboard_welcome.css가
// 테마마다 정한다(카드 바탕과 트랙 띠에 3:1 이상). 팔레트에 없는 색은 그대로 쓴다.
const INSIGHT_FILLS = { '#a855f7': 'purple', '#38bdf8': 'sky', '#34d399': 'green', '#f97316': 'orange', '#ec4899': 'pink' };
export function insightFill(color) {
  const name = INSIGHT_FILLS[String(color).toLowerCase()];
  return name ? `var(--insight-fill-${name}, ${color})` : color;
}

// window.t does not exist; the shared dictionary lives on window.i18n.
function tr(key, vars, fallback) {
  const i18n = window.i18n;
  return i18n && typeof i18n.t === 'function' ? i18n.t(key, vars || {}, fallback) : fallback;
}

if (!window.__dashboardInsightsDelegationBound) {
  document.addEventListener('click', (event) => {
    const target = event && event.target && typeof event.target.closest === 'function'
      ? event.target.closest('[data-role="reading-goal-edit"], [data-role="currently-reading-book"]')
      : null;
    if (!target) return;

    event.preventDefault();
    const role = target.getAttribute('data-role');
    if (role === 'reading-goal-edit') {
      window.openEditReadingGoalModal?.();
      return;
    }
    const bookId = Number.parseInt(target.getAttribute('data-book-id') || '', 10);
    if (role === 'currently-reading-book' && Number.isFinite(bookId) && bookId > 0) {
      window.openBookViewer?.(bookId);
    }
  }, true);
  window.__dashboardInsightsDelegationBound = true;
}

export async function loadDashboardInsights(libraryType = 'general') {
  if (state.currentLibraryId !== 'home') return;
  try {
    const isShow = (document.documentElement.dataset.showDashboardInsights !== '0');
    const container = document.querySelector('.dashboard-insights-container');
    const slot = document.querySelector('[data-widget-id="core.reading_insights"]');
    if (container) container.style.display = isShow ? 'block' : 'none';
    if (slot) slot.style.display = isShow ? '' : 'none';
    window.refreshHomeWidgetDividers?.();
    if (!isShow) return;
    loadDashboardActivity(libraryType);

    const res = await fetch(`/api/dashboard/insights?library_type=${encodeURIComponent(libraryType)}`);
    if (!res.ok) return;
    const data = await res.json();
    if (!data.success) return;

    // 2. Currently Reading
    const currentlyContainer = document.getElementById('currently-reading-list');
    if (currentlyContainer) {
      if (Array.isArray(data.currently_reading) && data.currently_reading.length > 0) {
        currentlyContainer.innerHTML = data.currently_reading.map(book => {
          const detectedFmt = (book.file_format || book.format || '').toLowerCase();
          const resolvedFmt = detectedFmt || (
            (book.file_path || book.title || '').match(/\.(epub|pdf|mp3|m4a|m4b|flac|cbz|zip)$/i)?.[1]?.toLowerCase() || 'zip'
          );

          const coverSrc = getBookCoverSrc({
            coverImage: book.cover_url || book.cover_image,
            title: book.title,
            format: resolvedFmt,
            seed: book.id
          });
          const fallbackSrc = buildFallbackCoverUrl({
            title: book.title,
            format: resolvedFmt,
            seed: book.id
          });

          // 표지 주소와 숫자 값도 서버에서 온 문자열일 수 있으므로 속성에 넣기 전에 이스케이프한다.
          const progressPct = toPercent(book.progress_pct);
          return `
            <div class="currently-book-item ui-hover-currently-book" data-role="currently-reading-book" data-book-id="${escapeHtml(book.id)}" data-file-format="${escapeHtml(resolvedFmt)}" data-book-title="${escapeHtml(book.title)}" data-pages-read="${escapeHtml(book.current_page || book.pages_read || 0)}" data-total-pages="${escapeHtml(book.total_pages || 0)}" style="display: flex; align-items: center; gap: 0.5rem; background: rgba(var(--app-panel-rgb), 0.4); padding: 0.35rem 0.5rem; border-radius: 8px; cursor: pointer; transition: background 0.2s;">
              <img src="${escapeHtml(coverSrc)}" onerror="this.onerror=null; this.src='${escapeHtml(fallbackSrc)}';" alt="Cover" style="width: 26px; height: 36px; object-fit: cover; border-radius: 4px; box-shadow: 0 2px 5px rgba(0,0,0,0.3);">
              <div style="flex: 1; min-width: 0;">
                <div style="font-size: 0.78rem; font-weight: 700; color: var(--app-text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${escapeHtml(book.title)}</div>
                <div class="insight-caption" style="margin-bottom: 0.2rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${escapeHtml(book.author)}</div>
                <div class="insight-meter">
                  <div class="insight-meter-fill" style="width: ${progressPct}%; background: ${insightFill('#38bdf8')};"></div>
                </div>
              </div>
              <div class="insight-value" style="margin-left: 0.2rem;">${progressPct}%</div>
            </div>
          `;
        }).join('');
      } else {
        currentlyContainer.innerHTML = `<div class="insight-caption insight-empty" style="padding: 0.4rem 0;" data-i18n="dashboard.insights_no_currently">${escapeHtml(tr('dashboard.insights_no_currently', null, '현재 진행 중인 도서가 없습니다.'))}</div>`;
      }
    }

    // 3. Reading Goal 2026
    const yearLabel = document.getElementById('insights-year-label');
    if (yearLabel) yearLabel.textContent = data.annual_goal.year || 2026;

    const completedEl = document.getElementById('goal-completed-count');
    if (completedEl) completedEl.textContent = data.annual_goal.completed || 0;

    const targetEl = document.getElementById('goal-target-count');
    if (targetEl) targetEl.textContent = data.annual_goal.target || 30;

    const pctLabel = document.getElementById('goal-pct-label');
    if (pctLabel) pctLabel.textContent = data.annual_goal.pct || 0;

    const svgProgress = document.getElementById('goal-svg-progress');
    if (svgProgress) {
      const circumference = 2 * Math.PI * 27; // r=27 ➔ 169.64
      const pct = (data.annual_goal.pct || 0) / 100;
      const offset = circumference * (1 - pct);
      svgProgress.style.strokeDasharray = `${circumference}`;
      svgProgress.style.strokeDashoffset = `${offset}`;
    }

    // 4. Genre Breakdown 2026
    const genreContainer = document.getElementById('genre-breakdown-list');
    if (genreContainer) {
      if (Array.isArray(data.genre_breakdown) && data.genre_breakdown.length > 0) {
        genreContainer.innerHTML = data.genre_breakdown.map((g) => {
          // 색과 비율은 style 속성에 들어간다. 색 모양이 아닌 값은 기본색으로, 비율은 숫자로 바꿔 넣는다.
          const color = insightFill(safeCssColor(g.color, '#a855f7'));
          const pct = toPercent(g.pct);
          return `
          <div class="genre-item" style="display: flex; flex-direction: column; gap: 0.15rem;">
            <div class="insight-caption" style="display: flex; justify-content: space-between; gap: 0.5rem; font-weight: 600;">
              <span style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0;">${escapeHtml(g.name)}</span>
              <span class="insight-value">${pct}%</span>
            </div>
            <div class="insight-meter insight-meter-genre">
              <div class="insight-meter-fill" style="width: ${pct}%; background: ${color}; transition: width 0.6s ease-in-out;"></div>
            </div>
          </div>
        `;
        }).join('');
      } else {
        genreContainer.innerHTML = `<div class="insight-caption insight-empty" data-i18n="dashboard.insights_no_genre">${escapeHtml(tr('dashboard.insights_no_genre', null, '올해 독서 장르 기록이 없습니다.'))}</div>`;
      }
    }

    if (typeof window.updateI18nDOM === 'function') {
      window.updateI18nDOM();
    }

  } catch (err) {
    console.error('[DashboardInsights] Load error:', err);
  }
}

// 서버가 준 진행률을 0~100 사이 숫자로 맞춘다(style 속성과 글자 양쪽에 들어간다).
function toPercent(value) {
  return Math.max(0, Math.min(100, Number(value) || 0));
}

window.openBookViewer = function(bookId) {
  if (typeof window.openMediaViewer === 'function') {
    window.openMediaViewer(bookId);
  }
};

window.openEditReadingGoalModal = async function() {
  const currentTarget = document.getElementById('goal-target-count')?.textContent || '30';
  const year = document.getElementById('insights-year-label')?.textContent.trim() || String(new Date().getFullYear());
  const promptText = tr('dashboard.insights_edit_prompt', { year }, `${year}년 연간 완독 목표 권수를 입력하세요:`);
  const input = prompt(promptText, currentTarget);
  if (input === null) return;

  const val = parseInt(input.trim(), 10);
  if (isNaN(val) || val <= 0) {
    alert(tr('dashboard.insights_goal_invalid', null, '1 이상의 숫자를 입력해 주세요.'));
    return;
  }

  try {
    const activeType = window.currentLibraryType || 'general';
    const res = await fetch('/api/dashboard/goal', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target_books: val, library_type: activeType })
    });
    const data = await res.json();
    if (data.success) {
      window.loadDashboardInsights(activeType);
    } else {
      alert(data.error || tr('dashboard.insights_goal_save_fail', null, '목표 권수를 저장하지 못했습니다.'));
    }
  } catch (e) {
    console.error('[EditGoal] Error:', e);
    alert(tr('dashboard.insights_goal_save_fail', null, '목표 권수를 저장하지 못했습니다.'));
  }
};

window.loadDashboardInsights = function(libType) {
  const activeType = libType || window.currentLibraryType || 'general';
  loadDashboardInsights(activeType);
};

// ── 현재 읽는 중 카드 클릭 핸들러 등록 ──
if (!window.__currentlyReadingClickBound) {
  document.addEventListener('click', (e) => {
    const item = e.target.closest('[data-role="currently-reading-book"]');
    if (!item) return;

    e.preventDefault();
    const bookId = Number.parseInt(item.getAttribute('data-book-id') || '', 10);
    const fileFormat = (item.getAttribute('data-file-format') || 'zip').toLowerCase();
    const title = item.getAttribute('data-book-title') || '';
    const pagesRead = Number.parseInt(item.getAttribute('data-pages-read') || '0', 10) || 0;
    const totalPages = Number.parseInt(item.getAttribute('data-total-pages') || '0', 10) || 0;

    const isAudio = fileFormat === 'audiobook' || fileFormat === 'audio';
    if (isAudio && typeof window.openAudioPlayer === 'function') {
      window.openAudioPlayer(bookId);
    } else if (bookId && typeof window.openReader === 'function') {
      window.openReader(bookId, fileFormat, title, pagesRead, totalPages);
    } else if (typeof window.openBookViewer === 'function') {
      window.openBookViewer(bookId);
    }
  });
  window.__currentlyReadingClickBound = true;
}

// Dashboard entry loads insights after navigation resolves.
