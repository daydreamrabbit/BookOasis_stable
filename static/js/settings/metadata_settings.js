// metadata_settings.js - 라이브러리 설정의 메타데이터 수집 / 표지 / 작품 정보 / 유지보수 탭
//
// 네 탭은 같은 설정 묶음(/api/settings/metadata?type=...)을 기능별로 나눠 보여 준다.
// - 적용 범위는 화면 위 보관함 종류(일반/성인/오디오북/영상)를 따른다. 일반 도서가 기본값이고
//   다른 보관함에서는 바꾼 항목만 그 보관함에 따로 저장된다(일반 설정 따르기로 되돌릴 수 있다).
// - 구역(form)마다 바뀐 항목만 PATCH한다. 저장하지 않은 다른 구역의 입력은 그대로 둔다.
// - 플러그인 관리 목록이나 외부 스크립트는 쓰지 않는다.
import { state } from '../state.js';
import {
  KIND_SETTING_KEYS, SECRET_KEYS, SETTING_KINDS,
  boolSetting, buildPatchBody, canonFields, canonKinds, canonSections, displayedKinds, encodeLike,
  fieldFromError, isExtensionRenderer, isScopeEditable, kindMigrationValues, kindsFromLibraries, knownSections,
  normalizeSettingsResponse, normalizeText, parseConversionMap, parseFields, parseSections, parseSources,
  safeType, scopedSettings, secretState, serializeConversionMap, serializeFields, serializeKinds, serializeSources,
  shiftSourceUnit, moveSource, sourceUnits, toInt,
} from './metadata_settings_model.js';
import { fetchMetadataSettings, patchMetadataSettings } from './metadata_settings_api.js';
import {
  confirmAction, createErrorReference, describeError, describeFailure, element, iconButton, isAdmin, setStatus, t, toast, translated,
  typeLabel, view,
} from './metadata_settings_dom.js';
import {
  bindMetadataOperations, openMetadataOperations, refreshMetadataOperationText, setMetadataOperationLibraries,
  setMetadataOperationScope, stopMetadataOperations,
} from './metadata_operations.js';

export const METADATA_SETTINGS_TABS = Object.freeze([
  'metadata-collection', 'metadata-covers', 'metadata-works', 'metadata-maintenance',
]);

const LIBRARY_CACHE_MS = 30000;

const ctx = {
  scope: null,          // 화면에 올라와 있는 보관함 종류
  server: null,         // 마지막으로 받은 서버 상태
  epoch: 0,             // 늦게 도착한 조회 응답을 버리기 위한 번호
  loading: null,
  abort: null,
  busy: false,          // 저장/복원/삭제는 한 번에 하나만
  kinds: { type: null, list: null, error: false },
  libraries: new Map(), // type -> { at, promise }
  runtimeBase: null,
};
const bindings = new Map();
let bound = false;

function panels() {
  return Array.from(view().querySelectorAll('[data-meta-panel]'));
}

function forms() {
  return Array.from(view().querySelectorAll('form[data-meta-section]'));
}

function rootFieldset(form) {
  return form.querySelector(':scope > fieldset');
}

function saveStatus(form) {
  return form.querySelector('[data-meta-save-status]');
}

function panelVisible(tabId) {
  return !!view().querySelector(`[data-meta-panel="${tabId}"]`)?.getClientRects().length;
}

function anyPanelVisible() {
  return panels().some(panel => panel.getClientRects().length > 0);
}

// ── 항목별 화면 연결 ────────────────────────────────────────
// canon(raw): 서버 값의 비교용 표현, write(raw): 화면에 쓰기, read(): 화면 값의 비교용 표현,
// wire(sample): 서버가 준 표현(sample)에 맞춘 저장값.

function boolBinding(key, wrapper) {
  const input = wrapper.querySelector(`input[name="${key}"]`);
  return {
    control: input,
    canon: (raw, settings) => String(boolSetting(key, { ...settings, [key]: raw })),
    write: (raw, settings) => { input.checked = boolSetting(key, { ...settings, [key]: raw }); },
    read: () => String(input.checked),
    wire: sample => encodeLike('bool', sample, input.checked),
  };
}

function textBinding(key, wrapper) {
  const input = wrapper.querySelector(`[name="${key}"]`);
  return {
    control: input,
    canon: raw => normalizeText(raw),
    write: raw => { input.value = String(raw ?? ''); },
    read: () => normalizeText(input.value),
    wire: () => normalizeText(input.value),
    validate: () => input.reportValidity(),
  };
}

function intBinding(key, wrapper) {
  const input = wrapper.querySelector(`[name="${key}"]`);
  // 숫자가 아닌 입력은 "바뀜"으로 잡아 저장 전에 검증에 걸리게 한다.
  const typed = () => {
    const raw = input.value.trim();
    return /^\d+$/.test(raw) ? String(Number(raw)) : `?${raw}`;
  };
  return {
    control: input,
    canon: raw => String(toInt(raw, 0)),
    write: raw => { input.value = String(toInt(raw, 0)); },
    read: typed,
    wire: sample => encodeLike('int', sample, toInt(input.value, 0)),
    validate: () => input.reportValidity() && !typed().startsWith('?'),
  };
}

