/* The recovery key page: copy the key. The page works without it. */
(function () {
  'use strict';

  const button = document.querySelector('[data-rky-copy]');
  const key = document.querySelector('[data-rky-key]');
  if (!button || !key || !navigator.clipboard) return;
  button.hidden = false;
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(key.dataset.rkyKey);
      button.textContent = 'Copied';
    } catch (error) {
      button.textContent = 'Copy failed';
    }
    window.setTimeout(() => { button.textContent = 'Copy key'; }, 2000);
  });
})();
