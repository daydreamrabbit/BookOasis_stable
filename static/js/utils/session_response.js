let sessionExpiredNotified = false;
let loginRedirectPending = false;

export function notifySessionExpired(redirectOnUnauthorized) {
  const browser = globalThis.window;
  if (!browser) return;
  const shouldRedirect = redirectOnUnauthorized && !loginRedirectPending && browser.location
    && browser.location.pathname !== '/login' && browser.location.href !== '/login';
  if (shouldRedirect) loginRedirectPending = true;
  if (!sessionExpiredNotified && typeof browser.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
    sessionExpiredNotified = true;
    browser.dispatchEvent(new CustomEvent('bookoasis:session-expired', {
      detail: { http_status: 401, redirecting: Boolean(shouldRedirect) },
    }));
  }
  if (shouldRedirect) browser.location.href = '/login';
}

export function isJsonResponse(response) {
  const type = response.headers?.get?.('content-type');
  return !type || /\bapplication\/(?:[\w.-]+\+)?json\b/i.test(type);
}

function isBrowserSessionApi(input) {
  const url = input?.url || input;
  const origin = globalThis.window?.location?.origin;
  if (!origin) {
    return typeof url === 'string' && url.startsWith('/api/') && !url.startsWith('/api/webhook/');
  }
  try {
    const target = new URL(url, origin);
    return target.origin === origin && target.pathname.startsWith('/api/') &&
      !target.pathname.startsWith('/api/webhook/');
  } catch (_) {
    return false;
  }
}

export async function isSessionChallenge(response, input, {allowLegacy = false} = {}) {
  if (response.status !== 401 || !isBrowserSessionApi(input) || !isJsonResponse(response)) return false;
  let data;
  try {
    data = await response.clone().json();
  } catch (error) {
    if (error?.name === 'AbortError') throw error;
    return false;
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  return data.error_code === 'login_required' || (allowLegacy && !data.error_code);
}

// For callers that read the original Response (including byte ranges and
// text bodies), observe a session challenge without consuming their body.
export async function requestResponse(input, options) {
  const response = await fetch(input, options);
  if (await isSessionChallenge(response, input)) notifySessionExpired(false);
  return response;
}
