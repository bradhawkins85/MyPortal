(function () {
  'use strict';

  // Bulk actions on the Assets list: tick devices in the first column, then
  // choose an action from the header's "Bulk actions" menu. Each action goes to
  // the same endpoint as the row's own menu item, once per device, so every
  // device keeps its own permission check, audit entry and run history.
  // Actions with a form (run script, execute command, install package,
  // uninstall agents) open the shared modals with every chosen device.
  const CONCURRENCY = 4;

  const table = document.getElementById('assets-table');
  const bar = document.querySelector('[data-asset-bulk-bar]');
  if (!table || !bar) {
    return;
  }
  const selectAll = table.querySelector('[data-asset-select-all]');
  const countLabel = bar.querySelector('[data-asset-bulk-count]');
  const items = Array.from(document.querySelectorAll('[data-asset-bulk]'));

  // What a device needs for each kind of action (see the row's data-bulk-* attributes).
  const NEEDS = {
    any: () => true,
    rmm: (row) => row.hasAttribute('data-bulk-rmm'),
    command: (row) => row.hasAttribute('data-bulk-rmm'),
    windows: (row) => row.hasAttribute('data-bulk-windows') && Boolean(row.getAttribute('data-bulk-agent-id')),
    health: (row) => row.hasAttribute('data-bulk-health'),
    upgrade: (row) => row.hasAttribute('data-bulk-upgrade'),
    push: (row) => row.hasAttribute('data-bulk-push'),
    uninstall: (row) => row.hasAttribute('data-bulk-uninstall'),
  };

  // Actions sent straight away, one request per device.
  const DIRECT = {
    checkin: {
      done: 'Check-in queued',
      confirm: (n) => 'Queue a full check-in on ' + n + '? Their normal reporting schedule is unchanged.',
      send: (id) => request('POST', '/api/rmm/assets/' + encodeURIComponent(id) + '/checkin', {}),
    },
    'health-check': {
      done: 'Health check started',
      confirm: (n) => 'Run a health check on ' + n + '? Offline devices run it when they reconnect.',
      send: (id) => request('POST', '/api/assets/' + encodeURIComponent(id) + '/health-checks', {}),
    },
    upgrade: {
      done: 'Agent upgrade sent',
      confirm: (n) => 'Upgrade the agents on ' + n + ' to the latest release? Nothing changes on devices that are already up to date.',
      send: (id) => request('POST', '/api/rmm/assets/' + encodeURIComponent(id) + '/agent-upgrade', {}),
    },
    repair: {
      done: 'RMM agent repair queued',
      confirm: (n) => 'Reinstall and reconnect the RMM agent on ' + n + '? This also installs it where it is missing.',
      send: (id) => request('POST', '/api/rmm/assets/' + encodeURIComponent(id) + '/agent-repair', {}),
    },
    wake: {
      done: 'Wake on LAN sent',
      confirm: (n) => 'Wake ' + n + '? A magic packet is broadcast by online agents on each device\'s network.',
      send: (id) => request('POST', '/api/wol/assets/' + encodeURIComponent(id) + '/wake', {}),
    },
    delete: {
      done: (n) => devices(n).replace('device', 'asset') + ' deleted.',
      confirm: (n) => 'Delete ' + n + ' from MyPortal?\n\nIf the tray or RMM agent is still installed, each device is registered '
        + 'again as a new asset the next time it checks in. Use "Uninstall agents" to remove them first.',
      send: (id) => request('DELETE', '/assets/' + encodeURIComponent(id)),
    },
  };

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') || '' : '';
  }

  async function request(method, url, body) {
    const response = await fetch(url, {
      method: method,
      credentials: 'same-origin',
      headers: Object.assign(
        { Accept: 'application/json', 'X-CSRF-Token': csrfToken() },
        body === undefined ? {} : { 'Content-Type': 'application/json' },
      ),
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data = {};
    try {
      data = await response.json();
    } catch (error) {
      data = {};
    }
    if (!response.ok) {
      const failure = new Error(typeof data.detail === 'string' ? data.detail : 'Request failed (' + response.status + ').');
      failure.data = data;
      throw failure;
    }
    return data;
  }

  function notify(message, variant) {
    if (window.__portalToast && typeof window.__portalToast.show === 'function') {
      window.__portalToast.show(message, { variant: variant || 'info' });
    } else {
      window.alert(message);
    }
  }

  function rows() {
    return Array.from(table.tBodies[0] ? table.tBodies[0].rows : []);
  }

  function rowFor(id) {
    return document.getElementById('asset-' + id);
  }

  function nameOf(id) {
    const row = rowFor(id);
    return (row && row.getAttribute('data-asset-name')) || 'Asset ' + id;
  }

  function selectedRows() {
    return rows().filter((row) => {
      const box = row.querySelector('[data-asset-select]');
      return box && box.checked;
    });
  }

  function devices(n) {
    return n + ' device' + (n === 1 ? '' : 's');
  }

  function described(list) {
    return list.length === 1 ? nameOf(list[0].getAttribute('data-asset-id')) : devices(list.length);
  }

  function eligible(item, selected) {
    const need = NEEDS[item.getAttribute('data-asset-bulk-needs')] || NEEDS.any;
    return selected.filter(need);
  }

  function shellsOf(row) {
    return (row.getAttribute('data-bulk-languages') || '').split(',').filter(Boolean);
  }

  // Every shell any chosen device offers; the command goes to the devices with the chosen one.
  function offeredLanguages(list) {
    const offered = [];
    list.forEach((row) => shellsOf(row).forEach((language) => {
      if (!offered.includes(language)) {
        offered.push(language);
      }
    }));
    return offered;
  }

  function refresh() {
    const selected = selectedRows();
    const visible = rows().filter((row) => row.style.display !== 'none');
    const visibleChecked = visible.filter((row) => selected.includes(row));
    if (selectAll) {
      selectAll.checked = visible.length > 0 && visibleChecked.length === visible.length;
      selectAll.indeterminate = visibleChecked.length > 0 && visibleChecked.length < visible.length;
    }
    if (countLabel) {
      countLabel.textContent = selected.length ? devices(selected.length).replace('device', 'asset') + ' selected' : 'None selected';
    }
    items.forEach((item) => {
      const targets = eligible(item, selected);
      const ids = targets.map((row) => row.getAttribute('data-asset-id'));
      const name = described(targets);
      let disabled = targets.length === 0;
      let title = '';
      switch (item.getAttribute('data-asset-bulk')) {
        case 'run-script':
          item.setAttribute('data-rmm-run-assets', ids.join(','));
          break;
        case 'command':
          item.setAttribute('data-rmm-command-asset', ids.join(','));
          item.setAttribute('data-rmm-command-name', name);
          item.setAttribute('data-rmm-command-languages', offeredLanguages(targets).join(','));
          item.setAttribute('data-rmm-command-shells', targets.map((row) => row.getAttribute('data-asset-id') + ':' + shellsOf(row).join('+')).join(','));
          break;
        case 'package':
          item.setAttribute('data-choco-modal-agents', targets.map((row) => row.getAttribute('data-bulk-agent-id')).join(','));
          item.setAttribute('data-choco-modal-name', name);
          break;
        case 'uninstall':
          item.setAttribute('data-asset-uninstall', ids.join(','));
          item.setAttribute('data-asset-uninstall-name', name);
          break;
        default:
          break;
      }
      if (!title && selected.length && targets.length < selected.length) {
        title = targets.length
          ? 'Applies to ' + targets.length + ' of the ' + selected.length + ' selected; the others cannot take this action.'
          : 'None of the selected devices can take this action.';
      }
      item.disabled = disabled;
      if (title) {
        item.setAttribute('title', title);
      } else {
        item.removeAttribute('title');
      }
    });
  }

  // Calls `send` for each ID, a few at a time, and collects what happened.
  async function runEach(ids, send, onProgress) {
    const outcome = { done: 0, results: [], failed: [], firstError: null };
    let next = 0;
    let finished = 0;
    async function worker() {
      while (next < ids.length) {
        const id = ids[next];
        next += 1;
        try {
          outcome.results.push({ id: id, result: await send(id) });
          outcome.done += 1;
        } catch (error) {
          outcome.failed.push({ id: id, name: nameOf(id), message: error.message || 'Failed.' });
          if (!outcome.firstError) {
            outcome.firstError = error;
          }
        }
        finished += 1;
        if (onProgress) {
          onProgress(finished, ids.length);
        }
      }
    }
    await Promise.all(Array.from({ length: Math.min(CONCURRENCY, ids.length) }, worker));
    return outcome;
  }

  // `label` is "Check-in queued" (read as "… on 3 devices.") or a function of the count.
  function report(label, outcome, extra) {
    const parts = [];
    if (outcome.done) {
      parts.push(typeof label === 'function' ? label(outcome.done) : label + ' on ' + devices(outcome.done) + '.');
    }
    if (extra) {
      parts.push(extra);
    }
    if (outcome.failed.length) {
      parts.push('Failed on ' + devices(outcome.failed.length) + ': '
        + outcome.failed.map((failure) => failure.name + ' (' + failure.message + ')').join('; ') + '.');
    }
    notify(parts.join(' '), outcome.failed.length ? (outcome.done ? 'warning' : 'error') : 'success');
  }

  window.MyPortalAssetBulk = { runEach: runEach, report: report, notify: notify, devices: devices };

  async function runDirect(item) {
    const kind = item.getAttribute('data-asset-bulk');
    const action = DIRECT[kind];
    const selected = selectedRows();
    const targets = eligible(item, selected);
    if (!action || !targets.length) {
      return;
    }
    let question = action.confirm(described(targets));
    if (targets.length < selected.length) {
      question += '\n\n' + devices(selected.length - targets.length) + ' of the selection cannot take this action and will be skipped.';
    }
    if (!window.confirm(question)) {
      return;
    }
    const ids = targets.map((row) => row.getAttribute('data-asset-id'));
    items.forEach((button) => { button.disabled = true; });
    bar.setAttribute('aria-busy', 'true');
    try {
      const outcome = await runEach(ids, action.send, (finished, total) => {
        if (countLabel) {
          countLabel.textContent = 'Working… ' + finished + ' of ' + total;
        }
      });
      if (kind === 'delete') {
        outcome.results.forEach(({ id }) => {
          const row = rowFor(id);
          if (row) {
            row.remove();
          }
        });
        table.dispatchEvent(new CustomEvent('table:rows-updated'));
      }
      report(action.done, outcome);
    } finally {
      bar.removeAttribute('aria-busy');
      refresh();
    }
  }

  items.forEach((item) => {
    if (DIRECT[item.getAttribute('data-asset-bulk')]) {
      item.addEventListener('click', (event) => {
        event.preventDefault();
        runDirect(item);
      });
    }
  });

  table.addEventListener('change', (event) => {
    if (event.target.matches('[data-asset-select-all]')) {
      const checked = event.target.checked;
      rows().forEach((row) => {
        const box = row.querySelector('[data-asset-select]');
        if (box && row.style.display !== 'none') {
          box.checked = checked;
        }
      });
      refresh();
    } else if (event.target.matches('[data-asset-select]')) {
      refresh();
    }
  });
  // Searching, filtering and paging change which rows "Select all" covers.
  ['table:render', 'table:sorted', 'table:rows-updated'].forEach((name) => table.addEventListener(name, refresh));
  refresh();
})();
