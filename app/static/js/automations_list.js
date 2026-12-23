// Allow row-level action dropdowns to overflow the table wrapper.
document.addEventListener('DOMContentLoaded', function () {
  document.querySelectorAll('#automations-table [data-header-menu]').forEach(function (menu) {
    const wrapper = menu.closest('.table-wrapper');
    if (!wrapper) return;
    menu.addEventListener('toggle', function () {
      wrapper.style.overflow = menu.open ? 'visible' : '';
    });
  });

  const table = document.querySelector('[data-automation-reorder-table]');
  if (!table) return;
  const tbody = table.querySelector('tbody');
  let draggedRow = null;

  function reorderableRows() {
    return Array.from(tbody.querySelectorAll('[data-automation-row][draggable="true"]'));
  }

  function orderedIds() {
    return Array.from(tbody.querySelectorAll('[data-automation-row]')).map(function (row) {
      return Number(row.dataset.automationId);
    }).filter(Boolean);
  }

  async function saveOrder() {
    const response = await fetch('/admin/automations/reorder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ ordered_ids: orderedIds() }),
    });
    if (!response.ok) {
      throw new Error('Failed to save automation order.');
    }
    const data = await response.json();
    (data.automations || []).forEach(function (automation) {
      const row = tbody.querySelector('[data-automation-id="' + automation.id + '"]');
      if (!row) return;
      row.dataset.automationOrder = String(automation.execution_order || 0);
      const orderCell = row.querySelector('[data-column-key="order"]');
      if (orderCell) orderCell.textContent = String(automation.execution_order || 0);
    });
  }

  table.addEventListener('dragstart', function (event) {
    const row = event.target.closest('[data-automation-row][draggable="true"]');
    if (!row) return;
    draggedRow = row;
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', row.dataset.automationId || '');
    row.classList.add('is-dragging');
  });

  table.addEventListener('dragend', function () {
    if (draggedRow) draggedRow.classList.remove('is-dragging');
    draggedRow = null;
  });

  table.addEventListener('dragover', function (event) {
    if (!draggedRow) return;
    const target = event.target.closest('[data-automation-row][draggable="true"]');
    if (!target || target === draggedRow) return;
    event.preventDefault();
    const rect = target.getBoundingClientRect();
    const insertAfter = event.clientY > rect.top + rect.height / 2;
    tbody.insertBefore(draggedRow, insertAfter ? target.nextSibling : target);
  });

  table.addEventListener('drop', async function (event) {
    if (!draggedRow) return;
    event.preventDefault();
    try {
      await saveOrder();
    } catch (error) {
      window.location.reload();
    }
  });

  reorderableRows().forEach(function (row) {
    row.title = 'Drag to reorder automation execution order.';
  });
});
