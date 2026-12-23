(function () {
  'use strict';

  const COLUMN_COUNT_REGULAR = 4;
  const COLUMN_COUNT_ADMIN = 9;

  function openModal(modal) {
    if (!modal) {
      return;
    }
    modal.hidden = false;
    modal.classList.add('is-visible');
  }

  function closeModal(modal) {
    if (!modal) {
      return;
    }
    modal.classList.remove('is-visible');
    modal.hidden = true;
  }

  function bindModalDismissal(modal) {
    if (!modal) {
      return;
    }
    
    // Close modal on background click
    modal.addEventListener('click', (event) => {
      if (event.target === modal || event.target.hasAttribute('data-modal-close')) {
        closeModal(modal);
      }
    });
    
    // Close modal on Escape key (using capture to handle once globally)
    const handleEscape = (event) => {
      if (event.key === 'Escape' && !modal.hidden) {
        closeModal(modal);
      }
    };
    
    // Store handler reference for cleanup if needed in future
    modal._escapeHandler = handleEscape;
    document.addEventListener('keydown', handleEscape);
  }

  async function requestJson(url, options = {}) {
    const headers = {
      'Content-Type': 'application/json',
      ...options.headers,
    };

    const response = await fetch(url, {
      ...options,
      headers,
    });

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(errorData.detail || 'Request failed');
    }

    return response.json();
  }

  function formatPrice(price) {
    if (price === null || price === undefined) {
      return '—';
    }
    return `$${parseFloat(price).toFixed(2)}`;
  }

  function formatStock(stock) {
    if (stock === null || stock === undefined) {
      return '—';
    }
    return stock.toString();
  }

  function appendCell(row, label, value) {
    const cell = document.createElement('td');
    cell.setAttribute('data-label', label);
    cell.textContent = value;
    row.appendChild(cell);
  }

  async function loadQuoteDetails(quoteNumber, companyId) {
    const modal = document.getElementById('quote-details-modal');
    const modalTitle = document.getElementById('modal-quote-title');
    const loadingDiv = document.getElementById('modal-quote-loading');
    const contentDiv = document.getElementById('modal-quote-content');
    const errorDiv = document.getElementById('modal-quote-error');
    const itemsContainer = document.getElementById('modal-quote-items');

    if (!modal || !modalTitle || !loadingDiv || !contentDiv || !errorDiv || !itemsContainer) {
      return;
    }

    // Check if user is super admin
    const isSuperAdmin = document.body.dataset.superAdmin === 'true';

    // Reset modal state
    modalTitle.textContent = `Quote ${quoteNumber}`;
    loadingDiv.style.display = 'block';
    contentDiv.style.display = 'none';
    errorDiv.style.display = 'none';
    itemsContainer.innerHTML = '';

    openModal(modal);

    try {
      const data = await requestJson(`/api/quotes/${quoteNumber}?companyId=${companyId}`);
      
      // Populate items table
      if (data.items && data.items.length > 0) {
        data.items.forEach((item) => {
          const row = document.createElement('tr');

          appendCell(row, 'Product', item.productName || '—');
          appendCell(row, 'SKU', item.sku || '—');
          appendCell(row, 'Quantity', String(item.quantity));
          appendCell(row, 'Price', formatPrice(item.price));

          // Add stock columns for super admins
          if (isSuperAdmin) {
            appendCell(row, 'Stock (Total)', formatStock(item.stock));
            appendCell(row, 'Stock NSW', formatStock(item.stockNsw));
            appendCell(row, 'Stock QLD', formatStock(item.stockQld));
            appendCell(row, 'Stock VIC', formatStock(item.stockVic));
            appendCell(row, 'Stock SA', formatStock(item.stockSa));
          }

          itemsContainer.appendChild(row);
        });
      } else {
        const emptyRow = document.createElement('tr');
        const colspan = isSuperAdmin ? COLUMN_COUNT_ADMIN : COLUMN_COUNT_REGULAR;
        emptyRow.innerHTML = `<td colspan="${colspan}" class="table__empty">No items found in this quote.</td>`;
        itemsContainer.appendChild(emptyRow);
      }

      loadingDiv.style.display = 'none';
      contentDiv.style.display = 'block';
    } catch (error) {
      console.error('Failed to load quote details:', error);
      loadingDiv.style.display = 'none';
      errorDiv.style.display = 'block';
    }
  }

  async function deleteQuote(quoteNumber, companyId) {
    if (!confirm(`Are you sure you want to delete quote ${quoteNumber}? This action cannot be undone.`)) {
      return;
    }

    try {
      const response = await fetch(`/api/quotes/${quoteNumber}?companyId=${companyId}`, {
        method: 'DELETE',
        headers: {
          'Content-Type': 'application/json',
        },
      });

      if (!response.ok) {
        throw new Error('Failed to delete quote');
      }

      // Reload the page to show updated quotes list
      window.location.reload();
    } catch (error) {
      console.error('Failed to delete quote:', error);
      window.MyPortalUI.notify('Failed to delete quote. Please try again.');
    }
  }

  async function loadCompanyUsers(companyId) {
    try {
      const response = await fetch(`/api/companies/${companyId}/members`);
      if (!response.ok) {
        throw new Error('Failed to load company users');
      }
      const data = await response.json();
      return data.members || [];
    } catch (error) {
      console.error('Failed to load company users:', error);
      return [];
    }
  }

  async function openAssignModal(quoteNumber, companyId, currentAssignedUserId) {
    const modal = document.getElementById('quote-assign-modal');
    const modalTitle = document.getElementById('modal-assign-title');
    const form = document.getElementById('quote-assign-form');
    const userSelect = document.getElementById('assign-user-select');
    const unassignButton = document.getElementById('unassign-button');
    const errorDiv = document.getElementById('modal-assign-error');

    if (!modal || !modalTitle || !form || !userSelect || !unassignButton || !errorDiv) {
      return;
    }

    // Reset modal state
    modalTitle.textContent = `Assign Quote ${quoteNumber}`;
    errorDiv.style.display = 'none';
    userSelect.innerHTML = '<option value="">Select a user...</option>';

    // Store quote info for submission
    form.dataset.quoteNumber = quoteNumber;
    form.dataset.companyId = companyId;

    // Load company users
    const users = await loadCompanyUsers(companyId);
    users.forEach((user) => {
      const option = document.createElement('option');
      option.value = user.user_id;
      option.textContent = user.email || `User ${user.user_id}`;
      if (user.user_id === parseInt(currentAssignedUserId, 10)) {
        option.selected = true;
      }
      userSelect.appendChild(option);
    });

    openModal(modal);
  }

  async function assignQuote(quoteNumber, companyId, assignedUserId) {
    const errorDiv = document.getElementById('modal-assign-error');
    
    try {
      await requestJson(
        `/api/quotes/${quoteNumber}/assign?companyId=${companyId}`,
        {
          method: 'POST',
          body: JSON.stringify({
            assignedUserId: assignedUserId || null,
          }),
        }
      );

      // Close modal and reload page
      const modal = document.getElementById('quote-assign-modal');
      closeModal(modal);
      window.location.reload();
    } catch (error) {
      console.error('Failed to assign quote:', error);
      if (errorDiv) {
        errorDiv.style.display = 'block';
        errorDiv.textContent = error.message || 'Failed to assign quote. Please try again.';
      }
    }
  }

  async function syncQuoteToXero(quoteNumber, companyId) {
    try {
      const response = await requestJson(
        `/api/quotes/${quoteNumber}/sync-to-xero?companyId=${companyId}`,
        {
          method: 'POST',
        }
      );
      const quoteRef = response && response.xero_quote_number ? ` Xero Quote: ${response.xero_quote_number}.` : '';
      window.MyPortalUI.notify(`Quote ${quoteNumber} synced to Xero successfully.${quoteRef}`, 'success', { afterReload: true });
      window.location.reload();
    } catch (error) {
      console.error('Failed to sync quote to Xero:', error);
      window.MyPortalUI.notify(`Failed to sync quote ${quoteNumber} to Xero. ${error.message || 'Please try again.'}`);
    }
  }


  async function openQuoteLinkModal(quoteNumber, companyId) {
    const modal = document.getElementById('quote-link-modal');
    const modalTitle = document.getElementById('modal-link-title');
    const linkInput = document.getElementById('quote-link-url');
    const errorDiv = document.getElementById('modal-link-error');

    if (!modal || !modalTitle || !linkInput || !errorDiv) {
      return;
    }

    modalTitle.textContent = `Quote Link ${quoteNumber}`;
    linkInput.value = '';
    errorDiv.style.display = 'none';
    openModal(modal);

    try {
      const data = await requestJson(`/api/quotes/${quoteNumber}/magic-link?companyId=${companyId}`, {
        method: 'POST',
      });
      linkInput.value = data.url || '';
      linkInput.focus();
      linkInput.select();
    } catch (error) {
      console.error('Failed to create quote link:', error);
      errorDiv.style.display = 'block';
      errorDiv.textContent = error.message || 'Failed to create quote link. Please try again.';
    }
  }

  function bindQuoteViewButtons() {
    document.querySelectorAll('[data-quote-view]').forEach((button) => {
      button.addEventListener('click', async (event) => {
        const quoteNumber = button.dataset.quoteNumber;
        const companyId = button.dataset.companyId;
        
        if (!quoteNumber || !companyId) {
          return;
        }

        await loadQuoteDetails(quoteNumber, companyId);
      });
    });
  }

  function bindQuoteDeleteButtons() {
    document.querySelectorAll('[data-quote-delete]').forEach((button) => {
      button.addEventListener('click', async (event) => {
        const quoteNumber = button.dataset.quoteNumber;
        const companyId = button.dataset.companyId;
        
        if (!quoteNumber || !companyId) {
          return;
        }

        await deleteQuote(quoteNumber, companyId);
      });
    });
  }

  function bindQuoteAssignButtons() {
    document.querySelectorAll('[data-quote-assign]').forEach((button) => {
      button.addEventListener('click', async (event) => {
        const quoteNumber = button.dataset.quoteNumber;
        const companyId = button.dataset.companyId;
        const assignedUserId = button.dataset.assignedUserId;
        
        if (!quoteNumber || !companyId) {
          return;
        }

        await openAssignModal(quoteNumber, companyId, assignedUserId);
      });
    });
  }

  function bindQuoteLinkButtons() {
    document.querySelectorAll('[data-quote-link]').forEach((button) => {
      button.addEventListener('click', async () => {
        const quoteNumber = button.dataset.quoteNumber;
        const companyId = button.dataset.companyId;
        if (!quoteNumber || !companyId) {
          return;
        }
        await openQuoteLinkModal(quoteNumber, companyId);
      });
    });
  }

  function bindQuoteSyncButtons() {
    document.querySelectorAll('[data-quote-sync]').forEach((button) => {
      button.addEventListener('click', async () => {
        const quoteNumber = button.dataset.quoteNumber;
        const companyId = button.dataset.companyId;
        if (!quoteNumber || !companyId) {
          return;
        }
        await syncQuoteToXero(quoteNumber, companyId);
      });
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    const modal = document.getElementById('quote-details-modal');
    const assignModal = document.getElementById('quote-assign-modal');
    const assignForm = document.getElementById('quote-assign-form');
    const unassignButton = document.getElementById('unassign-button');
    const linkModal = document.getElementById('quote-link-modal');
    const copyQuoteLinkButton = document.getElementById('copy-quote-link-button');
    
    bindModalDismissal(modal);
    bindModalDismissal(assignModal);
    bindModalDismissal(linkModal);
    bindQuoteViewButtons();
    bindQuoteDeleteButtons();
    bindQuoteAssignButtons();
    bindQuoteLinkButtons();
    bindQuoteSyncButtons();

    if (copyQuoteLinkButton) {
      copyQuoteLinkButton.addEventListener('click', async () => {
        const linkInput = document.getElementById('quote-link-url');
        if (!linkInput || !linkInput.value) {
          return;
        }
        await navigator.clipboard.writeText(linkInput.value);
        copyQuoteLinkButton.textContent = 'Copied';
        window.setTimeout(() => {
          copyQuoteLinkButton.textContent = 'Copy link';
        }, 1600);
      });
    }

    // Handle assign form submission
    if (assignForm) {
      assignForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        const quoteNumber = assignForm.dataset.quoteNumber;
        const companyId = assignForm.dataset.companyId;
        const userSelect = document.getElementById('assign-user-select');
        const assignedUserId = userSelect.value ? parseInt(userSelect.value, 10) : null;
        
        await assignQuote(quoteNumber, companyId, assignedUserId);
      });
    }

    // Handle unassign button
    if (unassignButton) {
      unassignButton.addEventListener('click', async (event) => {
        event.preventDefault();
        const quoteNumber = assignForm.dataset.quoteNumber;
        const companyId = assignForm.dataset.companyId;
        
        await assignQuote(quoteNumber, companyId, null);
      });
    }
  });
})();
