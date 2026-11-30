// Changes page (/admin/changes). Choosing a company in the filter shows its
// changes straight away; choosing one for a new change reloads the editor
// with that company's devices. Escape closes the editor. Without JavaScript
// the Show button submits the filter.
(function () {
  'use strict';

  const filter = document.querySelector('[data-ch-autosubmit]');
  if (filter && filter.form) {
    const button = filter.form.querySelector('[data-ch-filter-submit]');
    if (button) button.hidden = true;
    filter.addEventListener('change', () => filter.form.submit());
  }

  const company = document.querySelector('[data-ch-company]');
  if (company) {
    company.addEventListener('change', () => {
      const url = new URL('/admin/changes', window.location.origin);
      url.searchParams.set('new', '1');
      if (company.value) url.searchParams.set('company_id', company.value);
      url.hash = 'ch-editor';
      window.location.assign(url.toString());
    });
  }

  const modal = document.querySelector('[data-ch-modal]');
  if (modal) {
    const first = modal.querySelector('select, input:not([type="hidden"])');
    if (first) first.focus();
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') window.location.assign('/admin/changes');
    });
  }
})();
