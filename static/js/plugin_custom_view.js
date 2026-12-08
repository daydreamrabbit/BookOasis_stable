// static/js/plugin_custom_view.js – 카테고리 레벨 플러그인 전용 풀페이지 뷰포트 마운트 오케스트레이터
import { state } from './state.js';
import { withPluginGlobals } from './utils/script_loader.js';
import { switchActiveView } from './view_manager.js';
import { updateCurrentCategoryIndicator } from './category_indicator.js';
import { bindImageFallback, safeImageUrl, safeLinkUrl } from './utils/safe_html.js';
import { errorReference, renderState, stripErrorReference } from './app_state.js';

function escapeHtml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

const tr = (key, values = {}) => window.i18n?.t?.(key, values) ?? key;

// 번들이 없는 플러그인의 기본 화면(통계·항목 격자)은 받은 데이터로 그린다. 언어를 바꾸면 다시 받지 않고
// 마지막으로 그린 재료로 다시 그린다. 불러오는 중·실패 안내는 data-i18n이라 언어 팩이 바로 바꾼다.
let lastBuiltInView = null;

// 부문/카테고리를 빠르게 연속 전환하면 먼저 연 플러그인 화면의 비동기 로딩이 나중에
// 끝나면서, 이미 다른 화면으로 넘어간 컨테이너를 낡은 내용으로 덮어쓸 수 있다.
// static/js/dashboard.js의 dashboardLoadToken과 동일한 관례로 방지한다.
let pluginViewLoadToken = 0;

// 플러그인 번들의 <style>은 숨은 화면 상자 안에 있어도 문서 전체에 적용된다. 그대로 두면 홈 같은 다른 화면의
// 모양까지 바꾸므로, 다른 화면으로 가면 화면을 비운다. 상세는 닫으면 이 화면으로 돌아오므로
// (detail/index.js getReturnViewName) 본문은 남기고 스타일만 끄며, 돌아오면 다시 켠다.
function setBundleStylesEnabled(container, enabled) {
  container?.querySelectorAll('style[id^="plugin-custom-style-"]').forEach((style) => { style.disabled = !enabled; });
}

// 번들 script.js가 정리 함수를 돌려주면(Promise로 돌려줘도 된다) 화면을 비우거나 다른 플러그인 화면으로
// 바꿀 때 한 번 부른다. 타이머·문서 전체 리스너처럼 화면을 떠나도 남는 것은 번들이 이 함수에서 거둔다.
// 상세로 갔다 돌아오는 동안에는 같은 화면이 이어지므로 부르지 않는다.
let mountedBundle = null;
function releaseBundle() {
  const cleanup = mountedBundle?.cleanup;
  mountedBundle = null;
  if (typeof cleanup !== 'function') return;
  try {
    cleanup();
  } catch (err) {
    console.error('[PluginCustomView] Bundle cleanup error:', err);
  }
}
window.addEventListener('kiwiki:view-changing', event => {
  const viewName = event.detail?.viewName;
  const container = document.getElementById('library-plugin-custom-view');
  if (viewName === 'plugin_custom') {
    setBundleStylesEnabled(container, true);
    return;
  }
  ++pluginViewLoadToken;
  if (viewName === 'detail') {
    setBundleStylesEnabled(container, false);
    return;
  }
  lastBuiltInView = null;
  releaseBundle();
  container?.replaceChildren();
});
window.addEventListener('kiwiki_language_changed', () => {
  const view = lastBuiltInView;
  if (!view || view.token !== pluginViewLoadToken || !view.container.isConnected) return;
  if (!view.container.querySelector('.custom-plugin-page-container')) return;
  renderBuiltInView(view);
});

