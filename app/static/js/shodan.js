/*
 * Internet exposure page (/shodan): filters the address list as you type.
 * Without JavaScript every address stays listed.
 */
(function () {
  'use strict';

  const search = document.querySelector('[data-shodan-search]');
  const list = document.querySelector('[data-shodan-list]');
  if (!search || !list) return;
  const empty = document.querySelector('[data-shodan-no-results]');
  const items = Array.from(list.querySelectorAll('[data-shodan-item]'));

  search.addEventListener('input', () => {
    const query = search.value.trim().toLowerCase();
    let shown = 0;
    items.forEach((item) => {
      const match = !query || (item.getAttribute('data-search') || '').toLowerCase().includes(query);
      item.hidden = !match;
      if (match) shown += 1;
    });
    if (empty) empty.hidden = shown !== 0;
  });
})();
