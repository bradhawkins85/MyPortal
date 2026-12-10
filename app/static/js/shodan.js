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

/*
 * Shodan admin page (/admin/shodan): the "Last seen" filter on the company
 * addresses table. tables.js sorts, searches, filters columns and pages the
 * table; this narrows it to addresses a device reported within a period, not
 * within it, never, or on one local date. The choice is remembered per viewer.
 * Without JavaScript every address stays listed.
 */
(function () {
  'use strict';

  const table = document.getElementById('shodan-targets');
  const range = document.querySelector('[data-shodan-seen-range]');
  if (!table || !range) return;
  const dateField = document.querySelector('[data-shodan-seen-date-field]');
  const dateInput = document.querySelector('[data-shodan-seen-date]');
  const status = document.querySelector('[data-shodan-seen-status]');
  const empty = document.querySelector('[data-shodan-targets-empty]');
  const rows = Array.from(table.tBodies[0] ? table.tBodies[0].rows : []);
  const STORAGE_KEY = 'myportal.shodan.lastSeenFilter';
  const DAY = 24 * 60 * 60 * 1000;

  function localDate(date) {
    const pad = (n) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  }

  function seenAt(row) {
    const value = row.getAttribute('data-shodan-seen');
    if (!value) return null;
    const date = window.MyPortalTime ? window.MyPortalTime.toDate(value) : new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function matches(row, choice, onDate, now) {
    if (!choice) return true;
    const seen = seenAt(row);
    if (choice === 'never') return !seen;
    if (choice === 'on') return !onDate || (seen && localDate(seen) === onDate);
    if (!seen) return choice.startsWith('older-');
    const older = choice.startsWith('older-');
    const days = Number.parseInt(older ? choice.slice(6) : choice, 10);
    const within = now - seen.getTime() <= days * DAY;
    return older ? !within : within;
  }

  function apply() {
    const choice = range.value;
    if (dateField) dateField.hidden = choice !== 'on';
    const onDate = dateInput ? dateInput.value : '';
    const now = Date.now();
    let count = 0;
    rows.forEach((row) => {
      if (matches(row, choice, onDate, now)) {
        delete row.dataset.statFilterHidden;
        count += 1;
      } else {
        row.dataset.statFilterHidden = 'true';
      }
    });
    if (status) {
      status.hidden = !choice;
      status.textContent = choice
        ? `${count} of ${rows.length} address${rows.length === 1 ? '' : 'es'} match the last seen filter.`
        : '';
    }
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ range: choice, date: onDate }));
    } catch (error) { /* preferences are optional */ }
    table.dispatchEvent(new CustomEvent('table:rows-updated'));
  }

  table.addEventListener('table:render', (event) => {
    if (empty) empty.hidden = !(event.detail && event.detail.filteredCount === 0);
  });

  try {
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || 'null');
    if (saved && Array.from(range.options).some((option) => option.value === saved.range)) {
      range.value = saved.range;
      if (dateInput && saved.date) dateInput.value = saved.date;
    }
  } catch (error) { /* preferences are optional */ }

  range.addEventListener('change', apply);
  if (dateInput) dateInput.addEventListener('input', apply);
  // tables.js builds its controller on DOMContentLoaded; apply after it.
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => window.setTimeout(apply, 0));
  } else {
    apply();
  }
})();