// 실패 안내: 무엇을 못 했는지, 서버가 준 번역된 까닭(문의 번호를 뗀 것), 문의 번호 줄, '다시 시도'.
// 다시 시도하면 안내가 불러오는 중으로 바뀌어 버튼이 사라지므로 초점을 화면 상자에 둔다.
function showLoadFailure(container, pluginId, { detail = '', reference = '', descKey = '' } = {}) {
  renderState(container, {
    kind: 'error',
    titleKey: 'plugin_view.load_failed_title',
    detailText: stripErrorReference(detail, reference),
    descKey,
    reference,
    actions: [{
      id: 'retry', labelKey: 'common.retry', icon: 'fa-rotate-right', primary: true,
      onClick: () => {
        if (!container.hasAttribute('tabindex')) container.setAttribute('tabindex', '-1');
        container.focus({ preventScroll: true });
        mountCategoryPluginUI(pluginId);
      },
    }],
  });
}

export async function mountCategoryPluginUI(pluginId, categoryId = `plugin_${pluginId}`) {
  const container = document.getElementById('library-plugin-custom-view');
  if (!container) return;
  const requestToken = ++pluginViewLoadToken;

  // 1. 플러그인 전용 본문으로 전환하되 공통 검색창과 세션 탭은 유지한다.
  switchActiveView('plugin_custom');
  updateCurrentCategoryIndicator(categoryId);

  if (requestToken !== pluginViewLoadToken) return;
  lastBuiltInView = null;
  releaseBundle();
  renderState(container, { kind: 'loading', titleKey: 'plugin_view.loading' });

  try {
    // 2. 먼저 플러그인 풀페이지 UI 번들 확인 (/api/media/plugins/<pluginId>/ui)
    const resUi = await fetch(`/api/media/plugins/${encodeURIComponent(pluginId)}/ui`);
    if (resUi.ok) {
      const dataUi = await resUi.json();
      if (requestToken !== pluginViewLoadToken) return;
      if (dataUi.success && dataUi.bundle) {
        const bundle = dataUi.bundle;
        let html = '';
        if (bundle.css) {
          html += `<style id="plugin-custom-style-${pluginId}">${bundle.css}</style>`;
        }
        if (bundle.html) {
          html += bundle.html;
        }
        container.innerHTML = html;
        const mount = { pluginId, cleanup: null };
        mountedBundle = mount;
        if (bundle.js) {
          try {
            const scriptFn = new Function('pluginId', 'container', bundle.js);
            const cleanup = await withPluginGlobals(bundle.js, () => {
              if (requestToken === pluginViewLoadToken && container.isConnected) return scriptFn(pluginId, container);
            });
            if (typeof cleanup === 'function') {
              // 정리 함수가 오기 전에 화면을 떠났거나 바꿨으면 바로 부른다.
              if (mountedBundle === mount) mount.cleanup = cleanup;
              else {
                try { cleanup(); } catch (err) { console.error('[PluginCustomView] Bundle cleanup error:', err); }
              }
            }
          } catch (err) {
            console.error(`[PluginCustomView] Script execution error (${pluginId}):`, err);
          }
        }
        return;
      }
    }

    // 3. 번들이 없는 경우: get_dashboard_data API를 호출하여 독립 카테고리 풀페이지 뷰로 렌더링
    const resData = await fetch(`/api/media/dashboard/widgets/${encodeURIComponent(pluginId)}/data?type=${state.currentLibraryType}&limit=50`);
    const data = await resData.json();
    if (requestToken !== pluginViewLoadToken) return;

    if (!data.success) {
      const reference = errorReference(data) || (resData.status >= 500 ? resData.headers.get('X-Request-ID') || '' : '');
      showLoadFailure(container, pluginId, {
        detail: typeof data.error === 'string' ? data.error : '',
        reference,
        descKey: data.error ? '' : 'common.try_again_later',
      });
      return;
    }

    // 카테고리 정보 조회
    const resCat = await fetch(`/api/media/category-plugins?type=${state.currentLibraryType}`);
    const catData = await resCat.json();
    if (requestToken !== pluginViewLoadToken) return;
    const pluginInfo = (catData.category_plugins || []).find(p => p.id === pluginId) || {};

    // 카테고리 헤더 지시자 동기화
    updateCurrentCategoryIndicator(`plugin_${pluginId}`);

    lastBuiltInView = { container, pluginId, pluginInfo, data, token: requestToken };
    renderBuiltInView(lastBuiltInView);
  } catch (e) {
    // 연결이 끊겼거나 응답이 JSON이 아니면(프록시 오류 화면 등) 브라우저 오류 문구 대신 연결 안내를 보인다.
    console.error(`[PluginCustomView] Loading error (${pluginId}):`, e);
    if (requestToken !== pluginViewLoadToken) return;
    showLoadFailure(container, pluginId, { descKey: 'plugin_view.network_failed' });
  }
}
window.mountCategoryPluginUI = mountCategoryPluginUI;

