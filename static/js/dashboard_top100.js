// dashboard_top100.js - '내 독서 요약' 하단 만화 TOP 100 / 소설 TOP 100 (리디북스 기준)
import { state } from './state.js';
import { buildFallbackCoverUrl, getBookCoverSrc } from './cover_fallback.js';
import { applyElementCoverPalette } from './detail/cover_tint.js';
import { bindShelfDrag } from './shelf_drag.js';

const STORAGE_VIEW_PREFIX = 'kiwiki.home.top100.view.';
const STORAGE_PERIOD_PREFIX = 'kiwiki.home.top100.period.';
const STORAGE_FORMAT_KEY = 'kiwiki.home.top100.novel_format';

const VIEW_MODES = ['grid', 'card', 'list'];
const SVG_NS = 'http://www.w3.org/2000/svg';

const sectionState = {
  comics: {
    category: 'comics',
    period: readStored(STORAGE_PERIOD_PREFIX + 'comics', 'weekly'),
    format: 'all',
    viewMode: readStoredView('comics', 'grid'),
    filters: { q: '', taxonomy: '', status: '', year: '' },
    data: null,
    loading: false,
    error: '',
    refreshingTimer: null,
  },
  novel: {
    category: 'novel',
    period: readStored(STORAGE_PERIOD_PREFIX + 'novel', 'weekly'),
    format: readStored(STORAGE_FORMAT_KEY, 'all'),
    viewMode: readStoredView('novel', 'grid'),
    filters: { q: '', taxonomy: '', status: '', year: '' },
    data: null,
    loading: false,
    error: '',
    refreshingTimer: null,
  },
};

const fetchCache = new Map();
let activeLibraryType = 'general';
let rootEl = null;
let tooltipEl = null;
let tooltipTarget = null;
let chunkTokens = { comics: 0, novel: 0 };
let manualRefreshing = false;
let refreshProgress = { status: 'idle' };
let refreshPollTimer;
let refreshRequestId = 0;

function paintRefreshProgress() {
  syncRefreshButtonsUi();
  const { status, completed = 0, total = 0, category, period, page, saving, failures } = refreshProgress;
  let message = '';
  if (status === 'running') {
    if (saving) {
      message = tr('top100.progress_saving', '순위를 저장하는 중입니다.');
    } else if (category) {
      const categoryLabel = {
        comics: tr('top100.comics_title', '만화 TOP 100'),
        lightnovel: tr('top100.format_lightnovel', '라이트노벨'),
        webnovel: tr('top100.format_webnovel', '웹소설'),
      }[category];
      const periodLabels = {
        weekly: tr('top100.period_weekly', '주간'),
        monthly: tr('top100.period_monthly', '월간'),
        steady: tr('top100.period_steady', '스테디셀러'),
      };
      message = tr('top100.progress_collecting', '{category} {period} 순위 · {page}쪽 수집 중', {
        category: categoryLabel, period: periodLabels[period], page,
      });
    } else {
      message = tr('top100.progress_starting', '순위 갱신을 준비하는 중입니다.');
    }
    if (total) message = `${message} (${completed}/${total})`;

  } else if (status === 'partial') {
    message = tr('top100.progress_partial', '{total}개 순위 중 {failures}개를 갱신하지 못했습니다.', { total, failures });
  } else if (status === 'failed') {
    message = tr('top100.refresh_failed', 'TOP 100 수동 갱신에 실패했습니다.');
  } else if (status === 'unavailable') {
    message = tr('top100.progress_unavailable', '갱신 상태를 확인할 수 없습니다.');
  }

  rootEl?.querySelectorAll('[data-top100-progress]').forEach(panel => {
    const caption = panel.querySelector('[role="status"]');
    const bar = panel.querySelector('progress');
    panel.hidden = !message;
    panel.dataset.status = status;
    if (caption.textContent !== message) caption.textContent = message;
    bar.hidden = status !== 'running';
    bar.max = total || 1;
    if (total) bar.value = completed;
    else bar.removeAttribute('value');
  });
}

async function observeRefresh(requestId, { start = false, category = activeCategory, secState } = {}) {
  try {
    const options = start ? {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        background: true, library_type: activeLibraryType, category,
        period: secState.period, format: secState.format,
      }),
    } : { cache: 'no-store' };
    const res = await fetch('/api/dashboard/top100/refresh', options);
    const data = await res.json();
    if (!res.ok || !data.success || !data.progress) throw new Error();
    if (requestId !== refreshRequestId) return;
    const previousStatus = refreshProgress.status;
    refreshProgress = data.progress;
    manualRefreshing = refreshProgress.status === 'running';
    paintRefreshProgress();
    if (manualRefreshing) {
      refreshPollTimer = setTimeout(() => {
        if (rootEl?.isConnected && !rootEl.hidden && rootEl.getClientRects().length) {
          void observeRefresh(requestId);
        }
      }, 1000);
    } else if (start || (
      previousStatus !== refreshProgress.status && ['completed', 'partial', 'failed'].includes(refreshProgress.status)
    )) {
      fetchCache.clear();
      await fetchCategoryData(activeCategory, { force: true });
    }
  } catch {
    if (requestId !== refreshRequestId) return;
    manualRefreshing = false;
    refreshProgress = { status: 'unavailable' };
    paintRefreshProgress();
    if (rootEl?.isConnected && !rootEl.hidden && rootEl.getClientRects().length) {
      refreshPollTimer = setTimeout(() => void observeRefresh(requestId), 4000);
    }
  }
}

