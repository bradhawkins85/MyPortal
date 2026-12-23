(function () {
  'use strict';

  // The asset page's RustDesk > "Convert to Chocolatey" or "Recheck Chocolatey
  // install" menu item: runs the built-in conversion script, which leaves healthy
  // Chocolatey installs alone, and opens the run in the shared result viewer.
  document.querySelectorAll('[data-rmm-rustdesk-convert]').forEach((button) => button.addEventListener('click', async () => {
    const assetId = button.getAttribute('data-rmm-rustdesk-convert');
    const name = button.getAttribute('data-rmm-rustdesk-convert-name') || 'this device';
    const question = button.hasAttribute('data-rmm-rustdesk-recheck')
      ? 'Recheck RustDesk on ' + name + '? If it really comes from Chocolatey nothing changes. If not, it is replaced '
        + 'with the Chocolatey package, keeping its RustDesk ID.'
      : 'Move RustDesk on ' + name + ' to Chocolatey? The current install is replaced '
        + 'with the Chocolatey package, keeping its RustDesk ID. If that fails, the current install is put back.';
    if (button.disabled || !window.confirm(question)) {
      return;
    }
    const rmm = window.MyPortalRmm;
    button.disabled = true;
    try {
      const result = await rmm.api('/api/rmm/assets/' + encodeURIComponent(assetId) + '/rustdesk-convert', { method: 'POST', body: {} });
      if (result.run_id) {
        rmm.openResult(result.run_id);
      } else {
        window.MyPortalUI.notify(result.message, 'info');
      }
    } catch (error) {
      window.MyPortalUI.notify(error.message || 'Could not start the RustDesk conversion.');
    } finally {
      button.disabled = false;
    }
  }));
})();