// 독점 풀페이지 전용 레이아웃: 머리(플러그인 이름·제공)와 본문(통계 또는 항목 격자).
function renderBuiltInView({ container, pluginId, pluginInfo, data }) {
  const title = escapeHtml(pluginInfo.title || pluginInfo.name || pluginId);
  const icon = escapeHtml(pluginInfo.icon || 'fa-solid fa-puzzle-piece');
  const provider = escapeHtml(tr('plugin_view.provided_by', { name: pluginInfo.name || 'Kiwiki Plugin' }));
  container.innerHTML = `
      <div class="custom-plugin-page-container" style="padding: 1.5rem 2rem; width: 100%; box-sizing: border-box; display: flex; flex-direction: column; min-height: 80vh;">
        <div class="custom-plugin-page-header" style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 1.5rem; border-bottom: 1px solid rgba(255,255,255,0.08); padding-bottom: 1rem;">
          <h2 style="margin: 0; color: var(--app-text-primary); font-size: 1.5rem; font-weight: 700; display: flex; align-items: center; gap: 0.6rem;">
            <i class="${icon}" style="color: var(--app-accent-text);" aria-hidden="true"></i> <span>${title}</span>
          </h2>
          <span style="color: var(--app-text-muted); font-size: 0.85rem;">${provider}</span>
        </div>
        <div id="custom-plugin-body-${escapeHtml(pluginId)}" class="custom-plugin-page-body" style="width: 100%; flex: 1;">
        </div>
      </div>
    `;

  const bodyContainer = container.querySelector('.custom-plugin-page-body');
  if (pluginId === 'stats_dashboard') {
    renderStatsDashboardCustomView(bodyContainer, data.stats || {});
  } else {
    renderCustomPluginGridItems(bodyContainer, data.items || []);
  }
}

