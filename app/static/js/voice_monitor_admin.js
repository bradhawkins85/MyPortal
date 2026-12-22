(function () {
  'use strict';

  const form = document.getElementById('voice-monitor-endpoint-form');
  if (!form) {
    return;
  }
  const status = document.getElementById('voice-monitor-form-status');
  const submit = form.querySelector('[type="submit"]');

  function setupTimezones() {
    const zones = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
    document.getElementById('voice-monitor-timezones').replaceChildren(
      ...zones.map((zone) => {
        const option = document.createElement('option');
        option.value = zone;
        return option;
      }),
    );
    const own = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (own) {
      form.elements.timezone.value = own;
      form.elements.timezone.defaultValue = own;
    }
  }

  setupTimezones();

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const query = new URLSearchParams({ company_id: data.get('company_id'), product_id: data.get('product_id') });
    status.textContent = 'Adding the number…';
    status.classList.remove('form-help--error');
    submit.disabled = true;
    try {
      const response = await fetch(`/admin/voice-monitor/endpoints?${query}`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '',
        },
        body: JSON.stringify({
          destination_e164: data.get('destination_e164'),
          display_label: data.get('display_label'),
          schedule_cron: data.get('schedule_cron'),
          timezone: data.get('timezone'),
          consent_granted: data.has('consent_granted'),
          ticket_on_failure: data.has('ticket_on_failure'),
          transcription_enabled: data.has('transcription_enabled'),
        }),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(
          typeof result.detail === 'string' ? result.detail : 'The number could not be added. Check the details and try again.',
        );
      }
      form.reset();
      status.textContent = `${result.display_label} is now monitored.`;
    } catch (error) {
      status.textContent = error.message;
      status.classList.add('form-help--error');
    } finally {
      submit.disabled = false;
    }
  });
})();
