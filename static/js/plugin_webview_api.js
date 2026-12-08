// plugin_webview_api.js – 플러그인이 사용하는 외부 도메인 웹뷰/다운로드 공개 API
//
// 앱은 어떤 외부 도메인도 기본 제공/추천하지 않는다. 여기서 열거나 다운로드하는 모든 URL은
// 사용자가 [설정 > 외부 도메인] 탭에서 직접 등록한 화이트리스트 안에서만 허용되며,
// 최종 검증은 항상 서버(api/routes/plugin_webview_routes.py)가 수행한다 — 아래 클라이언트
// 사전 체크는 왕복 없이 빠른 안내를 보여주기 위한 UX용일 뿐, 보안 경계가 아니다.

import { state } from './state.js';
import { requestResponse } from './utils/session_response.js';

// 언어 팩 문구. 사전을 아직 못 읽었으면(키가 그대로 오면) 한국어 기본 문구를 쓴다.
function feedbackText(key, fallback, vars = {}) {
  const text = window.i18n?.t?.(key, vars);
  if (text && text !== key) return text;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? vars[name] : match));
}

// 서버 안내와 문의 번호. 안내는 message를, 없으면 코드(영문 소문자·밑줄)가 아닌 error를 쓰고 끝의 " [문의 번호]"는 뗀다.
const REFERENCE_PATTERN = /^[A-Za-z0-9-]{6,64}$/;
const ERROR_CODE_PATTERN = /^[a-z0-9_.-]+$/;

function serverReference(data) {
  const value = String(data?.error_id ?? '').trim();
  return REFERENCE_PATTERN.test(value) ? value : '';
}

function serverReason(data) {
  let text = String(data?.message || '').trim();
  const error = String(data?.error || '').trim();
  if (!text && error && !ERROR_CODE_PATTERN.test(error)) text = error;
  const reference = serverReference(data);
  if (reference && text.endsWith(`[${reference}]`)) text = text.slice(0, -(reference.length + 2)).trimEnd();
  return text;
}

// 토스트 하나: 무엇을 했는지·못 했는지(언어 팩), 서버 응답이 있으면 그 안내와 문의 번호.
function notify(type, key, fallback, data = null, vars = {}) {
  if (typeof window.showToast !== 'function') return;
  const message = [feedbackText(key, fallback, vars), serverReason(data)].filter(Boolean).join(' ');
  const reference = serverReference(data);
  window.showToast(message, type, reference ? { reference } : undefined);
}

// 시작 주소: 플러그인이 넘긴 외부 URL을 이 앱의 웹뷰/프록시 라우트로 보내는 첫 요청의 주소.
// 앱을 /kiwiki 같은 하위 경로에 설치하면 '/api/webview/...'는 앱 바깥(출처의 루트)을 가리킨다.
// 그래서 주소는 앱의 URL 생성기(Flask url_for)가 설치 경로를 붙여 만들고, 템플릿
// (templates/components/plugin_webview_urls.html)이 window.__BO_WEBVIEW_URLS로 넘긴다.
// 정적 자산 주소를 넘기는 window.__BO_LIB_URLS(utils/script_loader.js)와 같은 방식이다.
// 넘겨받지 못한 화면(이 스크립트만 따로 불러온 경우, 예전에 캐시된 페이지)은 웹 루트 설치의 주소를 그대로 쓴다.
const ROOT_WEBVIEW_URLS = {
  check: '/api/webview/check',
  proxy: '/api/webview/proxy',
  hls: '/api/webview/hls-proxy',
  logo: '/api/webview/logo-cache',
  download: '/api/webview/download',
};

function webviewEndpoint(name) {
  const given = window.__BO_WEBVIEW_URLS?.[name];
  // 같은 출처의 경로만 받는다. 로그인 세션으로 보내는 요청이 다른 호스트(//host, /\host, https://...)로 가지 않게 한다.
  return typeof given === 'string' && /^\/(?![\/\\])/.test(given) ? given : ROOT_WEBVIEW_URLS[name];
}

// 플러그인이 고른 외부 URL은 고치지 않고 url= 값으로만 싣는다.
function webviewUrl(name, externalUrl) {
  return `${webviewEndpoint(name)}?url=${encodeURIComponent(externalUrl)}`;
}

