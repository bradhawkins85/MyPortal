(function () {
  'use strict';

  const workspace = document.querySelector('[data-hol-workspace]');
  if (!workspace) {
    return;
  }

  const modal = document.getElementById('hol-modal');
  const form = modal ? modal.querySelector('[data-hol-form]') : null;
  if (!modal || !form) {
    return;
  }

  const title = form.querySelector('[data-hol-title]');
  const nameInput = form.querySelector('[data-hol-name]');
  const startsInput = form.querySelector('[data-hol-starts]');
  const endsInput = form.querySelector('[data-hol-ends]');
  const preview = form.querySelector('[data-hol-preview]');
  const errorBox = form.querySelector('[data-hol-error]');
  const deleteButton = form.querySelector('[data-hol-delete]');
  const saveButton = form.querySelector('[data-hol-save]');
  const DAY_MS = 24 * 60 * 60 * 1000;
  const MAX_DAYS = 366;
  let initialState = '';
  let returnFocus = null;

  function parseDay(value) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value || '')) {
      return null;
    }
    const [year, month, day] = value.split('-').map(Number);
    const date = new Date(Date.UTC(year, month - 1, day));
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function formatDay(date) {
    return date.toLocaleDateString(undefined, {
      weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC',
    });
  }

  function problem() {
    const name = nameInput.value.trim();
    const starts = parseDay(startsInput.value);
    const ends = parseDay(endsInput.value);
    if (!name) return 'Enter a name for the holiday.';
    if (!starts) return 'Enter the first closed day.';
    if (!ends) return 'Enter the last closed day.';
    if (ends < starts) return 'The last closed day must be on or after the first.';
    if (Math.round((ends - starts) / DAY_MS) + 1 > MAX_DAYS) return 'A holiday can be at most 366 days long.';
    return '';
  }

  function updatePreview() {
    const starts = parseDay(startsInput.value);
    const ends = parseDay(endsInput.value);
    if (!starts || !ends || ends < starts) {
      preview.textContent = 'Choose the first and last closed days.';
      return;
    }
    const days = Math.round((ends - starts) / DAY_MS) + 1;
    const reopens = new Date(ends.getTime() + DAY_MS);
    const label = nameInput.value.trim() || 'This holiday';
    preview.textContent = `${label}: closed for ${days} day${days === 1 ? '' : 's'} · reopens ${formatDay(reopens)}`;
  }

  function snapshot() {
    return [nameInput.value, startsInput.value, endsInput.value].join('|');
  }

  function open({ id = '', name = '', starts = '', ends = '', heading = 'Add holiday' } = {}, trigger = null) {
    returnFocus = trigger;
    title.textContent = heading;
    nameInput.value = name;
    startsInput.value = starts;
    endsInput.value = ends;
    form.action = id ? `/admin/holidays/${encodeURIComponent(id)}` : '/admin/holidays';
    deleteButton.hidden = !id;
    deleteButton.setAttribute('formaction', id ? `/admin/holidays/${encodeURIComponent(id)}/delete` : '');
    saveButton.textContent = id ? 'Save changes' : 'Save holiday';
    errorBox.hidden = true;
    errorBox.textContent = '';
    updatePreview();
    initialState = snapshot();
    modal.hidden = false;
    modal.classList.add('is-visible');
    document.body.classList.add('hol-modal-open');
    nameInput.focus();
  }

  function close(force = false) {
    if (!force && snapshot() !== initialState && !window.confirm('Discard your changes to this holiday?')) {
      return;
    }
    modal.hidden = true;
    modal.classList.remove('is-visible');
    document.body.classList.remove('hol-modal-open');
    if (returnFocus && typeof returnFocus.focus === 'function') {
      returnFocus.focus();
    }
  }

  workspace.addEventListener('click', (event) => {
    const add = event.target.closest('[data-hol-add]');
    const edit = event.target.closest('[data-hol-edit]');
    const duplicate = event.target.closest('[data-hol-duplicate]');
    if (add) {
      event.preventDefault();
      open({}, add);
    } else if (edit) {
      event.preventDefault();
      const { id, name, starts, ends } = edit.dataset;
      open({ id, name, starts, ends, heading: 'Edit holiday' }, edit);
    } else if (duplicate) {
      event.preventDefault();
      const { name, starts, ends } = duplicate.dataset;
      open({ name: `${name} (copy)`, starts, ends, heading: 'Duplicate holiday' }, duplicate);
    }
  });

  // The header action lives outside the workspace element.
  document.querySelectorAll('[data-hol-add]').forEach((button) => {
    if (!workspace.contains(button)) {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        open({}, button);
      });
    }
  });

  modal.querySelectorAll('[data-hol-close]').forEach((button) => {
    button.addEventListener('click', () => close());
  });
  modal.addEventListener('click', (event) => {
    if (event.target === modal) {
      close();
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !modal.hidden) {
      close();
    }
  });

  [nameInput, startsInput, endsInput].forEach((input) => {
    input.addEventListener('input', () => {
      if (input === startsInput && startsInput.value && !endsInput.value) {
        endsInput.value = startsInput.value;
      }
      if (!errorBox.hidden) {
        const message = problem();
        errorBox.hidden = !message;
        errorBox.textContent = message;
      }
      updatePreview();
    });
  });

  form.addEventListener('submit', (event) => {
    const submitter = event.submitter;
    if (submitter && submitter === deleteButton) {
      if (!window.confirm(`Delete ${nameInput.value.trim() || 'this holiday'}? Message templates stop treating these days as a holiday.`)) {
        event.preventDefault();
      }
      return;
    }
    const message = problem();
    if (message) {
      event.preventDefault();
      errorBox.textContent = message;
      errorBox.hidden = false;
      return;
    }
    initialState = snapshot();
  });

  const searchInput = workspace.querySelector('[data-hol-search-input]');
  const noResults = workspace.querySelector('[data-hol-no-results]');
  if (searchInput) {
    searchInput.addEventListener('input', () => {
      const query = searchInput.value.trim().toLowerCase();
      let shown = 0;
      workspace.querySelectorAll('[data-hol-item]').forEach((item) => {
        const match = !query || (item.dataset.holSearch || '').includes(query);
        item.hidden = !match;
        if (match) shown += 1;
      });
      workspace.querySelectorAll('[data-hol-group]').forEach((group) => {
        group.hidden = !group.querySelector('[data-hol-item]:not([hidden])');
        if (query && group.tagName === 'DETAILS' && !group.hidden) {
          group.open = true;
        }
      });
      if (noResults) {
        noResults.hidden = shown > 0;
      }
    });
  }
})();
