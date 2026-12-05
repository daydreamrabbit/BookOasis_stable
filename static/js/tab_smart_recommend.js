/* tab_smart_recommend.js - 최근 읽은 시리즈 기준 장르/태그 겹침 "스마트 추천" UI 렌더러 */
import { state } from './state.js';
import * as api from './api.js';
import { createBookCard } from './ui.js';
import { openBookDetail } from './modal.js';
import { getBookCoverSrc, handleCoverError } from './cover_fallback.js';
import { buildRowNavButtonsHtml } from './scrollable_row_nav.js';
import {
  escapeHtml, renderState, focusStateAction, isSessionEnded, sessionEndedState, errorReference, stripErrorReference,
} from './app_state.js';

const RECENT_TAB_COUNT = 8;

let activeSeriesKey = null;

// 가장 최근에 연 스마트 추천 화면과 가장 최근에 고른 기준 작품. 사용자가 기준 작품이나 메뉴를 빠르게
// 바꾸면 앞서 보낸 요청의 응답이 늦게 와도 지금 화면을 덮지 않도록 번호로 걸러 낸다.
// 번호 검사는 그대로 두고, 더는 필요 없는 읽기 요청은 AbortController로 끊어 서버와 네트워크를 아낀다.
let viewSerial = 0;
let viewController = null;
let selectionSerial = 0;
let selectionController = null;

function newController() {
  return typeof AbortController === 'function' ? new AbortController() : null;
}

// 스마트 추천 메뉴를 떠날 때(tab_media_library.js의 selectCategory) 부른다. 기다리던 기록·추천 요청을 끊고,
// 번호를 올려 그사이 도착한 응답도 다른 화면을 건드리지 않게 한다.
export function cancelSmartRecommendRequests() {
  viewSerial += 1;
  selectionSerial += 1;
  viewController?.abort();
  viewController = null;
  selectionController?.abort();
  selectionController = null;
}

function seriesKey(item) {
  return `${item.library_id}::${item.series_name}`;
}

const currentDbType = () => state.currentLibraryType || 'general';

function isAbortError(error) {
  return error?.name === 'AbortError';
}

// 서버에 닿지 못한 실패: fetch가 던진 TypeError, 또는 공통 요청 함수가 돌려줄 network_error·timeout.
function isNetworkFailure(failure) {
  if (!failure || typeof failure !== 'object') return false;
  if (failure instanceof TypeError) return true;
  return failure.error_code === 'network_error' || failure.error_code === 'timeout';
}

// 서버가 보낸 번역된 안내(끝의 문의 번호는 뗀다). 던져진 오류(Error)의 메시지는 번역되지 않은
// 브라우저 문구라서 보여 주지 않는다. 화면에는 textContent로만 들어간다(app_state.js detailText).
function serverFailureText(failure, reference) {
  if (!failure || typeof failure !== 'object' || failure instanceof Error) return '';
  return typeof failure.error === 'string' ? stripErrorReference(failure.error, reference) : '';
}

// 실패 안내: 무엇을 못 했는지, 서버가 보낸 까닭, 문의 번호, '다시 시도'. 로그인이 풀렸으면 '다시 로그인'만 준다.
// api.js가 실패를 던지든(TypeError, SyntaxError) 실패 본문을 돌려주든({success:false, error, error_code, error_id})
// 같은 모양으로 보여 준다.
function failureState(failure, { titleKey, retry }) {
  if (isSessionEnded(failure)) return sessionEndedState();
  const reference = errorReference(failure);
  const network = isNetworkFailure(failure);
  const detailText = network ? '' : serverFailureText(failure, reference);
  return {
    kind: 'error',
    titleKey,
    detailText,
    descKey: network ? 'smart_recommend.network_failed' : (detailText ? '' : 'common.try_again_later'),
    reference,
    actions: [{ id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true, onClick: retry }],
  };
}

// 누른 버튼이 다시 그려져 사라졌거나 초점이 어디에도 없을 때만 초점을 옮긴다.
function focusIfFree(target) {
  const active = document.activeElement;
  if (target?.isConnected && (!active || active === document.body || !active.isConnected)) {
    target.focus({ preventScroll: true });
  }
}

