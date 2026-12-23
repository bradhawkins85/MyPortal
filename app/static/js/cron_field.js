/* "How often" pickers (macros/forms.html cron_field) and readable schedules.
 * Elements with data-cron-text are replaced by a description of that cron. */
(function () {
  'use strict';

  const describe = (cron) => window.MyPortalCron?.describeCron(cron) || '';

  document.querySelectorAll('[data-cron-text]').forEach((element) => {
    const text = describe(element.dataset.cronText);
    if (text) {
      element.title = element.dataset.cronText;
      element.textContent = text;
    }
  });

  document.querySelectorAll('[data-cron-field]').forEach((field) => {
    const preset = field.querySelector('[data-cron-preset]');
    const input = field.querySelector('[data-cron-input]');
    const summary = field.querySelector('[data-cron-summary]');

    function showSummary() {
      const custom = preset.value === 'custom';
      input.hidden = !custom;
      summary.textContent = custom
        ? describe(input.value.trim()) || 'Enter a cron expression, such as 30 8 * * 1-5 for 8:30 on weekdays.'
        : '';
    }

    function readInput() {
      const known = Array.from(preset.options).some((option) => option.value === input.value.trim());
      preset.value = known ? input.value.trim() : 'custom';
      showSummary();
    }

    field.querySelector('[data-cron-label]').htmlFor = preset.id;
    preset.hidden = false;
    preset.addEventListener('change', () => {
      if (preset.value !== 'custom') {
        input.value = preset.value;
      }
      showSummary();
      if (preset.value === 'custom') {
        input.focus();
      }
    });
    input.addEventListener('input', showSummary);
    // A reset restores the values after this event has finished.
    input.form?.addEventListener('reset', () => window.setTimeout(readInput));
    readInput();
  });
})();