function sourcesBinding(key, wrapper) {
  const list = wrapper.querySelector('[data-meta-sources]');
  const live = wrapper.querySelector('[data-meta-sources-live]');
  let order = parseSources(undefined).order;
  let selected = new Set();
  const names = unit => unit.sources.map(source => t(`source_${source}`)).join(' · ');

  function render() {
    const units = sourceUnits(order);
    list.replaceChildren(...units.map((unit, index) => {
      const item = element('li', `meta-source-unit${unit.sources.length > 1 ? ' is-group' : ''}`);
      item.dataset.sourceUnit = unit.sources[0];
      const grip = element('span', 'meta-source-grip', '⠿');
      grip.draggable = true;
      grip.setAttribute('aria-hidden', 'true');
      grip.title = t('sources_drag');
      const rows = element('div', 'meta-source-rows');
      unit.sources.forEach(source => {
        const label = element('label', 'meta-source-row');
        const input = element('input');
        input.type = 'checkbox';
        input.dataset.metaSource = source;
        input.checked = selected.has(source);
        label.classList.toggle('is-selected', input.checked);
        label.append(input, translated(element('span'), `source_${source}`));
        rows.append(label);
      });
      const moves = element('div', 'meta-source-moves');
      [[-1, 'fa-chevron-up', 'sources_move_up'], [1, 'fa-chevron-down', 'sources_move_down']].forEach(([delta, icon, labelKey]) => {
        const button = iconButton('meta-icon-button', icon, t(labelKey, { name: names(unit) }));
        button.dataset.metaSourceMove = String(delta);
        button.disabled = !units[index + delta];
        moves.append(button);
      });
      item.append(grip, rows, moves);
      return item;
    }));
  }

  function reorder(next, movedKey, delta = 0) {
    if (!next) return;
    order = next;
    render();
    const units = sourceUnits(order);
    const position = units.findIndex(unit => unit.sources.includes(movedKey));
    const item = list.children[position];
    if (delta && item) {
      const buttons = Array.from(item.querySelectorAll('[data-meta-source-move]'));
      (buttons.find(button => button.dataset.metaSourceMove === String(delta) && !button.disabled)
        || buttons.find(button => !button.disabled))?.focus();
    }
    if (live && position >= 0) live.textContent = t('sources_moved', { name: names(units[position]), position: position + 1 });
  }

  list.addEventListener('change', event => {
    const source = event.target.dataset?.metaSource;
    if (!source) return;
    if (event.target.checked) selected.add(source);
    else selected.delete(source);
    event.target.closest('label').classList.toggle('is-selected', event.target.checked);
  });
  list.addEventListener('click', event => {
    const button = event.target.closest('[data-meta-source-move]');
    if (!button || button.disabled) return;
    const unitKey = button.closest('[data-source-unit]').dataset.sourceUnit;
    const delta = Number(button.dataset.metaSourceMove);
    reorder(shiftSourceUnit(order, unitKey, delta), unitKey, delta);
  });
  list.addEventListener('dragstart', event => {
    const item = event.target.closest?.('[data-source-unit]');
    if (!item || !event.target.classList.contains('meta-source-grip')) return;
    item.classList.add('is-dragging');
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', item.dataset.sourceUnit);
  });
  list.addEventListener('dragend', () => {
    list.querySelectorAll('.is-dragging').forEach(item => item.classList.remove('is-dragging'));
  });
  list.addEventListener('dragover', event => {
    if (event.target.closest?.('[data-source-unit]')) event.preventDefault();
  });
  list.addEventListener('drop', event => {
    const item = event.target.closest?.('[data-source-unit]');
    if (!item) return;
    event.preventDefault();
    const moved = event.dataTransfer.getData('text/plain');
    reorder(moveSource(order, moved, item.dataset.sourceUnit), moved);
  });

  return {
    control: list,
    canon: raw => { const parsed = parseSources(raw); return serializeSources(parsed.order, parsed.selected); },
    write: raw => { ({ order, selected } = parseSources(raw)); render(); },
    read: () => serializeSources(order, selected),
    wire: sample => encodeLike('sources', sample, serializeSources(order, selected)),
    retranslate: render,
  };
}

function fieldsBinding(key, wrapper) {
  const inputs = Array.from(wrapper.querySelectorAll('[data-meta-token]'));
  let extra = [];
  const checked = () => new Set(inputs.filter(input => input.checked).map(input => input.dataset.metaToken));
  const sync = () => inputs.forEach(input => input.closest('label').classList.toggle('is-selected', input.checked));
  wrapper.addEventListener('change', sync);
  return {
    control: inputs[0],
    // 비교 기준은 서버가 준 그대로다(번역가 자동 포함은 서버가 이미 반영해 보낸다).
    canon: raw => canonFields(parseFields(raw, 1).selected),
    write: (raw, settings) => {
      const parsed = parseFields(raw, settings.metadata_fields_version);
      extra = parsed.extra;
      inputs.forEach(input => { input.checked = parsed.selected.has(input.dataset.metaToken); });
      sync();
    },
    read: () => canonFields(checked()),
    wire: sample => encodeLike('fields', sample, serializeFields(checked(), extra)),
  };
}

