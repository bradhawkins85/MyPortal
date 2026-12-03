/*
 * Fail2ban page (/admin/fail2ban): the Recent connections row actions.
 *
 * - "View log lines" fetches /admin/fail2ban/address?ip=… and lists the
 *   address's entries from the last 24 hours in #f2b-lines-modal.
 * - "Block command" fills #f2b-block-modal with a fail2ban-client command the
 *   admin copies and runs on the server. The page itself never blocks anyone.
 *
 * Addresses come from server-rendered data-ip attributes that the server has
 * already validated as IP addresses; everything is written with textContent.
 */
(function () {
  'use strict';

  const JAIL_STORAGE_KEY = 'myportal:fail2ban:block-jail';

  function readJails() {
    const node = document.getElementById('f2b-block-jails');
    if (!node) return [];
    try {
      const value = JSON.parse(node.textContent || '[]');
      return Array.isArray(value) ? value : [];
    } catch (error) {
      return [];
    }
  }

  function rememberedJail() {
    try {
      return window.localStorage.getItem(JAIL_STORAGE_KEY);
    } catch (error) {
      return null;
    }
  }

  function rememberJail(name) {
    try {
      window.localStorage.setItem(JAIL_STORAGE_KEY, name);
    } catch (error) {
      /* storage unavailable: the default jail is used next time */
    }
  }

  function openModal(modal, trigger) {
    if (!modal) return;
    modal.hidden = false;
    modal._f2bTrigger = trigger || null;
    const focusTarget = modal.querySelector('.modal__close');
    if (focusTarget) focusTarget.focus();
  }

  function closeMenu(element) {
    const menu = element && element.closest('details[open]');
    if (menu) menu.removeAttribute('open');
  }

  function formatTime(value) {
    if (window.MyPortalTime && typeof window.MyPortalTime.format === 'function') {
      return window.MyPortalTime.format(value, 'datetime') || value;
    }
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  function statusVariant(entry) {
    const status = Number.parseInt(entry.status || '', 10);
    if (entry.kind === 'login_fail' || entry.kind === 'trap' || entry.kind === 'probe') return 'danger';
    if (entry.kind === 'login_success') return 'success';
    if (Number.isNaN(status)) return 'neutral';
    if (status >= 500) return 'danger';
    if (status >= 400) return 'warning';
    return 'neutral';
  }

  /* ---------------------------------------------------------------- block */

  const blockModal = document.getElementById('f2b-block-modal');
  const jails = readJails();
  let blockState = { ip: '', jail: '' };

  function renderBlock() {
    if (!blockModal) return;
    const command = blockModal.querySelector('[data-f2b-block-command]');
    const undo = blockModal.querySelector('[data-f2b-unblock-command]');
    if (command) command.textContent = `sudo fail2ban-client set ${blockState.jail} banip ${blockState.ip}`;
    if (undo) undo.textContent = `sudo fail2ban-client set ${blockState.jail} unbanip ${blockState.ip}`;
  }

  function buildJailChoices() {
    const container = blockModal && blockModal.querySelector('[data-f2b-block-jails]');
    if (!container) return;
    container.textContent = '';
    const remembered = rememberedJail();
    const fallback = (jails.find((jail) => jail.name === 'myportal-honeypot') || jails[0] || {}).name || 'myportal-honeypot';
    blockState.jail = jails.some((jail) => jail.name === remembered) ? remembered : fallback;
    jails.forEach((jail) => {
      const option = document.createElement('label');
      option.className = 'f2b-jail-choice__option';
      const input = document.createElement('input');
      input.type = 'radio';
      input.name = 'f2b-block-jail';
      input.value = jail.name;
      input.checked = jail.name === blockState.jail;
      input.addEventListener('change', () => {
        blockState.jail = jail.name;
        rememberJail(jail.name);
        renderBlock();
      });
      const text = document.createElement('span');
      text.className = 'f2b-jail-choice__text';
      const title = document.createElement('span');
      title.className = 'f2b-jail-choice__title';
      title.textContent = jail.label;
      const name = document.createElement('code');
      name.className = 'f2b-jail-choice__name';
      name.textContent = jail.name;
      const help = document.createElement('span');
      help.className = 'f2b-jail-choice__help muted';
      help.textContent = jail.rules || (jail.running ? '' : 'Not reported running by the last ban snapshot.');
      text.append(title, name);
      if (help.textContent) text.append(help);
      option.append(input, text);
      container.append(option);
    });
  }

  function blockWarning(data) {
    if (data.known === 'current') {
      return 'Your tray agents report this address as their public IP right now. Blocking it cuts off those devices and anyone else on that network.';
    }
    if (data.known === 'historical') {
      return 'Your tray agents used this address before. Check it no longer belongs to a customer before blocking it.';
    }
    if (data.private === 'true') {
      return 'This is a private or reserved address, usually your own network or a proxy. Blocking it may cut off your own staff or every visitor.';
    }
    if (data.blocked === 'true') {
      return 'Fail2ban is already blocking this address.';
    }
    return '';
  }

  function openBlock(trigger, data) {
    if (!blockModal || !data.ip) return;
    blockState = { ip: data.ip, jail: blockState.jail };
    buildJailChoices();
    const title = blockModal.querySelector('[data-f2b-block-title]');
    if (title) title.textContent = `Block ${data.ip}`;
    const warning = blockModal.querySelector('[data-f2b-block-warning]');
    if (warning) {
      warning.textContent = blockWarning(data);
      warning.hidden = !warning.textContent;
    }
    const copyStatus = blockModal.querySelector('[data-f2b-copy-status]');
    if (copyStatus) copyStatus.textContent = '';
    renderBlock();
    openModal(blockModal, trigger);
  }

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.className = 'visually-hidden';
    document.body.append(area);
    area.select();
    try {
      document.execCommand('copy');
    } finally {
      area.remove();
    }
  }

  if (blockModal) {
    blockModal.addEventListener('click', async (event) => {
      const button = event.target.closest('[data-f2b-copy]');
      if (!button) return;
      const source = document.getElementById(button.getAttribute('data-f2b-copy'));
      if (!source) return;
      const status = blockModal.querySelector('[data-f2b-copy-status]');
      const label = button.firstChild;
      const original = label && label.nodeType === Node.TEXT_NODE ? label.nodeValue : null;
      const show = (text) => { if (original !== null) label.nodeValue = text; };
      try {
        await copyText(source.textContent || '');
        show('Copied');
        if (status) status.textContent = 'Command copied.';
      } catch (error) {
        show('Select and copy');
        if (status) status.textContent = 'Copying failed; select the command and copy it.';
      }
      window.setTimeout(() => show(original), 2000);
    });
  }

  /* ---------------------------------------------------------------- lines */

  const linesModal = document.getElementById('f2b-lines-modal');
  let linesRequest = 0;
  let linesData = null;

  function setLinesStatus(text) {
    const status = linesModal.querySelector('[data-f2b-lines-status]');
    if (status) {
      status.textContent = text;
      status.hidden = !text;
    }
  }

  function renderLines(result) {
    const body = linesModal.querySelector('[data-f2b-lines-body]');
    const wrapper = linesModal.querySelector('[data-f2b-lines-wrapper]');
    body.textContent = '';
    const entries = Array.isArray(result.entries) ? result.entries : [];
    entries.forEach((entry) => {
      const row = document.createElement('tr');
      const when = document.createElement('td');
      when.textContent = formatTime(entry.occurred_at);
      const event = document.createElement('td');
      event.textContent = entry.label || '';
      const detail = document.createElement('td');
      detail.className = 'f2b-detail';
      const code = document.createElement('code');
      code.textContent = entry.detail || '—';
      detail.append(code);
      const status = document.createElement('td');
      if (entry.status) {
        const pill = document.createElement('span');
        pill.className = `status status--${statusVariant(entry)}`;
        pill.textContent = entry.status;
        status.append(pill);
      } else {
        status.textContent = '—';
      }
      row.append(when, event, detail, status);
      body.append(row);
    });
    wrapper.hidden = entries.length === 0;
    const notes = [];
    if (!entries.length) notes.push('Nothing from this address in the last 24 hours of the log.');
    if (result.limited) notes.push(`Showing the newest ${entries.length} entries.`);
    if (result.truncated) notes.push('The log is too large to read all 24 hours, so older entries may be missing.');
    setLinesStatus(notes.join(' '));
  }

  async function openLines(trigger, data) {
    if (!linesModal || !data.ip) return;
    const requestId = ++linesRequest;
    linesData = data;
    const title = linesModal.querySelector('[data-f2b-lines-title]');
    if (title) title.textContent = data.ip;
    linesModal.querySelector('[data-f2b-lines-body]').textContent = '';
    linesModal.querySelector('[data-f2b-lines-wrapper]').hidden = true;
    const blockButton = linesModal.querySelector('[data-f2b-lines-block]');
    if (blockButton) blockButton.hidden = !data.blockable;
    setLinesStatus('Loading…');
    openModal(linesModal, trigger);

    const url = new URL(linesModal.getAttribute('data-f2b-lines-url'), window.location.origin);
    url.searchParams.set('ip', data.ip);
    try {
      const response = await fetch(url.toString(), {
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
      });
      const result = await response.json().catch(() => ({}));
      if (requestId !== linesRequest) return;
      if (!response.ok) {
        setLinesStatus(result.detail || 'The log lines could not be loaded.');
        return;
      }
      renderLines(result);
    } catch (error) {
      if (requestId === linesRequest) setLinesStatus('The log lines could not be loaded. Check your connection and try again.');
    }
  }

  if (linesModal) {
    const blockButton = linesModal.querySelector('[data-f2b-lines-block]');
    if (blockButton) {
      blockButton.addEventListener('click', () => {
        if (!linesData) return;
        linesModal.hidden = true;
        openBlock(linesModal._f2bTrigger, linesData);
      });
    }
  }

  /* ------------------------------------------------------------- triggers */

  function blockDataFor(ip) {
    const trigger = document.querySelector(`[data-f2b-block-open][data-ip="${CSS.escape(ip)}"]`);
    if (!trigger) return { ip, blockable: false };
    return {
      ip,
      blockable: true,
      known: trigger.getAttribute('data-known') || '',
      private: trigger.getAttribute('data-private') || 'false',
      blocked: trigger.getAttribute('data-blocked') || 'false',
    };
  }

  document.addEventListener('click', (event) => {
    const lines = event.target.closest('[data-f2b-lines-open]');
    if (lines) {
      event.preventDefault();
      closeMenu(lines);
      openLines(lines, blockDataFor(lines.getAttribute('data-ip') || ''));
      return;
    }
    const block = event.target.closest('[data-f2b-block-open]');
    if (block) {
      event.preventDefault();
      closeMenu(block);
      openBlock(block, blockDataFor(block.getAttribute('data-ip') || ''));
    }
  });
})();
