// Booking kinds on /admin/schedule (super admins): the list and the editor,
// opened from the page's Actions menu. Without JavaScript the links load the
// page with ?kinds=1 or ?kind=new|<id> and the server opens the modal.
(function () {
  'use strict';

  const listModal = document.querySelector('[data-sch-kinds-modal]');
  const editModal = document.querySelector('[data-sch-kind-modal]');
  if (!listModal || !editModal) return;
  const form = editModal.querySelector('[data-sch-kind-form]');
  const deleteForm = document.getElementById('sch-kind-delete-form');
  const deleteButton = form.querySelector('[data-sch-kind-delete]');
  const labelInput = form.querySelector('[name="label"]');
  const defaultInput = form.querySelector('[data-sch-kind-default]');
  const defaultHelp = form.querySelector('[data-sch-kind-default-help]');
  const preview = form.querySelector('[data-sch-kind-preview]');
  const previewLabel = form.querySelector('[data-sch-kind-preview-label]');
  const summary = form.querySelector('[data-sch-kind-summary]');
  const labelError = form.querySelector('[data-sch-kind-error="label"]');
  const durationList = form.querySelector('[data-sch-durations]');
  const durationJson = form.querySelector('[data-sch-durations-json]');
  const durationAdd = form.querySelector('[data-sch-duration-add]');
  const defaultDuration = form.querySelector('[data-sch-default-duration]');
  const durationError = form.querySelector('[data-sch-kind-error="duration_options"]');
  const labourSelect = form.querySelector('[name="default_labour_type_id"]');
  const bookableInput = form.querySelector('[name="customer_bookable"]');
  const phoneInput = form.querySelector('[name="requires_phone"]');
  const addressInput = form.querySelector('[name="requires_address"]');
  let durationRowId = 0;

  function durationLabel(minutes) {
    if (minutes >= 60 && minutes % 60 === 0) {
      const hours = minutes / 60;
      return `${hours} hour${hours === 1 ? '' : 's'}`;
    }
    if (minutes > 60) return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
    return `${minutes} min`;
  }

  function durationValues() {
    const values = new Set();
    durationList.querySelectorAll('input[type="number"]').forEach((input) => {
      const minutes = Number.parseInt(input.value, 10);
      if (Number.isSafeInteger(minutes) && minutes > 0) values.add(minutes);
    });
    return Array.from(values).sort((a, b) => a - b);
  }

  function syncDurations() {
    const values = durationValues();
    durationJson.value = JSON.stringify(values);
    durationList.querySelectorAll('[data-sch-duration-row]').forEach((row) => {
      const minutes = Number.parseInt(row.querySelector('input').value, 10);
      row.querySelector('[data-sch-duration-hint]').textContent =
        Number.isSafeInteger(minutes) && minutes > 0 ? durationLabel(minutes) : '';
    });
    const current = defaultDuration.value;
    defaultDuration.replaceChildren(...values.map((minutes) => {
      const option = document.createElement('option');
      option.value = String(minutes);
      option.textContent = durationLabel(minutes);
      return option;
    }));
    if (values.map(String).includes(current)) defaultDuration.value = current;
  }

  function addDurationRow(minutes) {
    durationRowId += 1;
    const row = document.createElement('li');
    row.className = 'sch-durations__row';
    row.setAttribute('data-sch-duration-row', '');
    const label = document.createElement('label');
    label.className = 'visually-hidden';
    label.htmlFor = `sch-duration-js-${durationRowId}`;
    label.textContent = 'Length in minutes';
    const input = document.createElement('input');
    input.className = 'form-input sch-durations__input';
    input.id = label.htmlFor;
    input.type = 'number';
    input.min = '5';
    input.max = '1440';
    input.step = '5';
    input.inputMode = 'numeric';
    input.value = minutes ? String(minutes) : '';
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        addDurationRow(null).focus();
      }
    });
    const unit = document.createElement('span');
    unit.className = 'sch-durations__unit';
    unit.textContent = 'minutes';
    const hint = document.createElement('span');
    hint.className = 'sch-durations__hint';
    hint.setAttribute('data-sch-duration-hint', '');
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'button button--ghost button--small';
    remove.textContent = 'Remove';
    remove.setAttribute('aria-label', 'Remove this length');
    remove.addEventListener('click', () => {
      row.remove();
      dirty = true;
      syncDurations();
    });
    row.append(label, input, unit, hint, remove);
    durationList.append(row);
    syncDurations();
    return input;
  }

  function setDurations(values) {
    durationList.replaceChildren();
    (values || []).forEach((minutes) => addDurationRow(minutes));
    if (!values || !values.length) addDurationRow(null);
    syncDurations();
  }

  // With JavaScript the rows are rebuilt and posted as one JSON field.
  if (durationList && durationJson) {
    durationJson.disabled = false;
    setDurations(durationValues());
    if (durationAdd) {
      durationAdd.hidden = false;
      durationAdd.addEventListener('click', () => addDurationRow(null).focus());
    }
    durationList.addEventListener('input', syncDurations);
  }

  let kinds = [];
  try {
    kinds = JSON.parse((document.getElementById('sch-kinds-data') || {}).textContent || '[]');
  } catch (error) {
    kinds = [];
  }

  let dirty = false;
  let lastTrigger = null;

  function tone() {
    return (form.querySelector('[name="tone"]:checked') || {}).value || 'accent';
  }

  function updatePreview() {
    preview.className = 'sch-block sch-block--tone-' + tone();
    previewLabel.textContent = labelInput.value.trim() || 'New booking kind';
  }

  function show(modal, trigger) {
    lastTrigger = trigger || lastTrigger;
    modal.hidden = false;
    const focusable = modal === editModal ? labelInput : modal.querySelector('[data-sch-kinds-search]');
    if (focusable) focusable.focus();
  }

  function hide(modal) {
    modal.hidden = true;
    if (/[?&](kinds|kind)=/.test(window.location.search)) {
      const params = new URLSearchParams(window.location.search);
      params.delete('kinds');
      params.delete('kind');
      window.history.replaceState(null, '', '/admin/schedule' + (params.toString() ? '?' + params.toString() : ''));
    }
  }

  function openEditor(kind, trigger) {
    // Only a positive integer ID ever reaches the form URLs.
    const kindId = kind ? Number.parseInt(String(kind.id), 10) : NaN;
    const editing = Number.isSafeInteger(kindId) && kindId > 0;
    form.setAttribute('action', editing ? `/admin/schedule/kinds/${kindId}` : '/admin/schedule/kinds');
    form.querySelector('[data-sch-kind-title]').textContent = editing ? 'Edit booking kind' : 'Add booking kind';
    labelInput.value = editing ? kind.label : '';
    const radio = form.querySelector(`[name="tone"][value="${CSS.escape(editing ? kind.tone : 'accent')}"]`);
    if (radio) radio.checked = true;
    const isDefault = editing && kind.is_default;
    defaultInput.checked = isDefault;
    defaultInput.disabled = isDefault;
    defaultHelp.hidden = !isDefault;
    const count = editing ? kind.appointment_count : 0;
    summary.textContent = count
      ? `Used by ${count} appointment${count === 1 ? '' : 's'}. Renaming it changes their label too.`
      : 'Not used by any appointment yet.';
    bookableInput.checked = Boolean(editing && kind.customer_bookable);
    phoneInput.checked = Boolean(editing && kind.requires_phone);
    addressInput.checked = Boolean(editing && kind.requires_address);
    labourSelect.value = editing && kind.default_labour_type_id ? String(kind.default_labour_type_id) : '';
    setDurations(editing ? kind.duration_options : []);
    if (editing && kind.default_duration_minutes) defaultDuration.value = String(kind.default_duration_minutes);
    if (durationError) durationError.hidden = true;
    deleteButton.hidden = !editing || isDefault;
    deleteButton.textContent = count ? 'Archive' : 'Delete';
    deleteForm.setAttribute('action', `/admin/schedule/kinds/${editing ? kindId : 0}/delete`);
    if (labelError) labelError.hidden = true;
    form.querySelectorAll('.alert').forEach((alert) => alert.remove());
    dirty = false;
    updatePreview();
    listModal.hidden = true;
    show(editModal, trigger);
  }

  document.querySelectorAll('[data-sch-kinds-open]').forEach((trigger) => {
    trigger.addEventListener('click', (event) => {
      event.preventDefault();
      show(listModal, trigger);
    });
  });

  document.querySelectorAll('[data-sch-kind-new]').forEach((trigger) => {
    trigger.addEventListener('click', (event) => {
      event.preventDefault();
      openEditor(null, trigger);
    });
  });

  document.querySelectorAll('[data-sch-kind-edit]').forEach((trigger) => {
    trigger.addEventListener('click', (event) => {
      const kind = kinds.find((item) => String(item.id) === trigger.getAttribute('data-sch-kind-edit'));
      if (!kind) return;
      event.preventDefault();
      openEditor(kind, trigger);
    });
  });

  form.addEventListener('input', () => { dirty = true; updatePreview(); });
  form.addEventListener('change', () => { dirty = true; updatePreview(); });

  form.addEventListener('submit', (event) => {
    if (event.submitter && event.submitter.getAttribute('form') === 'sch-kind-delete-form') return;
    if (bookableInput.checked && !durationValues().length) {
      event.preventDefault();
      if (durationError) {
        durationError.textContent = 'Add at least one length customers can choose.';
        durationError.hidden = false;
      }
      return;
    }
    if (!labelInput.value.trim()) {
      event.preventDefault();
      if (labelError) labelError.hidden = false;
      labelInput.focus();
      return;
    }
    dirty = false;
  });

  deleteForm.addEventListener('submit', (event) => {
    if (!window.confirm(deleteForm.getAttribute('data-confirm') || 'Are you sure?')) event.preventDefault();
  });

  listModal.querySelectorAll('[data-modal-close]').forEach((control) => {
    control.addEventListener('click', (event) => {
      event.preventDefault();
      hide(listModal);
      if (lastTrigger && lastTrigger.focus) lastTrigger.focus();
    });
  });

  editModal.querySelectorAll('[data-modal-close]').forEach((control) => {
    control.addEventListener('click', (event) => {
      event.preventDefault();
      if (dirty && !window.confirm('Discard your changes to this booking kind?')) return;
      dirty = false;
      hide(editModal);
      show(listModal);
    });
  });

  const search = listModal.querySelector('[data-sch-kinds-search]');
  const empty = listModal.querySelector('[data-sch-kinds-empty]');
  if (search) {
    search.addEventListener('input', () => {
      const query = search.value.trim().toLowerCase();
      let shown = 0;
      listModal.querySelectorAll('[data-sch-kind-item]').forEach((item) => {
        const match = !query || (item.getAttribute('data-search-text') || '').toLowerCase().includes(query);
        item.hidden = !match;
        if (match) shown += 1;
      });
      if (empty) empty.hidden = shown > 0;
    });
  }

  window.addEventListener('beforeunload', (event) => {
    if (dirty && !editModal.hidden) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  updatePreview();
  if (listModal.hasAttribute('data-sch-open-on-load')) show(listModal, null);
  if (editModal.hasAttribute('data-sch-open-on-load')) show(editModal, null);
})();