function kindsBinding(key, wrapper) {
  const box = wrapper.querySelector('[data-meta-kinds]');
  const toggleKey = wrapper.dataset.metaKindsToggle;
  let raw;
  let lastIndex = -1;
  const available = () => (ctx.kinds.list || []).map(kind => kind.code);
  const inputs = () => Array.from(box.querySelectorAll('[data-meta-kind]'));
  const checked = () => new Set(inputs().filter(input => input.checked).map(input => input.dataset.metaKind));

  function sync() {
    const all = box.querySelector('[data-meta-kind-all]');
    const items = inputs();
    const count = items.filter(input => input.checked).length;
    if (all) {
      all.checked = items.length > 0 && count === items.length;
      all.indeterminate = count > 0 && count < items.length;
      all.closest('label').classList.toggle('is-selected', all.checked);
    }
    items.forEach(input => input.closest('label').classList.toggle('is-selected', input.checked));
  }

  function syncAvailability() {
    const toggle = toggleKey && wrapper.closest('form')?.querySelector(`input[name="${toggleKey}"]`);
    const enabled = !toggle || toggle.checked;
    wrapper.classList.toggle('is-disabled', !enabled);
    box.querySelectorAll('input').forEach(input => { input.disabled = !enabled; });
  }

  function render(selected) {
    lastIndex = -1;
    const list = ctx.kinds.list;
    if (!list) {
      box.replaceChildren(translated(element('span', 'meta-muted'), ctx.kinds.error ? 'kinds_error' : 'kinds_loading'));
      return;
    }
    if (!list.length) {
      box.replaceChildren(translated(element('span', 'meta-muted'), 'kinds_empty'));
      return;
    }
    const choice = (name, marker, value, isChecked) => {
      const label = element('label', 'meta-choice');
      const input = element('input');
      input.type = 'checkbox';
      input.dataset[marker] = value;
      input.checked = isChecked;
      label.append(input, name);
      return label;
    };
    const all = choice(translated(element('span'), 'kinds_all'), 'metaKindAll', key, false);
    all.classList.add('meta-choice--all');
    box.replaceChildren(all, ...list.map(kind => {
      const name = kind.code === 'unspecified' && (!kind.name || kind.name === kind.code)
        ? translated(element('span'), 'kinds_unspecified') : element('span', '', kind.name);
      return choice(name, 'metaKind', kind.code, selected.has(kind.code));
    }));
    sync();
    syncAvailability();
  }

  box.addEventListener('click', event => {
    const input = event.target;
    if (input.dataset?.metaKindAll !== undefined) {
      inputs().forEach(item => { item.checked = input.checked; });
    } else if (input.dataset?.metaKind !== undefined) {
      const items = inputs();
      const index = items.indexOf(input);
      if (event.shiftKey && lastIndex >= 0) {
        items.slice(Math.min(lastIndex, index), Math.max(lastIndex, index) + 1).forEach(item => { item.checked = input.checked; });
      }
      lastIndex = index;
    } else {
      return;
    }
    sync();
  });
  wrapper.closest('form')?.addEventListener('change', event => {
    if (event.target.name === toggleKey) syncAvailability();
  });

  return {
    control: box,
    ready: () => !!ctx.kinds.list,
    canon: value => canonKinds(displayedKinds(value, available(), 1), available()),
    write: (value, settings) => {
      raw = value;
      render(displayedKinds(value, available(), settings.metadata_kind_defaults_version));
    },
    read: () => canonKinds(checked(), available()),
    wire: sample => encodeLike('kinds', sample, serializeKinds(checked(), available(), raw)),
    retranslate: () => render(ctx.kinds.list ? checked() : new Set()),
    restore: codes => {
      inputs().forEach(input => { input.checked = codes.has(input.dataset.metaKind); });
      sync();
    },
    syncAvailability,
  };
}

function mapBinding(key, wrapper) {
  const list = wrapper.querySelector('[data-meta-conversions]');
  const subject = list.dataset.metaConversions;
  const rows = () => Array.from(list.querySelectorAll('.meta-conversion-row')).map(row => ({
    from: row.querySelector('[data-conversion-from]').value,
    to: row.querySelector('[data-conversion-to]').value,
  }));

  function addRow(rule = {}) {
    const row = element('div', 'meta-conversion-row');
    const input = (marker, labelKey, value) => {
      const field = element('input');
      field.type = 'text';
      field.dataset[marker] = '';
      field.value = value || '';
      field.setAttribute('aria-label', t(labelKey));
      field.placeholder = t(labelKey);
      return field;
    };
    const arrow = element('span', 'meta-conversion-arrow', '→');
    arrow.setAttribute('aria-hidden', 'true');
    const remove = iconButton('meta-icon-button meta-icon-button--danger', 'fa-xmark', t('conversion_remove'));
    remove.dataset.conversionRemove = '';
    row.append(input('conversionFrom', `conversion_from_${subject}`, rule.from), arrow,
      input('conversionTo', `conversion_to_${subject}`, rule.to), remove);
    list.append(row);
    return row;
  }

  function render(rules) {
    list.replaceChildren();
    (rules.length ? rules : [{}]).forEach(addRow);
  }

  list.addEventListener('click', event => {
    const button = event.target.closest('[data-conversion-remove]');
    if (!button) return;
    const row = button.closest('.meta-conversion-row');
    const neighbour = row.nextElementSibling || row.previousElementSibling;
    row.remove();
    (neighbour || addRow()).querySelector('[data-conversion-from]').focus();
  });
  wrapper.querySelector('[data-meta-add-conversion]').addEventListener('click', () => {
    addRow().querySelector('[data-conversion-from]').focus();
  });

  return {
    control: list,
    canon: raw => serializeConversionMap(parseConversionMap(raw)),
    write: raw => render(parseConversionMap(raw)),
    read: () => serializeConversionMap(rows()),
    wire: sample => encodeLike('map', sample, rows()),
    retranslate: () => render(rows()),
  };
}

