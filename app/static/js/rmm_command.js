(function () {
  'use strict';

  // The asset page's "Execute command" modal: type a one-off command, choose
  // the shell and who it runs as, then watch it in the shared result viewer.
  const modal = document.querySelector('[data-rmm-command-modal]');
  if (!modal) return;
  const form = modal.querySelector('[data-rmm-command-form]');
  const language = modal.querySelector('[data-rmm-command-language]');
  const text = modal.querySelector('[data-rmm-command-text]');
  const runAs = modal.querySelector('[data-rmm-command-run-as]');
  const timeout = modal.querySelector('[data-rmm-command-timeout]');
  const submit = modal.querySelector('[data-rmm-command-submit]');
  const device = modal.querySelector('[data-rmm-command-device]');
  let assetId = modal.getAttribute('data-rmm-command-asset');
  let opener = null;
  // Bulk actions: the shells each chosen device offers ("10:powershell+cmd,12:bash").
  let shells = null;

  // The Assets list shares one modal between its rows: the row's menu item names
  // its device and the shells that device offers.
  function useDevice(trigger) {
    if (!trigger.hasAttribute('data-rmm-command-asset')) return;
    assetId = trigger.getAttribute('data-rmm-command-asset');
    shells = null;
    if (trigger.hasAttribute('data-rmm-command-shells')) {
      shells = {};
      (trigger.getAttribute('data-rmm-command-shells') || '').split(',').filter(Boolean).forEach((entry) => {
        const [id, offered] = entry.split(':');
        shells[id] = (offered || '').split('+').filter(Boolean);
      });
    }
    if (device) device.textContent = trigger.getAttribute('data-rmm-command-name') || 'this device';
    const offered = (trigger.getAttribute('data-rmm-command-languages') || '').split(',').filter(Boolean);
    Array.from(language.options).forEach((option) => {
      option.hidden = option.disabled = offered.length > 0 && !offered.includes(option.value);
    });
    if (offered.length) language.value = offered[0];
  }

  function clearErrors() {
    modal.querySelectorAll('[data-rmm-command-error]').forEach((node) => { node.hidden = true; });
  }

  function showError(key, message) {
    const target = modal.querySelector('[data-rmm-command-error="' + key + '"]') || modal.querySelector('[data-rmm-command-error="form"]');
    target.textContent = message;
    target.hidden = false;
  }

  function open(trigger) {
    opener = trigger;
    useDevice(trigger);
    const menu = trigger.closest('details');
    if (menu) menu.open = false;
    clearErrors();
    submit.disabled = false;
    modal.hidden = false;
    modal.classList.add('is-visible');
    modal.setAttribute('aria-hidden', 'false');
    text.focus();
  }

  function close() {
    modal.hidden = true;
    modal.classList.remove('is-visible');
    modal.setAttribute('aria-hidden', 'true');
    if (opener) opener.focus();
  }

  document.querySelectorAll('[data-rmm-command-open]').forEach((button) => button.addEventListener('click', () => open(button)));
  modal.querySelectorAll('[data-rmm-command-close]').forEach((button) => button.addEventListener('click', close));
  modal.addEventListener('keydown', (event) => { if (event.key === 'Escape') close(); });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    clearErrors();
    if (!text.value.trim()) {
      showError('command', 'Enter a command.');
      text.focus();
      return;
    }
    const rmm = window.MyPortalRmm;
    const body = {
      language: language.value,
      command: text.value,
      run_as: runAs.value,
      timeout_seconds: Math.round((Number(timeout.value) || 5) * 60),
    };
    const send = (id) => rmm.api('/api/rmm/assets/' + encodeURIComponent(id) + '/commands', { method: 'POST', body: body });
    // The Assets list's Bulk actions menu names several devices, comma separated;
    // the command goes to those that offer the chosen shell.
    const chosen = String(assetId || '').split(',').filter(Boolean);
    const ids = shells ? chosen.filter((id) => (shells[id] || []).includes(language.value)) : chosen;
    if (!ids.length) {
      showError('language', 'None of the selected devices offer this shell.');
      return;
    }
    submit.disabled = true;
    try {
      if (ids.length > 1) {
        const bulk = window.MyPortalAssetBulk;
        const outcome = await bulk.runEach(ids, send);
        if (!outcome.done) {
          throw outcome.firstError;
        }
        text.value = '';
        close();
        const skipped = chosen.length - ids.length;
        bulk.report('Command queued', outcome, skipped ? bulk.devices(skipped) + ' without that shell skipped.' : '');
        return;
      }
      const result = await send(ids[0]);
      text.value = '';
      close();
      rmm.openResult(result.run_id);
    } catch (error) {
      const errors = (error.data && error.data.errors) || {};
      if (Object.keys(errors).length) {
        Object.entries(errors).forEach(([key, message]) => showError(key, message));
      } else {
        showError('form', error.message);
      }
    } finally {
      submit.disabled = false;
    }
  });
})();
