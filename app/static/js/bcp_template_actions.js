/* Continuity pages: arrow keys on the risk heatmap, and lists that re-sort as
   soon as an order is chosen. Dialogs are handled by dialogs.js. */
(function () {
  'use strict';

  const COLUMNS = 4;

  function nextCell(index, key, total) {
    if (key === 'ArrowRight') {
      return (index + 1) % COLUMNS ? index + 1 : -1;
    }
    if (key === 'ArrowLeft') {
      return index % COLUMNS ? index - 1 : -1;
    }
    if (key === 'ArrowDown') {
      return index + COLUMNS < total ? index + COLUMNS : -1;
    }
    if (key === 'ArrowUp') {
      return index - COLUMNS;
    }
    return null;
  }

  document.addEventListener('keydown', (event) => {
    const grid = event.target instanceof Element ? event.target.closest('[data-bcp-heatmap]') : null;
    if (!grid) {
      return;
    }
    const cells = Array.from(grid.querySelectorAll('a'));
    const target = nextCell(cells.indexOf(event.target.closest('a')), event.key, cells.length);
    if (target === null) {
      return;
    }
    event.preventDefault();
    if (target >= 0) {
      cells[target].focus();
    }
  });

  document.addEventListener('change', (event) => {
    if (event.target instanceof Element && event.target.matches('[data-bcp-autosubmit]')) {
      event.target.form.requestSubmit();
    }
  });
})();
