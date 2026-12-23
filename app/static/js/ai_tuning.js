(function () {
  'use strict';

  const modal = document.querySelector('[data-ai-tuning-modal]');
  if (!modal) {
    return;
  }

  // The dialog is part of the page's address, so closing it is following its link.
  // This runs before the shared dialog script, which would only hide it.
  const closeLink = modal.querySelector('[data-ai-tuning-close]');
  window.addEventListener('click', (event) => {
    if (event.target instanceof Element && event.target.closest('[data-ai-tuning-close]')) {
      event.preventDefault();
      event.stopImmediatePropagation();
      window.location.assign(closeLink.href);
    }
  }, true);
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeLink.click();
    }
  }, true);

  let changed = false;
  modal.addEventListener('input', () => { changed = true; });
  modal.addEventListener('submit', () => { changed = false; });
  window.addEventListener('beforeunload', (event) => {
    if (changed) {
      event.preventDefault();
    }
  });

  const form = modal.querySelector('[data-ai-trial-form]');
  if (!form) {
    return;
  }
  const model = form.querySelector('#ai-trial-model');
  function show() {
    const what = form.elements.what.value;
    form.querySelectorAll('[data-ai-trial-for]').forEach((field) => {
      field.hidden = !field.dataset.aiTrialFor.split(' ').includes(what);
    });
    model.required = what === 'model';
  }
  form.addEventListener('change', show);
  show();
})();