// 카테고리탭 플러그인이 "지금 어느 세션(일반/성인/오디오북/영상강좌)에 떠 있는지" 동기적으로
// 조회할 수 있게 하는 스냅샷. 플러그인은 호스트와 같은 DOM/JS 컨텍스트에서 돌기 때문에(iframe
// 아님) 서버 왕복 없이 즉시 값을 돌려줄 수 있다. 세션이 바뀔 때마다 반응하려면
// window.addEventListener('kiwiki:session-change', ({ detail }) => ...)로 구독한다
// (library_type_toggle.js의 applyLibraryTypeButtonState가 발행).
function getSession() {
  return {
    libraryType: window.currentLibraryType || state.currentLibraryType || 'general',
    categoryId: state.currentLibraryId,
    username: state.currentUser?.username ?? window.currentUser?.username ?? null,
    role: state.currentUser?.role ?? window.currentUser?.role ?? null
  };
}

// 로그인이 풀렸으면(401 login_required) requestResponse가 세션 만료 안내를 띄운다.
async function isExternalUrlAllowed(url) {
  let response;
  let data;
  try {
    response = await requestResponse(webviewUrl('check', url), { cache: 'no-store' });
    data = await response.json();
  } catch {
    notify('error', 'plugin_webview.access_check_failed', '외부 콘텐츠 이용 권한을 확인하지 못했습니다.');
    return false;
  }
  if (!response.ok) {
    notify('error', 'plugin_webview.access_denied', '외부 콘텐츠를 이용할 수 없습니다.', data);
    return false;
  }
  if (!data?.allowed) showWhitelistPrompt(url);
  return data?.allowed === true;
}

export function invalidateWebviewWhitelistCache() {
  // Compatibility for settings/plugins; authorization is now checked per URL.
}
window.invalidateWebviewWhitelistCache = invalidateWebviewWhitelistCache;

function extractHost(url) {
  try {
    const u = new URL(url);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
    return u.hostname;
  } catch (e) {
    return null;
  }
}

function showWhitelistPrompt(url) {
  const host = extractHost(url) || url;
  // 정확히 어떤 호스트가 막혔는지 보여준다 — 예: apex(example.com)만 등록해둔 상태에서
  // www.example.com처럼 서브도메인이 요청되면 별개 호스트로 취급되어 거부되는데,
  // 이 사실이 안 보이면 사용자가 뭘 더 등록해야 할지 알 수 없다.
  // 토스트는 줄바꿈을 보이지 않으므로 한 줄로 읽히게 쓴다.
  const message = feedbackText('plugin_webview.not_allowed_host',
    '허용 목록에 없는 도메인입니다({host}). 관리자에게 외부 도메인 등록을 요청해 주세요.', { host });
  if (typeof window.showToast === 'function') {
    window.showToast(message, 'error');
  }
  console.warn(`[PluginWebview] ${message}`);
}

