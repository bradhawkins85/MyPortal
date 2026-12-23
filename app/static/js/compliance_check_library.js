document.addEventListener('DOMContentLoaded', () => {
  const csrfToken = getCsrfToken();

  // ---- Filtering ----
  const catFilter = document.getElementById('lib-category-filter');
  const txtFilter = document.getElementById('lib-text-filter');

  function applyFilters() {
    const cat = catFilter?.value || '';
    const txt = txtFilter?.value.toLowerCase() || '';
    document.querySelectorAll('#lib-table tbody tr[data-category]').forEach(row => {
      const matchCat = !cat || row.dataset.category === cat;
      const matchTxt = !txt || (row.dataset.search || '').includes(txt);
      row.style.display = matchCat && matchTxt ? '' : 'none';
    });
  }

  catFilter?.addEventListener('change', applyFilters);
  txtFilter?.addEventListener('input', applyFilters);

  // ---- Re-seed ----
  document.getElementById('seed-btn')?.addEventListener('click', async () => {
    if (!confirm('Re-seed predefined GMP/GLP checks? Existing entries will not be overwritten.')) return;
    try {
      await fetch('/api/compliance-checks/checks', { method: 'GET' });
      window.MyPortalUI.notify('Seeding happens via the database migration. To re-seed, re-run migration 213.');
    } catch {
      window.MyPortalUI.notify('Error');
    }
  });

  // ---- Modal helpers ----
  const modal = document.getElementById('check-modal');
  const modalTitle = document.getElementById('check-modal-title');
  const submitBtn = document.getElementById('check-submit-btn');
  const activeGroup = document.getElementById('form-active-group');
  const checkIdInput = document.getElementById('form-check-id');

  document.getElementById('add-check-btn')?.addEventListener('click', () => {
    modalTitle.textContent = 'Add check';
    submitBtn.textContent = 'Add check';
    document.getElementById('check-form').reset();
    checkIdInput.value = '';
    activeGroup.style.display = 'none';
    window.MyPortalUI.openModal(modal, document.activeElement);
  });


  // Edit buttons
  document.querySelectorAll('.edit-check-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const check = JSON.parse(btn.dataset.check);
      modalTitle.textContent = 'Edit check';
      submitBtn.textContent = 'Save changes';
      checkIdInput.value = check.id;
      document.getElementById('form-category').value = check.category_id;
      document.getElementById('form-code').value = check.code;
      document.getElementById('form-title').value = check.title;
      document.getElementById('form-description').value = check.description || '';
      document.getElementById('form-guidance').value = check.guidance || '';
      document.getElementById('form-interval').value = check.default_review_interval_days;
      document.getElementById('form-evidence-required').checked = !!check.default_evidence_required;
      document.getElementById('form-is-active').checked = !!check.is_active;
      activeGroup.style.display = '';
      window.MyPortalUI.openModal(modal, document.activeElement);
    });
  });

  // Deactivate buttons
  document.querySelectorAll('.deactivate-check-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!confirm('Deactivate this check? It will no longer be available for new assignments.')) return;
      const checkId = btn.dataset.checkId;
      try {
        const resp = await fetch(`/api/compliance-checks/checks/${checkId}`, {
          method: 'DELETE',
          headers: { 'X-CSRF-Token': csrfToken },
        });
        if (resp.ok || resp.status === 204) window.location.reload();
        else window.MyPortalUI.notify('Failed to deactivate check');
      } catch {
        window.MyPortalUI.notify('Failed to deactivate check');
      }
    });
  });

  // Form submit (create or update)
  document.getElementById('check-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = e.target;
    const checkId = checkIdInput.value;
    const payload = {
      category_id: parseInt(form.querySelector('[name=category_id]').value),
      code: form.querySelector('[name=code]').value,
      title: form.querySelector('[name=title]').value,
      description: form.querySelector('[name=description]').value || null,
      guidance: form.querySelector('[name=guidance]').value || null,
      default_review_interval_days: parseInt(form.querySelector('[name=default_review_interval_days]').value) || 365,
      default_evidence_required: form.querySelector('[name=default_evidence_required]').checked,
      is_active: form.querySelector('[name=is_active]')?.checked ?? true,
    };
    try {
      let resp;
      if (checkId) {
        resp = await fetch(`/api/compliance-checks/checks/${checkId}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
          body: JSON.stringify(payload),
        });
      } else {
        resp = await fetch('/api/compliance-checks/checks', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
          body: JSON.stringify(payload),
        });
      }
      if (resp.ok) {
        window.location.reload();
      } else {
        const data = await resp.json();
        window.MyPortalUI.notify(data.detail || 'Failed to save check');
      }
    } catch {
      window.MyPortalUI.notify('Failed to save check');
    }
  });

  function getCsrfToken() {
    return document.cookie.split('; ').find(r => r.startsWith('myportal_session_csrf='))?.split('=')[1] || '';
  }
});
