(function () {
  'use strict';

  function init() {
    const form = document.querySelector('#ticket-reply-form');
    if (!(form instanceof HTMLFormElement)) return;
    const wrapper = form.querySelector('[data-reply-sms]');
    const toggle = form.querySelector('[data-reply-sms-toggle]');
    const skipped = form.querySelector('[data-reply-sms-skipped]');
    const channel = document.querySelector('[data-reply-channel]');
    const internal = form.querySelector('input[name="isInternal"]');
    const files = form.querySelector('#ticket-reply-attachments');
    if (!(toggle instanceof HTMLInputElement)) return;

    let checkedBeforeInternal = toggle.checked;

    const updateSkipped = () => {
      if (!(skipped instanceof HTMLElement)) return;
      const names = [];
      if (toggle.checked && !toggle.disabled && files instanceof HTMLInputElement && files.files) {
        Array.from(files.files).forEach((file) => {
          if (!String(file.type || '').toLowerCase().startsWith('image/')) names.push(file.name);
        });
      }
      skipped.textContent = names.length
        ? `Won't go by SMS (stays on the ticket): ${names.join(', ')}`
        : '';
      skipped.hidden = names.length === 0;
    };

    const updateChannel = () => {
      if (!(channel instanceof HTMLElement)) return;
      channel.textContent = toggle.checked && !toggle.disabled ? 'Email and SMS' : 'Email';
    };

    const applyInternal = () => {
      const isInternal = internal instanceof HTMLInputElement && internal.checked;
      if (isInternal && !toggle.disabled) {
        checkedBeforeInternal = toggle.checked;
        toggle.checked = false;
        toggle.disabled = true;
      } else if (!isInternal && toggle.disabled) {
        toggle.disabled = false;
        toggle.checked = checkedBeforeInternal;
      }
      if (wrapper instanceof HTMLElement) wrapper.hidden = isInternal;
      updateChannel();
      updateSkipped();
    };

    toggle.addEventListener('change', () => {
      checkedBeforeInternal = toggle.checked;
      updateChannel();
      updateSkipped();
    });
    if (files instanceof HTMLInputElement) files.addEventListener('change', updateSkipped);
    if (internal instanceof HTMLInputElement) internal.addEventListener('change', applyInternal);
    applyInternal();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
