// On-call page (/admin/on-call). The rota, cover and policy editors are
// opened by their links (the server renders the one asked for); this moves
// focus into the open editor, closes it with Escape and greys out the
// technician picker on steps that do not page a named technician.
(function () {
  'use strict';

  const modal = document.querySelector('[data-oc-modal]');
  if (modal) {
    const first = modal.querySelector('input:not([type="hidden"]), select');
    if (first) first.focus();
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') window.location.assign('/admin/on-call');
    });
  }

  const policy = document.querySelector('[data-oc-policy-form]');
  if (policy) {
    const sync = () => {
      policy.querySelectorAll('.oc-step-row').forEach((row) => {
        const target = row.querySelector('select[name$="_target"]');
        const user = row.querySelector('select[name$="_user_id"]');
        if (target && user) user.disabled = target.value !== 'user';
      });
    };
    policy.addEventListener('change', sync);
    sync();
  }
})();
