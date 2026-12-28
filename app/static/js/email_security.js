/*
 * Email domain security (/email-security): search, copy buttons, and a refresh
 * once a check of every domain finishes. The pages work without it.
 */
(function () {
  'use strict';

  const search = document.querySelector('[data-eds-search]');
  const items = Array.from(document.querySelectorAll('[data-eds-item]'));
  const noResults = document.querySelector('[data-eds-no-results]');
  if (search) {
    search.addEventListener('input', () => {
      const query = search.value.trim().toLowerCase();
      let shown = 0;
      items.forEach((item) => {
        item.hidden = !item.dataset.edsItem.toLowerCase().includes(query);
        if (!item.hidden) shown += 1;
      });
      if (noResults) noResults.hidden = shown !== 0;
    });
  }

  const copyStatus = document.querySelector('[data-eds-copy-status]');
  if (navigator.clipboard) {
    document.querySelectorAll('[data-eds-copy]').forEach((button) => {
      button.hidden = false;
      button.addEventListener('click', async () => {
        let message = 'Copied';
        try {
          await navigator.clipboard.writeText(button.dataset.edsCopy);
        } catch (error) {
          message = 'Couldn’t copy';
        }
        button.textContent = message;
        if (copyStatus) copyStatus.textContent = message;
        window.setTimeout(() => {
          button.textContent = 'Copy';
          if (copyStatus) copyStatus.textContent = '';
        }, 2000);
      });
    });
  }

  const page = document.querySelector('[data-eds-checking]');
  const progress = document.querySelector('[data-eds-progress]');
  if (page && progress && items.length) {
    const started = Date.parse(page.dataset.edsChecking);
    const giveUpAt = Date.now() + 3 * 60 * 1000;
    const poll = async () => {
      try {
        const response = await fetch('/api/email-security', { headers: { Accept: 'application/json' } });
        if (response.ok) {
          const domains = (await response.json()).items;
          const done = domains.filter((item) => item.checked_at && Date.parse(item.checked_at) >= started).length;
          if (done === domains.length) {
            window.location.replace('/email-security');
            return;
          }
          progress.textContent = `Checked ${done} of ${domains.length} domains.`;
        }
      } catch (error) {
        // Try again on the next pass.
      }
      if (Date.now() < giveUpAt) {
        window.setTimeout(poll, 3000);
      } else {
        progress.textContent = 'The check is taking longer than usual. Reload the page later to see the results.';
      }
    };
    poll();
  }
})();
