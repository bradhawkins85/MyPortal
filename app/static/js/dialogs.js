/*
 * Shared dialogs and messages.
 *
 * Markup-only modals: a control with data-modal-open="modal-id" opens that
 * modal. Optional attributes on the control:
 *   data-modal-values='{"name": "…"}'  fills the modal's named fields and any
 *                                      [data-modal-text="name"] element
 *                                      An array ticks the matching checkboxes.
 *                                      [data-modal-show="name"] elements show,
 *                                      and [data-modal-readonly="name"] fields
 *                                      lock, when that value is true
 *   data-modal-action="/route"         sets the modal form's action
 *
 * A modal with data-modal-autoopen is opened when the page loads, for pages
 * whose server renders the record being edited. data-modal-close-url is where
 * closing it leads, so the address stops naming that record.
 *
 * Script API (window.MyPortalUI):
 *   notify(message, variant, options)  toast instead of alert(); pass
 *                                      { afterReload: true } when the page is
 *                                      about to reload or navigate
 *   ask(options)                       Promise of text, or null if cancelled,
 *                                      instead of prompt()
 *   openModal(modal, trigger) / closeModal(modal)
 */
(function () {
  'use strict';

  const PENDING_KEY = 'myportal.pending-message';
  const FOCUSABLE =
    'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
  const triggers = new WeakMap();

  function visible(element) {
    return element.getClientRects().length > 0;
  }

  function openModal(modal, trigger) {
    if (!modal) {
      return;
    }
    // A menu item closes its menu, and focus returns to the menu's button.
    const opener = trigger || document.activeElement;
    const menu = opener ? opener.closest('details[data-floating-menu], details[data-header-menu]') : null;
    if (menu) {
      menu.open = false;
    }
    triggers.set(modal, menu ? menu.querySelector('summary') : opener);
    modal.dataset.uiModal = 'true';
    modal.hidden = false;
    modal.style.removeProperty('display');
    modal.classList.add('is-visible');
    modal.removeAttribute('aria-hidden');
    const field =
      modal.querySelector('[data-autofocus]') ||
      Array.from(
        modal.querySelectorAll(
          'input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled])',
        ),
      ).find(visible) ||
      Array.from(modal.querySelectorAll(FOCUSABLE)).find(visible);
    if (field) {
      field.focus();
    }
    modal.dispatchEvent(new CustomEvent('ui:modal-open', { bubbles: true, detail: { trigger } }));
  }

  function closeModal(modal) {
    if (!modal || modal.hidden) {
      return;
    }
    modal.classList.remove('is-visible');
    modal.hidden = true;
    modal.dispatchEvent(new CustomEvent('ui:modal-close', { bubbles: true }));
    if (modal.dataset.modalCloseUrl) {
      window.location.assign(modal.dataset.modalCloseUrl);
      return;
    }
    const trigger = triggers.get(modal);
    if (trigger && trigger.isConnected && typeof trigger.focus === 'function') {
      trigger.focus();
    }
  }

  function fillModal(modal, values) {
    const form = modal.querySelector('form');
    Object.entries(values).forEach(([name, value]) => {
      modal.querySelectorAll(`[data-modal-text="${CSS.escape(name)}"]`).forEach((element) => {
        element.textContent = value ?? '';
      });
      modal.querySelectorAll(`[data-modal-show="${CSS.escape(name)}"]`).forEach((element) => {
        element.hidden = !value;
      });
      modal.querySelectorAll(`[data-modal-readonly="${CSS.escape(name)}"]`).forEach((element) => {
        element.readOnly = Boolean(value);
      });
      const field = form ? form.elements.namedItem(name) : null;
      if (!field) {
        return;
      }
      if (Array.isArray(value)) {
        const chosen = new Set(value.map(String));
        (field instanceof RadioNodeList ? Array.from(field) : [field]).forEach((option) => {
          option.checked = chosen.has(option.value);
        });
      } else if (field instanceof RadioNodeList) {
        field.value = String(value ?? '');
      } else if (field.type === 'checkbox') {
        field.checked = Boolean(value);
      } else {
        field.value = value ?? '';
      }
    });
  }

  function openFromTrigger(trigger) {
    const modal = document.getElementById(trigger.dataset.modalOpen);
    if (!modal) {
      return;
    }
    const form = modal.querySelector('form');
    if (form) {
      form.reset();
      if (trigger.dataset.modalAction) {
        form.action = trigger.dataset.modalAction;
      }
    }
    if (trigger.dataset.modalValues) {
      try {
        fillModal(modal, JSON.parse(trigger.dataset.modalValues));
      } catch (error) {
        console.error('Invalid data-modal-values', error);
      }
    }
    openModal(modal, trigger);
  }

  document.addEventListener('click', (event) => {
    if (!(event.target instanceof Element)) {
      return;
    }
    const opener = event.target.closest('[data-modal-open]');
    // Some older pages use the attribute as a bare hook for their own script.
    if (opener && opener.dataset.modalOpen) {
      event.preventDefault();
      openFromTrigger(opener);
      return;
    }
    const closer = event.target.closest('[data-modal-close], [data-auto-modal-close]');
    const modal = closer ? closer.closest('.modal[data-ui-modal]') : null;
    if (modal) {
      event.preventDefault();
      closeModal(modal);
    }
  });

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Tab') {
      return;
    }
    const open = Array.from(document.querySelectorAll('.modal[data-ui-modal]:not([hidden])'));
    const modal = open[open.length - 1];
    if (!modal) {
      return;
    }
    const items = Array.from(modal.querySelectorAll(FOCUSABLE)).filter(visible);
    if (!items.length) {
      return;
    }
    const first = items[0];
    const last = items[items.length - 1];
    if (!modal.contains(document.activeElement)) {
      event.preventDefault();
      first.focus();
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  function showToast(message, variant) {
    if (window.__portalToast) {
      window.__portalToast.show(message, { variant, persist: false });
      return;
    }
    // main.js creates the toast region; wait for it on a page still loading.
    window.addEventListener(
      'load',
      () => window.__portalToast?.show(message, { variant, persist: false }),
      { once: true },
    );
  }

  function notify(message, variant, options) {
    const text = String(message ?? '').trim();
    if (!text) {
      return;
    }
    const kind = variant || 'error';
    if (options && options.afterReload) {
      try {
        window.sessionStorage.setItem(PENDING_KEY, JSON.stringify({ text, kind }));
        return;
      } catch (error) {
        // Storage is unavailable: show it now, even if only briefly.
      }
    }
    showToast(text, kind);
  }

  function showPendingMessage() {
    try {
      const raw = window.sessionStorage.getItem(PENDING_KEY);
      if (!raw) {
        return;
      }
      window.sessionStorage.removeItem(PENDING_KEY);
      const pending = JSON.parse(raw);
      showToast(pending.text, pending.kind);
    } catch (error) {
      // Nothing to show without storage.
    }
  }

  let askCount = 0;

  function ask(options) {
    const settings = options || {};
    askCount += 1;
    const id = `ui-ask-${askCount}`;
    const modal = document.createElement('div');
    modal.className = 'modal';
    modal.id = id;
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-labelledby', `${id}-title`);
    modal.hidden = true;
    modal.innerHTML = `
      <form class="modal__panel ui-ask" novalidate>
        <header class="modal__header">
          <h2 class="modal__title" id="${id}-title"></h2>
          <button type="button" class="modal__close" data-modal-close aria-label="Close"></button>
        </header>
        <div class="modal__body">
          <div class="form-field">
            <label class="form-label" for="${id}-value"></label>
            <p class="form-help" id="${id}-help" hidden></p>
            <p class="form-help form-help--error" id="${id}-error" role="alert" hidden></p>
          </div>
        </div>
        <footer class="modal__footer">
          <button type="button" class="button button--ghost" data-modal-close>Cancel</button>
          <button type="submit" class="button button--primary"></button>
        </footer>
      </form>`;
    const form = modal.querySelector('form');
    const label = modal.querySelector('label');
    const help = modal.querySelector(`#${id}-help`);
    const error = modal.querySelector(`#${id}-error`);
    const submit = modal.querySelector('[type="submit"]');
    const input = document.createElement(settings.options ? 'select' : settings.multiline ? 'textarea' : 'input');
    input.id = `${id}-value`;
    input.className = 'form-input';
    if (settings.options) {
      settings.options.forEach((option) => input.add(new Option(option.label, option.value)));
    } else if (settings.multiline) {
      input.rows = 4;
    } else {
      input.type = settings.type || 'text';
    }
    ['min', 'max', 'maxLength', 'placeholder', 'inputMode', 'readOnly'].forEach((name) => {
      if (settings[name] !== undefined) {
        input[name] = settings[name];
      }
    });
    if (!settings.options || settings.value !== undefined) {
      input.value = settings.value ?? '';
    }
    input.setAttribute('aria-describedby', `${id}-help ${id}-error`);
    label.after(input);
    modal.querySelector('.modal__title').textContent = settings.title || 'Enter a value';
    label.textContent = settings.label || settings.title || 'Value';
    if (settings.help) {
      help.textContent = settings.help;
      help.hidden = false;
    }
    submit.textContent = settings.confirmLabel || 'Save';
    submit.classList.toggle('button--danger', Boolean(settings.danger));
    document.body.append(modal);

    return new Promise((resolve) => {
      let result = null;
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        const value = input.value.trim();
        let problem = '';
        if (settings.required !== false && !value) {
          problem = settings.requiredMessage || 'Enter a value to continue.';
        } else if (value && !input.checkValidity()) {
          problem = input.validationMessage;
        } else if (typeof settings.validate === 'function') {
          problem = settings.validate(value) || '';
        }
        if (problem) {
          error.textContent = problem;
          error.hidden = false;
          input.setAttribute('aria-invalid', 'true');
          input.focus();
          return;
        }
        result = value;
        closeModal(modal);
      });
      modal.addEventListener('ui:modal-close', () => {
        modal.remove();
        resolve(result);
      });
      openModal(modal);
      if (!settings.options && (!settings.multiline || input.readOnly)) {
        input.select();
      }
    });
  }

  window.MyPortalUI = { notify, ask, openModal, closeModal };

  function start() {
    showPendingMessage();
    const modal = document.querySelector('.modal[data-modal-autoopen]');
    if (modal) {
      openModal(modal);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