function sectionsBinding(key, wrapper) {
  const type = wrapper.dataset.metaHomeType;
  const list = wrapper.querySelector('[data-meta-home-rows]');
  const addButton = wrapper.querySelector('[data-meta-home-add]');
  let sections = [];
  let libraries = null;   // null: 아직 모름(불러오는 중이거나 실패)
  let failed = false;
  const name = id => libraries?.find(library => String(library.id) === id)?.name || t('home_library');

  function render() {
    list.replaceChildren();
    if (!libraries) {
      list.append(translated(element('span', 'meta-muted'), failed ? 'home_load_error' : 'home_loading'));
      addButton.disabled = true;
      return;
    }
    if (!libraries.length) {
      list.append(translated(element('span', 'meta-muted'), `home_empty_${type}`));
      addButton.disabled = true;
      return;
    }
    sections.forEach((section, index) => {
      const row = element('div', 'meta-home-row');
      const librarySelect = element('select');
      librarySelect.setAttribute('aria-label', t('home_library_select'));
      libraries.filter(library => !sections.some((other, otherIndex) => otherIndex !== index && other.library_id === String(library.id)))
        .forEach(library => librarySelect.add(new Option(library.name, String(library.id))));
      librarySelect.value = section.library_id;
      librarySelect.addEventListener('change', () => {
        section.library_id = librarySelect.value;
        render();
        list.children[index]?.querySelector('select')?.focus();
      });
      const countSelect = element('select');
      countSelect.setAttribute('aria-label', t('home_count_select', { name: name(section.library_id) }));
      for (let count = 1; count <= 20; count += 1) countSelect.add(new Option(t('home_count', { count }), String(count)));
      countSelect.value = String(section.limit);
      countSelect.addEventListener('change', () => { section.limit = Number(countSelect.value); });
      const move = (delta, icon, labelKey) => {
        const button = iconButton('meta-icon-button', icon, t(labelKey, { name: name(section.library_id) }));
        button.dataset.metaHomeMove = String(delta);
        button.disabled = !sections[index + delta];
        button.addEventListener('click', () => {
          sections.splice(index + delta, 0, sections.splice(index, 1)[0]);
          render();
          const buttons = Array.from(list.children[index + delta]?.querySelectorAll('[data-meta-home-move]') || []);
          (buttons.find(item => item.dataset.metaHomeMove === String(delta) && !item.disabled)
            || buttons.find(item => !item.disabled))?.focus();
        });
        return button;
      };
      const remove = iconButton('meta-icon-button meta-icon-button--danger', 'fa-trash', t('home_remove', { name: name(section.library_id) }));
      remove.addEventListener('click', () => {
        sections.splice(index, 1);
        render();
        (list.children[Math.min(index, sections.length - 1)]?.querySelector('select') || addButton).focus();
      });
      row.append(librarySelect, countSelect, move(-1, 'fa-chevron-up', 'home_move_up'), move(1, 'fa-chevron-down', 'home_move_down'), remove);
      list.append(row);
    });
    const used = new Set(sections.map(section => section.library_id));
    addButton.disabled = libraries.every(library => used.has(String(library.id)));
  }

  addButton.addEventListener('click', () => {
    const library = libraries?.find(item => !sections.some(section => section.library_id === String(item.id)));
    if (!library) return;
    sections.push({ library_id: String(library.id), limit: 5 });
    render();
    list.lastElementChild?.querySelector('select')?.focus();
  });

  return {
    control: addButton,
    libraryType: type,
    // 목록을 모르면 저장 대상에서 뺀다. 불러오기 실패가 저장된 탭을 지우면 안 된다.
    ready: () => !!libraries,
    canon: raw => canonSections(knownSections(parseSections(raw), libraries)),
    write: raw => {
      sections = knownSections(parseSections(raw), libraries);
      render();
    },
    read: () => canonSections(sections),
    wire: sample => encodeLike('sections', sample, sections),
    retranslate: render,
    setLibraries: (next, error = false) => { libraries = next; failed = error; },
  };
}

const BINDING_FACTORIES = {
  bool: boolBinding, text: textBinding, int: intBinding, sources: sourcesBinding,
  fields: fieldsBinding, kinds: kindsBinding, map: mapBinding, sections: sectionsBinding,
};

function buildBindings() {
  view().querySelectorAll('[data-meta-field]').forEach(wrapper => {
    const key = wrapper.dataset.metaField;
    const factory = BINDING_FACTORIES[SETTING_KINDS[key]];
    if (factory && !bindings.has(key)) {
      bindings.set(key, { key, wrapper, form: wrapper.closest('form'), loaded: false, raw: undefined, baseline: '', ...factory(key, wrapper) });
    }
    // 보관함 전용 값 표시와 "일반 설정 따르기". 잠긴(공통) 항목도 정리할 수 있게 항목 밖에 둔다.
    const row = element('div', 'meta-override');
    row.dataset.metaOverrideFor = key;
    row.hidden = true;
    const button = translated(element('button', 'meta-button meta-button--small'), 'override_inherit');
    button.type = 'button';
    button.dataset.metaInherit = key;
    row.append(translated(element('span', 'meta-badge'), 'override_badge'), button);
    wrapper.after(row);
    if (wrapper.hasAttribute('data-meta-shared')) {
      const note = translated(element('p', 'meta-shared-note'), 'shared_note');
      note.dataset.metaSharedNote = '';
      note.hidden = true;
      wrapper.before(note);
    }
  });
}

function isReady(binding) {
  return binding.loaded && (!binding.ready || binding.ready());
}

function isDirty(binding) {
  return isReady(binding) && binding.read() !== binding.baseline;
}

function applyBinding(binding, raw, settings, force) {
  binding.raw = raw;
  if (binding.ready && !binding.ready()) {
    binding.loaded = false;   // 목록(자료 유형/라이브러리)이 도착하면 그때 화면에 쓴다.
    binding.write(raw, settings);
    return;
  }
  const keepDraft = !force && isDirty(binding);
  if (!keepDraft) binding.write(raw, settings);
  binding.baseline = binding.canon(raw, settings);
  binding.loaded = true;
}

// ── 사용 여부·상세 화면 (일반 도서 범위 전용) ──────────────

function runtimeControls() {
  const root = view().querySelector('[data-meta-runtime]');
  return {
    root,
    note: view().querySelector('[data-meta-runtime-note]'),
    enabled: root?.querySelector('[data-meta-enabled]'),
    selects: Array.from(root?.querySelectorAll('[data-meta-renderer]') || []),
  };
}

function rendererLabel(value) {
  if (isExtensionRenderer(value)) return t('renderer_extension', { id: value.slice('extension:'.length) });
  return value || t('renderer_unknown');
}

