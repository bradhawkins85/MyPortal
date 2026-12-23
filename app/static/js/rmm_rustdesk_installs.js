// RustDesk installations (/rmm/remote-control/rustdesk-installs): row selection
// for the bulk "Convert or recheck selected" action, and the By version list
// filtering the device table. Without JavaScript the checkboxes still submit.
(function () {
  'use strict';
  const page = document.querySelector('[data-rdi-page]');
  if (!page) return;
  const blocked = page.hasAttribute('data-rdi-blocked');
  const bulkButton = document.querySelector('[data-rdi-bulk-convert]');
  const selection = page.querySelector('[data-rdi-selection]');
  const search = document.getElementById('rmm-rustdesk-installs-search');

  function boxes() {
    return Array.from(page.querySelectorAll('[data-rdi-select]'));
  }

  function update() {
    const count = boxes().filter((box) => box.checked).length;
    if (bulkButton) bulkButton.disabled = blocked || count === 0;
    if (selection) {
      selection.textContent = count === 0
        ? 'No devices selected.'
        : `${count} device${count === 1 ? '' : 's'} selected.`;
    }
  }

  page.addEventListener('change', (event) => {
    if (event.target instanceof HTMLInputElement && event.target.hasAttribute('data-rdi-select')) update();
  });

  // Picks the rows on screen, so a filter such as "Already on Chocolatey" can be acted on at once.
  const selectShown = page.querySelector('[data-rdi-select-shown]');
  if (selectShown && !blocked) {
    selectShown.hidden = false;
    selectShown.addEventListener('click', () => {
      boxes().forEach((box) => { box.checked = box.closest('tr').offsetParent !== null; });
      update();
    });
  }

  page.querySelectorAll('[data-rdi-version]').forEach((button) => {
    button.addEventListener('click', () => {
      if (!search) return;
      const pressed = button.getAttribute('aria-pressed') === 'true';
      page.querySelectorAll('[data-rdi-version]').forEach((other) => other.setAttribute('aria-pressed', 'false'));
      button.setAttribute('aria-pressed', pressed ? 'false' : 'true');
      search.value = pressed ? '' : button.getAttribute('data-rdi-version') || '';
      search.dispatchEvent(new Event('input', { bubbles: true }));
      if (!pressed) search.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    });
  });

  update();
})();
