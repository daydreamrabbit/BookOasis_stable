// reader_note_feedback.js — 책갈피·형광펜을 저장하거나 지우지 못했을 때의 알림.
// 무엇을 못 했는지, 서버 안내(끝의 " [문의 번호]"를 뗀 것), 토스트 아래 줄의 문의 번호를 함께 보인다.
import { createErrorReference, errorReference, stripErrorReference } from '../app_state.js';
import { vt } from './viewer_i18n.js';

// 응답을 읽어 성공 여부와 본문을 돌려준다. JSON이 아니면 빈 본문으로 본다.
// 실패 응답 본문에 문의 번호가 없으면 X-Request-ID 헤더를 쓴다(200의 success:false는 서버 오류가 아니라 번호가 없다).
export async function readReaderNoteResponse(response) {
  const parsed = await response.json().catch(() => null);
  const data = parsed && typeof parsed === 'object' ? parsed : {};
  if (response.ok && data.success) return { ok: true, data };
  const header = response.ok ? '' : (response.headers?.get?.('X-Request-ID') || '');
  return { ok: false, data, failure: { ...data, error_id: data.error_id ?? header } };
}

function failureParts(failure, key, fallback) {
  const reference = errorReference(failure);
  const reason = stripErrorReference(failure?.error, reference);
  return { message: [vt(key, fallback), reason].filter(Boolean).join(' '), reference };
}

export function showReaderNoteFailure(failure, key, fallback) {
  const { message, reference } = failureParts(failure, key, fallback);
  window.showToast?.(message, 'error', reference ? { reference } : undefined);
}

// 책갈피·독서노트 목록을 불러오지 못했을 때 패널에 둘 안내. '저장된 책갈피가 없습니다'와 구분되게
// 실패 문구와 서버 안내, 그 아래 문의 번호 줄(문단)을 둔다. 번호 줄이 문단이라 바깥은 div다.
export function createReaderNoteListFailure(failure, key, fallback, className) {
  const { message, reference } = failureParts(failure, key, fallback);
  const box = document.createElement('div');
  box.className = className;
  box.dataset.state = 'error';
  box.append(message, ...[createErrorReference(reference)].filter(Boolean));
  return box;
}
