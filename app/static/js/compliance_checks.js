const pageData = JSON.parse(document.getElementById('compliance-checks-data').textContent);

document.addEventListener('DOMContentLoaded', () => {
  const companyId = pageData.companyId;
  const csrfToken = getCsrfToken();

  // ---- Filtering ----
  const categoryFilter = document.getElementById('category-filter');
  const statusFilter = document.getElementById('status-filter');
  const textFilter = document.getElementById('text-filter');

  function applyFilters() {
    const cat = categoryFilter?.value.toLowerCase() || '';
    const st = statusFilter?.value.toLowerCase() || '';
    const txt = textFilter?.value.toLowerCase() || '';
    document.querySelectorAll('#checks-table tbody tr[data-status]').forEach(row => {
      const matchCat = !cat || row.dataset.category?.toLowerCase() === cat;
      const matchSt = !st || row.dataset.status === st;
      const matchTxt = !txt || (row.dataset.search || '').includes(txt);
      row.style.display = matchCat && matchSt && matchTxt ? '' : 'none';
    });
  }

  categoryFilter?.addEventListener('change', applyFilters);
  statusFilter?.addEventListener('change', applyFilters);
  textFilter?.addEventListener('input', applyFilters);

  // ---- Assign modal ----
  const modal = document.getElementById('assign-modal');
  const openBtn = document.getElementById('assign-check-btn');
  const assignCategorySelect = document.getElementById('assign-category');
  const assignCheckSelect = document.getElementById('assign-check');
  const bulkSection = document.getElementById('assign-bulk-section');
  const bulkBtn = document.getElementById('bulk-assign-btn');

  if (openBtn && modal) {
    openBtn.addEventListener('click', () => window.MyPortalUI.openModal(modal, openBtn));
  }

  // Populate checks when category changes
  assignCategorySelect?.addEventListener('change', async () => {
    const catId = assignCategorySelect.value;
    assignCheckSelect.innerHTML = '<option value="">Loading…</option>';
    const url = `/api/compliance-checks/checks${catId ? `?category_id=${catId}&is_active=true` : '?is_active=true'}`;
    try {
      const resp = await fetch(url);
      const checks = await resp.json();
      assignCheckSelect.replaceChildren(
        new Option('Select a check…', ''),
        ...checks.map(c => new Option(`${c.code} – ${c.title}`, c.id)),
      );
    } catch {
      assignCheckSelect.innerHTML = '<option value="">Failed to load</option>';
    }
    if (bulkSection) bulkSection.style.display = catId ? '' : 'none';
  });

  // Submit single assignment
  document.getElementById('assign-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const checkId = parseInt(assignCheckSelect.value);
    if (!checkId || !companyId) return;
    try {
      const resp = await fetch(`/api/compliance-checks/companies/${companyId}/assignments`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({
          check_id: checkId,
          notes: document.getElementById('assign-notes')?.value || null,
        }),
      });
      if (resp.ok) {
        window.location.reload();
      } else {
        const data = await resp.json();
        window.MyPortalUI.notify(data.detail || 'Failed to assign check');
      }
    } catch {
      window.MyPortalUI.notify('Failed to assign check');
    }
  });

  // Bulk assign by category
  bulkBtn?.addEventListener('click', async () => {
    const catId = parseInt(assignCategorySelect?.value);
    if (!catId || !companyId) { window.MyPortalUI.notify('Select a category first'); return; }
    try {
      const resp = await fetch(`/api/compliance-checks/companies/${companyId}/assignments/bulk-by-category`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({ category_id: catId }),
      });
      if (resp.ok) {
        const data = await resp.json();
        window.MyPortalUI.notify(`${data.created_count} check(s) assigned.`, 'success', { afterReload: true });
        window.location.reload();
      } else {
        window.MyPortalUI.notify('Bulk assignment failed');
      }
    } catch {
      window.MyPortalUI.notify('Bulk assignment failed');
    }
  });

  // ---- Delete assignment ----
  document.querySelectorAll('.delete-assignment-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const title = btn.dataset.checkTitle || 'this check';
      if (!confirm(`Delete assignment for "${title}"? This cannot be undone.`)) return;
      const assignmentId = btn.dataset.assignmentId;
      try {
        const resp = await fetch(`/api/compliance-checks/companies/${companyId}/assignments/${assignmentId}`, {
          method: 'DELETE',
          headers: { 'X-CSRF-Token': csrfToken },
        });
        if (resp.ok || resp.status === 204) {
          window.location.reload();
        } else {
          const data = await resp.json().catch(() => ({}));
          window.MyPortalUI.notify(data.detail || 'Failed to delete assignment');
        }
      } catch {
        window.MyPortalUI.notify('Failed to delete assignment');
      }
    });
  });

  function getCsrfToken() {
    return document.cookie.split('; ').find(r => r.startsWith('myportal_session_csrf='))?.split('=')[1] || '';
  }
});
