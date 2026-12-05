// book_actions.js – 도서/시리즈 즐겨찾기 토글 및 재스캔 액션 핸들러
import { state } from '../state.js';
import * as api from '../api.js';
import { showFavoriteFailure } from '../favorite_toggle.js';

// 언어 팩 문구. 사전을 아직 못 읽었으면(키가 그대로 오면) 한국어 기본 문구를 쓴다.
function feedbackText(key, fallback, vars = {}) {
  const text = window.i18n?.t?.(key, vars);
  if (text && text !== key) return text;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? vars[name] : match));
}

// 서버 실패(error·error_id)나 api.js의 네트워크 오류면 그 번역된 까닭을, 그 밖의 예외면 빈 글을 돌려준다.
function failureReason(error) {
  if (error?.failure) return String(error.failure.error || '').trim();
  return error?.error_code ? String(error.message || '').trim() : '';
}

export async function markSeriesUnread(event, seriesName, libraryId) {
  event?.stopPropagation();
  const button = event?.target?.closest?.('button');
  if (button?.disabled) return;
  const type = state.currentLibraryType;
  if (type === 'video') return;
  const audiobook = type === 'audiobook';
  const ids = state.detailBookIds?.length ? state.detailBookIds : collectDetailBookIds();
  const id = audiobook ? collectDetailAudiobookContext().audiobookId
    : (state.detailRepresentativeBookId || ids[0]);
  if (!id || (!audiobook && (!seriesName || !libraryId))) return;
  if (!window.confirm(audiobook
    ? feedbackText('detail.reset_listening_confirm', '이 작품의 청취 기록과 트랙 완료 표시를 모두 초기화할까요?')
    : feedbackText('detail.mark_unread_confirm', '이 시리즈 전체를 미독 상태로 되돌릴까요?'))) return;
  const representative = state.detailRepresentativeBookId;
  const currentView = document.getElementById('book-detail-view');
  const currentRoot = currentView?.firstElementChild;
  if (button) button.disabled = true;
  try {
    const result = await api.markBookAsUnread(type, id, audiobook ? { scope: 'book' }
      : { scope: 'series', seriesName, libraryId });
    if (!result?.success) throw Object.assign(new Error(String(result?.error || 'unread failed')), { failure: result || {} });
    for (const bookId of audiobook ? [] : new Set([id, ...ids])) {
      try {
        localStorage.removeItem(`viewer_last_pos_${bookId}`);
      } catch {}
    }
    document.dispatchEvent(new CustomEvent('book-reading-reset', { detail: {
      type, id, scope: audiobook ? 'book' : 'series', seriesName, libraryId
    } }));
    window.dispatchEvent(new CustomEvent('bookoasis:reading-reset', { detail: { type } }));
    window.showToast?.(audiobook
      ? feedbackText('detail.reset_listening_done', '청취 기록을 초기화했습니다.')
      : feedbackText('detail.mark_unread_done', '{count}권을 미독 처리했습니다.', { count: result.affected_count || 0 }), 'success');
    // 기록은 이미 바뀌었다. 상세 화면을 다시 그리다 실패해도 '되돌리지 못했습니다'로 알리지 않는다.
    if (currentView && currentView.firstElementChild === currentRoot && state.detailRepresentativeBookId === representative
        && state.currentLibraryType === type && !currentView.querySelector('.ds')) {
      await Promise.resolve(window.openBookDetail?.(null, seriesName, libraryId, representative, state.detailDisplayTitle))
        .catch(refreshError => console.error('[markSeriesUnread] detail refresh failed:', refreshError));
    }
  } catch (error) {
    const what = audiobook
      ? feedbackText('detail.reset_listening_failed', '청취 기록을 초기화하지 못했습니다.')
      : feedbackText('detail.mark_unread_failed', '미독으로 되돌리지 못했습니다.');
    window.showToast?.([what, failureReason(error)].filter(Boolean).join(' '), 'error',
      { reference: String((error?.failure || error)?.error_id || '') });
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

// 전역 작업 차단 로딩 오버레이 헬퍼 (대량 삭제/긴 비동기 작업용)
export function showGlobalLoadingSpinner(message = feedbackText('common.processing_wait', '처리 중입니다. 잠시만 기다려 주세요...')) {
  let overlay = document.getElementById('global-loading-overlay');
  if (!overlay) {
    overlay = document.createElement('div');
    overlay.id = 'global-loading-overlay';
    overlay.style.cssText = `
      position: fixed;
      top: 0;
      left: 0;
      width: 100vw;
      height: 100vh;
      background: rgba(15, 23, 42, 0.85);
      backdrop-filter: blur(8px);
      z-index: 99999;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      color: var(--app-text-primary);
      font-family: inherit;
      pointer-events: auto;
    `;
    overlay.innerHTML = `
      <div style="background: rgba(var(--app-panel-rgb), 0.95); padding: 2rem 2.5rem; border-radius: 16px; border: 1px solid rgba(var(--app-panel-border-rgb), 0.1); box-shadow: 0 25px 50px -12px rgba(0,0,0,0.5); text-align: center; max-width: 90vw; width: 400px;">
        <i class="fa-solid fa-circle-notch fa-spin" style="font-size: 2.5rem; color: var(--app-accent); margin-bottom: 1.2rem;"></i>
        <div id="global-loading-overlay-msg" style="font-size: 1rem; font-weight: 600; color: var(--app-text-primary); line-height: 1.5; word-break: keep-all;">${message}</div>
        <div style="font-size: 0.8rem; color: var(--app-text-muted); margin-top: 0.8rem;">작업이 진행되는 동안 잠시만 기다려 주세요</div>
      </div>
    `;
    document.body.appendChild(overlay);
  } else {
    const msgEl = document.getElementById('global-loading-overlay-msg');
    if (msgEl) msgEl.innerText = message;
    overlay.style.display = 'flex';
  }
}

export function hideGlobalLoadingSpinner() {
  const overlay = document.getElementById('global-loading-overlay');
  if (overlay) {
    overlay.style.display = 'none';
  }
}

function collectDetailBookIds() {
  const cards = Array.from(document.querySelectorAll('.volume-card, .vol-grid-card'));
  const ids = cards
    .map((card) => parseInt(card.dataset.bookId, 10))
    .filter((id) => Number.isFinite(id) && id > 0);
  return Array.from(new Set(ids));
}

function collectDetailAudiobookContext() {
  const audiobookIds = Array.from(document.querySelectorAll('[data-audiobook-id]'))
    .map((el) => parseInt(el.getAttribute('data-audiobook-id'), 10))
    .filter((id) => Number.isFinite(id) && id > 0);

  const trackIds = Array.from(document.querySelectorAll('[data-track-id]'))
    .map((el) => parseInt(el.getAttribute('data-track-id'), 10))
    .filter((id) => Number.isFinite(id) && id > 0);

  const representativeId = parseInt(state.detailRepresentativeBookId, 10);
  const audiobookId = audiobookIds[0] || (Number.isFinite(representativeId) && representativeId > 0 ? representativeId : null);

  return {
    audiobookId,
    trackIds: Array.from(new Set(trackIds)),
  };
}

export async function toggleBookFavorite(event, bookId, nextStatus, seriesName, libraryId) {
  if (event) event.stopPropagation();
  const res = await window.toggleFavoriteAction(bookId, nextStatus);
  if (res && res.success) {
    const statusText = nextStatus === 1 ? i18n.t('modal.fav_added') : i18n.t('modal.fav_removed');
    if (typeof window.showToast === 'function') {
      window.showToast(i18n.t('modal.fav_status', {statusText: statusText}), 'success');
    }
    if (typeof window.openBookDetail === 'function') {
      window.openBookDetail(null, seriesName, libraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
    }
  } else {
    // 서버가 보낸 이유와 문의 번호, 연결 실패·DB 바쁨(503) 안내를 카드 별과 같은 규칙으로 보인다.
    showFavoriteFailure(res, 'modal.fav_fail');
  }
}

export async function toggleSeriesFavorite(event, seriesName, currentStatus, libraryId) {
  if (event) event.stopPropagation();
  try {
    // 시리즈명 기준 단건 토글 API를 직접 호출한다(오디오북/영상은 시리즈=단일 엔티티라
    // 개별 항목을 순회하며 잘못된 id로 토글하던 예전 로직을 제거 - 일반 도서도 서버가
    // 시리즈에 속한 도서 전체를 한 번에 처리하므로 N번 호출이 필요 없다).
    const nextStatus = currentStatus === 1 ? 0 : 1;
    const data = await api.toggleSeriesFavorite(state.currentLibraryType, seriesName, nextStatus === 1);
    if (data.success) {
      const statusText = nextStatus === 1 ? i18n.t('modal.fav_added') : i18n.t('modal.fav_removed');
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('modal.series_fav_status', {seriesName: seriesName, statusText: statusText}), 'success');
      }
      if (typeof window.openBookDetail === 'function') {
        window.openBookDetail(null, seriesName, libraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
      }
    } else {
      showFavoriteFailure(data, 'modal.series_fav_fail');
    }
  } catch (err) {
    console.error('시리즈 즐겨찾기 토글 실패:', err);
    showFavoriteFailure({ error_code: 'network_error' }, 'modal.series_fav_fail');
  }
}

export async function rescanBook(event, bookId, seriesName, libraryId) {
  if (event) event.stopPropagation();

  // interactions.js가 document에 위임된 클릭 리스너를 쓰기 때문에 event.currentTarget은
  // 항상 document이지 실제로 클릭한 버튼이 아니다(위임 구조로 바뀌기 전 코드가 그대로 남아있던
  // 버그) — 클릭된 실제 지점에서 가장 가까운 버튼을 직접 찾는다.
  const btn = (event.target && typeof event.target.closest === 'function' && event.target.closest('button')) || event.currentTarget;
  const originalHtml = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin"></i> ${i18n.t('modal.scanning')}`;

  try {
    const formData = new FormData();
    formData.append('type', state.currentLibraryType);

    const res = await fetch(`/api/media/books/${bookId}/scan`, {
      method: 'POST',
      body: formData
    });
    const data = await res.json();

    if (data.success) {
      window.dispatchEvent(new CustomEvent('bookoasis:scan-queued', {
        detail: { type: String(state.currentLibraryType || 'general') }
      }));
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('modal.scan_done'), 'success');
      }
      setTimeout(() => {
        if (typeof window.openBookDetail === 'function') {
          window.openBookDetail(null, seriesName, libraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
        }
      }, 1000);
    } else {
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('modal.scan_fail', {error: data.error || ''}), 'error');
      } else {
        alert(i18n.t('modal.scan_fail', {error: data.error || ''}));
      }
    }
  } catch (err) {
    console.error('[rescanBook] 오류:', err);
    btn.disabled = false;
    btn.innerHTML = originalHtml;
    if (typeof window.showToast === 'function') {
      window.showToast(feedbackText('modal.server_error', '서버 통신 중 오류가 발생했습니다.'), 'error');
    }
  }
}