function renderStatsDashboardCustomView(container, stats) {
  const books = (stats.total_books || 0).toLocaleString();
  const series = (stats.total_series || 0).toLocaleString();
  const weekPages = (stats.week_pages_read || 0).toLocaleString();
  const monthCompleted = (stats.month_completed_books || stats.monthly_completed || 0).toLocaleString();
  const weekCompleted = (stats.weekly_completed || 0).toLocaleString();

  const label = key => escapeHtml(tr(`plugin_view.${key}`));
  const value = (key, values) => escapeHtml(tr(`plugin_view.${key}`, values));

  const fmtMap = stats.format_counts || {};
  const zipCnt = fmtMap.zip || 0;
  const epubCnt = fmtMap.epub || 0;
  const pdfCnt = fmtMap.pdf || 0;
  const m4bCnt = fmtMap.m4b_m4a || 0;
  const mp3Cnt = fmtMap.mp3 || 0;

  container.innerHTML = `
    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 1.2rem; margin-bottom: 2rem;">
      <div style="background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 12px; padding: 1.2rem; display: flex; align-items: center; gap: 1rem;">
        <div style="width: 50px; height: 50px; border-radius: 10px; background: rgba(56, 189, 248, 0.15); color: #38bdf8; display: flex; align-items: center; justify-content: center; font-size: 1.4rem;">
          <i aria-hidden="true" class="fa-solid fa-book-open"></i>
        </div>
        <div>
          <div style="color: var(--app-text-muted); font-size: 0.85rem; font-weight: 500;">${label('stats_owned')}</div>
          <div style="color: var(--app-text-primary); font-size: 1.4rem; font-weight: 700; margin-top: 0.2rem;">${value('stats_owned_value', { series, books })}</div>
        </div>
      </div>

      <div style="background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 12px; padding: 1.2rem; display: flex; align-items: center; gap: 1rem;">
        <div style="width: 50px; height: 50px; border-radius: 10px; background: color-mix(in srgb, var(--app-accent) 15%, transparent); color: var(--app-accent); display: flex; align-items: center; justify-content: center; font-size: 1.4rem;">
          <i aria-hidden="true" class="fa-solid fa-chart-line"></i>
        </div>
        <div>
          <div style="color: var(--app-text-muted); font-size: 0.85rem; font-weight: 500;">${label('stats_week_finished')}</div>
          <div style="color: var(--app-text-primary); font-size: 1.4rem; font-weight: 700; margin-top: 0.2rem;">${value('stats_week_finished_value', { count: weekCompleted })}</div>
        </div>
      </div>

      <div style="background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 12px; padding: 1.2rem; display: flex; align-items: center; gap: 1rem;">
        <div style="width: 50px; height: 50px; border-radius: 10px; background: rgba(34, 197, 94, 0.15); color: #4ade80; display: flex; align-items: center; justify-content: center; font-size: 1.4rem;">
          <i aria-hidden="true" class="fa-solid fa-circle-check"></i>
        </div>
        <div>
          <div style="color: var(--app-text-muted); font-size: 0.85rem; font-weight: 500;">${label('stats_month_finished')}</div>
          <div style="color: var(--app-text-primary); font-size: 1.4rem; font-weight: 700; margin-top: 0.2rem;">${value('stats_month_finished_value', { count: monthCompleted })}</div>
        </div>
      </div>

      <div style="background: rgba(var(--app-panel-rgb), 0.6); border: 1px solid rgba(var(--app-panel-border-rgb), 0.08); border-radius: 12px; padding: 1.2rem; display: flex; align-items: center; gap: 1rem;">
        <div style="width: 50px; height: 50px; border-radius: 10px; background: rgba(251, 146, 60, 0.15); color: #fb923c; display: flex; align-items: center; justify-content: center; font-size: 1.4rem;">
          <i aria-hidden="true" class="fa-solid fa-file-lines"></i>
        </div>
        <div>
          <div style="color: var(--app-text-muted); font-size: 0.85rem; font-weight: 500;">${label('stats_week_pages')}</div>
          <div style="color: var(--app-text-primary); font-size: 1.4rem; font-weight: 700; margin-top: 0.2rem;">${value('stats_week_pages_value', { count: weekPages })}</div>
        </div>
      </div>
    </div>

    <!-- 포맷 분석 영역 -->
    <div style="background: rgba(var(--app-panel-rgb), 0.4); border: 1px solid rgba(var(--app-panel-border-rgb), 0.05); border-radius: 12px; padding: 1.5rem;">
      <h3 style="margin: 0 0 1rem 0; color: var(--app-text-muted); font-size: 1.1rem;">${label('formats_title')}</h3>
      <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 1rem;">
        <div style="background: rgba(var(--app-panel-rgb), 0.6); border-radius: 8px; padding: 1rem; text-align: center;">
          <div style="color: #38bdf8; font-size: 1.5rem; font-weight: 700;">${zipCnt.toLocaleString()}</div>
          <div style="color: var(--app-text-muted); font-size: 0.8rem; margin-top: 0.2rem;">${label('format_archive')}</div>
        </div>
        <div style="background: rgba(var(--app-panel-rgb), 0.6); border-radius: 8px; padding: 1rem; text-align: center;">
          <div style="color: var(--app-accent); font-size: 1.5rem; font-weight: 700;">${epubCnt.toLocaleString()}</div>
          <div style="color: var(--app-text-muted); font-size: 0.8rem; margin-top: 0.2rem;">${label('format_ebook')}</div>
        </div>
        <div style="background: rgba(var(--app-panel-rgb), 0.6); border-radius: 8px; padding: 1rem; text-align: center;">
          <div style="color: #4ade80; font-size: 1.5rem; font-weight: 700;">${pdfCnt.toLocaleString()}</div>
          <div style="color: var(--app-text-muted); font-size: 0.8rem; margin-top: 0.2rem;">${label('format_pdf')}</div>
        </div>
        ${(m4bCnt || mp3Cnt) ? `
        <div style="background: rgba(var(--app-panel-rgb), 0.6); border-radius: 8px; padding: 1rem; text-align: center;">
          <div style="color: #fb923c; font-size: 1.5rem; font-weight: 700;">${(m4bCnt + mp3Cnt).toLocaleString()}</div>
          <div style="color: var(--app-text-muted); font-size: 0.8rem; margin-top: 0.2rem;">${label('format_audio')}</div>
        </div>
        ` : ''}
      </div>
    </div>
  `;
}