function applyRuntime(next, force) {
  const { root, note, enabled, selects } = runtimeControls();
  if (!root) return;
  const general = next.type === 'general';
  const base = ctx.runtimeBase;
  if (force || !base || !general || enabled.checked === base.enabled) enabled.checked = next.enabled;
  selects.forEach(select => {
    const type = select.dataset.metaRenderer;
    const value = next.renderers[type];
    const draft = !force && base && general && select.value !== base.renderers[type] ? select.value : null;
    select.querySelectorAll('option[data-meta-dynamic]').forEach(option => option.remove());
    // 외부 확장 상세는 이미 선택돼 있을 때만 "유지" 항목으로 보여 준다. 새로 고르는 곳은 확장 관리 탭이다.
    if (!['integrated', 'classic'].includes(value)) {
      const option = new Option(rendererLabel(value), value);
      option.dataset.metaDynamic = '';
      select.add(option);
    }
    select.value = draft !== null && Array.from(select.options).some(option => option.value === draft) ? draft : value;
  });
  ctx.runtimeBase = { enabled: next.enabled, renderers: { ...next.renderers } };
  const limited = next.writableSettings !== null;
  root.disabled = !general || limited;
  if (note) {
    note.hidden = general && !limited;
    translated(note, limited ? 'postgresql_readonly_note' : 'runtime_general_only');
  }
  view().querySelectorAll('[data-meta-disabled-note]').forEach(node => {
    node.hidden = next.enabled && !limited;
    translated(node.querySelector('span'), limited ? 'postgresql_readonly_note' : 'disabled_note');
    node.querySelector('[data-meta-open-tab]').hidden = limited;
  });
}

function runtimeChanges(form) {
  const { root, enabled, selects } = runtimeControls();
  const base = ctx.runtimeBase;
  if (!root || !base || ctx.scope !== 'general' || !form.contains(root) || ctx.server.writableSettings !== null) return {};
  const changes = {};
  if (enabled.checked !== base.enabled) changes.enabled = enabled.checked;
  const renderers = {};
  selects.forEach(select => {
    const type = select.dataset.metaRenderer;
    if (select.value && select.value !== base.renderers[type]) renderers[type] = select.value;
  });
  if (Object.keys(renderers).length) changes.renderers = renderers;
  return changes;
}

// ── 비밀 값 (예스24 API 키) ─────────────────────────────────

function secretInput(key) {
  return view().querySelector(`input[name="${key}"]`);
}

// 서버가 준 저장 여부(configured)와 출처(origin)만으로 표시한다. 키 원문은 받지도 보여 주지도 않는다.
// 다른 보관함에서는 전용 키 저장, 이 보관함에서만 지우기, 일반 설정 따르기를 모두 할 수 있다.
const SECRET_STATE_TEXT = {
  configured: 'secret_configured', missing: 'secret_missing',
  own: 'secret_own', inherited: 'secret_inherited', cleared: 'secret_cleared',
};

function applySecrets(next) {
  const general = next.type === 'general';
  SECRET_KEYS.forEach(key => {
    const status = secretState(key, next);
    const stateNode = view().querySelector(`[data-meta-secret-state="${key}"]`);
    if (stateNode) {
      translated(stateNode, SECRET_STATE_TEXT[status]);
      stateNode.dataset.metaSecretStatus = status;
      if (next.secrets[key]) stateNode.dataset.state = 'success';
      else delete stateNode.dataset.state;
    }
    const remove = view().querySelector(`[data-meta-secret-delete="${key}"]`);
    if (remove) {
      // 쓸 키가 있을 때만 지울 수 있다. 이미 비워 둔 보관함은 "일반 설정 따르기"로 되돌린다.
      remove.hidden = !next.secrets[key];
      translated(remove, general ? 'secret_delete' : 'secret_clear_scope');
    }
    const input = secretInput(key);
    if (input) {
      const replace = status === 'configured' || status === 'own';
      input.placeholder = t(replace ? 'secret_placeholder_replace' : general ? 'secret_placeholder_new' : 'secret_placeholder_scope');
    }
  });
}

// ── 보관함 범위 표시 ────────────────────────────────────────

// 스캔 후 자동 수집은 일반·성인 도서에서만 돈다(서버 기준). 다른 보관함에서는 스위치 바로 위에 알린다.
const AUTO_COLLECT_TYPES = ['general', 'adult'];

function renderScope() {
  const type = ctx.scope || 'general';
  const text = type === 'general' ? t('scope_general') : t('scope_other', { name: typeLabel(type) });
  view().querySelectorAll('[data-meta-scope]').forEach(node => {
    const maintenance = node.closest('[data-meta-panel]')?.dataset.metaPanel === 'metadata-maintenance';
    setStatus(node, maintenance ? t('scope_maintenance') : text);
  });
  const auto = view().querySelector('[data-meta-field="metadata_auto_enabled"]');
  let note = view().querySelector('[data-meta-auto-scope-note]');
  if (auto && !AUTO_COLLECT_TYPES.includes(type)) {
    if (!note) {
      note = translated(element('p', 'meta-note'), 'auto_scope_unsupported');
      note.dataset.metaAutoScopeNote = '';
      auto.before(note);
    }
  } else note?.remove();
}

function engineAllows(key) {
  return ctx.server?.writableSettings?.has(key) ?? true;
}

function applyCapabilities() {
  view().querySelectorAll('[data-meta-field]').forEach(wrapper => {
    const supported = engineAllows(wrapper.dataset.metaField);
    wrapper.querySelectorAll('button, input, select, textarea').forEach(control => {
      if (!supported) {
        control.dataset.metaEngineDisabled ??= String(control.disabled);
        control.disabled = true;
      } else if ('metaEngineDisabled' in control.dataset) {
        control.disabled = control.dataset.metaEngineDisabled === 'true';
        delete control.dataset.metaEngineDisabled;
      }
    });
  });
  const limited = ctx.server?.writableSettings instanceof Set;
  if (limited) view().querySelectorAll('[data-meta-op]').forEach(button => { button.disabled = true; });
}

function applyOverrides(next) {
  const general = next.type === 'general';
  view().querySelectorAll('[data-meta-override-for]').forEach(row => {
    const key = row.dataset.metaOverrideFor;
    // 비밀 값은 출처로 판단한다. 예전 화면이 남긴 빈 값은 일반 도서 키를 따르는 상태라 전용 값이 아니다.
    const local = SECRET_KEYS.includes(key)
      ? ['own', 'cleared'].includes(secretState(key, next))
      : next.overrides.has(key);
    row.hidden = general || !local || !engineAllows(key);
  });
  view().querySelectorAll('[data-meta-shared]').forEach(wrapper => { wrapper.disabled = !general; });
  view().querySelectorAll('[data-meta-shared-note]').forEach(note => { note.hidden = general; });
}

