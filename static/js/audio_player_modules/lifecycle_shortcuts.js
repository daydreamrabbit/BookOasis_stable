// lifecycle_shortcuts.js - 전역 단축키/라이프사이클 저장 이벤트 전담
import { isEditingKeyEvent } from '../utils/key_target.js';

function isTextInputFocused() {
  const active = document.activeElement;
  const activeTag = (active && active.tagName) ? active.tagName.toUpperCase() : '';
  return ['INPUT', 'TEXTAREA', 'SELECT'].includes(activeTag) || !!(active && active.isContentEditable);
}

export function initAudioLifecycleAndShortcuts(deps) {
  if (window.__audioLifecycleAndShortcutsBound) return;

  const {
    getModalElement,
    isModalOpen,
    isAudioActive,
    onEscape,
    onTogglePlay,
    onSkipBackward,
    onSkipForward,
    onPageHide,
    onBeforeUnload,
    onVisibilityHidden,
    onVisibilityVisible
  } = deps;

  // 같은 키 이벤트를 플레이어와 window에서 두 번 처리하지 않는다(재생/일시정지가 두 번 뒤집히면 그대로다).
  const handledEvents = new WeakSet();
  const onShortcutKeydown = (e) => {
    if (handledEvents.has(e)) return;
    handledEvents.add(e);
    if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || e.ctrlKey || e.altKey || e.metaKey ||
        document.getElementById('media-viewer-modal')?.style.display === 'flex') return;
    const modalOpen = !!isModalOpen();
    const audioActive = !!isAudioActive();

    if (modalOpen && e.key === 'Escape') {
      e.preventDefault();
      onEscape();
      return;
    }

    if (!modalOpen && !audioActive) return;
    // Shadow DOM 안의 입력칸(플러그인 위젯 등)은 document.activeElement가 그 주인으로 보이므로 키를 받은 요소도 본다.
    if (isTextInputFocused() || isEditingKeyEvent(e)) return;

    const key = String(e.key || '').toLowerCase();

    // '<' / '>'는 키보드 레이아웃에 따라 ',' / '.' 키로 들어올 수 있어 둘 다 허용한다.
    if (key === 's') {
      e.preventDefault();
      onTogglePlay();
    } else if (key === '<' || key === ',') {
      e.preventDefault();
      onSkipBackward();
    } else if (key === '>' || key === '.') {
      e.preventDefault();
      onSkipForward();
    }
  };
  window.addEventListener('keydown', onShortcutKeydown);
  // 펼친 플레이어와 그 위의 목차 서랍은 대화상자라서(utils/focus_trap.js) 안에서 누른 키가 window까지 올라가지 않는다.
  // 플레이어 요소에서 캡처 단계로도 받아, 초점이 플레이어나 서랍 안에 있어도 S·<·> 단축키가 듣게 한다.
  // (Esc와 Tab은 대화상자가 먼저 처리한다.)
  const modal = typeof getModalElement === 'function' ? getModalElement() : null;
  if (modal) modal.addEventListener('keydown', onShortcutKeydown, true);

  window.addEventListener('pagehide', () => {
    onPageHide();
  });

  window.addEventListener('beforeunload', () => {
    onBeforeUnload();
  });

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      onVisibilityHidden();
    } else if (document.visibilityState === 'visible') {
      onVisibilityVisible();
    }
  });

  window.__audioLifecycleAndShortcutsBound = true;
}