function checkRefresh(options) {
  clearTimeout(refreshPollTimer);
  const requestId = ++refreshRequestId;
  void observeRefresh(requestId, options);
}

function isTop100Admin() {
  const role = String(state.currentUser?.role || (typeof window !== 'undefined' ? window.currentUser?.role : '') || '').trim().toLowerCase();
  return role === 'admin';
}

function syncRefreshButtonsUi() {
  if (!rootEl) return;
  rootEl.querySelectorAll('[data-top100-refresh]').forEach((btn) => {
    btn.disabled = manualRefreshing;
    btn.classList.toggle('is-refreshing', manualRefreshing);
    const icon = btn.querySelector('i');
    if (icon) icon.classList.toggle('fa-spin', manualRefreshing);
    const label = btn.querySelector('span');
    if (label) {
      label.textContent = manualRefreshing
        ? tr('top100.refreshing', '갱신 중...')
        : tr('top100.manual_refresh', '수동 갱신');
    }
  });
}

function readStored(key, fallback) {
  try {
    return localStorage.getItem(key) || fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {}
}

function readStoredView(category, fallback) {
  const v = readStored(STORAGE_VIEW_PREFIX + category, fallback);
  return VIEW_MODES.includes(v) ? v : fallback;
}

function tr(key, fallback, vars) {
  const val = typeof window !== 'undefined' ? window.i18n?.t?.(key, vars || {}, fallback) : null;
  let text = val && val !== key ? val : fallback;
  if (vars && typeof text === 'string') {
    for (const [k, v] of Object.entries(vars)) {
      text = text.replaceAll(`{${k}}`, String(v ?? ''));
    }
  }
  return text;
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[c]);
}

function coverSrcFor(item) {
  return getBookCoverSrc({
    coverImage: item.cover_image,
    title: item.display_title || item.series_name,
    format: item.file_format || 'cbz',
    seed: item.id,
  });
}

function fallbackCoverFor(item) {
  return buildFallbackCoverUrl({
    title: item.display_title || item.series_name,
    format: item.file_format || 'cbz',
    seed: item.id,
  });
}

function statusLabel(statusKey) {
  return statusKey === 'completed'
    ? tr('top100.status_completed', '완결')
    : tr('top100.status_ongoing', '연재 중');
}

function formatLabel(formatType) {
  if (formatType === 'webnovel') return tr('top100.format_webnovel', '웹소설');
  if (formatType === 'lightnovel') return tr('top100.format_lightnovel', '라이트노벨');
  return '';
}

function countLabel(item) {
  if (!item.total_count || item.total_count <= 0) return '';
  const unit = item.unit || (item.format_type === 'webnovel' ? '화' : '권');
  return tr('top100.total_count', '총 {count}{unit}', { count: item.total_count, unit });
}

function svgViewIcon(mode) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 18 18');
  svg.setAttribute('fill', 'currentColor');
  svg.setAttribute('aria-hidden', 'true');
  const rects = mode === 'grid'
    ? [
        [1, 1, 4, 4, 1], [7, 1, 4, 4, 1], [13, 1, 4, 4, 1],
        [1, 7, 4, 4, 1], [7, 7, 4, 4, 1], [13, 7, 4, 4, 1],
        [1, 13, 4, 4, 1], [7, 13, 4, 4, 1], [13, 13, 4, 4, 1],
      ]
    : mode === 'card'
      ? [
          [1, 1, 7, 7, 1.4], [10, 1, 7, 7, 1.4],
          [1, 10, 7, 7, 1.4], [10, 10, 7, 7, 1.4],
        ]
      : [
          [1, 1.5, 3.8, 3.8, 1], [6.5, 1.5, 10.5, 3.8, 1],
          [1, 7.1, 3.8, 3.8, 1], [6.5, 7.1, 10.5, 3.8, 1],
          [1, 12.7, 3.8, 3.8, 1], [6.5, 12.7, 10.5, 3.8, 1],
        ];
  for (const [x, y, width, height, rx] of rects) {
    const r = document.createElementNS(SVG_NS, 'rect');
    r.setAttribute('x', String(x));
    r.setAttribute('y', String(y));
    r.setAttribute('width', String(width));
    r.setAttribute('height', String(height));
    r.setAttribute('rx', String(rx));
    svg.appendChild(r);
  }
  return svg;
}

function ensureTooltip() {
  if (tooltipEl && tooltipEl.isConnected) return tooltipEl;
  tooltipEl = document.createElement('div');
  tooltipEl.id = 'top100-hover-popover';
  tooltipEl.className = 'top100-popover';
  tooltipEl.setAttribute('role', 'tooltip');
  tooltipEl.hidden = true;
  document.body.appendChild(tooltipEl);
  return tooltipEl;
}

function hideTooltip() {
  tooltipTarget = null;
  if (tooltipEl) {
    tooltipEl.hidden = true;
    tooltipEl.classList.remove('is-visible');
  }
}

