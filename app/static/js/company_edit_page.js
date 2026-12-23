const pageData = JSON.parse(document.getElementById('company-edit-page-data').textContent);

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text;
  return div.innerHTML;
}

// Billing contacts management
document.addEventListener('DOMContentLoaded', function() {
  const companyId = pageData.companyId;
  const select = document.getElementById('billing-contact-select');
  const list = document.getElementById('billing-contacts-list');

  if (!select || !list) return;

  // Handle adding billing contact
  select.addEventListener('change', async function() {
    const staffId = this.value;
    if (!staffId) return;

    try {
      const response = await fetch(`/admin/companies/${companyId}/billing-contacts/add`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': document.querySelector('input[name="_csrf"]')?.value || ''
        },
        body: JSON.stringify({ staff_id: staffId })
      });

      if (response.ok) {
        const data = await response.json();
        addBillingContactToList(data.contact);
        this.value = '';  // Reset select
      } else {
        const error = await response.json();
        window.MyPortalUI.notify(error.detail || 'Failed to add billing contact');
      }
    } catch (err) {
      console.error('Error adding billing contact:', err);
      window.MyPortalUI.notify('Failed to add billing contact');
    }
  });

  // Handle adding a custom (non-staff) billing email
  const emailInput = document.querySelector('[data-billing-email-input]');
  const emailName = document.querySelector('[data-billing-email-name]');
  const emailAdd = document.querySelector('[data-billing-email-add]');
  const emailError = document.querySelector('[data-billing-email-error]');

  function showEmailError(message) {
    if (!emailError) return;
    emailError.textContent = message || '';
    emailError.hidden = !message;
  }

  async function addCustomEmail() {
    const email = (emailInput?.value || '').trim();
    const name = (emailName?.value || '').trim();
    if (!email) {
      showEmailError('Enter an email address.');
      emailInput?.focus();
      return;
    }
    if (emailInput && !emailInput.checkValidity()) {
      showEmailError('Enter a valid email address.');
      emailInput.focus();
      return;
    }
    showEmailError('');
    emailAdd.disabled = true;
    try {
      const response = await fetch(`/admin/companies/${companyId}/billing-contacts/emails/add`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': document.querySelector('input[name="_csrf"]')?.value || ''
        },
        body: JSON.stringify({ email, name })
      });
      if (response.ok) {
        const data = await response.json();
        const existing = list.querySelector(`[data-email-id="${CSS.escape(String(data.contact.email_id))}"]`);
        if (!existing) addBillingContactToList(data.contact);
        emailInput.value = '';
        if (emailName) emailName.value = '';
      } else {
        const error = await response.json().catch(() => ({}));
        showEmailError(error.detail || 'Failed to add billing email.');
      }
    } catch (err) {
      console.error('Error adding billing email:', err);
      showEmailError('Failed to add billing email.');
    } finally {
      emailAdd.disabled = false;
    }
  }

  if (emailAdd) {
    emailAdd.addEventListener('click', addCustomEmail);
    [emailInput, emailName].forEach(function(input) {
      input?.addEventListener('keydown', function(e) {
        if (e.key === 'Enter') {
          e.preventDefault();
          addCustomEmail();
        }
      });
    });
  }

  // Handle removing billing contact
  list.addEventListener('click', async function(e) {
    const btn = e.target.closest('[data-billing-contact-remove], [data-billing-email-remove]');
    if (!btn) return;

    const item = btn.closest('.billing-contact-item');
    const removeUrl = btn.dataset.billingEmailRemove
      ? `/admin/companies/${companyId}/billing-contacts/emails/${encodeURIComponent(btn.dataset.billingEmailRemove)}/remove`
      : `/admin/companies/${companyId}/billing-contacts/${encodeURIComponent(btn.dataset.billingContactRemove)}/remove`;

    try {
      const response = await fetch(removeUrl, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': document.querySelector('input[name="_csrf"]')?.value || ''
        }
      });

      if (response.ok) {
        item.remove();
        // Show empty message if no contacts left
        if (list.querySelectorAll('.billing-contact-item').length === 0) {
          list.innerHTML = '<p class="text-muted" data-empty-message>No billing contacts configured yet.</p>';
        }
      } else {
        window.MyPortalUI.notify('Failed to remove billing contact');
      }
    } catch (err) {
      console.error('Error removing billing contact:', err);
      window.MyPortalUI.notify('Failed to remove billing contact');
    }
  });

  function addBillingContactToList(contact) {
    // Remove empty message if it exists
    const emptyMsg = list.querySelector('[data-empty-message]');
    if (emptyMsg) emptyMsg.remove();

    const isEmail = contact.kind === 'email';
    const fullName = isEmail
      ? (contact.name || '')
      : [contact.first_name, contact.last_name].filter(Boolean).join(' ');
    const item = document.createElement('div');
    item.className = 'billing-contact-item';
    if (isEmail) {
      item.dataset.emailId = contact.email_id;
    } else {
      item.dataset.staffId = contact.staff_id;
    }
    const removeAttr = isEmail
      ? `data-billing-email-remove="${escapeHtml(String(contact.email_id))}"`
      : `data-billing-contact-remove="${escapeHtml(String(contact.staff_id))}"`;
    item.innerHTML = `
      <div class="billing-contact-info">
        <span class="billing-contact-email">${escapeHtml(contact.email)}</span>
        ${fullName ? `<span class="billing-contact-name">${escapeHtml(fullName)}</span>` : ''}
      </div>
      <span class="status ${isEmail ? 'status--neutral' : 'status--info'}">${isEmail ? 'Custom email' : 'Staff'}</span>
      <button 
        type="button" 
        class="button button--ghost button--small" 
        ${removeAttr}
        title="Remove billing contact"
      >
        Remove
      </button>
    `;
    list.appendChild(item);
  }
});

