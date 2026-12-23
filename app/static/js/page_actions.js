/*
 * Runs the small actions that templates ask for with data attributes. The
 * content security policy refuses onclick="" and similar attributes, so that
 * injected HTML cannot run code; use these instead.
 *
 *   data-action="name"             run a registered action on click
 *   data-change-action="name"      run it when the field changes
 *   data-action-args="[1, true]"   arguments for either, as JSON
 *   data-confirm-click="Sure?"     ask before a button does its work
 *   data-submit-on-change          submit the form when the field changes
 *   data-dialog-open="id"          open the dialog with that id
 *   data-dialog-close="id"         close it
 *   data-set-fields='{"a": "1"}'   set fields of the same form, on click or change
 *   data-stop-click                keep clicks from reaching what is around it
 *
 * Forms ask for confirmation with data-confirm, handled in layout.js.
 *
 * Page scripts offer their functions with
 *   pageActions.register({ closeModal, showRole });
 * Only registered functions can be named, so injected HTML cannot call others.
 * They receive the arguments, then the element and the event.
 */
(function () {
  'use strict';

  const actions = new Map([['go-back', () => window.history.back()]]);

  window.pageActions = {
    register(functions) {
      Object.entries(functions).forEach(([name, run]) => actions.set(name, run));
    },
  };

  function find(event, attribute) {
    return event.target instanceof Element ? event.target.closest(`[${attribute}]`) : null;
  }

  function parse(text, fallback) {
    try {
      return text ? JSON.parse(text) : fallback;
    } catch (error) {
      console.error('Could not read the settings of a page action', error);
      return fallback;
    }
  }

  function runAction(event, attribute) {
    const element = find(event, attribute);
    const run = element && actions.get(element.getAttribute(attribute));
    if (run) {
      run(...parse(element.getAttribute('data-action-args'), []), element, event);
    }
  }

  function setFields(event) {
    const element = find(event, 'data-set-fields');
    if (!element || !element.form) {
      return;
    }
    const values = parse(element.getAttribute('data-set-fields'), {});
    Object.entries(values).forEach(([name, value]) => {
      const field = element.form.elements.namedItem(name);
      if (field) {
        field.value = value;
      }
    });
  }

  // Before any other handler, so that "Cancel" stops all of them.
  document.addEventListener(
    'click',
    (event) => {
      const element = find(event, 'data-confirm-click');
      if (element && !window.confirm(element.getAttribute('data-confirm-click'))) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    },
    true,
  );

  document.addEventListener('click', (event) => {
    const opener = find(event, 'data-dialog-open');
    if (opener) {
      document.getElementById(opener.getAttribute('data-dialog-open'))?.showModal();
    }
    const closer = find(event, 'data-dialog-close');
    if (closer) {
      document.getElementById(closer.getAttribute('data-dialog-close'))?.close();
    }
    setFields(event);
    runAction(event, 'data-action');
  });

  document.addEventListener('change', (event) => {
    setFields(event);
    runAction(event, 'data-change-action');
    const field = find(event, 'data-submit-on-change');
    if (field && field.form) {
      field.form.submit();
    }
  });

  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-stop-click]').forEach((element) => {
      element.addEventListener('click', (event) => event.stopPropagation());
    });
  });
})();