function showTooltip(anchor, item) {
  if (!anchor || !item) return;
  const pop = ensureTooltip();
  tooltipTarget = anchor;

  const yearText = item.release_year || tr('top100.year_unknown', '연도 미상');
  const scoreText = item.rating > 0 ? `★ ${Number(item.rating).toFixed(1)}` : tr('top100.no_rating', '평점 없음');
  const countText = countLabel(item) || tr('top100.count_unknown', '권수 정보 없음');
  const genres = Array.isArray(item.genres) ? item.genres.slice(0, 4) : [];

  pop.innerHTML = `
    <div class="top100-popover-top">
      <span class="top100-popover-year">${escapeHtml(yearText)}</span>
      <span class="top100-popover-dot" aria-hidden="true">·</span>
      <span class="top100-popover-score">${escapeHtml(scoreText)}</span>
      <span class="top100-popover-rank">#${Number(item.rank)}</span>
    </div>
    <strong class="top100-popover-title">${escapeHtml(item.display_title)}</strong>
    <div class="top100-popover-meta">
      <span>${escapeHtml(countText)}</span>
      <span class="top100-popover-status is-${escapeHtml(item.status || 'ongoing')}">${escapeHtml(statusLabel(item.status))}</span>
    </div>
    ${genres.length ? `<div class="top100-popover-genres">${genres.map((g) => `<span class="top100-popover-genre">${escapeHtml(g)}</span>`).join('')}</div>` : ''}
  `;

  if (anchor.classList.contains('has-cover-palette')) {
    for (const prop of ['--cover-hue', '--cover-sat', '--cover-hue-2', '--cover-sat-2']) {
      const val = anchor.style.getPropertyValue(prop);
      if (val) pop.style.setProperty(prop, val);
    }
    pop.classList.add('has-cover-palette');
  } else {
    pop.classList.remove('has-cover-palette');
  }

  pop.hidden = false;
  pop.classList.remove('is-visible');

  const rect = anchor.getBoundingClientRect();
  const popW = pop.offsetWidth || 256;
  const popH = pop.offsetHeight || 130;
  const margin = 12;

  let left = rect.right + margin;
  let side = 'right';
  if (left + popW > window.innerWidth - 10) {
    left = rect.left - popW - margin;
    side = 'left';
  }
  if (left < 10) {
    left = Math.max(10, Math.min(window.innerWidth - popW - 10, rect.left + (rect.width - popW) / 2));
    side = 'above';
  }
  let top = side === 'above'
    ? Math.max(10, rect.top - popH - 10)
    : Math.max(10, Math.min(window.innerHeight - popH - 10, rect.top + 8));

  pop.dataset.side = side;
  pop.style.transform = `translate3d(${Math.round(left)}px, ${Math.round(top)}px, 0)`;
  pop.classList.add('is-visible');
}

let activeCategory = 'comics';

function ensureRootPlacement() {
  const container = document.getElementById('library-top100-view');
  if (!container) return null;

  if (!rootEl || !rootEl.isConnected || rootEl.parentElement !== container) {
    rootEl = container.querySelector('#home-top100-root');
  }
  if (!rootEl) {
    rootEl = document.createElement('div');
    rootEl.id = 'home-top100-root';
    rootEl.className = 'home-top100-host top100-page-host';
    rootEl.innerHTML = `
      <section class="dashboard-section home-top100-section" data-top100-category="comics"></section>
      <section class="dashboard-section home-top100-section" data-top100-category="novel"></section>
    `;
    container.replaceChildren(rootEl);
    bindRootEvents(rootEl);
  }

  const isBookSession = activeLibraryType === 'general' || activeLibraryType === 'adult';
  rootEl.hidden = !isBookSession;
  if (!isBookSession) {
    hideTooltip();
    return rootEl;
  }

  for (const cat of ['comics', 'novel']) {
    const sec = rootEl.querySelector(`[data-top100-category="${cat}"]`);
    if (sec) sec.hidden = cat !== activeCategory;
  }
  return rootEl;
}

