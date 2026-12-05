// Timed native scrolling: existing scroll listeners retain progress/lazy loading.
import { state } from '../state.js';
import { nextPage } from '../reader_loader.js';
import { vt, onViewerLanguageChange } from './viewer_i18n.js';
import { isEditingKeyEvent } from '../utils/key_target.js';

const modal = document.getElementById('media-viewer-modal');
const button = document.getElementById('viewer-auto-scroll-toggle');
const speedInput = document.getElementById('viewer-auto-scroll-speed');
const output = document.getElementById('viewer-auto-scroll-value');
const status = document.getElementById('viewer-auto-scroll-status');
const normalizeSpeed = value => Math.max(10, Math.min(200, Number(value) || 40));
let speed = 40;
try { speed = normalizeSpeed(localStorage.getItem('viewer_auto_scroll_speed')); } catch {}
let running = false;
let frame = 0;
let lastTime = null;
let position = 0;
let bookId = null;
let scrollTarget = null;
let activeMode = 'scroll';
let pageElapsed = 0;
let lastTurnPosition = null;
let interval = 5;
let displayMode = '';
let statusKey = null; // 마지막 정지 안내. 언어를 바꾸면 같은 안내를 새 언어로 다시 쓴다.
try { interval = Math.max(2, Math.min(120, Number(localStorage.getItem('viewer_auto_page_interval')) || 5)); } catch {}
const pageMode = () => localStorage.getItem('viewer_scroll_mode') !== 'scroll';

function available() {
  return modal && getComputedStyle(modal).display !== 'none'
    && ['zip','cbz','imgdir','txt','epub','pdf'].includes(String(state.currentViewerFormat || '').toLowerCase());
}

function getTarget() {
  if (!modal || getComputedStyle(modal).display === 'none'
      || localStorage.getItem('viewer_scroll_mode') !== 'scroll') return null;
  const format = String(state.currentViewerFormat || '').toLowerCase();
  const selector = ['zip', 'cbz', 'imgdir'].includes(format) ? '.comic-image-wrapper'
    : ['txt', 'epub'].includes(format) ? '#txt-scroll-wrapper'
    : format === 'pdf' ? '#pdf-render-area' : null;
  const target = selector && modal.querySelector(selector);
  return target && target.getClientRects().length ? target : null;
}

const STOP_MESSAGES = {
  end: ['viewer.auto.stopped_end', '마지막 페이지이거나 이동할 수 없어 자동 넘김을 정지했습니다.'],
  error: ['viewer.auto.stopped_error', '페이지 이동 중 오류가 발생해 정지했습니다.'],
  bottom: ['viewer.auto.stopped_bottom', '맨 아래에 도착해 자동 스크롤을 정지했습니다.'],
  paused: ['viewer.auto.paused', '자동 스크롤을 일시정지했습니다.'],
  manual: ['viewer.auto.paused_manual', '직접 조작하여 자동 스크롤을 일시정지했습니다.'],
};

function syncUI(message) {
  const enabled = pageMode() ? available() : !!getTarget();
  button.closest('.viewer-auto-scroll-settings').hidden = !enabled;
  button.disabled = !enabled;
  document.getElementById('viewer-auto-move-title').textContent = pageMode()
    ? vt('viewer.auto.page', '자동 페이지 넘김') : vt('viewer.auto.scroll', '자동 스크롤');
  document.getElementById('viewer-auto-move-label').textContent = pageMode()
    ? vt('viewer.auto.interval', '넘김 간격') : vt('viewer.auto.speed', '이동 속도');
  speedInput.setAttribute('aria-label', pageMode()
    ? vt('viewer.auto.interval_label', '자동 페이지 넘김 간격') : vt('viewer.auto.speed_label', '자동 스크롤 속도'));
  speedInput.min = pageMode() ? '2' : '10';
  speedInput.max = pageMode() ? '120' : '200';
  speedInput.step = pageMode() ? '1' : '10';
  speedInput.value = String(pageMode() ? interval : speed);
  button.textContent = running ? vt('viewer.auto.pause', '일시정지') : vt('viewer.auto.start', '시작');
  button.setAttribute('aria-pressed', String(running));
  output.textContent = pageMode()
    ? vt('viewer.auto.interval_value', '{value}초', { value: interval })
    : vt('viewer.auto.speed_value', '{value} px/초', { value: speed });
  statusKey = STOP_MESSAGES[message] ? message : null;
  status.textContent = statusKey ? vt(...STOP_MESSAGES[statusKey])
    : running ? vt('viewer.auto.running', '자동 이동 중 · 본문을 터치하거나 휠을 움직이면 정지합니다.')
      : vt('viewer.auto.idle', '원하는 간격·속도를 선택한 뒤 시작하세요.');
}

function stop(message) {
  running = false;
  cancelAnimationFrame(frame);
  frame = 0;
  lastTime = null;
  scrollTarget = null;
  syncUI(message);
}

