// Reloads an AI report's page once the report is written.
(() => {
  'use strict';

  const root = document.querySelector('[data-ai-insight-wait]');
  if (!root) {
    return;
  }
  const url = root.dataset.aiInsightWait;
  let failures = 0;

  async function check() {
    try {
      const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
      if (!response.ok) {
        throw new Error(String(response.status));
      }
      failures = 0;
      if ((await response.json()).status !== 'working') {
        window.location.reload();
        return;
      }
    } catch (error) {
      failures += 1;
      if (failures >= 5) {
        const status = root.querySelector('[data-ai-insight-status]');
        if (status) {
          status.textContent = 'MyPortal could not check on this report. Reload the page to try again.';
        }
        return;
      }
    }
    window.setTimeout(check, 3000);
  }

  window.setTimeout(check, 2000);
})();
