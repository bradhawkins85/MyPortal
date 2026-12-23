const pageData = JSON.parse(document.getElementById('compliance-smb1001-data').textContent);

document.addEventListener('DOMContentLoaded', () => {
  const companyId = pageData.companyId;
  const csrfToken = getCsrfToken();
  const statusText = {
    not_started: 'Not started',
    in_progress: 'In progress',
    compliant: '✓ Compliant',
    non_compliant: '✗ Non-compliant',
    not_applicable: 'N/A',
  };

  document.querySelectorAll('.requirement-item').forEach(item => {
    item.addEventListener('toggle', () => item.classList.toggle('is-expanded', item.open));
  });

  document.querySelectorAll('[data-expand-all]').forEach(btn => {
    btn.addEventListener('click', () => {
      const section = btn.closest('.compliance-requirements__group');
      if (!section) return;
      const expand = btn.getAttribute('data-expanded') !== 'true';
      section.querySelectorAll('.requirement-item').forEach(item => {
        item.open = expand;
        item.classList.toggle('is-expanded', expand);
      });
      btn.setAttribute('data-expanded', expand ? 'true' : 'false');
      btn.textContent = expand ? 'Collapse all' : 'Expand all';
    });
  });

  const filterInput = document.getElementById('smb1001-filter');
  const statusFilter = document.getElementById('smb1001-status-filter');
  function applyFilters() {
    const text = (filterInput?.value || '').toLowerCase();
    const wanted = statusFilter?.value || '';
    document.querySelectorAll('.requirement-item').forEach(item => {
      const status = item.dataset.status;
      const statusMatch = !wanted
        || (wanted === 'outstanding' ? !['compliant', 'not_applicable'].includes(status) : status === wanted);
      item.style.display = statusMatch && item.textContent.toLowerCase().includes(text) ? '' : 'none';
    });
  }
  filterInput?.addEventListener('input', applyFilters);
  statusFilter?.addEventListener('change', applyFilters);

  async function send(url, method, body) {
    const response = await fetch(url, {
      method,
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      let detail = 'Request failed';
      try { detail = (await response.json()).detail || detail; } catch (error) { /* keep default */ }
      throw new Error(detail);
    }
    return response.json();
  }

  document.querySelectorAll('[data-save-control]').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!companyId) return;
      const id = btn.dataset.saveControl;
      const owner = parseInt(document.getElementById(`smb-owner-${id}`).value, 10);
      const statusSelect = document.getElementById(`smb-status-${id}`);
      const payload = {
        status: statusSelect.value,
        evidence: document.getElementById(`smb-evidence-${id}`).value || null,
        notes: document.getElementById(`smb-notes-${id}`).value || null,
        owner_user_id: Number.isFinite(owner) ? owner : null,
        last_reviewed_date: document.getElementById(`smb-reviewed-${id}`).value || null,
        target_compliance_date: document.getElementById(`smb-target-${id}`).value || null,
      };
      // Automatically checked statuses are reported, not stored.
      const statusLocked = statusSelect.disabled;
      if (statusLocked) delete payload.status;
      try {
        await send(`/api/smb1001/companies/${companyId}/controls/${id}/compliance`, 'PATCH', payload);
        const item = document.querySelector(`[data-control-id="${id}"]`);
        const badge = item?.querySelector('[data-requirement-status]');
        if (item && !statusLocked) item.dataset.status = payload.status;
        if (badge && !statusLocked) {
          badge.className = `badge badge--status-${payload.status}`;
          badge.textContent = statusText[payload.status] || 'Not started';
        }
        showNotification('Control saved. Refresh to update tier progress.', 'success');
      } catch (error) {
        showNotification(error.message || 'Failed to save control', 'error');
      }
    });
  });

  document.querySelectorAll('[data-upload-evidence]').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!companyId) return;
      const id = btn.dataset.uploadEvidence;
      const title = (document.getElementById(`smb-evidence-title-${id}`)?.value || '').trim();
      const file = document.getElementById(`smb-evidence-file-${id}`)?.files?.[0];
      if (!title || !file) {
        showNotification('Choose a file and enter an evidence title', 'error');
        return;
      }
      if (file.size > 15 * 1024 * 1024) {
        showNotification('Evidence files must be 15 MB or smaller', 'error');
        return;
      }
      const payload = new FormData();
      payload.append('title', title);
      payload.append('evidence_file', file);
      btn.disabled = true;
      try {
        const response = await fetch(`/api/smb1001/companies/${companyId}/controls/${id}/evidence`, {
          method: 'POST',
          headers: { 'X-CSRF-Token': csrfToken },
          body: payload,
        });
        if (!response.ok) {
          let detail = 'Evidence upload failed';
          try { detail = (await response.json()).detail || detail; } catch (error) { /* keep default */ }
          throw new Error(detail);
        }
        window.location.reload();
      } catch (error) {
        showNotification(error.message || 'Evidence upload failed', 'error');
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll('[data-delete-evidence]').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!companyId || !window.confirm('Delete this evidence file? This cannot be undone.')) return;
      try {
        await send(`/api/smb1001/companies/${companyId}/evidence/${btn.dataset.deleteEvidence}`, 'DELETE');
        window.location.reload();
      } catch (error) {
        showNotification(error.message || 'Failed to delete evidence', 'error');
      }
    });
  });

  document.getElementById('smb1001-target-tier')?.addEventListener('change', async event => {
    try {
      await send(`/api/smb1001/companies/${companyId}/target-tier`, 'PUT', { target_tier: parseInt(event.target.value, 10) });
      window.location.reload();
    } catch (error) {
      showNotification(error.message || 'Failed to update target tier', 'error');
    }
  });

  document.getElementById('smb1001-import-e8')?.addEventListener('click', async () => {
    try {
      const result = await send(`/api/smb1001/companies/${companyId}/import-essential8`, 'POST');
      showNotification(`${result.updated_count} control(s) updated from Essential 8`, 'success');
      setTimeout(() => window.location.reload(), 800);
    } catch (error) {
      showNotification(error.message || 'Import failed', 'error');
    }
  });

  function getCsrfToken() {
    return document.cookie
      .split('; ')
      .find(row => row.startsWith('myportal_session_csrf='))
      ?.split('=')[1] || '';
  }

  function showNotification(message, type) {
    const notification = document.createElement('div');
    notification.className = `compliance-toast compliance-toast--${type}`;
    notification.textContent = message;
    document.body.appendChild(notification);
    setTimeout(() => notification.remove(), 3000);
  }
});
