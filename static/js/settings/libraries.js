import { state } from '../state.js';
import { fetchLibraries } from '../api.js';
import { createErrorReference, errorReference } from '../app_state.js';
import { setCurrentTargetLibrary, triggerAddLibrary, triggerEditLibrary, triggerScanLibrary } from '../category.js';

const typeLabels = { general: 'general_books', adult: 'adult_books', audiobook: 'audiobooks', video: 'videos' };
let latestLoad = 0;

function panelIsOpen() {
  return window.currentUser?.role === 'admin'
    && document.getElementById('settings-tab-libraries')?.getClientRects().length > 0;
}

// 사이드바에 같은 '일부만 받음' 안내(문의 번호 포함)가 있는지(category/index.js). 전화기에서는 접힌 메뉴 안에 있다.
function sidebarNoticeShown() {
  return !!document.getElementById('sidebar-libraries-degraded');
}

// DB가 잠시 바빠 서재 목록을 일부만 받았을 때의 안내. 정말 서재가 없을 때의 문구와 다르게, 지워진 것이
// 없다고 알린다. 문의 번호는 사이드바 안내에 이미 있으면 여기서 다시 쓰지 않는다(한 화면에 한 번).
function showDegradedStatus(status, data, hasRows) {
  const text = document.createElement('span');
  text.dataset.i18n = hasRows ? 'settings.libraries_partial' : 'settings.libraries_degraded';
  text.textContent = i18n.t(text.dataset.i18n);
  const reference = sidebarNoticeShown() ? null : createErrorReference(errorReference(data));
  status.replaceChildren(...[text, reference].filter(Boolean));
}

function libraryRow(library, type) {
  const row = document.getElementById('settings-library-row').content.firstElementChild.cloneNode(true);
  i18n.translateDOM(row);
  row.querySelector('strong').textContent = library.name;
  row.querySelector('.settings-library-path').textContent = library.physical_path;
  const count = row.querySelector('.settings-library-count');
  count.textContent = i18n.t('settings.libraries_item_count', { count: library.book_count || 0 });
  for (const button of row.querySelectorAll('button')) {
    const isEdit = button.dataset.action === 'edit';
    button.setAttribute('aria-label', i18n.t(isEdit ? 'settings.libraries_edit_named' : 'settings.libraries_scan_named', { name: library.name }));
    button.onclick = async () => {
      if (!panelIsOpen() || type !== state.currentLibraryType) return;
      setCurrentTargetLibrary({ type: 'custom', id: library.id, name: library.name, libraryType: type, record: library });
      if (isEdit) return triggerEditLibrary();
      button.disabled = true;
      try { await triggerScanLibrary(); }
      finally { button.disabled = false; }
    };
  }
  return row;
}

export async function loadSettingsLibraries() {
  if (!panelIsOpen()) return;
  const request = ++latestLoad;
  const type = state.currentLibraryType;
  const panel = document.getElementById('settings-tab-libraries');
  const list = panel.querySelector('ul');
  const status = panel.querySelector('[role="status"]');
  const add = document.getElementById('settings-library-add');
  const refresh = document.getElementById('settings-library-refresh');
  panel.querySelector('.settings-library-type').textContent = i18n.t('header.' + typeLabels[type]);
  refresh.onclick = loadSettingsLibraries;
  add.onclick = () => {
    if (panelIsOpen() && type === state.currentLibraryType) triggerAddLibrary();
  };
  add.disabled = true;
  list.replaceChildren();
  status.textContent = i18n.t('common.loading');
  const isCurrent = () => request === latestLoad && type === state.currentLibraryType && panelIsOpen();
  try {
    const data = await fetchLibraries(type);
    if (!isCurrent()) return;
    if (!data.success || !Array.isArray(data.libraries)) throw new Error();
    const degraded = data.degraded === true;
    // 일부만 받은 응답에 그룹이 빠져 있으면 알던 그룹을 지우지 않는다(편집할 때 그룹이 풀리지 않게).
    if (Array.isArray(data.groups) || !degraded) state.libraryGroups = data.groups || [];
    state.libraryKinds = data.kinds || [];
    const rows = document.createDocumentFragment();
    data.libraries.forEach(library => rows.append(libraryRow(library, type)));
    list.replaceChildren(rows);
    if (degraded) showDegradedStatus(status, data, data.libraries.length > 0);
    else status.textContent = data.libraries.length ? '' : i18n.t('settings.libraries_empty');
    add.disabled = false;
  } catch {
    if (isCurrent()) status.textContent = i18n.t('settings.libraries_load_error');
  }
}

window.addEventListener('bookoasis:libraries-changed', event => {
  if (event.detail?.type === state.currentLibraryType && panelIsOpen()) loadSettingsLibraries();
});

// 이 탭이 '일부만 받음'을 보이는 동안 사이드바가 서재 목록을 온전히 다시 받았으면(안내가 사라짐) 이 탭도 다시 읽는다.
window.addEventListener('library:categories-rendered', event => {
  const degradedShown = !!document.querySelector('#settings-tab-libraries .settings-library-status [data-i18n^="settings.libraries_"]');
  if (degradedShown && !sidebarNoticeShown() && event.detail?.libraryType === state.currentLibraryType && panelIsOpen()) {
    loadSettingsLibraries();
  }
});
