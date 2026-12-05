// metadata_settings_api.js - 통합 메타데이터 설정/관리 작업 요청
//
// 설정:  GET/PATCH /api/settings/metadata?type=general|adult|audiobook|video
// 조회:  GET  /api/settings/metadata/operations/<operation>?type=...
// 실행:  POST /api/settings/metadata/operations/<operation>  (type은 JSON 본문)
// 조회와 실행을 함수 단계에서 나눠, 화면을 여는 것만으로 실행 요청이 나가지 않게 한다.

import { requestResponse } from '../utils/session_response.js';

const BASE = '/api/settings/metadata';

export const READ_OPERATIONS = Object.freeze(['series-status', 'holds', 'author-status', 'history']);
export const RUN_OPERATIONS = Object.freeze([
  'series-refresh', 'series-optimize', 'hold-confirm', 'cover-restore', 'author-scan', 'author-apply',
]);

async function readResult(response) {
  let data = null;
  try {
    data = JSON.parse(await response.text());
  } catch (error) {
    if (error?.name === 'AbortError') throw error;
  }
  if (response.ok && data && data.success === true) return data;
  const error = new Error(data && typeof data.error === 'string' ? data.error : '');
  error.status = response.status;
  error.data = data && typeof data === 'object' && !Array.isArray(data) ? data : null;
  // 본문에 번호가 없는 5xx(프록시·기본 오류 페이지의 HTML 502 등)는 X-Request-ID 헤더의 번호를 쓴다.
  // api.js의 requestReference와 같은 규칙이다. 4xx는 로그에 남지 않으므로 번호를 붙이지 않는다.
  const headerReference = response.status >= 500 ? (response.headers?.get?.('X-Request-ID') || '') : '';
  if (headerReference && !error.data?.error_id) error.data = { ...(error.data || {}), error_id: headerReference };
  throw error;
}

function settingsUrl(type) {
  return `${BASE}?type=${encodeURIComponent(type)}`;
}

export async function fetchMetadataSettings(type, { signal } = {}) {
  return readResult(await requestResponse(settingsUrl(type), { credentials: 'same-origin', cache: 'no-store', signal }));
}

export async function patchMetadataSettings(type, body) {
  return readResult(await requestResponse(settingsUrl(type), {
    method: 'PATCH',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }));
}

export async function fetchMetadataOperation(operation, params = {}, { signal } = {}) {
  if (!READ_OPERATIONS.includes(operation)) throw new Error(`Not a read operation: ${operation}`);
  const query = new URLSearchParams(params);
  return readResult(await requestResponse(`${BASE}/operations/${operation}?${query}`, {
    credentials: 'same-origin', cache: 'no-store', signal,
  }));
}

export async function runMetadataOperation(operation, body = {}) {
  if (!RUN_OPERATIONS.includes(operation)) throw new Error(`Not a run operation: ${operation}`);
  return readResult(await requestResponse(`${BASE}/operations/${operation}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }));
}
