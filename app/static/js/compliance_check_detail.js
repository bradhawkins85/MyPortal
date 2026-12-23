const pageData = JSON.parse(document.getElementById('compliance-check-detail-data').textContent);

document.addEventListener('DOMContentLoaded', () => {
  const companyId = pageData.companyId;
  const assignmentId = pageData.assignmentId;
  const csrfToken = getCsrfToken();

  // ---- Update status form ----
  document.getElementById('update-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = e.target;
    const payload = {};
    const status = form.querySelector('[name=status]')?.value;
    if (status) payload.status = status;
    const checkedAt = form.querySelector('[name=last_checked_at]')?.value;
    if (checkedAt) payload.last_checked_at = checkedAt + 'T00:00:00';
    const interval = parseInt(form.querySelector('[name=review_interval_days]')?.value);
    if (interval) payload.review_interval_days = interval;
    const notes = form.querySelector('[name=notes]')?.value;
    if (notes !== undefined) payload.notes = notes;
    const evidenceSummary = form.querySelector('[name=evidence_summary]')?.value;
    if (evidenceSummary !== undefined) payload.evidence_summary = evidenceSummary;

    try {
      const resp = await fetch(`/api/compliance-checks/companies/${companyId}/assignments/${assignmentId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
        body: JSON.stringify(payload),
      });
      if (resp.ok) {
        window.location.reload();
      } else {
        const data = await resp.json();
        window.MyPortalUI.notify(data.detail || 'Failed to save changes');
      }
    } catch {
      window.MyPortalUI.notify('Failed to save changes');
    }
  });

  // ---- Add evidence form ----
  document.getElementById('add-evidence-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = e.target;
    const payload = {
      evidence_type: form.querySelector('[name=evidence_type]')?.value,
      title: form.querySelector('[name=title]')?.value,
      content: form.querySelector('[name=content]')?.value || null,
    };
    try {
      const resp = await fetch(`/api/compliance-checks/companies/${companyId}/assignments/${assignmentId}/evidence`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
        body: JSON.stringify(payload),
      });
      if (resp.ok) {
        window.location.reload();
      } else {
        const data = await resp.json();
        window.MyPortalUI.notify(data.detail || 'Failed to add evidence');
      }
    } catch {
      window.MyPortalUI.notify('Failed to add evidence');
    }
  });

  // ---- Delete evidence ----
  document.querySelectorAll('.delete-evidence-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!confirm('Delete this evidence item?')) return;
      const evId = btn.dataset.evidenceId;
      try {
        const resp = await fetch(
          `/api/compliance-checks/companies/${companyId}/assignments/${assignmentId}/evidence/${evId}`,
          { method: 'DELETE', headers: { 'X-CSRF-Token': csrfToken } },
        );
        if (resp.ok) window.location.reload();
        else window.MyPortalUI.notify('Failed to delete evidence');
      } catch {
        window.MyPortalUI.notify('Failed to delete evidence');
      }
    });
  });

  function getCsrfToken() {
    return document.cookie.split('; ').find(r => r.startsWith('myportal_session_csrf='))?.split('=')[1] || '';
  }
});