// Toggle inactive tasks visibility
document.addEventListener('DOMContentLoaded', function() {
  const toggleBtn = document.getElementById('toggle-inactive-tasks');
  if (!toggleBtn) return;

  toggleBtn.addEventListener('click', function() {
    const currentShowInactive = toggleBtn.dataset.showInactive === 'true';
    const newShowInactive = !currentShowInactive;

    // Build the new URL with the show_inactive parameter
    const url = new URL(window.location.href);
    if (newShowInactive) {
      url.searchParams.set('show_inactive', 'true');
    } else {
      url.searchParams.delete('show_inactive');
    }

    // Navigate to the new URL
    window.location.href = url.toString();
  });
});

// User permissions modal management
document.addEventListener('DOMContentLoaded', function() {
  const companyId = pageData.companyId;
  const modal = document.getElementById('user-permissions-modal');
  const form = document.getElementById('user-permissions-form');
  const roleList = document.getElementById('user-permissions-role-list');
  const titleEl = document.getElementById('user-permissions-title');
  const subtitleEl = document.getElementById('user-permissions-subtitle');

  if (!modal || !form) return;

  // Open permissions modal
  document.addEventListener('click', async function(e) {
    const btn = e.target.closest('[data-edit-user-permissions]');
    if (!btn) return;

    const membershipId = btn.dataset.membershipId;
    const userId = btn.dataset.userId;
    const userEmail = btn.dataset.userEmail || 'User';
    const userName = btn.dataset.userName?.trim() || userEmail;

    // Update modal title
    titleEl.textContent = `Permissions for ${userName}`;
    subtitleEl.textContent = `Manage permissions for ${userEmail}. User-specific permissions are cumulative with role-based permissions.`;

    // Set form data
    document.getElementById('user-permissions-membership-id').value = membershipId;
    document.getElementById('user-permissions-company-id').value = companyId;
    document.getElementById('user-permissions-user-id').value = userId;

    try {
      // Fetch membership details to get role permissions
      const membershipResponse = await fetch(`/api/companies/${companyId}/memberships`, {
        headers: {
          'Authorization': `Bearer ${localStorage.getItem('auth_token') || ''}`
        }
      });

      if (!membershipResponse.ok) throw new Error('Failed to fetch memberships');

      const memberships = await membershipResponse.json();
      const membership = memberships.find(m => m.id === parseInt(membershipId));

      if (membership) {
        // Display role permissions (read-only)
        const rolePermissions = membership.permissions || [];
        if (rolePermissions.length > 0) {
          roleList.innerHTML = '<div class="tag-list">' +
            rolePermissions.map(p => `<span class="tag tag--muted">${escapeHtml(p)}</span>`).join('') +
            '</div>';
        } else {
          roleList.innerHTML = '<p class="text-muted">No role permissions assigned</p>';
        }
      }

      // Fetch and display current user permissions
      const userPermsResponse = await fetch(
        `/api/companies/${companyId}/memberships/${membershipId}/user-permissions`,
        {
          headers: {
            'Authorization': `Bearer ${localStorage.getItem('auth_token') || ''}`
          }
        }
      );

      if (!userPermsResponse.ok) throw new Error('Failed to fetch user permissions');

      const userPermissions = await userPermsResponse.json();

      // Clear all checkboxes
      form.querySelectorAll('[data-user-permission-checkbox]').forEach(cb => {
        cb.checked = false;
      });

      // Check boxes for current user permissions
      userPermissions.forEach(perm => {
        const checkbox = form.querySelector(`[data-user-permission-checkbox][value="${perm}"]`);
        if (checkbox) checkbox.checked = true;
      });

      // Show modal
      modal.hidden = false;
      modal.setAttribute('aria-hidden', 'false');

    } catch (err) {
      console.error('Error loading permissions:', err);
      window.MyPortalUI.notify('Failed to load user permissions. Please try again.');
    }
  });

  // Handle form submission
  form.addEventListener('submit', async function(e) {
    e.preventDefault();

    const membershipId = document.getElementById('user-permissions-membership-id').value;
    const checkedBoxes = form.querySelectorAll('[data-user-permission-checkbox]:checked');
    const permissions = Array.from(checkedBoxes).map(cb => cb.value);

    try {
      const response = await fetch(
        `/api/companies/${companyId}/memberships/${membershipId}/user-permissions`,
        {
          method: 'PUT',
          headers: {
            'Content-Type': 'application/json',
            'Authorization': `Bearer ${localStorage.getItem('auth_token') || ''}`,
            'X-CSRF-Token': document.querySelector('input[name="_csrf"]')?.value || ''
          },
          body: JSON.stringify({ permissions })
        }
      );

      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.detail || 'Failed to update permissions');
      }

      // Close modal
      modal.hidden = true;
      modal.setAttribute('aria-hidden', 'true');

      // Show success message (optional - could add a toast notification)
      window.MyPortalUI.notify('User permissions updated successfully!', 'success');

      // Optionally reload the page to reflect changes
      window.location.reload();

    } catch (err) {
      console.error('Error saving permissions:', err);
      window.MyPortalUI.notify(err.message || 'Failed to save user permissions. Please try again.');
    }
  });

  // Handle modal close
  modal.addEventListener('click', function(e) {
    if (e.target.closest('[data-modal-close]') || e.target === modal) {
      modal.hidden = true;
      modal.setAttribute('aria-hidden', 'true');
    }
  });

});

