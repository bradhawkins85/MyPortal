// Allow row-level action dropdowns to overflow the table wrapper.
document.addEventListener('DOMContentLoaded', function () {
  document.querySelectorAll('#modules-table [data-header-menu]').forEach(function (menu) {
    var wrapper = menu.closest('.table-wrapper');
    if (!wrapper) return;
    menu.addEventListener('toggle', function () {
      wrapper.style.overflow = menu.open ? 'visible' : '';
    });
  });
});

(function () {
  var btn = document.getElementById('show-disabled-modules');
  if (!btn) return;
  var showingDisabled = false;
  btn.addEventListener('click', function () {
    showingDisabled = !showingDisabled;
    var rows = document.querySelectorAll('#modules-table tbody tr[data-enabled="false"]');
    rows.forEach(function (row) {
      row.hidden = !showingDisabled;
    });
    btn.textContent = showingDisabled ? 'Hide disabled modules' : 'Show disabled modules';
    btn.setAttribute('aria-pressed', showingDisabled ? 'true' : 'false');
  });
})();


(function () {
  var modal = document.getElementById('webhook-url-modal');
  if (!modal) return;

  var urlInput = document.getElementById('webhook-url-value');
  var modalTitle = document.getElementById('webhook-url-modal-title');
  var modalDescription = document.getElementById('webhook-url-modal-description');
  var modalLabel = document.getElementById('webhook-url-modal-label');
  var copyButton = document.getElementById('webhook-url-copy');
  var status = document.getElementById('webhook-url-copy-status');
  var previousActive = null;

  function setStatus(message) {
    if (!status) return;
    status.textContent = message || '';
  }

  function closeModal() {
    modal.hidden = true;
    modal.setAttribute('aria-hidden', 'true');
    setStatus('');
    if (previousActive && typeof previousActive.focus === 'function') {
      previousActive.focus();
    }
  }

  function openModal(trigger) {
    var webhookUrl = trigger.getAttribute('data-webhook-url');
    if (!webhookUrl || !urlInput) return;
    var title = trigger.getAttribute('data-webhook-url-title') || 'Webhook URL';
    var description = trigger.getAttribute('data-webhook-url-description') || 'Copy this URL and use it in your external app.';
    var label = trigger.getAttribute('data-webhook-url-label') || title;
    if (modalTitle) modalTitle.textContent = title;
    if (modalDescription) modalDescription.textContent = description;
    if (modalLabel) modalLabel.textContent = label;
    urlInput.value = webhookUrl;
    modal.hidden = false;
    modal.setAttribute('aria-hidden', 'false');
    previousActive = trigger;
    setStatus('');
    urlInput.focus();
    urlInput.select();
  }

  document.querySelectorAll('[data-webhook-url-open]').forEach(function (trigger) {
    trigger.addEventListener('click', function () {
      openModal(trigger);
    });
  });

  modal.addEventListener('click', function (event) {
    if (event.target === modal || event.target.hasAttribute('data-modal-close')) {
      closeModal();
    }
  });

  modal.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      closeModal();
    }
  });

  if (copyButton) {
    copyButton.addEventListener('click', async function () {
      if (!urlInput || !urlInput.value) return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(urlInput.value);
        } else {
          urlInput.focus();
          urlInput.select();
          if (!document.execCommand('copy')) {
            throw new Error('copy failed');
          }
        }
        setStatus('Webhook URL copied.');
      } catch (error) {
        setStatus('Copy failed. Please copy the URL manually.');
        urlInput.focus();
        urlInput.select();
      }
    });
  }
})();