export async function renderSmartRecommendView() {
  viewSerial += 1;
  const serial = viewSerial;
  // 앞 화면이 기다리던 기록 요청은 끊고, 기다리던 추천 응답은 번호로 버린다.
  viewController?.abort();
  const controller = newController();
  viewController = controller;
  selectionSerial += 1;
  // 앞 화면에서 고른 기준 작품의 추천 요청도 끊는다.
  selectionController?.abort();
  selectionController = null;
  const dbType = currentDbType();

  const container = document.getElementById('books-list-container');
  const indicator = document.getElementById('current-category-indicator');
  const countBadge = document.getElementById('library-total-count');
  const scrollSpinner = document.getElementById('infinite-scroll-spinner');
  if (scrollSpinner) scrollSpinner.style.display = 'none';

  if (indicator) indicator.innerText = i18n.t('smart_recommend.title');
  if (countBadge) countBadge.innerText = '';

  if (!container) return;
  container.innerHTML = `
    <div class="smart-rec-page">
      <div id="smart-rec-tabs" class="smart-rec-tabs-bar"></div>
      <div id="smart-rec-body"></div>
    </div>
  `;
  const tabsEl = container.querySelector('#smart-rec-tabs');
  const bodyEl = container.querySelector('#smart-rec-body');
  renderState(tabsEl, { kind: 'loading', compact: true, titleKey: 'smart_recommend.loading' });

  // 응답이 왔을 때 이 화면이 아직 보여 줄 화면인지: 더 새로 연 화면이 없고, 스마트 추천 메뉴에 머물러 있고,
  // 서재 종류가 같고, 그릴 자리가 아직 문서에 붙어 있어야 한다.
  const view = {
    dbType,
    tabsEl,
    bodyEl,
    isCurrent: () => serial === viewSerial
      && state.currentLibraryId === 'smart_rec'
      && currentDbType() === dbType
      && bodyEl.isConnected,
  };

  let data;
  try {
    data = await api.fetchReadingHistory(dbType, { signal: controller?.signal });
  } catch (error) {
    if (isAbortError(error) || !view.isCurrent()) return;
    console.warn('[SmartRecommend] 최근 기록 조회 오류:', error);
    showViewFailure(view, error);
    return;
  }
  if (!view.isCurrent()) return;
  if (!data?.success) {
    showViewFailure(view, data);
    return;
  }

  const recentSeries = [];
  const seen = new Set();
  for (const item of (data.books || [])) {
    const key = seriesKey(item);
    if (seen.has(key)) continue;
    seen.add(key);
    recentSeries.push(item);
    if (recentSeries.length >= RECENT_TAB_COUNT) break;
  }

  if (recentSeries.length === 0) {
    tabsEl.replaceChildren();
    bodyEl.innerHTML = `
      <div class="smart-rec-empty-state" role="status">
        <i class="fa-solid fa-wand-magic-sparkles smart-rec-empty-state-icon" aria-hidden="true"></i>
        <h4 class="smart-rec-empty-state-title" data-i18n="smart_recommend.no_history_title">${escapeHtml(i18n.t('smart_recommend.no_history_title'))}</h4>
        <p class="smart-rec-empty-state-desc" data-i18n="smart_recommend.no_history_desc">${escapeHtml(i18n.t('smart_recommend.no_history_desc'))}</p>
      </div>
    `;
    return;
  }

  activeSeriesKey = seriesKey(recentSeries[0]);
  renderTabs(view, recentSeries);
  // '다시 시도'로 다시 연 경우 누른 버튼이 사라졌으므로 고른 작품 버튼으로 초점을 옮긴다.
  focusIfFree(tabsEl.querySelector('.smart-rec-tab.active'));
  await renderRecommendationsFor(view, recentSeries[0]);
}

// 최근 기록을 읽지 못했을 때: 기준 작품 줄을 비우고 본문 자리에 안내와 '다시 시도'를 둔다.
function showViewFailure(view, failure) {
  view.tabsEl.replaceChildren();
  const block = renderState(view.bodyEl, failureState(failure, {
    titleKey: 'smart_recommend.history_failed_title',
    retry: () => renderSmartRecommendView(),
  }));
  focusStateAction(block);
}

