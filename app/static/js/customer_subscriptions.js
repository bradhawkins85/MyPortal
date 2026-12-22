/* Customer Subscriptions page: filter and sort the list, change licences,
   adjust reminder-only quantities and add existing subscriptions. */
(function () {
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;
  const filterInput = document.getElementById('subscription-filter');
  const table = document.querySelector('[data-subscription-table]');
  const changeDialog = document.getElementById('change-dialog');
  const changeForm = document.getElementById('change-form');
  const dialogTitle = document.getElementById('dialog-title');
  const changeInfo = document.getElementById('change-info');
  const pendingChangesSection = document.getElementById('pending-changes-section');
  const pendingChangesList = document.getElementById('pending-changes-list');
  const previewSection = document.getElementById('preview-section');
  const previewContent = document.getElementById('preview-content');
  const newQuantityInput = document.getElementById('new-quantity');
  const quantityLabel = document.getElementById('quantity-label');
  const changeReasonInput = document.getElementById('change-reason');
  const previewButton = document.getElementById('preview-change-btn');
  const submitButton = document.getElementById('submit-change');
  const existingDialog = document.getElementById('existing-subscription-dialog');
  const existingForm = document.getElementById('existing-subscription-form');
  const existingErrors = document.querySelector('[data-existing-subscription-errors]');
  const existingSubmit = document.querySelector('[data-existing-subscription-submit]');
  const quantityDialog = document.getElementById('quantity-dialog');
  const quantityForm = document.getElementById('quantity-form');
  const adjustedQuantity = document.getElementById('adjusted-quantity');
  const quantitySubscriptionName = document.getElementById('quantity-subscription-name');
  const quantitySubmit = document.querySelector('[data-quantity-submit]');

  let currentSubscriptionId = null;
  let currentChangeType = null;
  let currentPreview = null;
  let adjustedSubscriptionId = null;

  function showExistingErrors(messages) {
    if (!existingErrors) return;
    existingErrors.replaceChildren();
    const list = document.createElement('ul');
    messages.forEach((message) => {
      const item = document.createElement('li');
      item.textContent = message;
      list.appendChild(item);
    });
    existingErrors.appendChild(list);
    existingErrors.hidden = false;
  }

  const { notify, openModal, closeModal } = window.MyPortalUI;

  function reloadWith(message) {
    notify(message, 'success', { afterReload: true });
    window.location.reload();
  }

  function applyFilter() {
    if (!filterInput || !table) return;
    const term = filterInput.value.trim().toLowerCase();
    const rows = table.tBodies[0].rows;
    for (const row of rows) {
      const text = row.textContent.toLowerCase();
      row.style.display = term && !text.includes(term) ? 'none' : '';
    }
  }

  function sortTable(columnKey, ascending) {
    if (!table) return;
    const rows = Array.from(table.tBodies[0].rows);
    const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
    rows.sort((a, b) => {
      const aCell = a.querySelector(`[data-column='${columnKey}']`);
      const bCell = b.querySelector(`[data-column='${columnKey}']`);
      const aText = aCell ? aCell.getAttribute('data-value') || aCell.textContent.trim() : '';
      const bText = bCell ? bCell.getAttribute('data-value') || bCell.textContent.trim() : '';
      return ascending ? collator.compare(aText, bText) : collator.compare(bText, aText);
    });
    const fragment = document.createDocumentFragment();
    rows.forEach((row) => fragment.appendChild(row));
    table.tBodies[0].appendChild(fragment);
  }

  async function loadPendingChanges(subscriptionId) {
    try {
      const response = await fetch(`/api/v1/subscriptions/${subscriptionId}/pending-changes`, {
        headers: {
          'X-CSRF-Token': csrfToken || '',
        },
      });

      if (!response.ok) return [];

      return await response.json();
    } catch (err) {
      console.error('Failed to load pending changes:', err);
      return [];
    }
  }

  async function previewChange() {
    const quantity = parseInt(newQuantityInput.value, 10);

    if (isNaN(quantity) || quantity < 1) {
      notify('Enter a quantity of 1 or more.', 'error');
      return;
    }

    previewButton.disabled = true;

    try {
      const response = await fetch(`/api/v1/subscriptions/${currentSubscriptionId}/preview-change`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': csrfToken || '',
        },
        body: JSON.stringify({
          quantityChange: quantity,
          changeType: currentChangeType
        }),
      });

      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.detail || 'Preview failed');
      }

      currentPreview = await response.json();
      displayPreview(currentPreview);

      submitButton.hidden = false;
      previewButton.hidden = true;
      submitButton.focus();
    } catch (err) {
      console.error(err);
      notify(err.message || 'Unable to preview change.', 'error');
    } finally {
      previewButton.disabled = false;
    }
  }

  // A preview describes one quantity, so changing it means reviewing again.
  function clearPreview() {
    currentPreview = null;
    previewSection.hidden = true;
    submitButton.hidden = true;
    previewButton.hidden = false;
  }

  function displayPreview(preview) {
    previewSection.hidden = false;

    let html = '<ul>';
    html += `<li><strong>Current quantity:</strong> ${preview.currentQuantity}</li>`;
    html += `<li><strong>Quantity already due at the end of the term:</strong> ${preview.currentQuantityAtTermEnd}</li>`;
    html += `<li><strong>Charges already waiting:</strong> $${preview.currentTotalCharges}</li>`;

    if (currentChangeType === 'addition') {
      html += `<li><strong>Licences to add:</strong> ${preview.requestedChange}</li>`;
      html += `<li><strong>Charge for the rest of this term:</strong> $${preview.proratedCharge}</li>`;
      if (preview.proratedExplanation) {
        html += `<li class="text-muted">${preview.proratedExplanation.formula}</li>`;
      }
    } else {
      html += `<li><strong>Licences to remove:</strong> ${preview.requestedChange}</li>`;
      html += `<li>No charge</li>`;
    }

    html += `<li><strong>Net change at the end of the term:</strong> ${preview.newNetChange > 0 ? '+' : ''}${preview.newNetChange}</li>`;
    if (currentChangeType === 'addition' && preview.pendingChangesCount === 0) {
      html += `<li><strong>New quantity:</strong> ${preview.newQuantityAtTermEnd} (effective immediately)</li>`;
    } else {
      html += `<li><strong>Quantity after the term ends:</strong> ${preview.newQuantityAtTermEnd}</li>`;
    }
    if (Number(preview.newTotalCharges) > 0) {
      html += `<li><strong>Total charges waiting:</strong> $${preview.newTotalCharges}</li>`;
    }

    html += `<li class="text-muted">Term ends: ${preview.endDate}</li>`;
    html += '</ul>';

    previewContent.innerHTML = html;
  }

  function displayPendingChanges(changes) {
    if (!changes || changes.length === 0) {
      pendingChangesSection.hidden = true;
      return;
    }

    pendingChangesSection.hidden = false;

    let html = '';
    for (const change of changes) {
      const chargeInfo = change.proratedCharge ? ` ($${change.proratedCharge})` : '';
      html += `<li>${change.changeType === 'addition' ? 'Add' : 'Remove'} ${change.quantityChange} licence(s)${chargeInfo}</li>`;
    }

    pendingChangesList.innerHTML = html;
  }

  async function openAddDialog(subscriptionId, currentQuantity, endDate) {
    currentSubscriptionId = subscriptionId;
    currentChangeType = 'addition';
    currentPreview = null;

    dialogTitle.textContent = 'Add licences';
    changeInfo.textContent = `You have ${currentQuantity} now. New licences start straight away, and you pay for the rest of the term, which ends on ${endDate}.`;
    quantityLabel.textContent = 'Licences to add';
    newQuantityInput.value = '1';
    newQuantityInput.min = '1';
    newQuantityInput.removeAttribute('max');
    changeReasonInput.value = '';

    clearPreview();

    const pendingChanges = await loadPendingChanges(subscriptionId);
    displayPendingChanges(pendingChanges);

    openModal(changeDialog);
  }

  async function openDecreaseDialog(subscriptionId, currentQuantity, endDate) {
    currentSubscriptionId = subscriptionId;
    currentChangeType = 'decrease';
    currentPreview = null;

    dialogTitle.textContent = 'Request fewer licences';
    changeInfo.textContent = `You have ${currentQuantity} now. Licences are removed when the current term ends on ${endDate}. There is no charge.`;
    quantityLabel.textContent = 'Licences to remove';
    newQuantityInput.value = '1';
    newQuantityInput.min = '1';
    newQuantityInput.max = currentQuantity.toString();
    changeReasonInput.value = '';

    clearPreview();

    const pendingChanges = await loadPendingChanges(subscriptionId);
    displayPendingChanges(pendingChanges);

    openModal(changeDialog);
  }

  if (filterInput) {
    filterInput.addEventListener('input', applyFilter);
  }

  if (table) {
    table.querySelectorAll('th[data-sort-key]').forEach((header) => {
      let ascending = true;
      header.addEventListener('click', () => {
        table.querySelectorAll('th[data-sort-key]').forEach((h) => h.removeAttribute('aria-sort'));
        header.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
        sortTable(header.dataset.sortKey, ascending);
        ascending = !ascending;
      });
    });
  }

  document.querySelectorAll('[data-subscription-add]').forEach((button) => {
    button.addEventListener('click', () => {
      const subscriptionId = button.dataset.subscriptionAdd;
      const currentQuantity = button.dataset.currentQuantity;
      const endDate = button.dataset.endDate;
      openAddDialog(subscriptionId, currentQuantity, endDate);
    });
  });

  document.querySelectorAll('[data-subscription-adjust]').forEach((button) => {
    button.addEventListener('click', () => {
      adjustedSubscriptionId = button.dataset.subscriptionAdjust;
      adjustedQuantity.value = button.dataset.currentQuantity;
      quantitySubscriptionName.textContent = button.dataset.subscriptionName;
      openModal(quantityDialog, button);
    });
  });

  if (quantityForm) {
    quantityForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!quantityForm.reportValidity() || !adjustedSubscriptionId) return;
      quantitySubmit.disabled = true;
      try {
        const response = await fetch(`/subscriptions/${adjustedSubscriptionId}/quantity`, {
          method: 'PATCH',
          credentials: 'include',
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || ''},
          body: JSON.stringify({quantity: Number(adjustedQuantity.value)}),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.detail || 'Unable to update quantity.');
        closeModal(quantityDialog);
        reloadWith('Quantity saved.');
      } catch (error) {
        notify(error.message || 'Unable to update quantity.', 'error');
      } finally {
        quantitySubmit.disabled = false;
      }
    });
  }

  document.querySelectorAll('[data-open-existing-subscription]').forEach((button) => {
    button.addEventListener('click', () => {
      button.closest('details')?.removeAttribute('open');
      existingErrors?.setAttribute('hidden', '');
      openModal(existingDialog, button);
    });
  });

  if (existingForm) {
    existingForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!existingForm.reportValidity()) return;
      if (!Number(new FormData(existingForm).get('customerId'))) {
        showExistingErrors(['Select an active company before adding a subscription.']);
        return;
      }
      existingErrors.hidden = true;
      existingSubmit.disabled = true;
      const form = new FormData(existingForm);
      const payload = {
        customerId: Number(form.get('customerId')),
        productId: Number(form.get('productId')),
        startDate: form.get('startDate'),
        quantity: Number(form.get('quantity')),
        autoRenew: form.get('autoRenew') === 'on',
      };
      try {
        const response = await fetch('/api/v1/subscriptions', {
          method: 'POST',
          credentials: 'include',
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken || ''},
          body: JSON.stringify(payload),
        });
        if (!response.ok) {
          const body = await response.json().catch(() => ({}));
          const detail = body.detail;
          if (Array.isArray(detail)) throw new Error(detail.map((item) => item.msg).join('; '));
          throw new Error(detail || 'The subscription could not be created.');
        }
        const subscription = await response.json();
        closeModal(existingDialog);
        reloadWith('Subscription added.');
      } catch (error) {
        showExistingErrors([error.message || 'The subscription could not be created.']);
      } finally {
        existingSubmit.disabled = false;
      }
    });
  }

  document.querySelectorAll('[data-subscription-decrease]').forEach((button) => {
    button.addEventListener('click', () => {
      const subscriptionId = button.dataset.subscriptionDecrease;
      const currentQuantity = button.dataset.currentQuantity;
      const endDate = button.dataset.endDate;
      openDecreaseDialog(subscriptionId, currentQuantity, endDate);
    });
  });

  document.querySelectorAll('[data-subscription-delete]').forEach((button) => {
    button.addEventListener('click', async () => {
      const subscriptionId = button.dataset.subscriptionDelete;
      if (!window.confirm(`Delete ${button.dataset.subscriptionName}? This cannot be undone.`)) {
        return;
      }
      button.disabled = true;
      try {
        const response = await fetch(`/api/v1/subscriptions/${subscriptionId}`, {
          method: 'DELETE',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': csrfToken || '',
          },
          credentials: 'include',
        });
        if (response.ok) {
          reloadWith('Subscription deleted.');
        } else {
          const data = await response.json();
          throw new Error(data.detail || 'Failed to delete subscription');
        }
      } catch (err) {
        notify(err.message || 'Unable to delete subscription.', 'error');
        button.disabled = false;
      }
    });
  });

  newQuantityInput.addEventListener('input', clearPreview);

  if (previewButton) {
    previewButton.addEventListener('click', previewChange);
  }

  if (changeForm) {
    changeForm.addEventListener('submit', async (e) => {
      e.preventDefault();

      if (!currentSubscriptionId || !currentPreview) {
        notify('Review the change first.', 'error');
        return;
      }

      const quantity = parseInt(newQuantityInput.value, 10);
      const notes = changeReasonInput.value.trim();

      if (isNaN(quantity) || quantity < 1) {
        notify('Enter a quantity of 1 or more.', 'error');
        return;
      }

      submitButton.disabled = true;

      try {
        let endpoint, method, body;

        if (currentChangeType === 'addition') {
          endpoint = `/api/v1/subscriptions/${currentSubscriptionId}/add-licenses`;
          method = 'POST';
          body = JSON.stringify({
            quantity: quantity,
            notes: notes || null
          });
        } else {
          endpoint = `/api/v1/subscriptions/${currentSubscriptionId}/request-decrease`;
          method = 'POST';
          body = JSON.stringify({
            quantity: quantity,
            notes: notes || null
          });
        }

        const response = await fetch(endpoint, {
          method: method,
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': csrfToken || '',
          },
          body: body,
        });

        if (!response.ok) {
          const error = await response.json();
          throw new Error(error.detail || 'Request failed');
        }

        const result = await response.json();
        reloadWith(result.message || 'Change applied successfully.');

      } catch (err) {
        console.error(err);
        notify(err.message || 'Unable to apply change.', 'error');
      } finally {
        submitButton.disabled = false;
      }
    });
  }
})();
