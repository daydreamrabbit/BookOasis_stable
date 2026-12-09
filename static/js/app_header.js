import { state } from './state.js';
import { fetchBooksList, fetchBooksTotals } from './api.js';
import { mayLeaveVisibleDetail } from './detail/history_navigation.js';

const preferenceKeys = {
  recent: 'kiwiki:quick-home-recent',
  new: 'kiwiki:quick-home-new',
  comments: 'kiwiki:quick-series-comments',
};

function translate(key, fallback) {
  return window.i18n?.t?.(key, {}, fallback) || fallback;
}

function updatePreference(control) {
  const name = control.dataset.quickPreference;
  document.documentElement.toggleAttribute(`data-hide-quick-${name}`, !control.checked);
  window.refreshHomeWidgetDividers?.();
}

function initHeader() {
  const navigation = document.getElementById('header-navigation');
  const dialog = document.getElementById('quick-settings');
  if (!navigation || !dialog) return;

  const trigger = navigation.querySelector('summary');
  const search = document.getElementById('library-search');
  const theme = document.getElementById('quick-setting-theme');
  const status = document.getElementById('quick-setting-status');
  const preferences = [...dialog.querySelectorAll('[data-quick-preference]')];
  const installRow = dialog.querySelector('[data-quick-install]');
  let installPrompt;
  let navigationSerial = 0;

  function syncBookPaths() {
    const books = ['general', 'adult'].includes(state.currentLibraryType || 'general');
    navigation.querySelectorAll('[data-quick-book-nav]').forEach(button => { button.hidden = !books; });
  }
  syncBookPaths();
  window.addEventListener('kiwiki:session-change', syncBookPaths);
  window.addEventListener('kiwiki:view-changing', () => {
    ++navigationSerial;
    navigation.open = false;
  });

  for (const control of preferences) {
    const name = control.dataset.quickPreference;
    try { control.checked = localStorage.getItem(preferenceKeys[name]) !== '0'; } catch {}
    updatePreference(control);
    control.addEventListener('change', () => {
      try { localStorage.setItem(preferenceKeys[name], control.checked ? '1' : '0'); } catch {}
      updatePreference(control);
    });
  }

  function syncTheme() {
    const preference = document.documentElement.dataset.appThemePreference || '@system';
    for (const option of theme.querySelectorAll('[data-current-theme]')) option.remove();
    if (![...theme.options].some(option => option.value === preference)) {
      const option = new Option(preference, preference);
      option.dataset.currentTheme = '';
      theme.append(option);
    }
    theme.value = preference;
  }

  async function saveTheme(value) {
    theme.disabled = true;
    status.textContent = '';
    try {
      const { savePersonalTheme } = await import('./settings/general.js');
      await savePersonalTheme(value);
      return true;
    } catch {
      status.textContent = translate('settings.general_server_error', '설정을 저장하지 못했습니다.');
      return false;
    } finally {
      theme.disabled = false;
      syncTheme();
    }
  }
  theme.addEventListener('change', () => void saveTheme(theme.value));

  async function openRandom(button) {
    if (button.disabled || !mayLeaveVisibleDetail()) return;
    const type = state.currentLibraryType || 'general';
    const serial = ++navigationSerial;
    const scope = { type, libraryId: 'all', readFilter: '' };
    button.disabled = true;
    try {
      const totals = await fetchBooksTotals(scope);
      const count = Number(totals.total_series_count);
      if (!totals.success || !Number.isFinite(count) || count <= 0) throw new Error();
      const response = await fetchBooksList({
        ...scope, page: Math.floor(Math.random() * count) + 1, limit: 1, sort: 'asc', groupBy: 'default',
      });
      if (serial !== navigationSerial || type !== state.currentLibraryType) return;
      const item = response.series?.[0];
      if (!response.success || !item) throw new Error();
      window.openBookDetail?.(null, item.series_name || item.title, item.library_id,
        item.representative_book_id || item.id, item.series_alias || item.title || '');
    } catch {
      if (serial === navigationSerial) window.showToast?.(translate('header.quick_random_empty', '열 수 있는 작품을 찾지 못했습니다.'), 'warning');
    } finally {
      button.disabled = false;
    }
  }

  function showQuickSettings() {
    if (dialog.open) return;
    syncTheme();
    status.textContent = '';
    dialog.showModal();
  }

  dialog.addEventListener('close', () => {
    const active = document.activeElement;
    if (active === document.body || dialog.contains(active) || navigation.contains(active)) trigger.focus();
  });
  document.addEventListener('click', event => {
    const target = event.target.closest?.('button');
    const action = target?.dataset.quickAction;
    if (navigation.open && (target && navigation.contains(target) || !navigation.contains(event.target))) {
      navigation.open = false;
    }
    if (action === 'settings') showQuickSettings();
    if (action === 'close') dialog.close();
    if (action === 'full-settings' && mayLeaveVisibleDetail()) {
      dialog.close();
      window.selectCategory?.('settings');
    }
    if (action === 'filters') {
      dialog.close();
      document.getElementById('btn-advanced-search')?.click();
    }
    if (action === 'new' && mayLeaveVisibleDetail()) {
      void window.selectCategory?.('home')?.then(() => {
        document.getElementById('home-widget-core.new')?.scrollIntoView({block: 'start'});
      });
    }
    if (action === 'random') void openRandom(target);
    if (action === 'install' && installPrompt) {
      void installPrompt.prompt();
      installPrompt = null;
      installRow.hidden = true;
    }
    if (action === 'reset' && !theme.disabled) {
      void saveTheme('@system').then(saved => {
        if (!saved) return;
        for (const control of preferences) {
          control.checked = true;
          try { localStorage.removeItem(preferenceKeys[control.dataset.quickPreference]); } catch {}
          updatePreference(control);
        }
      });
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && navigation.open) {
      navigation.open = false;
      trigger.focus();
    }
  });
  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    installPrompt = event;
    installRow.hidden = false;
  });
  search?.setAttribute('aria-controls', 'library-search-preview');
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initHeader);
else initHeader();