// ── 자료 유형 / 라이브러리 목록 (코어 라이브러리 API) ──────

function fetchLibraries(type, fresh = false) {
  const cached = ctx.libraries.get(type);
  if (!fresh && cached && Date.now() - cached.at < LIBRARY_CACHE_MS) return cached.promise;
  const promise = fetch(`/api/media/libraries?type=${encodeURIComponent(type)}&_=${Date.now()}`, {
    credentials: 'same-origin', cache: 'no-store',
  }).then(async response => {
    const data = await response.json();
    if (!response.ok || !data?.success) throw new Error(data?.error || `HTTP ${response.status}`);
    return data;
  });
  promise.catch(() => { if (ctx.libraries.get(type)?.promise === promise) ctx.libraries.delete(type); });
  ctx.libraries.set(type, { at: Date.now(), promise });
  return promise;
}

function settleListBinding(binding) {
  if (!ctx.server) return;
  applyBinding(binding, ctx.server.settings[binding.key], ctx.server.settings, false);
}

async function loadKinds(type, fresh) {
  const kindBindings = KIND_SETTING_KEYS.map(key => bindings.get(key)).filter(Boolean);
  let list = null;
  let error = false;
  try {
    const request = fetchLibraries(type, fresh);
    const data = await request;
    // DB가 잠시 바빠 일부만 받은 응답(degraded)은 다음에 다시 묻도록 캐시에서 뺀다. 그 응답의 빈 서재·유형
    // 목록은 '없음'이 아니라 '못 읽음'이다: 보이던 목록은 그대로 두고, 처음이면 '유형을 불러오지 못함'으로
    // 보여 저장하지 않는다.
    const degraded = data?.degraded === true;
    if (degraded && ctx.libraries.get(type)?.promise === request) ctx.libraries.delete(type);
    const libraries = Array.isArray(data.libraries) ? data.libraries : [];
    if (ctx.scope === type && (!degraded || libraries.length)) setMetadataOperationLibraries(type, libraries);
    if (degraded && !(Array.isArray(data.kinds) && data.kinds.length)) {
      if (ctx.kinds.type === type && ctx.kinds.list) return;
      error = true;
    } else {
      list = kindsFromLibraries(data);
    }
  } catch (_) {
    error = true;
  }
  if (ctx.scope !== type) return;
  if (list && ctx.kinds.type === type && ctx.kinds.list
      && JSON.stringify(ctx.kinds.list) === JSON.stringify(list)) return;
  const drafts = new Map(kindBindings.filter(isDirty).map(binding => [binding, binding.read()]));
  ctx.kinds = { type, list, error };
  kindBindings.forEach(binding => {
    binding.loaded = false;
    settleListBinding(binding);
    // 유형 목록이 바뀌어도 저장하지 않은 선택은 남긴다.
    const draft = drafts.get(binding);
    if (draft !== undefined && list) binding.restore(new Set(draft.split(',').filter(Boolean)));
  });
}

async function loadHomeLibraries(fresh) {
  const scope = ctx.scope;
  const sectionBindings = Array.from(bindings.values()).filter(binding => binding.libraryType);
  await Promise.all(sectionBindings.map(async binding => {
    let libraries = null;
    try {
      const data = await fetchLibraries(binding.libraryType, fresh);
      libraries = (Array.isArray(data.libraries) ? data.libraries : []).filter(library => library && library.id != null);
    } catch (_) {
      libraries = null;
    }
    if (ctx.scope !== scope) return;
    const draft = isDirty(binding);
    binding.setLibraries(libraries, !libraries);
    if (draft && libraries) binding.retranslate();
    else { binding.loaded = false; settleListBinding(binding); }
  }));
}

// ── 불러오기 ────────────────────────────────────────────────

// 다시 시도가 성공해 안내 상자가 사라지면, 그 안에 있던 초점을 같은 탭의 첫 조작 요소로 옮긴다.
const FIRST_CONTROL = 'summary, button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])';

function setLoadError(error) {
  const failure = error ? describeFailure(error) : null;
  view().querySelectorAll('[data-meta-load-error]').forEach(box => {
    const hadFocus = box.contains(document.activeElement);
    box.hidden = !error;
    const detail = box.querySelector('[data-meta-load-error-detail]');
    if (detail) {
      detail.textContent = failure?.message || '';
      detail.parentElement.querySelector(':scope > .app-state__ref')?.remove();
      const line = failure ? createErrorReference(failure.reference) : null;
      if (line) detail.after(line);
    }
    if (hadFocus && !error) {
      const panel = box.closest('[data-meta-panel]');
      const next = Array.from(panel?.querySelectorAll(FIRST_CONTROL) || [])
        .find(node => !box.contains(node) && node.getClientRects().length);
      next?.focus();
    }
  });
}

function clearInvalid(root) {
  root.querySelectorAll('[aria-invalid]').forEach(node => node.removeAttribute('aria-invalid'));
  root.querySelectorAll('[data-meta-invalid]').forEach(node => node.removeAttribute('data-meta-invalid'));
}

function resetForScope(type) {
  ctx.scope = type;
  ctx.server = null;
  ctx.runtimeBase = null;
  ctx.kinds = { type: null, list: null, error: false };
  bindings.forEach(binding => { binding.loaded = false; });
  forms().forEach(form => {
    rootFieldset(form).disabled = true;
    setStatus(saveStatus(form), '');
    clearInvalid(form);
  });
  SECRET_KEYS.forEach(key => { const input = secretInput(key); if (input) input.value = ''; });
  renderScope();
}

