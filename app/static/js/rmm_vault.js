/* Recovery key and admin password pages: copy the secret. The pages work without it. */
(function () {
  'use strict';

  if (!navigator.clipboard) return;
  document.querySelectorAll('[data-vault-item]').forEach((item) => {
    const button = item.querySelector('[data-vault-copy]');
    const secret = item.querySelector('[data-vault-secret]');
    if (!button || !secret) return;
    const label = button.textContent;
    button.hidden = false;
    button.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(secret.dataset.vaultSecret || secret.textContent.trim());
        button.textContent = 'Copied';
      } catch (error) {
        button.textContent = 'Copy failed';
      }
      window.setTimeout(() => { button.textContent = label; }, 2000);
    });
  });
})();