export async function rescanMissingBooks(event, seriesName, libraryId) {
  if (event) event.stopPropagation();

  // interactions.js가 document에 위임된 클릭 리스너를 쓰기 때문에 event.currentTarget은
  // 항상 document이지 실제로 클릭한 버튼이 아니다(위임 구조로 바뀌기 전 코드가 그대로 남아있던
  // 버그) — 클릭된 실제 지점에서 가장 가까운 버튼을 직접 찾는다.
  const btn = (event.target && typeof event.target.closest === 'function' && event.target.closest('button')) || event.currentTarget;
  const originalHtml = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin"></i> ${i18n.t('modal.scanning')}`;

  try {
    const missingCards = Array.from(document.querySelectorAll('.volume-card[data-page-missing="1"]'));
    const bookIds = missingCards
      .map(card => parseInt(card.dataset.bookId, 10))
      .filter(id => !Number.isNaN(id));

    if (bookIds.length === 0) {
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('detail.no_missing_page_books'), 'info');
      }
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      return;
    }

    const errors = [];
    for (const bookId of bookIds) {
      try {
        const res = await api.scanSingleBook(state.currentLibraryType, bookId);
        if (!res.success) {
          errors.push(`ID:${bookId} ${res.error || 'unknown error'}`);
        }
      } catch (scanErr) {
        errors.push(`ID:${bookId} ${scanErr.message || scanErr}`);
      }
    }

    if (errors.length === 0) {
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('modal.scan_done'), 'success');
      }
      setTimeout(() => {
        if (typeof window.openBookDetail === 'function') {
          window.openBookDetail(null, seriesName, libraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
        }
      }, 1000);
    } else {
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      const message = i18n.t('modal.scan_fail', {error: errors.join('; ')});
      if (typeof window.showToast === 'function') {
        window.showToast(message, 'error');
      } else {
        alert(message);
      }
    }
  } catch (err) {
    console.error('[rescanMissingBooks] 오류:', err);
    btn.disabled = false;
    btn.innerHTML = originalHtml;
    if (typeof window.showToast === 'function') {
      window.showToast(feedbackText('modal.server_error', '서버 통신 중 오류가 발생했습니다.'), 'error');
    }
  }
}

