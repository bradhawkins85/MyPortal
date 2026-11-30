// Availability report (/rmm/availability): choosing a month loads it straight
// away; without JavaScript the Show button submits the month form.
(function () {
  'use strict';
  const month = document.querySelector('[data-av-month]');
  const submit = document.querySelector('[data-av-month-submit]');
  if (!month || !month.form) return;
  if (submit) submit.hidden = true;
  month.addEventListener('change', () => {
    if (month.value) month.form.submit();
  });
})();
