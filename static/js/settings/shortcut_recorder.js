// Each mapping is local to this browser. Keep only one recorder armed.
const defaultSearchShortcut = { ctrlKey: false, altKey: true, shiftKey: false, metaKey: false, key: '`', code: 'Backquote', display: 'Alt + `' };

const modifierKeys = ['Control', 'Alt', 'Shift', 'Meta'];

function searchShortcut(event) {
  const modifiers = [];
  if (event.ctrlKey) modifiers.push('Ctrl');
  if (event.altKey) modifiers.push('Alt');
  if (event.shiftKey) modifiers.push('Shift');
  if (event.metaKey) modifiers.push('Win');
  if (modifierKeys.includes(event.key)) return null;
  let key = event.key;
  if (event.code === 'Space') key = 'Space';
  else if (event.code === 'Backquote') key = '`';
  else if (key.length === 1) key = key.toUpperCase();
  return {
    ctrlKey: event.ctrlKey, altKey: event.altKey, shiftKey: event.shiftKey, metaKey: event.metaKey,
    key: event.key, code: event.code, display: [...modifiers, key].join(' + '),
  };
}

export function initShortcutRecorderEvents() {
  const panel = document.getElementById('settings-tab-keys');
  if (!panel || panel.dataset.recorderBound) return;
  panel.dataset.recorderBound = '1';
  const status = panel.querySelector('[data-role="key-record-status"]');
  const recordTab = panel.querySelector('#record-tab-key');
  recordTab.checked = false;
  let active;

  function translate(node, key) {
    node.dataset.i18n = key;
    node.textContent = window.i18n.t(key);
  }

  function restore(input, target) {
    try {
      if (target) {
        const saved = localStorage.getItem('custom_key_' + target);
        input.value = saved === ' ' ? 'Space' : saved || input.defaultValue;
      } else {
        input.value = JSON.parse(localStorage.getItem('settings_search_shortcut'))?.display || defaultSearchShortcut.display;
      }
    } catch {
      input.value = input.defaultValue;
    }
  }

  function finish(message) {
    if (!active) return;
    const {button, input, target} = active;
    active = null;
    recordTab.checked = false;
    window.removeEventListener('keydown', capture, true);
    window.removeEventListener('keyup', releaseModifier, true);
    delete input.dataset.i18nPlaceholder;
    input.removeAttribute('placeholder');
    button.setAttribute('aria-pressed', 'false');
    translate(button.querySelector('span'), 'settings.btn_record');
    restore(input, target);
    translate(status, message);
  }

  function capture(event) {
    if (!active) return;
    if (active.includeTab && event.key === 'Escape' && !event.altKey && !event.ctrlKey && !event.shiftKey && !event.metaKey) {
      event.preventDefault();
      event.stopImmediatePropagation();
      finish('settings.key_record_cancelled');
      return;
    }
    if (!active.includeTab && event.key === 'Tab' && !event.altKey && !event.ctrlKey && !event.metaKey) {
      finish('settings.key_record_cancelled');
      return; // Let the browser move focus to the next or previous control.
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    if (event.repeat) return;
    active.pendingModifier = null;
    if (!event.key || event.isComposing || event.keyCode === 229 || ['Dead', 'Process', 'Unidentified'].includes(event.key)) return;
    if (active.target && modifierKeys.includes(event.key)) {
      const count = [event.ctrlKey, event.altKey, event.shiftKey, event.metaKey].filter(Boolean).length;
      if (count === 1) active.pendingModifier = event.key;
      return;
    }
    save(event);
  }

  function releaseModifier(event) {
    if (active?.pendingModifier !== event.key) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    save(event);
  }

  function save(event) {
    const {target} = active;
    const shortcut = target ? null : searchShortcut(event);
    if (!target && !shortcut) return;
    try {
      if (target) localStorage.setItem('custom_key_' + target, event.key);
      else localStorage.setItem('settings_search_shortcut', JSON.stringify(shortcut));
    } catch {
      finish('settings.key_record_failed');
      return;
    }
    finish('settings.key_record_saved');
    if (!target) window.applySearchShortcutSetting?.();
  }

  for (const row of panel.querySelectorAll('.shortcut-controls-wrap')) {
    const input = row.querySelector('input, textarea');
    const button = row.querySelector('.btn-record-key, #btn-record-shortcut');
    const reset = row.querySelector('.btn-reset-key, #btn-reset-shortcut');
    const target = button.dataset.target;
    restore(input, target);
    button.setAttribute('aria-pressed', 'false');

    button.addEventListener('click', () => {
      if (active?.button === button) {
        finish('settings.key_record_cancelled');
        return;
      }
      finish('settings.key_record_cancelled');
      active = {button, input, target, includeTab: recordTab.checked};
      button.focus();
      button.setAttribute('aria-pressed', 'true');
      translate(button.querySelector('span'), 'common.cancel');
      input.value = '';
      input.dataset.i18nPlaceholder = target ? 'settings.key_record_physical' : 'settings.key_record_shortcut';
      input.placeholder = window.i18n.t(input.dataset.i18nPlaceholder);
      translate(status, active.includeTab ? 'settings.key_record_waiting_tab' : 'settings.key_record_waiting');
      window.addEventListener('keydown', capture, true);
      window.addEventListener('keyup', releaseModifier, true);
    });

    button.addEventListener('blur', () => {
      if (active?.button === button) finish('settings.key_record_cancelled');
    });
    reset.addEventListener('click', () => {
      finish('settings.key_record_cancelled');
      try {
        if (target) localStorage.removeItem('custom_key_' + target);
        else localStorage.setItem('settings_search_shortcut', JSON.stringify(defaultSearchShortcut));
      } catch {
        translate(status, 'settings.key_record_failed');
        return;
      }
      restore(input, target);
      translate(status, 'settings.key_record_reset');
      if (!target) window.applySearchShortcutSetting?.();
    });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initShortcutRecorderEvents, { once: true });
} else {
  initShortcutRecorderEvents();
}