// Shop item visibility
(function () {
  const panel = document.getElementById('shop-visibility-panel');
  const grid = document.getElementById('shop-visibility-grid');
  const loadingMsg = document.getElementById('shop-visibility-loading');
  const companyId = pageData.companyId;
  let loaded = false;

  if (!panel || !grid) return;

  // The settings workspace announces when this section is shown, so the
  // product list is only fetched when someone opens it.
  panel.addEventListener('ce:section-shown', async function () {
    if (loaded) return;
    loaded = true;

    if (loadingMsg) loadingMsg.hidden = false;

    try {
      const response = await fetch(`/api/admin/companies/${companyId}/shop-items`);
      if (!response.ok) throw new Error('Failed to load shop items');
      const products = await response.json();

      if (loadingMsg) loadingMsg.hidden = true;

      if (!products.length) {
        grid.innerHTML = '<p class="text-muted">No products are available.</p>';
        return;
      }

      let currentCategory = null;
      let html = '';
      for (const product of products) {
        const cat = product.category_name || 'Uncategorised';
        if (cat !== currentCategory) {
          if (currentCategory !== null) html += '</div>';
          html += `<div class="visibility-grid__group"><h3 class="visibility-grid__group-label">${escapeHtml(cat)}</h3>`;
          currentCategory = cat;
        }
        const checked = product.is_hidden ? ' checked' : '';
        html += `<label class="checkbox visibility-grid__item">
          <input type="checkbox" name="hidden" value="${product.id}"${checked} />
          <span>${escapeHtml(product.name)}</span>
          ${product.sku ? `<span class="text-muted visibility-grid__sku">${escapeHtml(product.sku)}</span>` : ''}
        </label>`;
      }
      if (currentCategory !== null) html += '</div>';
      grid.innerHTML = html;
    } catch (err) {
      if (loadingMsg) {
        loadingMsg.textContent = 'Unable to load products. Please refresh and try again.';
        loadingMsg.hidden = false;
      }
    }
  });
})();
