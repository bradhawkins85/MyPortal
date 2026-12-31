/* Reporting and Manage reports: keep the header's count in step with the
 * table's search and column filters (tables.js dispatches table:render). */
(function () {
  'use strict';

  var info = document.querySelector('[data-table-info-for]');
  var table = info && document.getElementById(info.getAttribute('data-table-info-for'));
  if (!table) {
    return;
  }
  var noun = info.getAttribute('data-table-info-noun') || 'row';

  table.addEventListener('table:render', function (event) {
    var total = table.tBodies[0] ? table.tBodies[0].rows.length : 0;
    var shown = event.detail && typeof event.detail.filteredCount === 'number'
      ? event.detail.filteredCount
      : total;
    var label = total + ' ' + noun + (total === 1 ? '' : 's');
    info.textContent = shown === total ? label : 'Showing ' + shown + ' of ' + label;
  });
})();