function ensureWebviewModal() {
  let modal = document.getElementById('plugin-webview-modal');
  if (modal) return modal;

  modal = document.createElement('div');
  modal.id = 'plugin-webview-modal';
  modal.style.cssText = `
    display: none; position: fixed; inset: 0; z-index: 100000;
    background: rgba(0, 0, 0, 0.7); align-items: center; justify-content: center;
  `;
  modal.innerHTML = `
    <div style="width: min(1000px, 92vw); height: min(760px, 88vh); background: #0f172a;
                border: 1px solid rgba(255,255,255,0.12); border-radius: 10px; overflow: hidden;
                display: flex; flex-direction: column;">
      <div style="display: flex; align-items: center; justify-content: space-between;
                  padding: 0.6rem 1rem; background: rgba(var(--app-panel-rgb), 0.9); border-bottom: 1px solid rgba(var(--app-panel-border-rgb), 0.08);">
        <span id="plugin-webview-modal-title" style="color: var(--app-text-muted); font-size: 0.85rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;"></span>
        <button type="button" data-role="plugin-webview-close" style="background: none; border: none; color: var(--app-text-muted); font-size: 1.2rem; cursor: pointer; padding: 0 0.3rem;">✕</button>
      </div>
      <div id="plugin-webview-modal-body" style="flex: 1; position: relative; background: #fff;">
        <iframe id="plugin-webview-iframe" style="width: 100%; height: 100%; border: none;"></iframe>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  modal.addEventListener('click', (event) => {
    if (event.target === modal || event.target.closest('[data-role="plugin-webview-close"]')) {
      closeWebviewModal();
    }
  });

  return modal;
}

function closeWebviewModal() {
  const modal = document.getElementById('plugin-webview-modal');
  if (!modal) return;
  modal.style.display = 'none';
  const iframe = document.getElementById('plugin-webview-iframe');
  if (iframe) iframe.src = 'about:blank';
}

/**
 * 플러그인이 외부 URL을 앱 내 모달(서버 프록시 경유)로 연다.
 * @param {string} url - 열려는 대상 URL (사용자가 화이트리스트에 등록한 도메인이어야 함)
 */
export async function openWebview(url) {
  const host = extractHost(url);
  if (!host) {
    notify('error', 'plugin_webview.invalid_url', 'URL 형식이 올바르지 않습니다.');
    return;
  }

  if (!await isExternalUrlAllowed(url)) {
    return;
  }

  const proxyUrl = webviewUrl('proxy', url);

  // 서버 응답을 먼저 프로브해서 JSON 에러 바디를 확인한다 (iframe src만으로는 에러를 못 봄).
  try {
    const probe = await requestResponse(proxyUrl);
    if (!probe.ok) {
      let errData = null;
      try {
        errData = await probe.json();
      } catch (e) { /* JSON이 아니면 서버 안내 없이 알린다 */ }
      notify('error', 'plugin_webview.page_load_failed', '외부 페이지를 불러오지 못했습니다.', errData);
      return;
    }
  } catch (e) {
    notify('error', 'plugin_webview.page_request_failed', '외부 페이지를 요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
    return;
  }

  const modal = ensureWebviewModal();
  const titleEl = document.getElementById('plugin-webview-modal-title');
  if (titleEl) titleEl.textContent = url;
  const iframe = document.getElementById('plugin-webview-iframe');
  if (iframe) iframe.src = proxyUrl;
  modal.style.display = 'flex';
}

/**
 * 화이트리스트 검증 후 일반 프록시(`/api/webview/proxy`) URL 문자열을 돌려준다.
 * 모달을 띄우지 않고 텍스트/JSON 등 작은 리소스를 직접 fetch()하려는 플러그인용.
 * 응답은 15MB로 캡되므로 미디어 스트림에는 쓰지 말 것 — 그 경우 getStreamProxyUrl()을 쓴다.
 * @param {string} url
 * @returns {Promise<string|null>} 화이트리스트에 없거나 URL이 잘못됐으면 null(토스트로 안내)
 */
export async function getProxyUrl(url) {
  const host = extractHost(url);
  if (!host) {
    notify('error', 'plugin_webview.invalid_url', 'URL 형식이 올바르지 않습니다.');
    return null;
  }
  if (!await isExternalUrlAllowed(url)) {
    return null;
  }
  return webviewUrl('proxy', url);
}

/**
 * 화이트리스트 검증 후 HLS/스트림 프록시(`/api/webview/hls-proxy`) URL 문자열을 돌려준다.
 * .m3u8 플레이리스트는 서버가 내부 세그먼트 URL까지 전부 프록시 경유로 재작성해서 돌려주고,
 * 세그먼트(.ts 등)는 버퍼링 없이 그대로 스트리밍된다 — hls.js/mpegts.js/<video src>에 그대로
 * 넘기면 된다. https로 서빙되는 페이지에서 http 스트림을 재생할 때(mixed-content 회피)나
 * 스트림 서버가 CORS를 안 열어준 경우에 이 함수를 쓴다.
 * @param {string} url
 * @returns {Promise<string|null>} 화이트리스트에 없거나 URL이 잘못됐으면 null(토스트로 안내)
 */
export async function getStreamProxyUrl(url) {
  const host = extractHost(url);
  if (!host) {
    notify('error', 'plugin_webview.invalid_url', 'URL 형식이 올바르지 않습니다.');
    return null;
  }
  if (!await isExternalUrlAllowed(url)) {
    return null;
  }
  return webviewUrl('hls', url);
}

/**
 * 방송사 로고처럼 도메인이 제각각인 외부 이미지를 <img src>에 바로 넣을 수 있는 로컬 캐시
 * URL로 바꿔준다. 화이트리스트 검증을 요구하지 않는다(사설 IP만 서버에서 차단) — 매번
 * 원본을 다시 받지 않도록 서버가 최초 1회만 WebP로 캐싱해서 이후엔 로컬 파일을 서빙한다.
 * http(s) URL이 아니면(빈 값, 상대경로, "None" 등 원본 소스의 placeholder 문자열) null을 반환한다.
 * @param {string} url
 * @returns {string|null}
 */
export function getCachedImageUrl(url) {
  const host = extractHost(url);
  if (!host) return null;
  return webviewUrl('logo', url);
}

/**
 * 플러그인이 외부 URL의 파일을 지정한 라이브러리로 다운로드+임포트한다.
 * @param {string} url
 * @param {{libraryId: number|string, dbType?: string}} options
 */
export async function downloadToLibrary(url, options = {}) {
  const host = extractHost(url);
  if (!host) {
    notify('error', 'plugin_webview.invalid_url', 'URL 형식이 올바르지 않습니다.');
    return { success: false, error: 'invalid_url' };
  }
  if (!options.libraryId) {
    notify('error', 'plugin_webview.no_target_library', '다운로드할 서재가 지정되지 않았습니다.');
    return { success: false, error: 'missing_library_id' };
  }

  if (!await isExternalUrlAllowed(url)) {
    return { success: false, error: 'not_whitelisted' };
  }

  notify('info', 'plugin_webview.download_started', '다운로드를 시작합니다...');

  try {
    const res = await requestResponse(webviewEndpoint('download'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url,
        library_id: options.libraryId,
        db_type: options.dbType || 'general'
      })
    });
    const data = await res.json();

    if (!res.ok || !data.success) {
      notify('error', 'plugin_webview.download_failed', '다운로드하지 못했습니다.', data);
      return data;
    }

    if (!data.imported_as_book) {
      notify('error', 'plugin_webview.download_not_book', '파일은 저장했지만 지원하는 도서 형식이 아니어서 목록에 보이지 않습니다.');
    } else if (data.scan_error) {
      // 저장은 됐고 스캔만 실패했다. 서버는 그 경고의 문의 번호를 scan_error_id에 준다(error_id는 실패 응답용).
      // 서버 문구(scan_error)는 이 안내와 같은 뜻이라 번호만 붙인다.
      notify('error', 'plugin_webview.download_scan_failed', '다운로드는 끝났지만 자동 스캔에 실패했습니다. 직접 스캔해 주세요.', { error_id: data.scan_error_id });
    } else {
      notify('success', 'plugin_webview.download_done', '"{filename}" 다운로드와 등록을 마쳤습니다.', null, { filename: data.filename });
    }
    return data;
  } catch (e) {
    notify('error', 'plugin_webview.download_request_failed', '다운로드를 요청하지 못했습니다. 연결을 확인한 뒤 다시 시도해 주세요.');
    return { success: false, error: 'request_failed' };
  }
}

// kiwiki-rename: keep-begin
// The plugin contract is window.KiwikiPlugin. Plugins written before the product was renamed use
// window.BookOasisPlugin; both names refer to the same object (docs/kiwiki_rename_compat.md).
const pluginApi = window.KiwikiPlugin || window.BookOasisPlugin || {};
window.KiwikiPlugin = pluginApi;
window.BookOasisPlugin = pluginApi;
// kiwiki-rename: keep-end
pluginApi.openWebview = openWebview;
pluginApi.downloadToLibrary = downloadToLibrary;
pluginApi.getProxyUrl = getProxyUrl;
pluginApi.getStreamProxyUrl = getStreamProxyUrl;
pluginApi.getCachedImageUrl = getCachedImageUrl;
pluginApi.getSession = getSession;