// 기준 작품 버튼 줄. 이름·표지 주소는 서버 값이므로 DOM으로 만들어 글자와 속성 값으로만 넣는다.
// 작품을 바꿔도 버튼을 다시 만들지 않고 고른 표시(active, aria-pressed)만 옮겨 초점이 그대로 남는다.
function renderTabs(view, recentSeries) {
  const { tabsEl } = view;
  const buttons = recentSeries.map((item) => {
    const key = seriesKey(item);
    const title = item.series_alias || item.series_name || '';
    const format = item.file_format || '';
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'smart-rec-tab';
    button.dataset.key = key;
    const img = document.createElement('img');
    img.className = 'smart-rec-tab-cover';
    // 이름은 옆 글자로 읽히므로 표지는 꾸밈 그림으로 둔다.
    img.alt = '';
    img.dataset.title = title;
    img.dataset.format = format;
    img.addEventListener('error', () => handleCoverError(img, title, format), { once: true });
    img.src = getBookCoverSrc({
      coverImage: item.cover_image,
      title,
      format: item.file_format,
      seed: item.id || item.representative_book_id || title
    });
    const label = document.createElement('span');
    label.className = 'smart-rec-tab-title';
    label.textContent = title;
    button.append(img, label);
    button.addEventListener('click', () => {
      if (key === activeSeriesKey || !view.isCurrent()) return;
      activeSeriesKey = key;
      markActiveTab(tabsEl);
      renderRecommendationsFor(view, item);
    });
    return button;
  });
  tabsEl.replaceChildren(...buttons);
  markActiveTab(tabsEl);
}