function renderCustomPluginGridItems(container, items) {
  if (!items || items.length === 0) {
    renderState(container, { kind: 'empty', titleKey: 'plugin_view.empty' });
    return;
  }

  let html = '<div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 1.5rem; width: 100%;">';
  items.forEach(item => {
    if (!item || typeof item !== 'object') return;
    // 표지와 링크도 플러그인이 준 문자열이다. 표지는 이미지 주소로 쓸 수 있을 때만 쓰고, 없거나 쓸 수 없으면
    // 외부 호스트가 아니라 앱에 들어 있는 기본 표지를 쓴다. 링크는 http(s)·같은 사이트 주소일 때만 만든다.
    const cover = safeImageUrl(item.cover || item.image || item.image_url) || '/static/images/default_cover.jpg';
    const title = escapeHtml(item.title || tr('dashboard.widget_item_untitled'));
    const author = escapeHtml(item.author || item.artist || tr('dashboard.widget_item_no_author'));
    const link = safeLinkUrl(item.link || item.url);
    const linkAttrs = link ? `href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer"` : '';
    // 표지와 제목이 같은 곳으로 가므로 키보드·화면 낭독기에는 제목 링크 하나만 보인다.
    const coverTag = link ? `a ${linkAttrs} tabindex="-1" aria-hidden="true"` : 'div';
    const titleTag = link ? `a ${linkAttrs}` : 'span';

    html += `
      <div style="background: rgba(var(--app-panel-rgb), 0.5); border: 1px solid rgba(var(--app-panel-border-rgb), 0.06); border-radius: 10px; overflow: hidden; display: flex; flex-direction: column; transition: transform 0.2s, box-shadow 0.2s;" class="custom-plugin-card">
        <${coverTag} style="display: block; width: 100%; aspect-ratio: 3/4; overflow: hidden; background: #0f172a; position: relative;">
          <img src="${escapeHtml(cover)}" alt="" style="width: 100%; height: 100%; object-fit: cover; transition: transform 0.3s;" loading="lazy">
        </${link ? 'a' : 'div'}>
        <div style="padding: 0.8rem; display: flex; flex-direction: column; gap: 0.3rem; flex: 1; justify-content: space-between;">
          <${titleTag} style="color: var(--app-text-primary); font-size: 0.9rem; font-weight: 600; text-decoration: none; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;" title="${title}">${title}</${link ? 'a' : 'span'}>
          <span style="color: var(--app-text-muted); font-size: 0.78rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${author}</span>
        </div>
      </div>
    `;
  });
  html += '</div>';
  container.innerHTML = html;
  // 표지를 받지 못하면(404, 끊긴 외부 주소) 앱 기본 표지로 바꾼다.
  container.querySelectorAll('.custom-plugin-card img').forEach(img => bindImageFallback(img, '/static/images/default_cover.jpg'));
}
