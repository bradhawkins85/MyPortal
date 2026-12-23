/* Filter and sort the permission list on the Microsoft 365 diagnostics page. */
(() => {
  const input = document.querySelector('[data-permission-filter]');
  const table = document.querySelector('#m365-permission-table');
  const rows = [...document.querySelectorAll('[data-permission-row]')];
  const tiles = [...document.querySelectorAll('[data-permission-status-filter]')];
  let activeStatus = '';
  const apply = () => {
    const value = input ? input.value.trim().toLowerCase() : '';
    rows.forEach(row => {
      const matchesText = !value || row.textContent.toLowerCase().includes(value);
      const matchesStatus = !activeStatus || row.dataset.status === activeStatus;
      row.hidden = !(matchesText && matchesStatus);
    });
  };
  input?.addEventListener('input', apply);
  const setStatus = (status) => {
    activeStatus = status;
    tiles.forEach(tile => {
      const value = tile.dataset.permissionStatusFilter || '';
      tile.classList.toggle('stat-strip__stat--active', value !== '' && value === activeStatus);
    });
    apply();
  };
  const toggleStatus = (status) => {
    if (status === '') { setStatus(''); return; }
    setStatus(activeStatus === status ? '' : status);
  };
  tiles.forEach(tile => {
    const status = tile.dataset.permissionStatusFilter || '';
    tile.addEventListener('click', () => toggleStatus(status));
    tile.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); toggleStatus(status); }
    });
  });
  document.querySelectorAll('[data-sort]').forEach(button => button.addEventListener('click', () => {
    const key = button.dataset.sort; const body = table ? table.querySelector('tbody') : null;
    if (!body) return;
    rows.sort((a, b) => a.dataset[key].localeCompare(b.dataset[key])); rows.forEach(row => body.appendChild(row));
  }));
})();