export async function rescanSeries(event, seriesName, libraryId) {
  if (event) event.stopPropagation();

  // interactions.js가 document에 위임된 클릭 리스너를 쓰기 때문에 event.currentTarget은
  // 항상 document이지 실제로 클릭한 버튼이 아니다(위임 구조로 바뀌기 전 코드가 그대로 남아있던
  // 버그) — 클릭된 실제 지점에서 가장 가까운 버튼을 직접 찾는다.
  const btn = (event.target && typeof event.target.closest === 'function' && event.target.closest('button')) || event.currentTarget;
  const originalHtml = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin"></i> ${i18n.t('modal.scanning')}`;

  try {
    const bookIds = collectDetailBookIds();

    if (bookIds.length === 0) {
      if (typeof window.showToast === 'function') {
        window.showToast(feedbackText('detail.no_rescan_books', '다시 스캔할 도서가 없습니다.'), 'info');
      }
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      return;
    }

    const errors = [];
    for (const bookId of bookIds) {
      try {
        const res = await api.scanSingleBook(state.currentLibraryType, bookId);
        if (!res.success) {
          errors.push(`ID:${bookId} ${res.error || 'unknown error'}`);
        }
      } catch (scanErr) {
        errors.push(`ID:${bookId} ${scanErr.message || scanErr}`);
      }
    }

    if (errors.length === 0) {
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('modal.scan_done'), 'success');
      }
      setTimeout(() => {
        if (typeof window.openBookDetail === 'function') {
          window.openBookDetail(null, seriesName, libraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
        }
      }, 1000);
    } else {
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      const message = i18n.t('modal.scan_fail', {error: errors.join('; ')});
      if (typeof window.showToast === 'function') {
        window.showToast(message, 'error');
      } else {
        alert(message);
      }
    }
  } catch (err) {
    console.error('[rescanSeries] 오류:', err);
    btn.disabled = false;
    btn.innerHTML = originalHtml;
    if (typeof window.showToast === 'function') {
      window.showToast(feedbackText('modal.server_error', '서버 통신 중 오류가 발생했습니다.'), 'error');
    }
  }
}

