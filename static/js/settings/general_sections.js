// Baselines belong to the actual form controls. A hidden or missing control
// cannot contribute a default to a different section's save.
const savedValues = new WeakMap();

function readField(field) {
  return field.type === 'checkbox' ? (field.checked ? '1' : '0') : field.value;
}

function writeField(field, value) {
  if (field.type === 'checkbox') {
    field.checked = value === '1';
  } else {
    // Keep settings from older versions or other server configurations visible.
    if (field.tagName === 'SELECT' && !Array.from(field.options).some(option => option.value === value)) {
      field.add(new Option(value, value));
    }
    field.value = value;
  }
}

function fields(form) {
  return Array.from(form.elements).filter(field => field.name);
}

export function loadSection(form, settings) {
  const controls = form.querySelector('fieldset');
  if (form.getAttribute('aria-busy') === 'true') return;
  for (const field of fields(form)) {
    const draft = readField(field);
    const dirty = savedValues.has(field) && draft !== savedValues.get(field);
    let value = settings[field.name] ?? field.dataset.default;
    if (value == null) {
      if (field.type === 'checkbox') value = field.defaultChecked ? '1' : '0';
      else if (field.tagName === 'SELECT') value = Array.from(field.options).find(option => option.defaultSelected)?.value ?? field.options[0]?.value ?? '';
      else value = field.defaultValue;
    }
    writeField(field, String(value));
    savedValues.set(field, readField(field));
    if (dirty) writeField(field, draft);
  }
  controls.disabled = false;
}

export function rememberSavedValue(field, value) {
  savedValues.set(field, value);
}

// Disabling the fieldset while saving drops keyboard focus to <body>. Put it
// back on the control the user pressed (usually the Save button) afterwards.
export function restoreFocus(form, focused) {
  const doc = globalThis.document;
  if (!doc || !focused || focused === doc.body || !focused.isConnected || focused.disabled) return;
  if (!form.contains?.(focused)) return;
  if (!doc.activeElement || doc.activeElement === doc.body) focused.focus();
}

// Each successful write advances just that field's baseline. Retry therefore
// sends failures and subsequent edits, even when another field was saved.
// A failure keeps the thrown error as `cause` (its data may carry the server's error_id).
export async function saveSection(form, persist, include = () => true) {
  const fieldset = form.querySelector('fieldset');
  if (fieldset.disabled || form.getAttribute('aria-busy') === 'true') return null;
  const changed = fields(form).filter(field => include(field) && savedValues.has(field) && readField(field) !== savedValues.get(field));
  if (!changed.every(field => field.reportValidity())) return null;

  const saved = [];
  const failed = [];
  const focused = globalThis.document?.activeElement;
  form.setAttribute('aria-busy', 'true');
  fieldset.disabled = true;
  try {
    for (const field of changed) {
      const value = readField(field).trim() || field.dataset.emptyValue || '';
      try {
        await persist(field.name, value);
        writeField(field, value);
        rememberSavedValue(field, readField(field));
        field.removeAttribute('aria-invalid');
        saved.push(field.name);
      } catch (err) {
        field.setAttribute('aria-invalid', 'true');
        failed.push({ field, error: err.message, cause: err });
      }
    }
  } finally {
    fieldset.disabled = false;
    form.removeAttribute('aria-busy');
    restoreFocus(form, focused);
  }
  return { saved, failed };
}