function applyServerState(next, { forceKeys = [], forceRuntime = false } = {}) {
  ctx.server = next;
  bindings.forEach(binding => {
    applyBinding(binding, next.settings[binding.key], next.settings, forceKeys.includes(binding.key));
  });
  applyRuntime(next, forceRuntime);
  applySecrets(next);
  applyOverrides(next);
  bindings.forEach(binding => binding.syncAvailability?.());
  applyCapabilities();
  forms().forEach(form => { rootFieldset(form).disabled = form.getAttribute('aria-busy') === 'true'; });
  setLoadError(null);
}

function loadSettings(type, { force = false } = {}) {
  if (!force && ctx.loading?.type === type) return ctx.loading.promise;
  if (ctx.scope !== type) resetForScope(type);
  ctx.abort?.abort();
  const controller = new AbortController();
  ctx.abort = controller;
  const epoch = ++ctx.epoch;
  const entry = { type, promise: null };
  entry.promise = (async () => {
    try {
      const data = await fetchMetadataSettings(type, { signal: controller.signal });
      if (epoch !== ctx.epoch) return;
      const next = normalizeSettingsResponse(data, type);
      applyServerState(next);
      if (next.writableSettings === null) {
        loadKinds(type, force);
        loadHomeLibraries(force);
        if (panelVisible('metadata-maintenance')) openMetadataOperations();
      } else stopMetadataOperations();
    } catch (error) {
      if (error.name === 'AbortError' || epoch !== ctx.epoch) return;
      setLoadError(error);
    } finally {
      if (ctx.loading === entry) ctx.loading = null;
    }
  })();
  ctx.loading = entry;
  return entry.promise;
}

// ── 저장 ────────────────────────────────────────────────────

// 예전 저장값을 화면 기준으로 옮길 때 함께 보내야 하는 표시(버전)와 보정값.
function addVersionMarkers(changes) {
  const raw = ctx.server.settings;
  if ('metadata_fields' in changes && toInt(raw.metadata_fields_version, 0) < 1) {
    changes.metadata_fields_version = encodeLike('version', raw.metadata_fields_version, 1);
  }
  const available = (ctx.kinds.list || []).map(kind => kind.code);
  if (!KIND_SETTING_KEYS.some(key => key in changes)
      || toInt(raw.metadata_kind_defaults_version, 0) >= 1 || !available.includes('webnovel')) return;
  changes.metadata_kind_defaults_version = encodeLike('version', raw.metadata_kind_defaults_version, 1);
  const migrated = kindMigrationValues(raw, available, Object.keys(changes));
  Object.entries(migrated).forEach(([key, value]) => { changes[key] = encodeLike('kinds', raw[key], value); });
}

function markFieldErrors(error) {
  const fieldErrors = error?.data?.errors || error?.data?.field_errors;
  const keys = fieldErrors && typeof fieldErrors === 'object' ? Object.keys(fieldErrors) : [];
  const named = fieldFromError(error?.message);
  if (named) keys.push(named);
  keys.forEach(key => {
    const binding = bindings.get(key);
    const control = binding?.control || secretInput(key);
    if (control?.matches?.('input, select, textarea')) control.setAttribute('aria-invalid', 'true');
    (binding?.wrapper || control?.closest('[data-meta-field]'))?.setAttribute('data-meta-invalid', 'true');
  });
}

function announceSaved(type, body) {
  window.dispatchEvent(new CustomEvent('kiwiki:metadata-settings-saved', {
    detail: { type, runtime: 'enabled' in body || 'detail_renderers' in body },
  }));
}

// 저장·상속 복원·키 삭제가 공유하는 요청 처리. 화면에 반영까지 끝나면 true.
async function sendPatch(form, body, { forceKeys = [], forceRuntime = false, successText } = {}) {
  const fieldset = rootFieldset(form);
  const status = saveStatus(form);
  const type = ctx.scope;
  const focused = document.activeElement;
  ctx.busy = true;
  form.setAttribute('aria-busy', 'true');
  fieldset.disabled = true;
  setStatus(status, t('settings.advanced_saving'));
  ++ctx.epoch;   // 저장 전에 출발한 조회 응답이 저장 결과를 덮지 않게 한다.
  let ok = false;
  try {
    const data = await patchMetadataSettings(type, body);
    ok = true;
    if (ctx.scope === type) {
      ++ctx.epoch;
      clearInvalid(form);
      if (data.settings && typeof data.settings === 'object') {
        applyServerState(normalizeSettingsResponse(data, type), { forceKeys, forceRuntime });
      } else {
        bindings.forEach(binding => { if (forceKeys.includes(binding.key)) binding.loaded = false; });
        if (forceRuntime) ctx.runtimeBase = null;
        await loadSettings(type, { force: true });
      }
      setStatus(status, successText || t('settings.advanced_saved'), 'success');
    } else {
      // 저장하는 사이 보관함을 바꿨다. 화면은 새 보관함 것이므로 결과만 알린다.
      toast(t('saved_elsewhere', { name: typeLabel(type) }), 'success');
    }
    announceSaved(type, body);
  } catch (error) {
    if (ctx.scope === type) {
      const { message, reference } = describeFailure(error);
      ++ctx.epoch;
      clearInvalid(form);
      markFieldErrors(error);
      setStatus(status, t('settings.advanced_save_error', { error: message }), 'error', reference);
    } else {
      toast(t('save_failed_elsewhere', { name: typeLabel(type), error: describeError(error) }), 'error');
    }
  } finally {
    ctx.busy = false;
    form.removeAttribute('aria-busy');
    fieldset.disabled = !ctx.server;
    if (focused?.isConnected && form.contains(focused) && !focused.disabled
        && (!document.activeElement || document.activeElement === document.body)) focused.focus();
  }
  return ok && ctx.scope === type;
}

function guardBusy(form) {
  if (!ctx.server || form.getAttribute('aria-busy') === 'true' || rootFieldset(form).disabled) return true;
  if (ctx.busy) {
    setStatus(saveStatus(form), t('busy_other'));
    return true;
  }
  return false;
}

