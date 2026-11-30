// Software deployment page (/rmm/software).
// Opens the editor and deploy dialog without a page load, summarises which
// platforms an application deploys to and what a deployment will do, filters
// the catalog and the device list. Without JavaScript the links load the page
// with the dialog open instead.
(function () {
  'use strict';

  const PLATFORMS = {
    winget_id: 'Windows devices with winget',
    apt_package: 'Linux devices with apt',
    dnf_package: 'Linux devices with dnf or yum',
    brew_package: 'Macs with Homebrew',
  };
  const NEEDS = { windows: ['winget'], linux: ['apt', 'dnf'], darwin: ['brew'] };
  const ACTIONS = { install: 'installed', upgrade: 'upgraded (or installed)', uninstall: 'removed' };

  function wireModal(modal, onOpen) {
    let lastTrigger = null;
    function open(trigger) {
      lastTrigger = trigger || null;
      modal.hidden = false;
      if (onOpen) onOpen(trigger);
      const first = modal.querySelector('input:not([type="hidden"]):not([disabled])');
      if (first) first.focus();
    }
    function close() {
      modal.hidden = true;
      if (window.location.search) window.history.replaceState(null, '', '/rmm/software');
      if (lastTrigger) lastTrigger.focus();
    }
    modal.querySelectorAll('[data-modal-close]').forEach((control) => {
      control.addEventListener('click', (event) => {
        event.preventDefault();
        close();
      });
    });
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') close();
    });
    if (modal.hasAttribute('data-sw-open-on-load')) open(null);
    return open;
  }

  // Editor
  const editor = document.querySelector('[data-sw-modal]');
  if (editor) {
    const form = editor.querySelector('[data-sw-form]');
    const preview = editor.querySelector('[data-sw-preview]');
    const sync = () => {
      const items = Object.keys(PLATFORMS)
        .map((name) => {
          const field = form.querySelector(`[name="${name}"]`);
          return field && field.value.trim() ? `${PLATFORMS[name]}: ${field.value.trim()}` : '';
        })
        .filter(Boolean);
      preview.replaceChildren();
      (items.length ? items : ['Enter a package for at least one platform.']).forEach((text) => {
        const item = document.createElement('li');
        item.textContent = text;
        preview.appendChild(item);
      });
    };
    form.addEventListener('input', sync);
    const open = wireModal(editor, sync);
    document.querySelectorAll('[data-sw-open]').forEach((trigger) => {
      trigger.addEventListener('click', (event) => {
        if (form.getAttribute('action') !== '/rmm/software') return;
        event.preventDefault();
        open(trigger);
      });
    });
    sync();
  }

  // Deploy dialog
  const deploy = document.querySelector('[data-sw-deploy-modal]');
  if (deploy) {
    const form = deploy.querySelector('[data-sw-deploy-form]');
    const preview = deploy.querySelector('[data-sw-deploy-preview]');
    const title = deploy.querySelector('[data-sw-deploy-name]');
    const submit = deploy.querySelector('[data-sw-deploy-submit]');
    let managers = [];
    let name = title ? title.textContent : '';

    const supported = (platform) => (NEEDS[platform] || []).some((manager) => managers.includes(manager));
    const sync = () => {
      const chosen = Array.from(form.querySelectorAll('[data-sw-device-box]:checked'));
      const action = (form.querySelector('[name="action"]:checked') || {}).value || 'install';
      const skipped = chosen.filter((box) => !supported(box.closest('[data-sw-device]').getAttribute('data-sw-platform'))).length;
      submit.disabled = chosen.length === 0;
      if (!chosen.length) {
        preview.textContent = 'Choose devices to see what happens.';
        return;
      }
      const runs = chosen.length - skipped;
      let text = `${name} will be ${ACTIONS[action]} on ${runs} device${runs === 1 ? '' : 's'}.`;
      if (skipped) text += ` ${skipped} chosen device${skipped === 1 ? ' has' : 's have'} no package for its platform and will be skipped.`;
      preview.textContent = text;
    };
    form.addEventListener('change', sync);
    const open = wireModal(deploy, sync);
    document.querySelectorAll('[data-sw-deploy]').forEach((trigger) => {
      trigger.addEventListener('click', (event) => {
        // Only a numeric package ID ever reaches the form's action URL.
        const packageId = Number.parseInt(trigger.getAttribute('data-sw-deploy') || '', 10);
        if (!Number.isSafeInteger(packageId) || packageId < 1) return;
        event.preventDefault();
        managers = (trigger.getAttribute('data-sw-platforms') || '').split(',').filter(Boolean);
        name = trigger.getAttribute('data-sw-name') || '';
        if (title) title.textContent = `Deploy ${name}`;
        form.action = '/rmm/software/' + String(packageId) + '/deploy';
        form.querySelectorAll('[data-sw-device-box]').forEach((box) => { box.checked = false; });
        open(trigger);
      });
    });
    const deviceSearch = deploy.querySelector('[data-sw-device-search]');
    if (deviceSearch) {
      deviceSearch.addEventListener('input', () => {
        const term = deviceSearch.value.trim().toLowerCase();
        deploy.querySelectorAll('[data-sw-device]').forEach((row) => {
          row.hidden = Boolean(term) && !(row.getAttribute('data-sw-device-text') || '').includes(term);
        });
      });
    }
    deploy.querySelectorAll('[data-sw-select]').forEach((button) => {
      button.addEventListener('click', () => {
        const all = button.getAttribute('data-sw-select') === 'all';
        deploy.querySelectorAll('[data-sw-device]').forEach((row) => {
          const box = row.querySelector('[data-sw-device-box]');
          if (box && !box.disabled && !row.hidden) box.checked = all;
        });
        sync();
      });
    });
    if (deploy.hasAttribute('data-sw-open-on-load')) {
      const openId = Number.parseInt((form.getAttribute('action') || '').split('/')[3] || '', 10);
      const current = Array.from(document.querySelectorAll('[data-sw-deploy]'))
        .find((link) => Number.parseInt(link.getAttribute('data-sw-deploy') || '', 10) === openId);
      if (current) managers = (current.getAttribute('data-sw-platforms') || '').split(',').filter(Boolean);
      sync();
    }
  }

  // Catalog search
  const search = document.querySelector('[data-sw-search]');
  if (search) {
    search.addEventListener('input', () => {
      const term = search.value.trim().toLowerCase();
      let shown = 0;
      document.querySelectorAll('[data-sw-item]').forEach((item) => {
        const match = !term || (item.getAttribute('data-sw-text') || '').includes(term);
        item.hidden = !match;
        if (match) shown += 1;
      });
      const empty = document.querySelector('[data-sw-no-results]');
      if (empty) empty.hidden = shown !== 0;
    });
  }
})();
