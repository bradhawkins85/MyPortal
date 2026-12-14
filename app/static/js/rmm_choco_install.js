(function () {
  'use strict';

  // The asset page's "Install Choco Package" modal: pick an app from the
  // downloaded Chocolatey list (or type a package ID) and push the chosen action.
  const modal = document.querySelector('[data-choco-modal]');
  if (!modal) return;
  const form = modal.querySelector('[data-choco-modal-form]');
  const other = modal.querySelector('[data-choco-modal-other]');
  const packageInput = modal.querySelector('[data-choco-modal-package]');
  const error = modal.querySelector('[data-choco-modal-error]');
  const picker = window.MyPortalChocoPicker.create({
    search: modal.querySelector('[data-choco-modal-search]'),
    button: modal.querySelector('[data-choco-modal-search-button]'),
    status: modal.querySelector('[data-choco-modal-status]'),
    results: modal.querySelector('[data-choco-modal-results]'),
    name: 'choco-modal-app',
    onChange: () => { other.value = ''; },
  });
  const device = modal.querySelector('[data-choco-modal-device]');
  let opener = null;
  // RMM agent IDs chosen in the Assets list's Bulk actions menu; null for one device.
  let bulkAgents = null;

  // The Assets list shares one modal between its rows: point it at the row's device.
  function useDevice(trigger) {
    bulkAgents = null;
    if (trigger.hasAttribute('data-choco-modal-agents')) {
      bulkAgents = (trigger.getAttribute('data-choco-modal-agents') || '').split(',').map(Number).filter(Boolean);
      if (device) device.textContent = trigger.getAttribute('data-choco-modal-name') || 'the selected devices';
      return;
    }
    if (!trigger.hasAttribute('data-choco-modal-asset')) return;
    form.action = '/rmm/assets/' + encodeURIComponent(trigger.getAttribute('data-choco-modal-asset')) + '/software/install';
    if (device) device.textContent = trigger.getAttribute('data-choco-modal-name') || 'this device';
  }

  function open(trigger) {
    opener = trigger;
    useDevice(trigger);
    const menu = trigger.closest('details');
    if (menu) menu.open = false;
    error.hidden = true;
    modal.hidden = false;
    modal.classList.add('is-visible');
    modal.setAttribute('aria-hidden', 'false');
    modal.querySelector('[data-choco-modal-search]').focus();
    picker.ensureLoaded();
  }

  function close() {
    modal.hidden = true;
    modal.classList.remove('is-visible');
    modal.setAttribute('aria-hidden', 'true');
    if (opener) opener.focus();
  }

  document.querySelectorAll('[data-choco-modal-open]').forEach((button) => button.addEventListener('click', () => open(button)));
  modal.querySelectorAll('[data-choco-modal-close]').forEach((button) => button.addEventListener('click', close));
  modal.addEventListener('keydown', (event) => { if (event.key === 'Escape') close(); });
  other.addEventListener('input', () => { if (other.value.trim()) picker.clear(); });

  form.addEventListener('submit', (event) => {
    const value = (other.value.trim() || picker.selected()[0] || '').toLowerCase();
    if (!/^[a-z0-9][a-z0-9._-]{0,127}$/.test(value)) {
      event.preventDefault();
      error.textContent = value ? 'Enter an exact Chocolatey package ID, such as googlechrome.' : 'Choose an application or enter a package ID.';
      error.hidden = false;
      return;
    }
    packageInput.value = value;
    if (bulkAgents) {
      event.preventDefault();
      pushToMany(value);
    }
  });

  function checked(name) {
    const box = form.querySelector('input[type="checkbox"][name="' + name + '"]');
    return Boolean(box && box.checked);
  }

  async function pushToMany(packageId) {
    const submit = form.querySelector('button[type="submit"]');
    const mode = form.querySelector('[name="mode"]');
    const version = form.querySelector('[name="version"]');
    submit.disabled = true;
    error.hidden = true;
    try {
      const result = await window.MyPortalRmm.api('/api/rmm/chocolatey/push', {
        method: 'POST',
        body: {
          package_ids: [packageId],
          mode: mode ? mode.value : 'install',
          version: version && version.value.trim() ? version.value.trim() : null,
          force: checked('force'),
          ignore_checksums: checked('ignore_checksums'),
          ignore_pending_reboots: checked('ignore_pending_reboots'),
          agent_ids: bulkAgents,
        },
      });
      close();
      const parts = [(mode ? mode.value : 'install').replace(/^./, (c) => c.toUpperCase()) + ' of ' + packageId
        + ' queued on ' + result.queued + ' device' + (result.queued === 1 ? '' : 's') + '.'];
      if (result.not_needed) parts.push(result.not_needed + ' had nothing to do.');
      (result.problems || []).forEach((problem) => parts.push((problem.hostname || 'A device') + ': ' + problem.detail));
      window.MyPortalAssetBulk.notify(parts.join(' '), (result.problems || []).length ? 'warning' : 'success');
    } catch (failure) {
      error.textContent = failure.message || 'Could not push the package.';
      error.hidden = false;
    } finally {
      submit.disabled = false;
    }
  }
})();
