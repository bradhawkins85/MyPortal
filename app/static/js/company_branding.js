// Edit company > Branding: preview a chosen logo before it is uploaded.
(function () {
  'use strict';

  const MAX_BYTES = 5 * 1024 * 1024;
  const MAX_PREVIEW_EDGE = 1200;
  const TYPES = ['image/png', 'image/jpeg', 'image/webp'];

  function problemWith(file) {
    if (!TYPES.includes(file.type)) {
      return 'Choose a PNG, JPEG or WebP image.';
    }
    if (file.size > MAX_BYTES) {
      return 'That image is larger than 5 MB. Choose a smaller one.';
    }
    return '';
  }

  function draw(canvas, bitmap) {
    const scale = Math.min(1, MAX_PREVIEW_EDGE / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close();
  }

  document.querySelectorAll('[data-ce-logo]').forEach((card) => {
    const input = card.querySelector('[data-ce-logo-input]');
    const current = card.querySelector('[data-ce-logo-current]');
    const preview = card.querySelector('[data-ce-logo-preview]');
    const error = card.querySelector('[data-ce-logo-error]');

    function update(message, showPreview) {
      error.textContent = message;
      error.hidden = !message;
      input.setCustomValidity(message);
      preview.hidden = !showPreview;
      current.hidden = showPreview;
    }

    input.addEventListener('change', async () => {
      const file = input.files[0];
      const problem = file ? problemWith(file) : '';
      update(problem, false);
      if (!file || problem) {
        return;
      }
      try {
        const bitmap = await createImageBitmap(file);
        if (input.files[0] !== file) {
          bitmap.close();
          return;
        }
        draw(preview, bitmap);
        update('', true);
      } catch (_error) {
        if (input.files[0] === file) {
          update('That image could not be read. Choose another file.', false);
        }
      }
    });
  });
})();
