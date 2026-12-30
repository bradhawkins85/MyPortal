/*
 * Microsoft 365 sign-in alerts (/m365/sign-in-alerts): search, and a refresh
 * once a check finishes. The page works without it.
 */
(function () {
  'use strict';

  function filter(input, items, text, onChange) {
    if (!input) return;
    input.addEventListener('input', () => {
      const query = input.value.trim().toLowerCase();
      let shown = 0;
      items.forEach((item) => {
        item.hidden = !text(item).toLowerCase().includes(query);
        if (!item.hidden) shown += 1;
      });
      if (onChange) onChange(shown);
    });
  }

  const noResults = document.querySelector('[data-msa-no-results]');
  filter(
    document.querySelector('[data-msa-search]'),
    Array.from(document.querySelectorAll('[data-msa-item]')),
    (item) => item.dataset.msaItem,
    (shown) => { if (noResults) noResults.hidden = shown !== 0; },
  );

  const countrySearch = document.querySelector('[data-msa-country-search]');
  if (countrySearch) {
    countrySearch.hidden = false;
    countrySearch.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') event.preventDefault();
    });
  }
  filter(countrySearch, Array.from(document.querySelectorAll('[data-msa-country]')), (item) => item.dataset.msaCountry);

  const page = document.querySelector('[data-msa-checking]');
  const progress = document.querySelector('[data-msa-progress]');
  if (page && progress) {
    const started = Date.parse(page.dataset.msaChecking);
    const giveUpAt = Date.now() + 5 * 60 * 1000;
    const poll = async () => {
      try {
        const response = await fetch('/api/m365/sign-in-alerts', { headers: { Accept: 'application/json' } });
        if (response.ok) {
          const sources = (await response.json()).sources;
          const done = sources.filter((item) => item.checked_at && Date.parse(item.checked_at) >= started).length;
          if (done === sources.length) {
            window.location.replace('/m365/sign-in-alerts');
            return;
          }
          progress.textContent = `Checked ${done} of ${sources.length} logs.`;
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