async function saveSection(form) {
  if (guardBusy(form)) return;
  const status = saveStatus(form);
  const dirty = Array.from(bindings.values()).filter(binding => binding.form === form
    && engineAllows(binding.key) && isScopeEditable(binding.key, ctx.scope) && isDirty(binding));
  if (!dirty.every(binding => !binding.validate || binding.validate())) {
    setStatus(status, t('invalid_input'), 'error');
    return;
  }
  const settings = {};
  dirty.forEach(binding => { settings[binding.key] = binding.wire(ctx.server.settings[binding.key]); });
  addVersionMarkers(settings);
  // 비밀 값은 새로 입력했을 때만 보낸다. 손대지 않으면 필드 자체를 생략한다.
  // 일반 도서가 아닌 보관함에서는 그 보관함 전용 키로 저장된다.
  const secrets = SECRET_KEYS.filter(key => engineAllows(key) && isScopeEditable(key, ctx.scope)
    && form.contains(secretInput(key)) && secretInput(key).value.trim());
  secrets.forEach(key => { settings[key] = secretInput(key).value.trim(); });
  const runtime = runtimeChanges(form);
  const body = buildPatchBody({
    settings: scopedSettings(settings, ctx.scope), enabled: runtime.enabled, renderers: runtime.renderers,
  });
  if (!Object.keys(body).length) {
    setStatus(status, t('settings.advanced_no_changes'));
    return;
  }
  const saved = await sendPatch(form, body, {
    forceKeys: Object.keys(settings), forceRuntime: Object.keys(runtime).length > 0,
  });
  if (saved) secrets.forEach(key => { secretInput(key).value = ''; });
}

async function inheritField(button) {
  const key = button.dataset.metaInherit;
  const row = button.closest('[data-meta-override-for]');
  const form = row?.closest('form');
  if (!form || ctx.scope === 'general' || !engineAllows(key) || guardBusy(form)) return;
  // 비밀 값의 "따르기"도 같은 요청이다. 이 보관함에서 지웠다는 표시는 서버가 함께 정리한다.
  const done = await sendPatch(form, { inherit: [key] }, { forceKeys: [key], successText: t('override_inherited') });
  if (!done) return;
  if (SECRET_KEYS.includes(key)) {
    const input = secretInput(key);
    if (input) input.value = '';   // 따르기로 되돌렸으므로 입력해 둔 새 키는 버린다.
  }
  if (row.hidden) {
    (bindings.get(key)?.wrapper || form.querySelector(`[data-meta-field="${key}"]`) || form)
      .querySelector('input:not(:disabled), select:not(:disabled), textarea:not(:disabled), button:not(:disabled)')?.focus();
  }
}

async function deleteSecret(button) {
  const key = button.dataset.metaSecretDelete;
  const form = button.closest('form');
  if (!form || !isScopeEditable(key, ctx.scope) || guardBusy(form)) return;
  const general = ctx.scope === 'general';
  const question = general ? t('secret_delete_confirm') : t('secret_clear_scope_confirm', { name: typeLabel(ctx.scope) });
  if (!confirmAction(question)) return;
  // 빈 문자열을 명시적으로 보내는 것이 "저장된 키 삭제"다. 입력란을 비워 둔 일반 저장과 구분된다.
  // 다른 보관함에서는 그 보관함에서만 키를 쓰지 않게 되고 일반 도서의 키는 그대로 남는다.
  const done = await sendPatch(form, { settings: { [key]: '' } }, {
    successText: t(general ? 'secret_deleted' : 'secret_cleared_done'),
  });
  if (done) {
    const input = secretInput(key);
    input.value = '';
    input.focus();
  }
}

// ── 진입점 ──────────────────────────────────────────────────

function retranslate() {
  renderScope();
  bindings.forEach(binding => binding.retranslate?.());
  if (ctx.server) applySecrets(ctx.server);
  runtimeControls().selects.forEach(select => select.querySelectorAll('option[data-meta-dynamic]').forEach(option => {
    option.textContent = rendererLabel(option.value);
  }));
  refreshMetadataOperationText();
  applyCapabilities();
}

function bind() {
  if (bound) return;
  bound = true;
  buildBindings();
  bindMetadataOperations();
  document.addEventListener('submit', event => {
    const form = event.target;
    if (!form?.matches?.('form[data-meta-section]')) return;
    event.preventDefault();
    saveSection(form);
  }, true);
  document.addEventListener('click', event => {
    const target = event.target.closest?.('[data-meta-reload], [data-meta-inherit], [data-meta-secret-delete], [data-meta-open-tab]');
    if (!target) return;
    if (target.matches('[data-meta-reload]')) loadSettings(ctx.scope || safeType(state.currentLibraryType), { force: true });
    else if (target.matches('[data-meta-inherit]')) inheritField(target);
    else if (target.matches('[data-meta-secret-delete]')) deleteSecret(target);
    else document.getElementById(`settings-tab-btn-${target.dataset.metaOpenTab}`)?.click();
  });
  // 보관함 종류가 바뀌면 열려 있는 탭을 새 보관함 기준으로 다시 읽는다.
  window.addEventListener('kiwiki:session-change', event => {
    const type = safeType(event.detail?.libraryType);
    if (!isAdmin() || type === ctx.scope || !anyPanelVisible()) return;
    setMetadataOperationScope(type);
    loadSettings(type);
  });
  window.addEventListener('kiwiki_language_changed', retranslate);
}

export function openMetadataSettings(tabId) {
  if (!isAdmin() || !view().querySelector('[data-meta-panel]')) return Promise.resolve();
  bind();
  const type = safeType(state.currentLibraryType);
  setMetadataOperationScope(type);
  if (tabId !== 'metadata-maintenance') stopMetadataOperations();
  return loadSettings(type);
}

export function stopMetadataSettings() {
  stopMetadataOperations();
}
