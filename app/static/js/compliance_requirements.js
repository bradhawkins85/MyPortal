const pageData = JSON.parse(document.getElementById('compliance-requirements-data').textContent);

document.addEventListener('DOMContentLoaded', () => {
  const companyId = pageData.companyId;
  const canManage = pageData.canManage;
  const csrfToken = getCsrfToken();

  const requirementItems = document.querySelectorAll('.requirement-item');

  requirementItems.forEach(item => {
    item.addEventListener('toggle', () => {
      item.classList.toggle('is-expanded', item.open);
    });

    item.classList.toggle('is-expanded', item.open);
  });

  // Expand all buttons
  document.querySelectorAll('[data-expand-all]').forEach(btn => {
    btn.addEventListener('click', () => {
      const section = btn.closest('.compliance-requirements__group');
      if (!section) return;
      const isExpanding = btn.getAttribute('data-expanded') !== 'true';
      const items = section.querySelectorAll('.requirement-item');

      items.forEach(item => {
        if (isExpanding) {
          item.setAttribute('open', '');
        } else {
          item.removeAttribute('open');
        }

        item.classList.toggle('is-expanded', item.hasAttribute('open'));
      });

      btn.setAttribute('data-expanded', isExpanding ? 'true' : 'false');
      btn.textContent = isExpanding ? 'Collapse all' : 'Expand all';
    });
  });

  // Save requirement
  document.querySelectorAll('[data-save-requirement]').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!companyId) return;
      const requirementId = btn.dataset.saveRequirement;

      const formData = {
        status: document.getElementById(`req-status-${requirementId}`).value,
        evidence: document.getElementById(`req-evidence-${requirementId}`).value || null,
        notes: document.getElementById(`req-notes-${requirementId}`).value || null,
        last_reviewed_date: document.getElementById(`req-reviewed-${requirementId}`).value || null,
        target_compliance_date: document.getElementById(`req-target-${requirementId}`)?.value || null,
        owner_user_id: parseOptionalInt(document.getElementById(`req-owner-${requirementId}`)?.value),
        approval_status: document.getElementById(`req-approval-${requirementId}`)?.value || 'draft',
        approval_notes: document.getElementById(`req-approval-notes-${requirementId}`)?.value || null,
        reminder_days_before: parseOptionalInt(document.getElementById(`req-reminder-days-${requirementId}`)?.value),
        overdue_alert_enabled: document.getElementById(`req-overdue-enabled-${requirementId}`)?.checked ?? true,
      };

      try {
        let response = await fetch(`/api/essential8/companies/${companyId}/requirements/${requirementId}/compliance`);

        let method = 'PATCH';
        let url = `/api/essential8/companies/${companyId}/requirements/${requirementId}/compliance`;

        if (response.status === 404) {
          method = 'POST';
          url = `/api/essential8/companies/${companyId}/requirements/compliance`;
          formData.company_id = companyId;
          formData.requirement_id = requirementId;
        }

        response = await fetch(url, {
          method,
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': csrfToken
          },
          body: JSON.stringify(formData)
        });

        if (response.ok) {
          updateRequirementStatus(requirementId, formData.status);
          showNotification('Requirement updated successfully', 'success');
        } else {
          showNotification('Failed to update requirement', 'error');
        }
      } catch (error) {
        console.error('Error:', error);
        showNotification('Failed to update requirement', 'error');
      }
    });
  });

  if (canManage) {
    document.getElementById('bulk-save-button')?.addEventListener('click', async () => {
      const selected = Array.from(document.querySelectorAll('[data-requirement-select]:checked'))
        .map(input => parseInt(input.value, 10))
        .filter(Boolean);
      if (!selected.length) {
        showNotification('Select at least one requirement for the bulk update', 'error');
        return;
      }
      try {
        const resp = await fetch(`/api/essential8/companies/${companyId}/requirements/compliance/bulk`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': csrfToken
          },
          body: JSON.stringify({
            requirement_ids: selected,
            status: document.getElementById('bulk-status').value
          })
        });
        if (resp.ok) {
          window.location.reload();
        } else {
          const data = await resp.json();
          showNotification(data.detail || 'Bulk update failed', 'error');
        }
      } catch (error) {
        console.error('Error:', error);
        showNotification('Bulk update failed', 'error');
      }
    });

    document.querySelectorAll('[data-upload-evidence]').forEach(uploadBtn => {
      uploadBtn.addEventListener('click', async () => {
        const requirementId = uploadBtn.dataset.uploadEvidence;
        const title = document.getElementById(`req-evidence-title-${requirementId}`)?.value || '';
        const fileInput = document.getElementById(`req-evidence-file-${requirementId}`);
        const file = fileInput?.files?.[0];
        if (!title || !file) {
          showNotification('Choose a file and provide an evidence title', 'error');
          return;
        }
        const payload = new FormData();
        payload.append('title', title);
        payload.append('evidence_file', file);
        try {
          const resp = await fetch(`/api/essential8/companies/${companyId}/requirements/${requirementId}/evidence/upload`, {
            method: 'POST',
            headers: { 'X-CSRF-Token': csrfToken },
            body: payload
          });
          if (resp.ok) {
            window.location.reload();
          } else {
            const data = await resp.json();
            showNotification(data.detail || 'Evidence upload failed', 'error');
          }
        } catch (error) {
          console.error('Error:', error);
          showNotification('Evidence upload failed', 'error');
        }
      });
    });
  }

  function updateRequirementStatus(requirementId, status) {
    const item = document.querySelector(`[data-requirement-id="${requirementId}"]`);
    if (!item) return;
    const statusBadge = item.querySelector('[data-requirement-status]');
    if (!statusBadge) return;

    statusBadge.className = `badge badge--status-${status}`;

    let statusText = 'Not started';
    if (status === 'in_progress') statusText = 'In progress';
    else if (status === 'compliant') statusText = '✓ Compliant';
    else if (status === 'non_compliant') statusText = '✗ Non-compliant';
    else if (status === 'not_applicable') statusText = 'N/A';

    statusBadge.textContent = statusText;
  }

  function getCsrfToken() {
    return document.cookie
      .split('; ')
      .find(row => row.startsWith('myportal_session_csrf='))
      ?.split('=')[1] || '';
  }

  function parseOptionalInt(value) {
    const parsed = parseInt(value, 10);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function showNotification(message, type) {
    const notification = document.createElement('div');
    notification.className = `compliance-toast compliance-toast--${type}`;
    notification.textContent = message;
    document.body.appendChild(notification);

    setTimeout(() => {
      notification.remove();
    }, 3000);
  }
});
