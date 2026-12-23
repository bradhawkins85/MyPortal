(function () {
  'use strict';

  const modal = document.getElementById('llmu-costs-modal');
  const opener = document.querySelector('[data-llmu-costs-open]');
  if (!modal || !opener) return;

  const form = modal.querySelector('form');

  opener.addEventListener('click', (event) => {
    event.preventDefault();
    modal.hidden = false;
    modal.querySelector('#llmu-limit').focus();
  });

  // The shared modal handler hides the dialog; start clean the next time.
  new MutationObserver(() => {
    if (modal.hidden) {
      form.reset();
      opener.focus();
    }
  }).observe(modal, { attributes: true, attributeFilter: ['hidden'] });
})();
