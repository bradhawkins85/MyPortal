(function () {
  function updateSummary() {
    const totalEl = document.querySelector('[data-invoice-total]');
    const paidEl = document.querySelector('[data-invoice-paid]');
    const openEl = document.querySelector('[data-invoice-open]');
    const table = document.querySelector('[data-invoice-table]');
    if (!totalEl && !paidEl && !openEl) {
      return;
    }
    if (!table) {
      if (totalEl) totalEl.textContent = '$0.00';
      if (paidEl) paidEl.textContent = '0';
      if (openEl) openEl.textContent = '0';
      return;
    }
    const rows = Array.from(table.querySelectorAll('tbody tr'));
    const visibleRows = rows.filter((row) => row.style.display !== 'none');
    const formatSample = totalEl?.getAttribute('data-currency-format') || '$0.00';
    const match = formatSample.match(/([^0-9-]*)([-0-9.,]+)(.*)/);
    const prefix = match ? match[1] : '';
    const suffix = match ? match[3] : '';
    if (!visibleRows.length) {
      const formattedZero = `${prefix}${Number(0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${suffix}`;
      if (totalEl) {
        totalEl.textContent = formattedZero;
        totalEl.setAttribute('data-currency-format', formattedZero);
      }
      if (paidEl) paidEl.textContent = '0';
      if (openEl) openEl.textContent = '0';
      return;
    }
    let total = 0;
    let paid = 0;
    visibleRows.forEach((row) => {
      const amountCell = row.querySelector('[data-invoice-amount]');
      if (amountCell) {
        const value = parseFloat(amountCell.getAttribute('data-value') || '0');
        if (!Number.isNaN(value)) total += value;
      }
      const status = (row.getAttribute('data-status') || '').toLowerCase();
      if (status === 'paid') {
        paid += 1;
      }
    });
    if (totalEl) {
      const formattedTotal = `${prefix}${total.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${suffix}`;
      totalEl.textContent = formattedTotal;
      totalEl.setAttribute('data-currency-format', formattedTotal);
    }
    if (paidEl) paidEl.textContent = String(paid);
    if (openEl) openEl.textContent = String(visibleRows.length - paid);
  }


  document.addEventListener('DOMContentLoaded', () => {
    const table = document.querySelector('[data-invoice-table]');
    if (table) {
      table.addEventListener('table:render', updateSummary);
      table.addEventListener('table:sorted', updateSummary);
    }
    updateSummary();

    document.querySelectorAll('[data-invoice-xero-sync]').forEach((button) => {
      button.addEventListener('click', async () => {
        const invoiceId = button.getAttribute('data-invoice-xero-sync');
        if (!invoiceId || button.disabled) return;
        if (!window.confirm('Push this invoice to Xero now?')) return;
        const originalText = button.textContent;
        button.disabled = true;
        button.textContent = 'Pushing…';
        try {
          const response = await fetch(`/api/invoices/${invoiceId}/xero/sync`, { method: 'POST' });
          const payload = await response.json().catch(() => ({}));
          if (!response.ok) {
            const detail = payload.detail || {};
            throw new Error(detail.error || detail.reason || 'Failed to push invoice to Xero');
          }
          const row = button.closest('tr');
          const statusCell = row?.querySelector('td[data-label="Status"]');
          if (row) row.setAttribute('data-status', 'xero');
          if (statusCell) {
            statusCell.setAttribute('data-value', 'xero');
            statusCell.innerHTML = '<span class="status status--xero">Xero</span>';
          }
          button.textContent = 'Pushed';
          button.setAttribute('title', 'Invoice is already linked to Xero');
          window.MyPortalUI.notify('Invoice pushed to Xero successfully.', 'success');
          updateSummary();
        } catch (error) {
          console.error(error);
          window.MyPortalUI.notify(error.message || 'Unable to push invoice to Xero. Please try again.');
          button.disabled = false;
          button.textContent = originalText;
        }
      });
    });

    async function runBatchSync(exceptionOnly) {
      const response = await fetch('/api/invoices/xero/batch-sync', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ exceptionOnly: exceptionOnly })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        window.MyPortalUI.notify(payload.detail || 'Unable to run the Xero batch sync.');
        return;
      }
      window.MyPortalUI.notify(`Batch sync complete: ${payload.syncedCount || 0} synced, ${payload.failedCount || 0} failed.`, payload.failedCount ? 'warning' : 'success', { afterReload: true });
      window.location.reload();
    }

    const batchSyncButton = document.querySelector('[data-xero-batch-sync]');
    if (batchSyncButton) {
      batchSyncButton.addEventListener('click', async () => {
        await runBatchSync(false);
      });
    }
    const batchRetryButton = document.querySelector('[data-xero-batch-retry]');
    if (batchRetryButton) {
      batchRetryButton.addEventListener('click', async () => {
        await runBatchSync(true);
      });
    }

    document.querySelectorAll('[data-invoice-delete]').forEach((button) => {
      button.addEventListener('click', async () => {
        const invoiceId = button.getAttribute('data-invoice-delete');
        if (!invoiceId) return;
        if (!window.confirm('Delete invoice?')) return;
        try {
          const response = await fetch(`/api/invoices/${invoiceId}`, { method: 'DELETE' });
          if (!response.ok) {
            throw new Error('Failed to delete invoice');
          }
          const row = button.closest('tr');
          if (row) {
            row.remove();
          }
          const table = document.querySelector('[data-invoice-table]');
          if (table && !table.querySelector('tbody tr')) {
            const wrapper = table.closest('.table-wrapper');
            const container = wrapper?.parentElement;
            if (wrapper) {
              wrapper.remove();
            }
            const emptyState = document.createElement('div');
            emptyState.className = 'empty-state';
            emptyState.innerHTML = `
              <h3 class="empty-state__title">No invoices yet</h3>
              <p class="empty-state__subtitle">
                When invoices are issued they will appear here with payment status and due dates.
              </p>
            `;
            container?.appendChild(emptyState);
          }
          updateSummary();
        } catch (error) {
          console.error(error);
          window.MyPortalUI.notify('Unable to delete invoice. Please try again.');
        }
      });
    });
  });
})();