function filterItems(secState) {
  const items = secState.data?.items || [];
  const q = secState.filters.q.trim().toLowerCase();
  const taxonomy = secState.filters.taxonomy;
  const status = secState.filters.status;
  const year = secState.filters.year;

  return items.filter((item) => {
    if (q) {
      const hay = `${item.display_title || ''} ${item.series_name || ''} ${item.author || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    if (taxonomy) {
      const kind = taxonomy[0];
      const val = taxonomy.slice(2);
      if (kind === 'g' && !(item.genres || []).includes(val)) return false;
      if (kind === 't' && !(item.tags || []).includes(val)) return false;
    }
    if (status && item.status !== status) return false;
    if (year && String(item.release_year || '') !== year) return false;
    return true;
  });
}

function createItemNode(item, viewMode) {
  const card = document.createElement('article');
  card.className = `top100-item top100-item--${viewMode}`;
  card.dataset.rank = String(item.rank);
  card._top100Item = item;

  const title = item.display_title || item.series_name || '';
  const coverUrl = coverSrcFor(item);
  const fallbackUrl = fallbackCoverFor(item);
  const ratingText = item.rating > 0 ? Number(item.rating).toFixed(1) : '—';
  const countText = countLabel(item);
  const genres = Array.isArray(item.genres) ? item.genres : [];
  const tags = Array.isArray(item.tags) ? item.tags : [];

  const img = document.createElement('img');
  img.src = coverUrl;
  img.alt = title;
  img.loading = 'lazy';
  img.decoding = 'async';
  img.draggable = false;
  img.addEventListener('error', () => {
    if (img.getAttribute('src') !== fallbackUrl) {
      img.setAttribute('src', fallbackUrl);
      img.dataset.fallbackApplied = 'true';
    }
  }, { once: true });

  const cover = document.createElement('button');
  cover.type = 'button';
  cover.className = 'top100-open-cover';
  cover.setAttribute('aria-label', title);
  cover.dataset.top100Open = '';
  cover.append(img);

  const read = document.createElement('button');
  read.type = 'button';
  read.className = 'top100-read';
  read.dataset.top100Read = '';
  read.setAttribute('aria-label', tr('book_list.card_read', '바로 읽기'));
  read.title = read.getAttribute('aria-label');
  read.innerHTML = '<span aria-hidden="true">›</span>';

  function createDescription() {
    const desc = document.createElement('div');
    desc.className = 'top100-card-desc';
    desc.textContent = item.description || tr('top100.no_description', '등록된 작품 설명이 없습니다.');
    desc.tabIndex = 0;
    desc.setAttribute('aria-label', tr('top100.description_label', '작품 설명'));
    return desc;
  }

  function createPills() {
    const strip = document.createElement('div');
    strip.className = 'top100-pills';
    for (const [kind, labels, prefix] of [['genre', genres, ''], ['tag', tags, '#']]) {
      for (const label of labels) {
        const pill = document.createElement('span');
        pill.className = `top100-pill top100-pill--${kind}`;
        pill.textContent = prefix + label;
        strip.appendChild(pill);
      }
    }
    if (strip.childElementCount) {
      strip.tabIndex = 0;
      strip.setAttribute('aria-label', tr('top100.filter_genre_tag', '장르 및 태그'));
      bindShelfDrag(strip);
    }
    return strip;
  }

  if (viewMode === 'grid') {
    const coverWrap = document.createElement('div');
    coverWrap.className = 'top100-grid-cover';
    const rankBadge = document.createElement('span');
    rankBadge.className = 'top100-rank-badge';
    rankBadge.textContent = `#${item.rank}`;
    coverWrap.append(cover, rankBadge, read);

    if (item.rating > 0) {
      const scoreBadge = document.createElement('span');
      scoreBadge.className = 'top100-grid-score';
      scoreBadge.textContent = `★ ${ratingText}`;
      coverWrap.appendChild(scoreBadge);
    }

    const titleEl = document.createElement('h4');
    titleEl.className = 'top100-grid-title';
    titleEl.textContent = title;
    card.append(coverWrap, titleEl);
  } else if (viewMode === 'card') {
    const coverWrap = document.createElement('div');
    coverWrap.className = 'top100-card-cover';
    const rankBadge = document.createElement('span');
    rankBadge.className = 'top100-rank-badge';
    rankBadge.textContent = `#${item.rank}`;
    coverWrap.append(cover, rankBadge, read);

    const body = document.createElement('div');
    body.className = 'top100-card-body';

    const head = document.createElement('div');
    head.className = 'top100-card-head';
    const titleEl = document.createElement('h4');
    titleEl.className = 'top100-card-title';
    titleEl.textContent = title;
    const score = document.createElement('span');
    score.className = 'top100-score-pill';
    score.textContent = item.rating > 0 ? `★ ${ratingText}` : '—';
    head.append(titleEl, score);

    const metaParts = [
      item.release_year,
      formatLabel(item.format_type),
      countText,
      statusLabel(item.status),
    ].filter(Boolean);
    const meta = document.createElement('div');
    meta.className = 'top100-card-meta';
    meta.textContent = metaParts.join(' · ');

    body.append(head, meta, createDescription(), createPills());
    card.append(coverWrap, body);
  } else {
    // list view
    const rankEl = document.createElement('div');
    rankEl.className = 'top100-list-rank';
    rankEl.textContent = `#${item.rank}`;

    const coverWrap = document.createElement('div');
    coverWrap.className = 'top100-list-cover';
    coverWrap.append(cover, read);

    const mainCol = document.createElement('div');
    mainCol.className = 'top100-list-main';
    const titleEl = document.createElement('h4');
    titleEl.className = 'top100-list-title';
    titleEl.textContent = title;
    mainCol.append(titleEl, createDescription(), createPills());

    const statsCol = document.createElement('div');
    statsCol.className = 'top100-list-stats';
    statsCol.innerHTML = `
      <span class="top100-list-score">${item.rating > 0 ? `★ ${escapeHtml(ratingText)}` : '—'}</span>
      <span class="top100-list-sub">${escapeHtml([formatLabel(item.format_type), countText].filter(Boolean).join(' · ') || '—')}</span>
      <span class="top100-list-sub">${escapeHtml([item.release_year, statusLabel(item.status)].filter(Boolean).join(' · '))}</span>
    `;
    card.append(rankEl, coverWrap, mainCol, statsCol);
  }

  applyElementCoverPalette(img, card);
  return card;
}

function renderSectionItems(sectionEl, secState) {
  const listEl = sectionEl.querySelector('.top100-results');
  if (!listEl) return;
  const token = ++chunkTokens[secState.category];
  hideTooltip();

  if (secState.loading && !secState.data) {
    listEl.className = 'top100-results top100-results--state';
    listEl.innerHTML = `<div class="loading-spinner"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> ${escapeHtml(tr('top100.loading', '리디북스 TOP 100 데이터를 불러오는 중...'))}</div>`;
    return;
  }
  if (secState.error && !secState.data) {
    listEl.className = 'top100-results top100-results--state';
    listEl.innerHTML = `<p class="top100-empty">${escapeHtml(secState.error)}</p>`;
    return;
  }

  const filtered = filterItems(secState);
  listEl.className = `top100-results top100-results--${secState.viewMode}`;
  listEl.replaceChildren();

  if (!filtered.length) {
    const emptyKey = secState.data?.refreshing
      ? tr('top100.collecting', '오늘의 랭킹 데이터를 수집하는 중입니다. 잠시 후 자동으로 표시됩니다.')
      : (secState.data?.items?.length
        ? tr('top100.no_filter_matches', '선택한 필터 조건에 맞는 작품이 없습니다.')
        : tr('top100.no_library_matches', '리디북스 TOP 100 중 내 라이브러리에 보유한 작품이 없습니다.'));
    listEl.innerHTML = `<p class="top100-empty">${escapeHtml(emptyKey)}</p>`;
    return;
  }

  const CHUNK = 24;
  const firstFrag = document.createDocumentFragment();
  const limit = Math.min(CHUNK, filtered.length);
  for (let i = 0; i < limit; i += 1) {
    firstFrag.appendChild(createItemNode(filtered[i], secState.viewMode));
  }
  listEl.appendChild(firstFrag);

  if (filtered.length > CHUNK) {
    let cursor = CHUNK;
    const appendChunk = () => {
      if (token !== chunkTokens[secState.category] || !listEl.isConnected) return;
      const end = Math.min(cursor + CHUNK, filtered.length);
      const frag = document.createDocumentFragment();
      for (let i = cursor; i < end; i += 1) {
        frag.appendChild(createItemNode(filtered[i], secState.viewMode));
      }
      listEl.appendChild(frag);
      cursor = end;
      if (cursor < filtered.length) requestAnimationFrame(appendChunk);
    };
    requestAnimationFrame(appendChunk);
  }
}

function populateSelectOptions(selectEl, defaultLabel, optionsHtml) {
  if (!selectEl) return;
  const current = selectEl.value;
  selectEl.innerHTML = `<option value="">${escapeHtml(defaultLabel)}</option>${optionsHtml}`;
  selectEl.value = current;
  if (selectEl.value !== current) selectEl.value = '';
}

function updateSectionFiltersUi(sectionEl, secState) {
  const all = tr('top100.filter_all', '전체');
  const facets = secState.data?.facets || { genres: [], tags: [], years: [] };
  const taxSelect = sectionEl.querySelector('[data-top100-filter="taxonomy"]');
  const yearSelect = sectionEl.querySelector('[data-top100-filter="year"]');
  const genresGroup = (facets.genres || []).length
    ? `<optgroup label="${escapeHtml(tr('filter.tab_genres', '장르'))}">${facets.genres.map((g) => `<option value="g:${escapeHtml(g)}">${escapeHtml(g)}</option>`).join('')}</optgroup>`
    : '';
  const tagsGroup = (facets.tags || []).length
    ? `<optgroup label="${escapeHtml(tr('filter.tab_tags', '태그'))}">${facets.tags.map((t) => `<option value="t:${escapeHtml(t)}">#${escapeHtml(t)}</option>`).join('')}</optgroup>`
    : '';
  populateSelectOptions(taxSelect, all, genresGroup + tagsGroup);
  populateSelectOptions(
    yearSelect,
    all,
    (facets.years || []).map((y) => `<option value="${escapeHtml(y)}">${escapeHtml(y)}</option>`).join(''),
  );

  const dateBadge = sectionEl.querySelector('.top100-snapshot-date');
  if (dateBadge) {
    const snapDate = secState.data?.snapshot_date;
    dateBadge.textContent = snapDate
      ? tr('top100.snapshot_label', '리디북스 기준 · {date} 00:00', { date: snapDate })
      : tr('top100.source_label', '리디북스 기준 · 매일 00:00 갱신');
  }

  // Novel webnovel format supports weekly/monthly only
  const steadyBtn = sectionEl.querySelector('[data-top100-period="steady"]');
  if (steadyBtn && secState.category === 'novel') {
    const isWebnovel = secState.format === 'webnovel';
    steadyBtn.disabled = isWebnovel;
    steadyBtn.title = isWebnovel ? tr('top100.webnovel_no_steady', '웹소설은 주간/월간만 지원합니다') : '';
  }
}

function renderSectionShell(sectionEl, secState) {
  const all = tr('top100.filter_all', '전체');
  const isNovel = secState.category === 'novel';
  const title = isNovel ? tr('top100.novel_title', '소설 TOP 100') : tr('top100.comics_title', '만화 TOP 100');
  const icon = isNovel ? 'fa-solid fa-book-open' : 'fa-solid fa-trophy';
  const periods = [
    ['weekly', tr('top100.period_weekly', '주간')],
    ['monthly', tr('top100.period_monthly', '월간')],
    ['steady', tr('top100.period_steady', '스테디셀러')],
  ];

  sectionEl.innerHTML = `
    <div class="section-header top100-header">
      <div class="top100-title-wrap">
        <h3 class="section-title"><i class="${icon}" aria-hidden="true"></i> <span>${escapeHtml(title)}</span></h3>
        <span class="top100-snapshot-date">${escapeHtml(tr('top100.source_label', '리디북스 기준 · 매일 00:00 갱신'))}</span>
      </div>
      <div class="top100-header-controls">
        <div class="top100-period-tabs" role="tablist" aria-label="${escapeHtml(title)}">
          ${periods.map(([p, lbl]) => `<button type="button" class="top100-period-btn${secState.period === p ? ' is-active' : ''}" data-top100-period="${p}" aria-pressed="${secState.period === p}">${escapeHtml(lbl)}</button>`).join('')}
        </div>
        <div class="top100-view-modes" role="group" aria-label="${escapeHtml(tr('top100.view_mode_label', '보기 방식'))}">
          <button type="button" class="top100-view-btn${secState.viewMode === 'grid' ? ' is-active' : ''}" data-top100-view="grid" title="${escapeHtml(tr('top100.view_grid', '바둑판형'))}" aria-label="${escapeHtml(tr('top100.view_grid', '바둑판형'))}" aria-pressed="${secState.viewMode === 'grid'}"></button>
          <button type="button" class="top100-view-btn${secState.viewMode === 'card' ? ' is-active' : ''}" data-top100-view="card" title="${escapeHtml(tr('top100.view_card', '카드형 (설명 포함)'))}" aria-label="${escapeHtml(tr('top100.view_card', '카드형 (설명 포함)'))}" aria-pressed="${secState.viewMode === 'card'}"></button>
          <button type="button" class="top100-view-btn${secState.viewMode === 'list' ? ' is-active' : ''}" data-top100-view="list" title="${escapeHtml(tr('top100.view_list', '리스트 형식'))}" aria-label="${escapeHtml(tr('top100.view_list', '리스트 형식'))}" aria-pressed="${secState.viewMode === 'list'}"></button>
        </div>
        ${isTop100Admin() ? `
        <button type="button" class="top100-refresh-btn${manualRefreshing ? ' is-refreshing' : ''}" data-top100-refresh title="${escapeHtml(tr('top100.manual_refresh', '수동 갱신'))}" aria-label="${escapeHtml(tr('top100.manual_refresh', '수동 갱신'))}"${manualRefreshing ? ' disabled' : ''}>
          <i class="fa-solid fa-rotate-right${manualRefreshing ? ' fa-spin' : ''}" aria-hidden="true"></i>
          <span>${escapeHtml(tr(manualRefreshing ? 'top100.refreshing' : 'top100.manual_refresh', manualRefreshing ? '갱신 중...' : '수동 갱신'))}</span>
        </button>` : ''}
      </div>
    </div>
    ${isTop100Admin() ? `<div class="top100-refresh-progress" data-top100-progress hidden>
      <p role="status"></p>
      <progress aria-label="${escapeHtml(tr('top100.progress_label', '순위 갱신 진행률'))}"></progress>
    </div>` : ''}
    <div class="top100-filter-bar">
      <label class="top100-filter-field top100-search-field">
        <span>${escapeHtml(tr('top100.filter_search', '검색'))}</span>
        <span class="top100-search-box">
          <i class="fa-solid fa-magnifying-glass" aria-hidden="true"></i>
          <input type="search" class="top100-filter-input" data-top100-filter="q" value="${escapeHtml(secState.filters.q)}" placeholder="${escapeHtml(tr('top100.search_placeholder', '작품 제목 또는 작가'))}">
        </span>
      </label>
      <label class="top100-filter-field">
        <span>${escapeHtml(tr('top100.filter_genre_tag', '장르 및 태그'))}</span>
        <select class="top100-filter-select" data-top100-filter="taxonomy"><option value="">${escapeHtml(all)}</option></select>
      </label>
      <label class="top100-filter-field">
        <span>${escapeHtml(tr('top100.filter_year', '연도'))}</span>
        <select class="top100-filter-select" data-top100-filter="year"><option value="">${escapeHtml(all)}</option></select>
      </label>
      ${isNovel ? `
      <label class="top100-filter-field">
        <span>${escapeHtml(tr('top100.filter_format', '포맷'))}</span>
        <select class="top100-filter-select" data-top100-filter="format">
          <option value="all"${secState.format === 'all' ? ' selected' : ''}>${escapeHtml(all)}</option>
          <option value="lightnovel"${secState.format === 'lightnovel' ? ' selected' : ''}>${escapeHtml(tr('top100.format_lightnovel', '라이트노벨'))}</option>
          <option value="webnovel"${secState.format === 'webnovel' ? ' selected' : ''}>${escapeHtml(tr('top100.format_webnovel', '웹소설'))}</option>
        </select>
      </label>` : ''}
      <label class="top100-filter-field">
        <span>${escapeHtml(tr('top100.filter_status', '연재 상태'))}</span>
        <select class="top100-filter-select" data-top100-filter="status">
          <option value="">${escapeHtml(all)}</option>
          <option value="ongoing"${secState.filters.status === 'ongoing' ? ' selected' : ''}>${escapeHtml(tr('top100.status_ongoing', '연재 중'))}</option>
          <option value="completed"${secState.filters.status === 'completed' ? ' selected' : ''}>${escapeHtml(tr('top100.status_completed', '완결'))}</option>
        </select>
      </label>
    </div>
    <div class="top100-results top100-results--${secState.viewMode}"></div>
  `;

  sectionEl.querySelectorAll('.top100-view-btn').forEach((btn) => {
    btn.appendChild(svgViewIcon(btn.dataset.top100View));
  });
}

async function fetchCategoryData(category, { force = false } = {}) {
  const secState = sectionState[category];
  if (!secState) return;
  if (category === 'novel' && secState.format === 'webnovel' && secState.period === 'steady') {
    secState.period = 'weekly';
    writeStored(STORAGE_PERIOD_PREFIX + 'novel', 'weekly');
  }
  const cacheKey = `${activeLibraryType}:${category}:${secState.period}:${secState.format}`;
  if (!force && fetchCache.has(cacheKey)) {
    secState.data = fetchCache.get(cacheKey);
    secState.loading = false;
    secState.error = '';
    const sectionEl = rootEl?.querySelector(`[data-top100-category="${category}"]`);
    if (sectionEl) {
      updateSectionFiltersUi(sectionEl, secState);
      renderSectionItems(sectionEl, secState);
    }
    return;
  }

  secState.loading = true;
  secState.error = '';
  const sectionEl = rootEl?.querySelector(`[data-top100-category="${category}"]`);
  if (sectionEl) renderSectionItems(sectionEl, secState);

  try {
    const params = new URLSearchParams({
      library_type: activeLibraryType,
      category,
      period: secState.period,
      format: secState.format,
    });
    const res = await fetch(`/api/dashboard/top100?${params}`, { cache: 'no-store' });
    const data = await res.json();
    if (!res.ok || !data.success) {
      throw new Error(data.error || tr('top100.load_failed', 'TOP 100 데이터를 불러오지 못했습니다.'));
    }
    secState.data = data;
    secState.loading = false;
    if (!data.refreshing) {
      fetchCache.set(cacheKey, data);
    } else if (!secState.refreshingTimer) {
      secState.refreshingTimer = setTimeout(() => {
        secState.refreshingTimer = null;
        if (rootEl && !rootEl.hidden) fetchCategoryData(category, { force: true });
      }, 4000);
    }
  } catch (err) {
    secState.loading = false;
    secState.error = err?.message || tr('top100.load_failed', 'TOP 100 데이터를 불러오지 못했습니다.');
  }

  const targetSection = rootEl?.querySelector(`[data-top100-category="${category}"]`);
  if (targetSection) {
    updateSectionFiltersUi(targetSection, secState);
    renderSectionItems(targetSection, secState);
  }
}

function bindRootEvents(root) {
  let searchTimer = null;

  root.addEventListener('click', async (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;

    const refreshBtn = target.closest('[data-top100-refresh]');
    if (refreshBtn) {
      if (!isTop100Admin() || manualRefreshing) return;
      const sectionEl = refreshBtn.closest('[data-top100-category]');
      const category = sectionEl?.dataset.top100Category || activeCategory;
      const secState = sectionState[category];
      if (!secState) return;
      manualRefreshing = true;
      refreshProgress = { status: 'running' };
      paintRefreshProgress();
      checkRefresh({ start: true, category, secState });
      return;
    }

    const periodBtn = target.closest('[data-top100-period]');
    if (periodBtn && !periodBtn.disabled) {
      const sectionEl = periodBtn.closest('[data-top100-category]');
      const category = sectionEl?.dataset.top100Category;
      const secState = sectionState[category];
      if (!secState) return;
      secState.period = periodBtn.dataset.top100Period;
      writeStored(STORAGE_PERIOD_PREFIX + category, secState.period);
      sectionEl.querySelectorAll('[data-top100-period]').forEach((b) => {
        const active = b.dataset.top100Period === secState.period;
        b.classList.toggle('is-active', active);
        b.setAttribute('aria-pressed', String(active));
      });
      await fetchCategoryData(category);
      return;
    }

    const viewBtn = target.closest('[data-top100-view]');
    if (viewBtn) {
      const sectionEl = viewBtn.closest('[data-top100-category]');
      const category = sectionEl?.dataset.top100Category;
      const secState = sectionState[category];
      if (!secState) return;
      secState.viewMode = viewBtn.dataset.top100View;
      writeStored(STORAGE_VIEW_PREFIX + category, secState.viewMode);
      sectionEl.querySelectorAll('[data-top100-view]').forEach((b) => {
        const active = b.dataset.top100View === secState.viewMode;
        b.classList.toggle('is-active', active);
        b.setAttribute('aria-pressed', String(active));
      });
      renderSectionItems(sectionEl, secState);
      return;
    }

    const open = target.closest('[data-top100-open]');
    const read = target.closest('[data-top100-read]');
    const card = (open || read)?.closest('.top100-item');
    if (card?._top100Item) {
      hideTooltip();
      const item = card._top100Item;
      if (item.db_type && state.currentLibraryType !== item.db_type) {
        await window.switchLibraryType?.(item.db_type, { skipRefresh: true });
      }
      if (read) window.resumeSeries?.(event, item.series_name, item.library_id, item.id);
      else window.openBookDetail?.(event, item.series_name, item.library_id, item.id, item.display_title);
    }
  });

  root.addEventListener('input', (event) => {
    const input = event.target.closest('[data-top100-filter="q"]');
    if (!input) return;
    const sectionEl = input.closest('[data-top100-category]');
    const secState = sectionState[sectionEl?.dataset.top100Category];
    if (!secState) return;
    secState.filters.q = input.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => renderSectionItems(sectionEl, secState), 120);
  });

  root.addEventListener('change', async (event) => {
    const select = event.target.closest('[data-top100-filter]');
    if (!select) return;
    const sectionEl = select.closest('[data-top100-category]');
    const category = sectionEl?.dataset.top100Category;
    const secState = sectionState[category];
    if (!secState) return;
    const kind = select.dataset.top100Filter;
    if (kind === 'format') {
      secState.format = select.value || 'all';
      writeStored(STORAGE_FORMAT_KEY, secState.format);
      const steadyBtn = sectionEl.querySelector('[data-top100-period="steady"]');
      if (steadyBtn && category === 'novel') {
        const isWebnovel = secState.format === 'webnovel';
        steadyBtn.disabled = isWebnovel;
        steadyBtn.title = isWebnovel ? tr('top100.webnovel_no_steady', '웹소설은 주간/월간만 지원합니다') : '';
      }
      if (secState.format === 'webnovel' && secState.period === 'steady') {
        secState.period = 'weekly';
        writeStored(STORAGE_PERIOD_PREFIX + 'novel', 'weekly');
        sectionEl.querySelectorAll('[data-top100-period]').forEach((b) => {
          const active = b.dataset.top100Period === 'weekly';
          b.classList.toggle('is-active', active);
          b.setAttribute('aria-pressed', String(active));
        });
      }
      await fetchCategoryData(category);
      return;
    }
    secState.filters[kind] = select.value;
    renderSectionItems(sectionEl, secState);
  });

  root.addEventListener('pointerover', (event) => {
    if (event.pointerType && event.pointerType !== 'mouse') return;
    const card = event.target.closest('.top100-item--grid');
    if (!card || card === tooltipTarget || !card._top100Item) return;
    showTooltip(card, card._top100Item);
  });

  root.addEventListener('pointerout', (event) => {
    if (!tooltipTarget) return;
    const related = event.relatedTarget instanceof Element ? event.relatedTarget : null;
    if (!related || !tooltipTarget.contains(related)) {
      const nextCard = related?.closest?.('.top100-item--grid');
      if (nextCard && nextCard._top100Item) showTooltip(nextCard, nextCard._top100Item);
      else hideTooltip();
    }
  });

  root.addEventListener('focusin', (event) => {
    const card = event.target.closest('.top100-item--grid');
    if (card && card._top100Item) showTooltip(card, card._top100Item);
  });

  root.addEventListener('focusout', (event) => {
    const related = event.relatedTarget instanceof Element ? event.relatedTarget : null;
    if (!related || !root.contains(related)) hideTooltip();
  });

  document.querySelector('.library-main-content')?.addEventListener('scroll', hideTooltip, { passive: true });
  window.addEventListener('kiwiki:view-changing', hideTooltip);
  window.addEventListener('kiwiki_language_changed', () => {
    if (!rootEl || rootEl.hidden) return;
    renderAllShells();
    for (const cat of ['comics', 'novel']) {
      const el = rootEl.querySelector(`[data-top100-category="${cat}"]`);
      if (el) {
        updateSectionFiltersUi(el, sectionState[cat]);
        renderSectionItems(el, sectionState[cat]);
      }
    }
  });
}

function renderAllShells() {
  if (!rootEl) return;
  for (const cat of ['comics', 'novel']) {
    const el = rootEl.querySelector(`[data-top100-category="${cat}"]`);
    if (el && !el.childElementCount) {
      renderSectionShell(el, sectionState[cat]);
    } else if (el && el.dataset.renderedLang !== String(window.i18n?.currentLang || 'ko')) {
      renderSectionShell(el, sectionState[cat]);
    }
    if (el) el.dataset.renderedLang = String(window.i18n?.currentLang || 'ko');
  }
}

export async function openTop100Page(category = 'comics', targetType = 'general') {
  activeCategory = category === 'novel' ? 'novel' : 'comics';
  activeLibraryType = targetType === 'adult' ? 'adult' : targetType === 'general' ? 'general' : targetType;
  const host = ensureRootPlacement();
  if (!host || host.hidden) return;
  renderAllShells();
  paintRefreshProgress();
  await fetchCategoryData(activeCategory);
  if (isTop100Admin()) checkRefresh();
}

export async function refreshDashboardTop100(targetType = 'general') {
  return openTop100Page(activeCategory, targetType);
}