function tick(time) {
  if (!running) return;
  const target = getTarget();
  if (document.hidden || !available() || (modal.dataset.displayMode || '') !== displayMode || (pageMode() ? 'page' : 'scroll') !== activeMode
      || (!pageMode() && (!target || target !== scrollTarget)) || state.activeBookId !== bookId) {
    stop(); return;
  }
  const elapsed = lastTime === null ? 0 : Math.min(100, Math.max(0, time - lastTime));
  lastTime = time;
  if (pageMode()) {
    const overlay = document.getElementById('viewer-common-overlay');
    const pair = modal.querySelector('.comic-page-pair');
    const busy = (overlay && getComputedStyle(overlay).display !== 'none')
      || (pair && pair.style.visibility === 'hidden');
    if (busy) pageElapsed = 0;
    else pageElapsed += elapsed;
    if (pageElapsed >= interval * 1000) {
      pageElapsed = 0;
      const slider = document.getElementById('viewer-page-slider');
      const positionKey = slider ? `${slider.value}/${slider.max}` : null;
      const lastImage = pair && [...pair.querySelectorAll('img[data-index]')]
        .some(img => Number(img.dataset.index) + 1 >= Number(slider?.max));
      const atEnd = slider && Number(slider.max) > 0 && (Number(slider.value) >= Number(slider.max)
        || (['zip','cbz','imgdir'].includes(state.currentViewerFormat) && lastImage));
      if (atEnd || (positionKey && positionKey === lastTurnPosition)) {
        stop('end'); return;
      }
      lastTurnPosition = positionKey;
      try { nextPage(); } catch { stop('error'); return; }
    }
    frame = requestAnimationFrame(tick);
    return;
  }
  const max = Math.max(0, target.scrollHeight - target.clientHeight);
  if (max <= 0 || target.scrollTop >= max - 1) {
    stop('bottom'); return;
  }
  // Keep fractional movement across frames, but respect layout/lazy image shifts.
  if (Math.abs(target.scrollTop - position) > 2) position = target.scrollTop;
  position = Math.min(max, position + speed * elapsed / 1000);
  target.scrollTo({top: position, behavior: 'instant'});
  frame = requestAnimationFrame(tick);
}

if (modal && button && speedInput && output && status) {
  speedInput.value = String(speed);
  button.addEventListener('click', () => {
    if (running) { stop('paused'); return; }
    scrollTarget = getTarget();
    if (!(pageMode() ? available() : scrollTarget) || document.hidden) return;
    running = true;
    bookId = state.activeBookId;
    activeMode = pageMode() ? 'page' : 'scroll';
    displayMode = modal.dataset.displayMode || '';
    position = scrollTarget?.scrollTop || 0;
    pageElapsed = 0;
    lastTurnPosition = null;
    lastTime = null;
    syncUI();
    frame = requestAnimationFrame(tick);
  });
  speedInput.addEventListener('input', () => {
    if (pageMode()) {
      interval = Math.max(2, Math.min(120, Number(speedInput.value) || 5));
      pageElapsed = 0;
      try { localStorage.setItem('viewer_auto_page_interval', String(interval)); } catch {}
    } else {
      speed = normalizeSpeed(speedInput.value);
      try { localStorage.setItem('viewer_auto_scroll_speed', String(speed)); } catch {}
    }
    syncUI();
  });
  const manualInput = event => {
    if (!running || event.target.closest?.('.ridi-view-settings')) return;
    stop('manual');
  };
  modal.addEventListener('wheel', manualInput, {passive: true, capture: true});
  modal.addEventListener('pointerdown', manualInput, {passive: true, capture: true});
  // 본문을 움직이는 키를 누르면 정지한다. 뷰어 안 검색칸·메모·플러그인 입력칸(열린 Shadow DOM 포함)에서 글을 쓰거나
  // 한글을 조합하며 누른 Space·화살표·Home·End·Escape는 그 칸의 것이라 정지하지 않는다(쪽 넘기기 키와 같은 판단).
  document.addEventListener('keydown', event => {
    if (!running || isEditingKeyEvent(event)) return;
    if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown', 'Home', 'End', 'Escape', ' '].includes(event.key)) manualInput(event);
  }, true);
  document.addEventListener('viewer-closed', () => stop());
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
  window.addEventListener('pagehide', () => stop());
  const observer = new MutationObserver(() => {
    if (running && (!available() || (pageMode() ? 'page' : 'scroll') !== activeMode || state.activeBookId !== bookId)) stop();
    else syncUI();
  });
  observer.observe(modal, {attributes: true, attributeFilter: ['style', 'data-display-mode', 'data-viewer-format']});
  const menu = document.getElementById('comic-overlay-menu');
  if (menu) observer.observe(menu, {attributes: true, attributeFilter: ['style']});
  onViewerLanguageChange(() => syncUI(statusKey || undefined));
  syncUI();
}