export async function markSeriesCompleted(event, seriesName, libraryId) {
  if (event) event.stopPropagation();

  // interactions.js가 document에 위임된 클릭 리스너를 쓰기 때문에 event.currentTarget은
  // 항상 document이지 실제로 클릭한 버튼이 아니다(위임 구조로 바뀌기 전 코드가 그대로 남아있던
  // 버그) — 클릭된 실제 지점에서 가장 가까운 버튼을 직접 찾는다.
  const btn = (event.target && typeof event.target.closest === 'function' && event.target.closest('button')) || event.currentTarget;
  const originalHtml = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `<i class="fa-solid fa-circle-notch fa-spin"></i> ${i18n.t('detail.marking_completed')}`;

  try {
    const isAudiobook = state.currentLibraryType === 'audiobook';
    const bookIds = isAudiobook ? [] : collectDetailBookIds();
    const audioContext = isAudiobook ? collectDetailAudiobookContext() : { audiobookId: null, trackIds: [] };
    const hasTarget = isAudiobook
      ? (Number.isFinite(audioContext.audiobookId) && audioContext.audiobookId > 0)
      : (bookIds.length > 0);

    if (!hasTarget) {
      if (typeof window.showToast === 'function') {
        window.showToast(i18n.t('detail.no_books_to_mark_completed'), 'info');
      }
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      return;
    }

    const confirmed = window.confirm(i18n.t('detail.confirm_mark_series_completed'));
    if (!confirmed) {
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      return;
    }

    const res = await api.markSeriesAsCompleted(state.currentLibraryType, bookIds, {
      audiobook_id: audioContext.audiobookId,
      track_ids: audioContext.trackIds,
    });
    if (res && res.success) {
      if (typeof window.showToast === 'function') {
        const count = res.updated_count || 0;
        const message = isAudiobook
          ? i18n.t('detail.mark_audiobook_completed_done', { count })
          : i18n.t('detail.mark_series_completed_done', { count });
        window.showToast(message, 'success');
      }
      setTimeout(() => {
        if (typeof window.openBookDetail === 'function') {
          window.openBookDetail(null, seriesName, libraryId, state.detailRepresentativeBookId, state.detailDisplayTitle);
        }
      }, 600);
    } else {
      btn.disabled = false;
      btn.innerHTML = originalHtml;
      const message = (res && res.error) ? res.error : i18n.t('detail.mark_series_completed_fail');
      if (typeof window.showToast === 'function') {
        window.showToast(message, 'error');
      } else {
        alert(message);
      }
    }
  } catch (err) {
    console.error('[markSeriesCompleted] 오류:', err);
    btn.disabled = false;
    btn.innerHTML = originalHtml;
    if (typeof window.showToast === 'function') {
      window.showToast(i18n.t('detail.mark_series_completed_fail'), 'error');
    }
  }
}