function markActiveTab(tabsEl) {
  tabsEl.querySelectorAll('.smart-rec-tab').forEach((button) => {
    const active = button.dataset.key === activeSeriesKey;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
}

async function renderRecommendationsFor(view, seriesItem) {
  if (!view.isCurrent()) return;
  selectionSerial += 1;
  const selection = selectionSerial;
  const isCurrent = () => selection === selectionSerial && view.isCurrent();
  // 다른 기준 작품을 고르면 앞 작품의 추천·플러그인 섹션 요청을 끊는다.
  selectionController?.abort();
  const controller = newController();
  selectionController = controller;
  const signal = controller?.signal;
  const { bodyEl, dbType } = view;
  renderState(bodyEl, { kind: 'loading', titleKey: 'smart_recommend.loading' });

  const retry = () => {
    // '다시 시도'는 곧 사라지므로 이 추천의 기준 작품 버튼으로 초점을 먼저 옮긴다.
    view.tabsEl.querySelector('.smart-rec-tab.active')?.focus({ preventScroll: true });
    renderRecommendationsFor(view, seriesItem);
  };
  const showFailure = (failure) => {
    focusStateAction(renderState(bodyEl, failureState(failure, { titleKey: 'smart_recommend.load_failed_title', retry })));
  };

  let data;
  let pluginData;
  try {
    [data, pluginData] = await Promise.all([
      api.fetchSmartRecommendations(dbType, seriesItem.series_name, seriesItem.library_id, { signal }),
      api.fetchSmartRecommendWidgets(dbType, seriesItem.series_name, seriesItem.library_id, { signal }).catch(() => ({ success: false })),
    ]);
  } catch (error) {
    if (isAbortError(error) || !isCurrent()) return;
    console.warn('[SmartRecommend] 추천 조회 오류:', error);
    showFailure(error);
    return;
  }
  // 그사이 다른 기준 작품을 고르거나 화면을 떠났다면 이 응답은 버린다.
  if (!isCurrent()) return;
  if (!data?.success) {
    showFailure(data);
    return;
  }

  const sections = [];
  // 플러그인이 붙이는 섹션(예: 공식 연관작)을 코어 기본 섹션보다 먼저 배치.
  // 아이템 스키마는 detail_sidebar_widget과 동일(book_id/cover) - buildSection이 기대하는
  // 형태(id/cover_image)로 맞춰준다.
  if (pluginData && pluginData.success && Array.isArray(pluginData.widgets)) {
    pluginData.widgets.forEach((widget) => {
      const items = (widget.items || []).map((item) => ({
        id: item.book_id,
        series_name: item.series_name || item.title,
        library_id: item.library_id,
        file_format: item.file_format,
        cover_image: item.cover,
      }));
      if (items.length === 0) return;
      const rowId = `smart-rec-plugin-${String(widget.id ?? '').replace(/[^A-Za-z0-9_-]/g, '_')}`;
      sections.push(buildSection(rowId, { text: String(widget.title ?? '') }, 'fa-puzzle-piece', items, false));
    });
  }
  const genre = Array.isArray(data.genre) ? data.genre : [];
  const tags = Array.isArray(data.tags) ? data.tags : [];
  const author = Array.isArray(data.author) ? data.author : [];

  // 기준 작품을 지금 서재에서 읽을 수 없거나 비슷한 작품이 없으면 서버는 200과 빈 목록을 준다.
  // 오류가 아니므로 세 칸의 '부족합니다' 대신 한 번에 알아볼 수 있는 빈 상태를 보여 준다.
  if (sections.length === 0 && genre.length === 0 && tags.length === 0 && author.length === 0) {
    renderState(bodyEl, {
      kind: 'empty',
      icon: 'fa-wand-magic-sparkles',
      titleKey: 'smart_recommend.no_results_title',
      descKey: 'smart_recommend.no_results_desc',
    });
    return;
  }

  sections.push(buildSection('smart-rec-genre', { key: 'smart_recommend.similar_genre' }, 'fa-tags', genre, data.genre_is_fallback));
  sections.push(buildSection('smart-rec-tags', { key: 'smart_recommend.similar_tags' }, 'fa-hashtag', tags, data.tags_is_fallback));
  sections.push(buildSection('smart-rec-author', { key: 'smart_recommend.same_author' }, 'fa-feather-pointed', author, false));
  bodyEl.replaceChildren(...sections);
}

// 앱 문구는 data-i18n으로 달아 언어를 바꾸면 i18n.translateDOM()이 다시 번역한다.
function translatedText(key, className = '', tag = 'span') {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.setAttribute('data-i18n', key);
  element.textContent = i18n.t(key);
  return element;
}

// title: { key } 앱 문구(번역 키) 또는 { text } 플러그인이 정한 이름(글자로만 넣는다).
function buildSection(rowId, title, iconClass, items, isFallback) {
  const section = document.createElement('div');
  section.className = 'smart-rec-section';

  const heading = document.createElement('div');
  heading.className = 'smart-rec-section-header';
  const titleEl = document.createElement('h3');
  titleEl.className = 'smart-rec-section-title';
  const icon = document.createElement('i');
  icon.className = `fa-solid ${iconClass}`;
  icon.setAttribute('aria-hidden', 'true');
  titleEl.append(icon, ' ');
  if (title.key) titleEl.append(translatedText(title.key));
  else titleEl.append(document.createTextNode(title.text || ''));
  if (isFallback) titleEl.append(translatedText('smart_recommend.fallback_note', 'smart-rec-fallback-note'));
  heading.appendChild(titleEl);
  heading.insertAdjacentHTML('beforeend', buildRowNavButtonsHtml(rowId, escapeHtml(i18n.t('common.prev')), escapeHtml(i18n.t('common.next'))));
  heading.querySelectorAll('.btn-nav-arrow').forEach((button, index) => {
    button.type = 'button';
    button.setAttribute('data-i18n-title', index === 0 ? 'common.prev' : 'common.next');
    button.querySelector('i')?.setAttribute('aria-hidden', 'true');
  });
  section.appendChild(heading);

  if (items.length === 0) {
    heading.querySelector('.section-nav-btns').classList.add('section-nav-btns--hidden');
    section.appendChild(translatedText('smart_recommend.empty', 'smart-rec-section-empty', 'div'));
    return section;
  }

  const row = document.createElement('div');
  row.className = 'dashboard-row-container';
  row.id = rowId;

  items.forEach((item) => {
    const card = createBookCard({
      id: item.id,
      representative_book_id: item.id,
      series_name: item.series_name,
      cover_image: item.cover_image,
      file_format: item.file_format,
      library_id: item.library_id,
    }, {
      onPrimaryClick: (e) => openBookDetail(e, item.series_name, item.library_id ?? 'all', item.id, item.series_name),
    });
    row.appendChild(card);
  });

  section.appendChild(row);
  return section;
}
