(function () {
  document.addEventListener('DOMContentLoaded', () => {
    const deleteBtn = document.querySelector('[data-invoice-delete]');
    const previewBtn = document.querySelector('[data-invoice-preview]');
    const approveBtn = document.querySelector('[data-invoice-approve]');
    const syncBtn = document.querySelector('[data-invoice-sync]');
    const saveAdjustmentBtn = document.querySelector('[data-invoice-adjustment-save]');
    const previewOutput = document.querySelector('[data-invoice-preview-output]');
    if (deleteBtn) {
      deleteBtn.addEventListener('click', async () => {
        const invoiceId = deleteBtn.getAttribute('data-invoice-delete');
        if (!invoiceId) return;
        if (!window.confirm('Delete this invoice and all its line items?')) return;
        try {
          const response = await fetch(`/api/invoices/${invoiceId}`, { method: 'DELETE' });
          if (!response.ok) throw new Error('Failed to delete invoice');
          window.location.href = '/invoices';
        } catch (error) {
          console.error(error);
          window.MyPortalUI.notify('Unable to delete invoice. Please try again.');
        }
      });
    }
    if (previewBtn && previewOutput) {
      previewBtn.addEventListener('click', async () => {
        const invoiceId = previewBtn.getAttribute('data-invoice-preview');
        if (!invoiceId) return;
        const response = await fetch(`/api/invoices/${invoiceId}/xero/preview`);
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          window.MyPortalUI.notify(payload.detail?.reason || 'Unable to preview invoice for Xero.');
          return;
        }
        previewOutput.hidden = false;
        previewOutput.textContent = JSON.stringify(payload, null, 2);
      });
    }
    if (saveAdjustmentBtn) {
      saveAdjustmentBtn.addEventListener('click', async () => {
        const invoiceId = saveAdjustmentBtn.getAttribute('data-invoice-adjustment-save');
        if (!invoiceId) return;
        const amount = document.querySelector('[data-invoice-adjustment-amount]')?.value ?? '';
        const adjustmentType = document.querySelector('[data-invoice-adjustment-type]')?.value ?? '';
        const reason = document.querySelector('[data-invoice-adjustment-reason]')?.value ?? '';
        const response = await fetch(`/api/invoices/${invoiceId}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            billingAdjustmentType: adjustmentType || null,
            billingAdjustmentAmount: amount === '' ? null : amount,
            billingAdjustmentReason: reason || null
          })
        });
        if (!response.ok) {
          window.MyPortalUI.notify('Unable to save the billing adjustment.');
          return;
        }
        window.location.reload();
      });
    }
    if (approveBtn) {
      approveBtn.addEventListener('click', async () => {
        const invoiceId = approveBtn.getAttribute('data-invoice-approve');
        if (!invoiceId) return;
        const response = await fetch(`/api/invoices/${invoiceId}/xero/approve`, { method: 'POST' });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          window.MyPortalUI.notify(payload.detail || 'Unable to approve invoice.');
          return;
        }
        window.location.reload();
      });
    }
    if (syncBtn) {
      syncBtn.addEventListener('click', async () => {
        const invoiceId = syncBtn.getAttribute('data-invoice-sync');
        if (!invoiceId) return;
        const response = await fetch(`/api/invoices/${invoiceId}/xero/sync`, { method: 'POST' });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          window.MyPortalUI.notify(payload.detail?.reason || payload.detail || 'Unable to push invoice to Xero.');
          return;
        }
        window.location.reload();
      });
    }
  });
})();
