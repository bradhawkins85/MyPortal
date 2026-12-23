// Initialize modal for ticket creation
(function() {
  function bindModal({ modalId, triggerSelector }) {
    const modal = document.getElementById(modalId);
    const triggerButtons = triggerSelector
      ? Array.from(document.querySelectorAll(triggerSelector))
      : [];

    if (!modal || triggerButtons.length === 0) {
      return;
    }

    const focusableSelector =
      'a[href], button:not([disabled]), textarea, input:not([type="hidden"]):not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
    let activeTrigger = null;

    function getFocusableElements() {
      return Array.from(modal.querySelectorAll(focusableSelector)).filter((element) => {
        if (element.hasAttribute('disabled')) {
          return false;
        }
        if (element.getAttribute('aria-hidden') === 'true') {
          return false;
        }
        return element.offsetParent !== null;
      });
    }

    function focusFirstElement() {
      const [firstFocusable] = getFocusableElements();
      if (firstFocusable && typeof firstFocusable.focus === 'function') {
        firstFocusable.focus();
      }
    }

    function handleKeydown(event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeModal();
        return;
      }
      if (event.key !== 'Tab') {
        return;
      }

      const focusable = getFocusableElements();
      if (!focusable.length) {
        event.preventDefault();
        return;
      }

      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const currentActive = document.activeElement;

      if (event.shiftKey) {
        if (currentActive === first) {
          event.preventDefault();
          last.focus();
        }
      } else if (currentActive === last) {
        event.preventDefault();
        first.focus();
      }
    }

    function openModal(trigger) {
      activeTrigger = trigger instanceof HTMLElement ? trigger : null;
      modal.hidden = false;
      modal.classList.add('is-visible');
      modal.setAttribute('aria-hidden', 'false');
      if (activeTrigger) {
        activeTrigger.setAttribute('aria-expanded', 'true');
      }
      document.addEventListener('keydown', handleKeydown);
      window.requestAnimationFrame(() => {
        focusFirstElement();
      });
    }

    function closeModal() {
      modal.hidden = true;
      modal.classList.remove('is-visible');
      modal.setAttribute('aria-hidden', 'true');
      if (activeTrigger) {
        activeTrigger.setAttribute('aria-expanded', 'false');
        activeTrigger.focus();
      }
      document.removeEventListener('keydown', handleKeydown);
      activeTrigger = null;
    }

    triggerButtons.forEach((button) => {
      button.addEventListener('click', () => {
        openModal(button);
      });
    });

    const closeButtons = modal.querySelectorAll('[data-modal-close]');
    closeButtons.forEach((button) => {
      button.addEventListener('click', () => {
        closeModal();
      });
    });

    modal.addEventListener('click', (event) => {
      if (event.target === modal) {
        closeModal();
      }
    });

    if (window.location.hash === '#new') {
      try {
        window.history.replaceState(null, '', window.location.pathname + window.location.search);
      } catch (error) {
        // Ignore history errors; the modal still opens.
      }
      openModal(triggerButtons[0]);
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    bindModal({ 
      modalId: 'create-ticket-modal', 
      triggerSelector: '[data-create-ticket-modal-open]' 
    });

    const statusFilter = document.querySelector('[data-ticket-status-filter]');
    const statusFilterForm = document.querySelector('[data-ticket-status-filter-form]');
    if (statusFilter instanceof HTMLSelectElement && statusFilterForm instanceof HTMLFormElement) {
      statusFilter.addEventListener('change', () => {
        const targetUrl = new URL(statusFilterForm.action || window.location.href, window.location.href);
        if (statusFilter.value) {
          targetUrl.searchParams.set(statusFilter.name, statusFilter.value);
        } else {
          targetUrl.searchParams.delete(statusFilter.name);
        }
        window.location.assign(targetUrl.toString());
      });
    }
  });
})();
