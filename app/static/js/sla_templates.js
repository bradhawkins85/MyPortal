(function () {
  'use strict';

  const targets = document.querySelector('[data-sla-targets]');
  const pauses = document.querySelector('[data-sla-pause-statuses]');
  if (!targets || !pauses) {
    return;
  }

  function add(list, templateId) {
    list.append(document.getElementById(templateId).content.cloneNode(true));
    list.lastElementChild.querySelector('input').focus();
  }

  document.addEventListener('click', (event) => {
    if (!(event.target instanceof Element)) {
      return;
    }
    if (event.target.closest('[data-add-sla-target]')) {
      add(targets, 'sla-target-row');
    } else if (event.target.closest('[data-add-pause-status]')) {
      add(pauses, 'sla-pause-status-row');
    } else if (event.target.closest('[data-remove-sla-target]') && targets.rows.length > 1) {
      event.target.closest('tr').remove();
    } else if (event.target.closest('[data-remove-pause-status]')) {
      event.target.closest('li').remove();
    }
  });
})();
