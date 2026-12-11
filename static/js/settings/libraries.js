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

// 사이드바에 서재 목록 안내('일부만 받음' 또는 '불러오지 못함')가 있는지(category/index.js). 전화기에서는 접힌 메뉴 안에 있다.
function sidebarNoticeShown() {
  return !!document.getElementById('sidebar-libraries-degraded');
}

// 그 안내가 문의 번호를 보이는지. 연결이 끊겨 실패한 안내에는 번호가 없다.
function sidebarReferenceShown() {
  return !!document.querySelector('#sidebar-libraries-degraded .app-state__ref');
}

// DB가 잠시 바빠 서재 목록을 일부만 받았을 때의 안내. 정말 서재가 없을 때의 문구와 다르게, 지워진 것이
// 없다고 알린다. 문의 번호는 사이드바 안내가 이미 번호를 보이면 감춘다(한 화면에 한 번).
// 지우지 않고 감춘다. 사이드바 안내가 나중에 번호 없이 다시 그려지거나(연결 끊김) 사라지면 category/index.js가
// 이 번호를 다시 보인다. 그렇지 않으면 화면 어디에도 번호가 남지 않는다.
function showDegradedStatus(status, data, hasRows) {
  const text = document.createElement('span');
  text.dataset.i18n = hasRows ? 'settings.libraries_partial' : 'settings.libraries_degraded';
  text.textContent = i18n.t(text.dataset.i18n);
  const reference = createErrorReference(errorReference(data));
  if (reference) reference.hidden = sidebarReferenceShown();
  status.replaceChildren(...[text, reference].filter(Boolean));
}

function libraryRow(library, type, countsUnavailable, isCurrent) {
  const row = document.getElementById('settings-library-row').content.firstElementChild.cloneNode(true);
  i18n.translateDOM(row);
  row.querySelector('strong').textContent = library.name;
  row.querySelector('.settings-library-path').textContent = library.physical_path;
  const count = row.querySelector('.settings-library-count');
  count.hidden = countsUnavailable;
  if (!countsUnavailable) count.textContent = i18n.t('settings.libraries_item_count', { count: library.book_count || 0 });
  for (const button of row.querySelectorAll('button')) {
    const isEdit = button.dataset.action === 'edit';
    button.setAttribute('aria-label', i18n.t(isEdit ? 'settings.libraries_edit_named' : 'settings.libraries_scan_named', { name: library.name }));
    button.onclick = async () => {
      if (!isCurrent()) return;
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
  const sectionId = state.currentLibrarySectionId;
  const isCurrent = () => request === latestLoad && type === state.currentLibraryType
    && sectionId === state.currentLibrarySectionId && panelIsOpen();
  const panel = document.getElementById('settings-tab-libraries');
  const list = panel.querySelector('ul');
  const status = panel.querySelector('[role="status"]');
  const add = document.getElementById('settings-library-add');
  const refresh = document.getElementById('settings-library-refresh');
  if (!state.librarySectionsEnabled) {
    panel.querySelector('.settings-library-type').textContent = i18n.t('header.' + typeLabels[type]);
  }
  refresh.onclick = loadSettingsLibraries;
  add.onclick = () => {
    if (isCurrent()) triggerAddLibrary();
  };
  add.disabled = true;
  list.replaceChildren();
  status.textContent = i18n.t('common.loading');
  try {
    let data = await fetchLibraries(type);
    if (!isCurrent()) return;
    const countsUnavailable = data?.error_code === 'library_counts_unavailable';
    if (countsUnavailable) {
      data = await fetchLibraries(type, { counts: false });
      if (!isCurrent()) return;
    }
    if (!data.success || !Array.isArray(data.libraries)) throw new Error();
    const degraded = data.degraded === true;
    // 일부만 받은 응답에 그룹이 빠져 있으면 알던 그룹을 지우지 않는다(편집할 때 그룹이 풀리지 않게).
    if (Array.isArray(data.groups) || !degraded) state.libraryGroups = data.groups || [];
    state.libraryKinds = data.kinds || [];
    const rows = document.createDocumentFragment();
    const sidebar = document.getElementById('sidebar-categories');
    const sidebarRows = sidebar?.dataset.libraryType === type
      ? sidebar.querySelectorAll('li[data-type="custom"]') : [];
    const visibleOrder = new Map(Array.from(
      sidebarRows,
      (item, index) => [String(item.dataset.id), index],
    ));
    const ordered = [...data.libraries].sort((a, b) =>
      (visibleOrder.get(String(a.id)) ?? Infinity) - (visibleOrder.get(String(b.id)) ?? Infinity));
    ordered.forEach(library => rows.append(libraryRow(library, type, countsUnavailable, isCurrent)));
    list.replaceChildren(rows);
    if (degraded) showDegradedStatus(status, data, data.libraries.length > 0);
    else status.textContent = data.libraries.length ? '' : i18n.t('settings.libraries_empty');
    add.disabled = false;
  } catch {
    if (isCurrent()) status.textContent = i18n.t('settings.libraries_load_error');
  }
}

window.addEventListener('kiwiki:libraries-changed', event => {
  if (event.detail?.type === state.currentLibraryType && panelIsOpen()) loadSettingsLibraries();
});

// 이 탭이 '일부만 받음'을 보이는 동안 사이드바가 서재 목록을 온전히 다시 받았으면(안내가 사라짐) 이 탭도 다시 읽는다.
window.addEventListener('library:categories-rendered', event => {
  const degradedShown = !!document.querySelector('#settings-tab-libraries .settings-library-status [data-i18n^="settings.libraries_"]');
  if (degradedShown && !sidebarNoticeShown() && event.detail?.libraryType === state.currentLibraryType && panelIsOpen()) {
    loadSettingsLibraries();
  }
});
