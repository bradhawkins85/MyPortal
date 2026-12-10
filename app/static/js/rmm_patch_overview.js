(function () {
  'use strict';

  // Patch management's overview (rmm/_patch_overview.html): choosing devices to
  // scan, choosing missing updates and the install dialog.

  function matches(row) {
    // Rows hidden by the table search or a column filter are not chosen by
    // "select all"; rows on another page of the table are.
    return row.dataset.filterHidden !== 'true' && !row.classList.contains('table-search-hidden') && !row.hidden;
  }

  function setUpChoices(form, kind, onChange) {
    const choices = Array.from(form.querySelectorAll('[data-patch-choice="' + kind + '"]'));
    const selectAll = form.querySelector('[data-patch-select-all="' + kind + '"]');

    function shown() {
      return choices.filter((choice) => !choice.disabled && matches(choice.closest('tr')));
    }

    function refresh() {
      if (selectAll) {
        const candidates = shown();
        const selected = candidates.filter((choice) => choice.checked).length;
        selectAll.checked = candidates.length > 0 && selected === candidates.length;
        selectAll.indeterminate = selected > 0 && selected < candidates.length;
        selectAll.disabled = candidates.length === 0;
      }
      onChange(choices.filter((choice) => choice.checked));
    }

    choices.forEach((choice) => choice.addEventListener('change', refresh));
    if (selectAll) {
      selectAll.addEventListener('change', () => {
        shown().forEach((choice) => { choice.checked = selectAll.checked; });
        refresh();
      });
    }
    form.addEventListener('input', (event) => {
      if (event.target.matches('[data-table-filter]')) {
        window.setTimeout(refresh, 0);
      }
    });
    refresh();
    return refresh;
  }

  function plural(count, word, suffix) {
    return count + ' ' + word + (count === 1 ? '' : (suffix || 's'));
  }

  function setUpScan(form) {
    const submit = form.querySelector('[data-patch-scan-submit]');
    const count = form.querySelector('[data-patch-scan-count]');
    if (!submit) {
      return;
    }
    setUpChoices(form, 'agent', (selected) => {
      submit.disabled = selected.length === 0;
      if (count) {
        count.textContent = selected.length ? plural(selected.length, 'device') + ' selected' : 'Choose devices to scan';
      }
    });
    form.addEventListener('submit', (event) => {
      // Enter in the search box must not scan anything.
      if (!event.submitter || !form.querySelector('[data-patch-choice="agent"]:checked')) {
        event.preventDefault();
      }
    });
  }

  function readData(form) {
    const node = form.querySelector('[data-patch-updates-data]');
    if (!node) {
      return { updates: [], every_company: false };
    }
    try {
      return JSON.parse(node.textContent || '{}');
    } catch (error) {
      return { updates: [], every_company: false };
    }
  }

  function setUpInstall(form) {
    const opener = form.querySelector('[data-patch-install-open]');
    const modal = form.querySelector('[data-patch-install-modal]');
    if (!opener || !modal) {
      return;
    }
    const data = readData(form);
    const byKey = new Map((data.updates || []).map((update) => [update.key, update]));
    const max = parseInt(form.dataset.max, 10) || 100;
    const count = form.querySelector('[data-patch-update-count]');
    const title = modal.querySelector('[data-patch-install-title]');
    const list = modal.querySelector('[data-patch-install-devices]');
    const empty = modal.querySelector('[data-patch-install-empty]');
    const search = modal.querySelector('[data-patch-install-search]');
    const selectAll = modal.querySelector('[data-patch-install-all]');
    const summary = modal.querySelector('[data-patch-install-summary]');
    const updateList = modal.querySelector('[data-patch-install-updates]');
    const reboot = modal.querySelector('[data-patch-install-reboot]');
    const delay = modal.querySelector('[data-patch-install-delay]');
    const submit = modal.querySelector('[data-patch-install-submit]');
    const deviceError = modal.querySelector('[data-patch-install-error="devices"]');
    const fields = Array.from(modal.querySelectorAll('[data-patch-install-field]'));
    let chosen = [];

    setUpChoices(form, 'update', (selected) => {
      chosen = selected.map((choice) => choice.value);
      opener.disabled = chosen.length === 0 || chosen.length > max;
      if (count) {
        count.textContent = chosen.length === 0 ? 'No updates selected'
          : plural(chosen.length, 'update') + ' selected' + (chosen.length > max ? ' (choose at most ' + max + ')' : '');
      }
    });

    function deviceChoices() {
      return Array.from(list.querySelectorAll('input[name="agent_ids"]'));
    }

    function buildDevices() {
      const devices = new Map();
      chosen.forEach((key) => {
        const update = byKey.get(key);
        (update ? update.devices : []).forEach((device) => {
          const entry = devices.get(device.agent_id) || { device: device, needed: 0, reason: device.reason_label };
          if (device.eligible) {
            entry.needed += 1;
          }
          devices.set(device.agent_id, entry);
        });
      });
      const entries = Array.from(devices.values()).sort((a, b) => {
        const left = (a.device.company_name + ' ' + a.device.name).toLowerCase();
        const right = (b.device.company_name + ' ' + b.device.name).toLowerCase();
        return left < right ? -1 : left > right ? 1 : 0;
      });
      list.replaceChildren();
      entries.forEach((entry) => {
        const item = document.createElement('li');
        item.className = 'patch-install__device';
        const label = document.createElement('label');
        label.className = 'checkbox';
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.name = 'agent_ids';
        input.value = String(entry.device.agent_id);
        input.checked = entry.needed > 0;
        input.disabled = entry.needed === 0;
        const text = document.createElement('span');
        text.textContent = entry.device.name;
        if (data.every_company && entry.device.company_name) {
          const company = document.createElement('span');
          company.className = 'text-muted';
          company.textContent = ' · ' + entry.device.company_name;
          text.append(company);
        }
        const note = document.createElement('span');
        note.className = 'scf-chip scf-chip--muted';
        note.textContent = entry.needed > 0 ? plural(entry.needed, 'update') : (entry.reason || 'Cannot install');
        label.append(input, text, document.createTextNode(' '), note);
        item.append(label);
        list.append(item);
      });
      updateList.replaceChildren();
      chosen.forEach((key) => {
        const update = byKey.get(key);
        const item = document.createElement('li');
        item.textContent = update ? (update.kb ? update.kb + ' · ' : '') + update.title : key;
        updateList.append(item);
      });
    }

    function filterDevices() {
      const words = (search.value || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
      let shown = 0;
      Array.from(list.children).forEach((item) => {
        const match = words.every((word) => item.textContent.toLowerCase().includes(word));
        item.hidden = !match;
        shown += match ? 1 : 0;
      });
      empty.hidden = shown > 0 || list.children.length === 0;
      refreshSummary();
    }

    function refreshSummary() {
      const choices = deviceChoices();
      const enabled = choices.filter((choice) => !choice.disabled && !choice.closest('li').hidden);
      const selected = choices.filter((choice) => choice.checked).length;
      selectAll.disabled = enabled.length === 0;
      selectAll.checked = enabled.length > 0 && enabled.every((choice) => choice.checked);
      selectAll.indeterminate = !selectAll.checked && enabled.some((choice) => choice.checked);
      delay.disabled = reboot.value === 'never';
      submit.disabled = selected === 0;
      submit.textContent = selected ? 'Install on ' + plural(selected, 'device') : 'Install';
      const restart = reboot.options[reboot.selectedIndex] ? reboot.options[reboot.selectedIndex].text : '';
      summary.textContent = selected === 0
        ? 'Choose at least one device.'
        : 'Queues one patch job on each of ' + plural(selected, 'device') + ' to install the chosen updates it is missing. '
          + restart + (reboot.value === 'never' ? '.' : ', with a ' + (delay.value || '15') + '-minute warning.')
          + ' Each device scans again when it finishes.';
      if (selected) {
        deviceError.hidden = true;
      }
    }

    let lastFocus = null;

    function open() {
      if (!chosen.length) {
        return;
      }
      lastFocus = document.activeElement;
      title.textContent = 'Install ' + plural(chosen.length, 'update');
      search.value = '';
      deviceError.hidden = true;
      buildDevices();
      fields.forEach((field) => { field.disabled = false; });
      modal.hidden = false;
      document.body.classList.add('patch-install-open');
      filterDevices();
      (search || submit).focus();
    }

    function close() {
      modal.hidden = true;
      document.body.classList.remove('patch-install-open');
      // Leave nothing behind for a submit that did not come from the dialog.
      list.replaceChildren();
      fields.forEach((field) => { field.disabled = true; });
      if (lastFocus && typeof lastFocus.focus === 'function') {
        lastFocus.focus();
      }
    }

    opener.addEventListener('click', open);
    list.addEventListener('change', refreshSummary);
    modal.querySelectorAll('[data-patch-install-close]').forEach((button) => button.addEventListener('click', close));
    search.addEventListener('input', filterDevices);
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
      }
    });
    selectAll.addEventListener('change', () => {
      deviceChoices().forEach((choice) => {
        if (!choice.disabled && !choice.closest('li').hidden) {
          choice.checked = selectAll.checked;
        }
      });
      refreshSummary();
    });
    reboot.addEventListener('change', refreshSummary);
    delay.addEventListener('input', refreshSummary);
    form.addEventListener('submit', (event) => {
      if (modal.hidden) {
        event.preventDefault();
        return;
      }
      if (!deviceChoices().some((choice) => choice.checked)) {
        event.preventDefault();
        deviceError.hidden = false;
        return;
      }
      submit.disabled = true;
    });
  }

  function setUpConfirm(form) {
    form.addEventListener('submit', (event) => {
      if (!window.confirm(form.getAttribute('data-patch-confirm'))) {
        event.preventDefault();
      }
    });
  }

  function init() {
    document.querySelectorAll('[data-patch-scan-form]').forEach(setUpScan);
    document.querySelectorAll('[data-patch-install-form]').forEach(setUpInstall);
    document.querySelectorAll('form[data-patch-confirm]').forEach(setUpConfirm);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
