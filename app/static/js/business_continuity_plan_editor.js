(function() {
  const form = document.getElementById('bc-plan-form');
  const planId = document.getElementById('plan_id').value;
  const saveButton = document.getElementById('save-button');
  const deleteButton = document.getElementById('delete-button');
  const addPermissionButton = document.getElementById('add-permission-button');
  let permissions = [];

  // Load existing permissions if editing
  if (planId) {
    loadPermissions();
  }

  // Form submission
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    saveButton.disabled = true;
    saveButton.textContent = 'Saving...';

    const formData = {
      title: document.getElementById('title').value,
      plan_type: document.getElementById('plan_type').value,
      content: document.getElementById('content').value,
      version: document.getElementById('version').value,
      status: document.getElementById('status').value,
    };

    if (document.getElementById('mark_reviewed').checked) {
      formData.last_reviewed_at = new Date().toISOString();
    }

    try {
      let response;
      if (planId) {
        response = await fetch(`/api/business-continuity-plans/${planId}`, {
          method: 'PUT',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
          },
          body: JSON.stringify(formData),
        });
      } else {
        response = await fetch('/api/business-continuity-plans/', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
          },
          body: JSON.stringify(formData),
        });
      }

      if (response.ok) {
        const data = await response.json();
        window.location.href = `/admin/business-continuity-plans/${data.id}`;
      } else {
        const error = await response.json();
        window.MyPortalUI.notify('Error: ' + (error.detail || 'Failed to save plan'));
        saveButton.disabled = false;
        saveButton.textContent = planId ? 'Update Plan' : 'Create Plan';
      }
    } catch (error) {
      window.MyPortalUI.notify('Error: ' + error.message);
      saveButton.disabled = false;
      saveButton.textContent = planId ? 'Update Plan' : 'Create Plan';
    }
  });

  // Delete plan
  if (deleteButton) {
    deleteButton.addEventListener('click', async () => {
      if (!confirm('Are you sure you want to delete this plan? This action cannot be undone.')) {
        return;
      }

      try {
        const response = await fetch(`/api/business-continuity-plans/${planId}`, {
          method: 'DELETE',
          headers: {
            'X-CSRF-Token': getCsrfToken(),
          },
        });

        if (response.ok) {
          window.location.href = '/admin/business-continuity-plans';
        } else {
          const error = await response.json();
          window.MyPortalUI.notify('Error: ' + (error.detail || 'Failed to delete plan'));
        }
      } catch (error) {
        window.MyPortalUI.notify('Error: ' + error.message);
      }
    });
  }

  // Add permission
  if (addPermissionButton) {
    addPermissionButton.addEventListener('click', async () => {
      const userId = document.getElementById('permission_user_id').value;
      const companyId = document.getElementById('permission_company_id').value;
      const permissionLevel = document.getElementById('permission_level').value;

      if (!userId && !companyId) {
        window.MyPortalUI.notify('Please select either a user or a company');
        return;
      }

      if (userId && companyId) {
        window.MyPortalUI.notify('Please select only one of user or company');
        return;
      }

      try {
        const response = await fetch(`/api/business-continuity-plans/${planId}/permissions`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
          },
          body: JSON.stringify({
            plan_id: parseInt(planId),
            user_id: userId ? parseInt(userId) : null,
            company_id: companyId ? parseInt(companyId) : null,
            permission_level: permissionLevel,
          }),
        });

        if (response.ok) {
          document.getElementById('permission_user_id').value = '';
          document.getElementById('permission_company_id').value = '';
          loadPermissions();
        } else {
          const error = await response.json();
          window.MyPortalUI.notify('Error: ' + (error.detail || 'Failed to add permission'));
        }
      } catch (error) {
        window.MyPortalUI.notify('Error: ' + error.message);
      }
    });
  }

  async function loadPermissions() {
    try {
      const response = await fetch(`/api/business-continuity-plans/${planId}/permissions`);
      if (response.ok) {
        permissions = await response.json();
        renderPermissions();
      }
    } catch (error) {
      console.error('Failed to load permissions:', error);
    }
  }

  function renderPermissions() {
    const tbody = document.getElementById('permissions-tbody');
    if (!tbody) return;

    tbody.replaceChildren();

    if (permissions.length === 0) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 3;
      cell.className = 'table__empty';
      cell.textContent = 'No permissions set. Super admins have full access.';
      row.appendChild(cell);
      tbody.appendChild(row);
      return;
    }

    permissions.forEach(perm => {
      const name = perm.user_id ? getUserName(perm.user_id) : getCompanyName(perm.company_id);
      const type = perm.user_id ? 'User' : 'Company';

      const row = document.createElement('tr');
      const nameCell = document.createElement('td');
      nameCell.textContent = `${type}: ${name}`;

      const permissionCell = document.createElement('td');
      const permissionTag = document.createElement('span');
      permissionTag.className = 'tag';
      permissionTag.textContent = perm.permission_level;
      permissionCell.appendChild(permissionTag);

      const actionsCell = document.createElement('td');
      const removeButton = document.createElement('button');
      removeButton.type = 'button';
      removeButton.className = 'button button--small button--danger';
      removeButton.textContent = 'Remove';
      removeButton.addEventListener('click', () => deletePermission(perm.id));
      actionsCell.appendChild(removeButton);

      row.appendChild(nameCell);
      row.appendChild(permissionCell);
      row.appendChild(actionsCell);
      tbody.appendChild(row);
    });
  }

  function getUserName(userId) {
    const select = document.getElementById('permission_user_id');
    const option = select.querySelector(`option[value="${userId}"]`);
    return option ? option.textContent : `User #${userId}`;
  }

  function getCompanyName(companyId) {
    const select = document.getElementById('permission_company_id');
    const option = select.querySelector(`option[value="${companyId}"]`);
    return option ? option.textContent : `Company #${companyId}`;
  }

  window.deletePermission = async function(permId) {
    if (!confirm('Remove this permission?')) return;

    try {
      const response = await fetch(`/api/business-continuity-plans/${planId}/permissions/${permId}`, {
        method: 'DELETE',
        headers: {
          'X-CSRF-Token': getCsrfToken(),
        },
      });

      if (response.ok) {
        loadPermissions();
      } else {
        const error = await response.json();
        window.MyPortalUI.notify('Error: ' + (error.detail || 'Failed to remove permission'));
      }
    } catch (error) {
      window.MyPortalUI.notify('Error: ' + error.message);
    }
  };

  function getCsrfToken() {
    const name = 'myportal_session_csrf=';
    const decodedCookie = decodeURIComponent(document.cookie);
    const ca = decodedCookie.split(';');
    for (let i = 0; i < ca.length; i++) {
      let c = ca[i];
      while (c.charAt(0) === ' ') {
        c = c.substring(1);
      }
      if (c.indexOf(name) === 0) {
        return c.substring(name.length, c.length);
      }
    }
    return '';
  }
})();
