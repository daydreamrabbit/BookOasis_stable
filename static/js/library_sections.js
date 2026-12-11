const API_URL = '/api/media/library-sections';

let initialization;
let onSelect;
let manageButton;
let selectedId = null;
const sectionsById = new Map();
const sectionButtons = new Map();

function translated(key, fallback) {
  const value = window.i18n?.t?.(key);
  return value && value !== key ? value : fallback;
}

export function selectLibrarySection(id) {
  selectedId = id == null ? null : String(id);
  sectionButtons.forEach((button, sectionId) => {
    const selected = sectionId === selectedId;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-pressed', String(selected));
  });
  if (manageButton) manageButton.hidden = !sectionsById.has(selectedId);
}

function activateSection(section, removedId) {
  selectLibrarySection(section?.id);
  onSelect?.(section, removedId);
}

function addSection(tabs, section) {
  const id = String(section.id);
  sectionsById.set(id, section);
  let button = sectionButtons.get(id);
  if (!button) {
    button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn-toggle';
    button.dataset.librarySectionId = id;
    button.addEventListener('click', () => activateSection(sectionsById.get(id)));
    sectionButtons.set(id, button);
  }
  button.textContent = section.name;
  tabs.append(button);
  return button;
}

function setSections(tabs, sections) {
  const available = new Set(sections.map(section => String(section.id)));
  sectionButtons.forEach((button, id) => {
    if (!available.has(id)) {
      button.remove();
      sectionButtons.delete(id);
      sectionsById.delete(id);
    }
  });
  sections.forEach(section => addSection(tabs, section));
  selectLibrarySection(selectedId);
}

async function requestSection(method, id, fields) {
  const url = id == null ? API_URL : [API_URL, id].join('/');
  const response = await fetch(url, {
    method,
    ...(fields && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(fields) }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    const failure = new Error();
    failure.sectionMessage = typeof data.error === 'string' ? data.error : '';
    throw failure;
  }
  return data;
}

function bindSectionForm(root, tabs) {
  const dialog = document.querySelector('[data-library-section-dialog]');
  if (!dialog) return;
  const form = dialog.querySelector('[data-library-section-form]');
  const title = dialog.querySelector('#library-section-dialog-title');
  const error = dialog.querySelector('[data-library-section-error]');
  const controls = dialog.querySelector('[data-library-section-edit-actions]');
  const typeGroup = dialog.querySelector('[data-library-section-type-group]');
  const name = form.elements.namedItem('name');
  const type = form.elements.namedItem('type');
  const submit = form.querySelector('[type="submit"]');
  const add = root.querySelector('[data-library-section-add]');
  const previous = controls.querySelector('[data-library-section-move="previous"]');
  const next = controls.querySelector('[data-library-section-move="next"]');
  const remove = controls.querySelector('[data-library-section-delete]');
  let editing = null;
  let pending = false;

  function editActions() {
    const button = sectionButtons.get(editing);
    previous.disabled = pending || !button?.previousElementSibling;
    next.disabled = pending || !button?.nextElementSibling;
    remove.disabled = pending;
    submit.disabled = pending;
  }

  function open(section) {
    if (pending) return;
    editing = section ? String(section.id) : null;
    form.reset();
    name.setCustomValidity('');
    error.textContent = '';
    name.value = section?.name ?? '';
    controls.hidden = !section;
    typeGroup.hidden = Boolean(section);
    title.dataset.i18n = section ? 'header.library_section_manage' : 'settings.libraries_add';
    title.textContent = translated(title.dataset.i18n, section ? '서재 관리' : '서재 추가');
    submit.dataset.i18n = section ? 'common.save' : 'settings.libraries_add';
    submit.textContent = translated(submit.dataset.i18n, section ? '저장' : '서재 추가');
    editActions();
    dialog.showModal();
    name.focus();
  }

  async function update(action, failureKey, fallback) {
    if (pending) return;
    pending = true;
    error.textContent = '';
    editActions();
    try {
      await action();
    } catch (failure) {
      error.textContent = failure.sectionMessage || translated(failureKey, fallback);
    } finally {
      pending = false;
      editActions();
    }
  }

  add.addEventListener('click', () => open(null));
  manageButton.addEventListener('click', () => {
    const current = sectionsById.get(selectedId);
    if (current) open(current);
  });
  dialog.querySelectorAll('[data-library-section-cancel], [data-library-section-close]').forEach(button => {
    button.addEventListener('click', () => { if (!pending) dialog.close(); });
  });
  dialog.addEventListener('cancel', event => { if (pending) event.preventDefault(); });
  name.addEventListener('input', () => name.setCustomValidity(''));

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const sectionName = name.value.trim();
    if (!sectionName) {
      name.setCustomValidity(translated('header.library_section_name_required', '서재 이름을 입력해 주세요.'));
      name.reportValidity();
      return;
    }
    const rename = editing !== null;
    const failure = rename ? 'header.library_section_update_error' : 'header.library_section_create_error';
    await update(async () => {
      const { section } = await requestSection(rename ? 'PATCH' : 'POST', editing,
        rename ? { name: sectionName } : { name: sectionName, type: type.value });
      const button = sectionButtons.get(String(section.id));
      if (button) {
        button.textContent = section.name;
        sectionsById.set(String(section.id), section);
      } else {
        addSection(tabs, section);
      }
      dialog.close();
      if (!rename) activateSection(section);
      sectionButtons.get(String(section.id)).focus();
    }, failure, rename ? '서재를 변경하지 못했습니다.' : '서재를 추가하지 못했습니다.');
  });

  for (const move of [previous, next]) {
    move.addEventListener('click', () => update(async () => {
      const { sections } = await requestSection('PATCH', editing, { direction: move.dataset.librarySectionMove });
      setSections(tabs, sections);
    }, 'header.library_section_update_error', '서재를 변경하지 못했습니다.'));
  }

  remove.addEventListener('click', () => {
    if (!window.confirm(translated('header.library_section_delete_confirm', '이 서재를 삭제하시겠습니까?'))) return;
    return update(async () => {
      await requestSection('DELETE', editing);
      const removed = editing;
      const button = sectionButtons.get(removed);
      const neighbor = button.nextElementSibling ?? button.previousElementSibling;
      button.remove();
      sectionButtons.delete(removed);
      sectionsById.delete(removed);
      dialog.close();
      activateSection(sectionsById.get(neighbor?.dataset.librarySectionId) ?? null, removed);
      (neighbor ?? add).focus();
    }, 'header.library_section_update_error', '서재를 변경하지 못했습니다.');
  });
}

async function loadSections(root, tabs) {
  const status = root.querySelector('[data-library-section-status]');
  let sections;
  try {
    const response = await fetch(API_URL, { cache: 'no-store' });
    const data = await response.json();
    if (!response.ok || !data.success || !Array.isArray(data.sections)) throw new Error('Invalid library section list');
    sections = data.sections;
  } catch {
    root.hidden = false;
    status.textContent = translated('header.library_sections_load_error', '서재 목록을 불러오지 못했습니다.');
    return [];
  }
  if (sections.length) root.hidden = false;
  setSections(tabs, sections);
  return sections;
}

export async function initLibrarySections(callback) {
  const root = document.getElementById('library-sections');
  if (!root) return [];
  onSelect = callback;
  if (!initialization) {
    const tabs = root.querySelector('[data-library-section-tabs]');
    manageButton = root.querySelector('[data-library-section-manage]');
    bindSectionForm(root, tabs);
    initialization = loadSections(root, tabs);
  }
  return initialization;
}
