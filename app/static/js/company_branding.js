// Edit company > Branding: preview a chosen logo before it is uploaded.
(function () {
  'use strict';

  const MAX_BYTES = 5 * 1024 * 1024;
  const TYPES = ['image/png', 'image/jpeg', 'image/webp'];

  document.querySelectorAll('[data-ce-logo]').forEach((card) => {
    const input = card.querySelector('[data-ce-logo-input]');
    const image = card.querySelector('[data-ce-logo-image]');
    const placeholder = card.querySelector('[data-ce-logo-placeholder]');
    const error = card.querySelector('[data-ce-logo-error]');
    const saved = image.getAttribute('src');
    let preview = null;

    function show(src) {
      image.hidden = !src;
      if (src) {
        image.src = src;
      } else {
        image.removeAttribute('src');
      }
      if (placeholder) {
        placeholder.hidden = Boolean(src);
      }
    }

    input.addEventListener('change', () => {
      if (preview) {
        URL.revokeObjectURL(preview);
        preview = null;
      }
      const file = input.files[0];
      let message = '';
      if (file && !TYPES.includes(file.type)) {
        message = 'Choose a PNG, JPEG or WebP image.';
      } else if (file && file.size > MAX_BYTES) {
        message = 'That image is larger than 5 MB. Choose a smaller one.';
      }
      error.textContent = message;
      error.hidden = !message;
      input.setCustomValidity(message);
      if (file && !message) {
        preview = URL.createObjectURL(file);
      }
      show(preview || saved);
    });
  });
})();
