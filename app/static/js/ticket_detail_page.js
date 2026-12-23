const pageData = JSON.parse(document.getElementById('ticket-detail-page-data').textContent);

document.addEventListener('DOMContentLoaded', () => {
  const descriptionField = document.getElementById('ticket-description-editor');
  const descriptionForm = document.querySelector('[data-ticket-description-form]');

  if (!descriptionField || typeof SUNEDITOR === 'undefined') {
    return;
  }

  const descriptionEditor = SUNEDITOR.create(descriptionField, {
    width: '100%',
    height: '240',
    buttonList: [
      ['undo', 'redo'],
      ['bold', 'underline', 'italic', 'strike'],
      ['fontColor', 'hiliteColor'],
      ['outdent', 'indent'],
      ['align', 'horizontalRule', 'list', 'lineHeight'],
      ['link'],
      ['removeFormat'],
      ['codeView'],
    ],
  });

  const syncDescriptionField = () => {
    descriptionField.value = descriptionEditor.getContents();
  };

  if (descriptionForm) {
    descriptionForm.addEventListener('submit', () => {
      syncDescriptionField();
    });
  }

  document.addEventListener('ticket:description-updated', (event) => {
    const html = event && event.detail && typeof event.detail.html === 'string' ? event.detail.html : '';
    descriptionEditor.setContents(html);
    syncDescriptionField();
  });
});

document.addEventListener('DOMContentLoaded', () => {
  const billNowButton = document.querySelector('[data-ticket-bill-now]');
  if (!billNowButton) {
    return;
  }
  billNowButton.addEventListener('click', async () => {
    const ticketId = billNowButton.getAttribute('data-ticket-bill-now');
    if (!ticketId) {
      return;
    }
    if (!window.confirm('Create a ticket-only invoice for this ticket? The invoice draft needs approval before it is pushed to Xero.')) {
      return;
    }
    billNowButton.disabled = true;
    try {
      const response = await fetch('/api/invoices/bill-now', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ticketId: Number(ticketId), approvalRequired: true })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload.detail?.reason || payload.detail || 'Unable to create manual invoice draft.');
      }
      window.location.href = payload.redirectUrl || `/invoices/${payload.invoice_id}`;
    } catch (error) {
      window.MyPortalUI.notify(error.message || 'Unable to create manual invoice draft.');
      billNowButton.disabled = false;
    }
  });
});

async function removeTag(tagSlug) {
  if (!confirm(`Remove tag "${tagSlug.replace('-', ' ')}" from this ticket?`)) {
    return;
  }

  try {
    const response = await fetch(`/api/tag-exclusions/tickets/${pageData.ticketId}/remove-tag`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ tag_slug: tagSlug }),
    });

    if (!response.ok) {
      const error = await response.json();
      throw new Error(error.detail || 'Failed to remove tag');
    }

    // Remove the tag from the UI
    const tagElement = document.querySelector(`[data-tag-slug="${tagSlug}"]`);
    if (tagElement) {
      tagElement.remove();
    }

    // Check if there are any tags left
    const container = document.getElementById('ai-tags-container');
    if (container && container.children.length === 0) {
      container.innerHTML = '<span class="card__empty">No AI tags remaining.</span>';
    }
  } catch (error) {
    console.error('Error removing tag:', error);
    window.MyPortalUI.notify(error.message || 'Failed to remove tag. Please try again.');
  }
}

async function excludeAndRemoveTag(tagSlug) {
  const displayName = tagSlug.replace(/-/g, ' ');
  if (!confirm(`Remove tag "${displayName}" from this ticket and exclude it from future AI tag generation?`)) {
    return;
  }

  try {
    const removeResponse = await fetch(`/api/tag-exclusions/tickets/${pageData.ticketId}/remove-tag`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tag_slug: tagSlug }),
    });

    if (!removeResponse.ok) {
      const error = await removeResponse.json();
      throw new Error(error.detail || 'Failed to remove tag from ticket');
    }

    const excludeResponse = await fetch('/api/tag-exclusions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tag_slug: tagSlug }),
    });

    if (!excludeResponse.ok && excludeResponse.status !== 409) {
      const error = await excludeResponse.json();
      throw new Error(error.detail || 'Failed to add tag exclusion');
    }

    const tagElement = document.querySelector(`[data-tag-slug="${tagSlug}"]`);
    if (tagElement) {
      tagElement.remove();
    }

    const container = document.getElementById('ai-tags-container');
    if (container && container.children.length === 0) {
      container.innerHTML = '<span class="card__empty">No AI tags remaining.</span>';
    }
  } catch (error) {
    console.error('Error excluding tag:', error);
    window.MyPortalUI.notify(error.message || 'Failed to exclude tag. Please try again.');
  }
}

pageActions.register({ excludeAndRemoveTag, removeTag });
