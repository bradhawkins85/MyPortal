(function () {
  'use strict';

  const form = document.querySelector('#mailbox-modal form');
  if (!form) {
    return;
  }
  const company = form.querySelector('[data-company-select]');
  const help = form.querySelector('[data-company-help]');
  const usualHelp = help.textContent;

  // DMARC and TLS reports name the domain they are about, so they need no company.
  function syncPurpose() {
    const dmarc = form.elements.importPurpose.value === 'dmarc';
    company.disabled = dmarc;
    if (dmarc) {
      company.value = '';
    }
    help.textContent = dmarc ? 'Not needed: each report goes to the company that owns its domain.' : usualHelp;
  }

  function syncAfterImport() {
    const action = form.elements.postImportAction.value;
    form.elements.markAsRead.value = action === 'mark_read' ? '1' : '0';
    form.elements.deleteAfterImport.value = action === 'delete' ? '1' : '0';
  }

  form.addEventListener('change', () => {
    syncPurpose();
    syncAfterImport();
  });
  form.addEventListener('reset', () =>
    window.setTimeout(() => {
      syncPurpose();
      syncAfterImport();
    }),
  );
  syncPurpose();
})();
