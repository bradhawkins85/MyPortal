(function () {
  document.querySelectorAll('[data-history-delete]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      if (!window.confirm(form.dataset.historyDeleteConfirm)) {
        event.preventDefault();
        return;
      }
      const button = form.querySelector('button[type="submit"]');
      if (button) {
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
      }
    });
  });

  const historyMenus = Array.from(document.querySelectorAll('[data-history-menu]'));
  const closeHistoryMenus = (except) => {
    historyMenus.forEach((menu) => {
      if (menu !== except && menu.open) menu.open = false;
    });
  };
  historyMenus.forEach((menu) => {
    menu.addEventListener('toggle', () => {
      if (menu.open) closeHistoryMenus(menu);
    });
    const panel = menu.querySelector('[data-floating-menu-panel]');
    if (panel) {
      panel.addEventListener('click', (event) => {
        if (event.target.closest('[data-reply-edit], [data-recording-edit], [data-reply-translate]')) menu.open = false;
      });
    }
  });
  if (historyMenus.length) {
    document.addEventListener('click', (event) => {
      if (!event.target.closest('[data-history-menu]')) closeHistoryMenus(null);
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      const open = historyMenus.find((menu) => menu.open);
      if (open) {
        open.open = false;
        open.querySelector('summary')?.focus();
      }
    });
  }

  const aiAgentName = document.querySelector("[data-ai-agent-name]")?.dataset.aiAgentName || "Sophia";

  document.querySelectorAll('[data-resolution-classification]').forEach((checkbox) => {
    checkbox.addEventListener('change', () => {
      if (!checkbox.checked) return;
      const form = checkbox.closest('form');
      form?.querySelectorAll('[data-resolution-classification]').forEach((other) => {
        if (other !== checkbox) other.checked = false;
      });
    });
  });

  document.querySelectorAll('[data-resolution-reprocess]').forEach((button) => {
    button.addEventListener('click', async (event) => {
      event.preventDefault();
      const original = button.textContent;
      button.disabled = true;
      button.textContent = 'Generating…';
      try {
        const response = await fetch(button.formAction, {
          method: 'POST',
          body: new FormData(button.form),
          headers: { Accept: 'application/json' },
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.detail || 'Unable to regenerate resolution steps.');
        if (window.__portalToast) {
          window.__portalToast.show(
            payload.message || 'Resolution steps will be regenerated shortly.',
            { variant: 'success' },
          );
        }
        button.textContent = 'Queued';
        window.setTimeout(() => window.location.reload(), 1200);
      } catch (error) {
        button.disabled = false;
        button.textContent = original;
        const message = error.message || 'Unable to regenerate resolution steps.';
        if (window.__portalToast) {
          window.__portalToast.show(message, { variant: 'error' });
        } else {
          window.MyPortalUI.notify(message);
        }
      }
    });
  });

  function initialiseOutlookContactLookup() {
    const root = document.querySelector('[data-outlook-contact-phones]');
    if (!root) return;
    const button = root.querySelector('[data-outlook-contact-load]');
    const status = root.querySelector('[data-outlook-contact-status]');
    const results = root.querySelector('[data-outlook-contact-results]');
    if (!button || !status || !results) return;
    button.addEventListener('click', async () => {
      button.disabled = true;
      status.hidden = false;
      status.textContent = 'Checking your Outlook contacts…';
      results.replaceChildren();
      try {
        const name = root.dataset.requesterName || '';
        const response = await fetch(
          `/api/profile/m365-contacts/phones?name=${encodeURIComponent(name)}`,
          { method: 'POST', headers: { Accept: 'application/json' } },
        );
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(formatApiErrorDetail(payload.detail)
            || `Unable to check Outlook contacts (HTTP ${response.status}).`);
        }
        const phones = Array.isArray(payload.phones) ? payload.phones : [];
        status.textContent = phones.length ? 'Outlook contact options:' : 'No matching Outlook contact phone numbers found.';
        phones.forEach((item) => {
          const line = document.createElement('p');
          line.className = 'form-help';
          const dialButton = document.createElement('button');
          dialButton.type = 'button';
          dialButton.className = 'click-to-call';
          dialButton.textContent = item.phone;
          dialButton.title = `Call ${item.phone}`;
          dialButton.addEventListener('click', () => {
            const clickToCall = window.__portalClickToCall;
            if (clickToCall && clickToCall.isEnabled()) {
              clickToCall.call(item.phone);
              return;
            }
            status.textContent = 'Enable click to call in your profile to dial this number.';
          });
          line.append(`${item.name}: `, dialButton);

          const staffId = root.dataset.requesterStaffId;
          const ticketId = root.dataset.ticketId;
          if (staffId && ticketId) {
            const attachButton = document.createElement('button');
            attachButton.type = 'button';
            attachButton.className = 'button button--ghost button--small';
            attachButton.textContent = 'Attach to contact';
            attachButton.addEventListener('click', async () => {
              attachButton.disabled = true;
              try {
                const attachResponse = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/requester/mobile`, {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ phone: item.phone }),
                });
                const attachPayload = await attachResponse.json().catch(() => ({}));
                if (!attachResponse.ok) throw new Error(attachPayload.detail || 'Unable to attach number');
                attachButton.textContent = 'Attached';
                status.textContent = 'Mobile number attached to the requester contact.';
              } catch (error) {
                attachButton.disabled = false;
                status.textContent = error.message || 'Unable to attach number.';
              }
            });
            line.append(' ', attachButton);
          }
          results.appendChild(line);
        });
      } catch (error) {
        status.textContent = error.message || 'Unable to check Outlook contacts.';
      } finally {
        button.disabled = false;
      }
    });
  }

  initialiseOutlookContactLookup();

  const PHONE_KIND_LABELS = { mobile: 'Mobile', landline: 'Landline', company: 'Company' };

  function showTicketPhoneStatus(message, variant) {
    const status = document.querySelector('[data-ticket-phone-status]');
    if (status) {
      status.hidden = false;
      status.textContent = message;
    }
    if (window.__portalToast) {
      window.__portalToast.show(message, { variant: variant || 'success' });
    }
  }

  function initialiseTicketPhoneAdd() {
    const trigger = document.querySelector('[data-ticket-phone-add]');
    const modal = document.querySelector('[data-ticket-phone-modal]');
    if (!trigger || !modal) return;
    const form = modal.querySelector('[data-ticket-phone-form]');
    const input = modal.querySelector('[data-ticket-phone-number]');
    const error = modal.querySelector('[data-ticket-phone-error]');
    const help = modal.querySelector('[data-ticket-phone-help]');
    const submit = modal.querySelector('[data-ticket-phone-submit]');
    const lines = document.querySelector('[data-ticket-requester-phone-lines]');
    const ticketId = modal.dataset.ticketId;
    if (!form || !input || !submit || !ticketId) return;
    const kindInputs = () => Array.from(modal.querySelectorAll('[data-ticket-phone-kind]'));
    const selectedKind = () => kindInputs().find((radio) => radio.checked)?.value || '';
    let dirty = false;

    function syncKindCards() {
      kindInputs().forEach((radio) => {
        radio.closest('.scf-type-card')?.classList.toggle('is-selected', radio.checked);
      });
      if (help) {
        help.textContent = selectedKind() === 'company'
          ? "Saved on the company record and shown on every ticket for this company."
          : "Saved on the requester's contact record and shown on their tickets.";
      }
    }

    function setError(message) {
      if (!error) return;
      error.hidden = !message;
      error.textContent = message || '';
      input.setAttribute('aria-invalid', message ? 'true' : 'false');
    }

    function open() {
      form.reset();
      dirty = false;
      setError('');
      const first = kindInputs()[0];
      if (first) first.checked = true;
      syncKindCards();
      modal.hidden = false;
      trigger.setAttribute('aria-expanded', 'true');
      input.focus();
    }

    function close(force) {
      if (!force && dirty && input.value.trim() && !window.confirm('Discard this phone number?')) return;
      modal.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
      trigger.focus();
    }

    function addLine(kind, display) {
      if (!lines) return;
      lines.querySelector('[data-ticket-phone-empty]')?.remove();
      const line = document.createElement('p');
      line.className = 'form-help';
      line.dataset.ticketPhoneLine = kind;
      line.textContent = `${PHONE_KIND_LABELS[kind] || 'Phone'}: ${display}`;
      const order = ['mobile', 'landline', 'company'];
      const next = Array.from(lines.querySelectorAll('[data-ticket-phone-line]'))
        .find((existing) => order.indexOf(existing.dataset.ticketPhoneLine) > order.indexOf(kind));
      lines.insertBefore(line, next || null);
    }

    function refreshAfterSave(kind) {
      const radio = kindInputs().find((item) => item.value === kind);
      radio?.closest('.scf-type-card')?.remove();
      const hasMobile = Boolean(lines?.querySelector('[data-ticket-phone-line="mobile"]'));
      const hasCompany = Boolean(lines?.querySelector('[data-ticket-phone-line="company"]'));
      if ((hasMobile && hasCompany) || !kindInputs().length) {
        trigger.hidden = true;
      }
    }

    trigger.addEventListener('click', open);
    modal.querySelectorAll('[data-ticket-phone-close]').forEach((button) => {
      button.addEventListener('click', () => close(false));
    });
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        close(false);
      }
    });
    modal.addEventListener('change', (event) => {
      if (event.target.matches('[data-ticket-phone-kind]')) syncKindCards();
    });
    input.addEventListener('input', () => {
      dirty = true;
      setError('');
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const kind = selectedKind();
      const phone = input.value.trim();
      const digits = phone.replace(/[^0-9+]/g, '');
      if (!kind) {
        setError('Choose which number this is.');
        return;
      }
      if (!/^\+?[0-9]{3,15}$/.test(digits)) {
        setError('Enter a valid phone number.');
        input.focus();
        return;
      }
      submit.disabled = true;
      setError('');
      try {
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/requester/phone`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify({ kind, phone }),
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(formatApiErrorDetail(payload.detail) || 'Unable to save the phone number.');
        addLine(kind, payload.display || phone);
        refreshAfterSave(kind);
        close(true);
        showTicketPhoneStatus(`${PHONE_KIND_LABELS[kind]} number saved.`, 'success');
      } catch (err) {
        setError(err.message || 'Unable to save the phone number.');
      } finally {
        submit.disabled = false;
      }
    });
  }

  function initialiseSendToOutlook() {
    const button = document.querySelector('[data-ticket-send-outlook]');
    if (!button) return;
    button.addEventListener('click', async () => {
      const ticketId = button.dataset.ticketId;
      if (!ticketId) return;
      const original = button.textContent;
      button.disabled = true;
      button.textContent = 'Sending…';
      try {
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/requester/outlook`, {
          method: 'POST',
          headers: { Accept: 'application/json' },
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(formatApiErrorDetail(payload.detail)
            || `Unable to send the contact to Outlook (HTTP ${response.status}).`);
        }
        showTicketPhoneStatus(payload.message || 'Contact saved to Outlook.', 'success');
      } catch (err) {
        showTicketPhoneStatus(err.message || 'Unable to send the contact to Outlook.', 'error');
      } finally {
        button.disabled = false;
        button.textContent = original;
      }
    });
  }

  initialiseTicketPhoneAdd();
  initialiseSendToOutlook();

  const TICKET_SECTION_STATE_STORAGE_KEY = 'myportal.admin.ticketDetail.sectionState.v1';

  function formatApiErrorDetail(detail) {
    if (typeof detail === 'string' && detail.trim()) {
      return detail;
    }

    if (Array.isArray(detail)) {
      const messages = detail
        .map(formatApiErrorDetail)
        .filter(Boolean);
      return messages.join('; ');
    }

    if (detail && typeof detail === 'object') {
      if (typeof detail.message === 'string' && detail.message.trim()) {
        return detail.message;
      }
      if (typeof detail.msg === 'string' && detail.msg.trim()) {
        return detail.msg;
      }
      if (typeof detail.error === 'string' && detail.error.trim()) {
        return detail.error;
      }
      try {
        return JSON.stringify(detail);
      } catch (error) {
        return '';
      }
    }

    return '';
  }

  async function getApiErrorMessage(response, fallback) {
    const fallbackMessage = fallback || 'Request failed';
    const contentType = response.headers && response.headers.get
      ? response.headers.get('content-type') || ''
      : '';

    if (contentType.includes('application/json')) {
      const errorData = await response.json().catch(() => ({}));
      return (
        formatApiErrorDetail(errorData.detail)
        || formatApiErrorDetail(errorData)
        || fallbackMessage
      );
    }

    const text = await response.text().catch(() => '');
    return text.trim() || fallbackMessage;
  }

  function readTicketSectionState() {
    try {
      const raw = window.localStorage.getItem(TICKET_SECTION_STATE_STORAGE_KEY);
      if (!raw) {
        return {};
      }
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch (error) {
      console.warn('Unable to read ticket section preferences:', error);
      return {};
    }
  }

  function writeTicketSectionState(state) {
    try {
      window.localStorage.setItem(TICKET_SECTION_STATE_STORAGE_KEY, JSON.stringify(state));
    } catch (error) {
      console.warn('Unable to save ticket section preferences:', error);
    }
  }

  function getTicketSectionStateKey(details, index) {
    if (!(details instanceof HTMLDetailsElement)) {
      return '';
    }

    const explicitKey = details.getAttribute('data-ticket-section-state-key');
    if (explicitKey && explicitKey.trim()) {
      return explicitKey.trim();
    }

    const title = details.querySelector('summary .card__title, summary h2, summary h3, summary');
    const label = title ? title.textContent.replace(/\s+/g, ' ').trim().toLowerCase() : '';
    const slug = label.replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    return slug || `section-${index + 1}`;
  }

  function initialisePersistentTicketSections() {
    const sections = Array.from(document.querySelectorAll('details.card-collapsible'));
    if (!sections.length || !window.localStorage) {
      return;
    }

    const state = readTicketSectionState();

    sections.forEach((section, index) => {
      if (!(section instanceof HTMLDetailsElement)) {
        return;
      }

      const key = getTicketSectionStateKey(section, index);
      if (!key) {
        return;
      }

      section.setAttribute('data-ticket-section-state-key', key);

      if (Object.prototype.hasOwnProperty.call(state, key)) {
        section.open = state[key] === true;
      }

      section.addEventListener('toggle', () => {
        const latestState = readTicketSectionState();
        latestState[key] = section.open;
        writeTicketSectionState(latestState);
      });
    });
  }

  function getLineHeightPx(element) {
    const computed = window.getComputedStyle(element);
    const lineHeight = parseFloat(computed.lineHeight);
    if (!Number.isNaN(lineHeight)) {
      return lineHeight;
    }

    const fontSize = parseFloat(computed.fontSize);
    if (!Number.isNaN(fontSize)) {
      return fontSize * 1.5;
    }

    return 24;
  }

  function initialiseTimelineMessage(wrapper, toggle) {
    const content = wrapper.querySelector('[data-timeline-message-content]');
    if (!content) {
      return;
    }

    const lineHeight = getLineHeightPx(content);
    const maxCollapsedHeight = lineHeight * 5;
    const currentScrollHeight = content.scrollHeight;

    if (currentScrollHeight <= maxCollapsedHeight + 1) {
      return;
    }

    const moreLabel = toggle.dataset.moreLabel || 'Show more';
    const lessLabel = toggle.dataset.lessLabel || 'Show less';

    function collapse() {
      const collapsedHeight = `${maxCollapsedHeight}px`;
      wrapper.style.maxHeight = collapsedHeight;
      content.style.maxHeight = collapsedHeight;
      wrapper.classList.add('timeline__message--collapsed');
      content.classList.add('timeline__message-content--collapsed');
      toggle.setAttribute('aria-expanded', 'false');
      toggle.textContent = moreLabel;
    }

    function expand() {
      wrapper.style.maxHeight = '';
      content.style.maxHeight = '';
      wrapper.classList.remove('timeline__message--collapsed');
      content.classList.remove('timeline__message-content--collapsed');
      toggle.setAttribute('aria-expanded', 'true');
      toggle.textContent = lessLabel;
    }

    collapse();
    toggle.hidden = false;

    toggle.addEventListener('click', () => {
      const isExpanded = toggle.getAttribute('aria-expanded') === 'true';
      if (isExpanded) {
        collapse();
      } else {
        expand();
      }
    });
  }

  function formatTimeSummary(minutes, isBillable, labourName) {
    if (typeof minutes !== 'number' || Number.isNaN(minutes) || minutes < 0) {
      return '';
    }
    const label = minutes === 1 ? 'minute' : 'minutes';
    const billing = isBillable ? 'Billable' : 'Non-billable';
    let summary = `${minutes} ${label} · ${billing}`;
    if (typeof labourName === 'string' && labourName.trim() !== '') {
      summary = `${summary} · ${labourName.trim()}`;
    }
    return summary;
  }

  function renderTimeSummary(container, minutes, isBillable, labourName, fallbackText = '') {
    if (!(container instanceof HTMLElement)) {
      return;
    }

    const summaryText = fallbackText || formatTimeSummary(minutes, isBillable, labourName);
    const hasSummary = typeof summaryText === 'string' && summaryText.trim() !== '';

    container.hidden = !hasSummary;
    container.replaceChildren();

    if (!hasSummary) {
      return;
    }

    const chips = [];
    const hasMinutes = typeof minutes === 'number' && !Number.isNaN(minutes) && minutes >= 0;
    if (hasMinutes) {
      const timeChip = document.createElement('span');
      timeChip.className = 'timeline__chip timeline__chip--time';
      const unit = minutes === 1 ? 'minute' : 'minutes';
      timeChip.textContent = `⏱️ ${minutes} ${unit}`;
      chips.push(timeChip);
    }

    const billableChip = document.createElement('span');
    billableChip.className = `timeline__chip ${isBillable ? 'timeline__chip--billable' : 'timeline__chip--nonbillable'}`;
    billableChip.textContent = isBillable ? 'Billable' : 'Non-billable';
    chips.push(billableChip);

    if (typeof labourName === 'string' && labourName.trim() !== '') {
      const labourChip = document.createElement('span');
      labourChip.className = 'timeline__chip timeline__chip--labour';
      labourChip.textContent = labourName.trim();
      chips.push(labourChip);
    }

    if (chips.length === 0) {
      container.textContent = summaryText;
      return;
    }

    chips.forEach((chip) => container.appendChild(chip));
  }

  function getCookie(name) {
    const pattern = `(?:^|; )${name.replace(/([.$?*|{}()\[\]\\\/\+^])/g, '\\$1')}=([^;]*)`;
    const matches = document.cookie.match(new RegExp(pattern));
    return matches ? decodeURIComponent(matches[1]) : '';
  }

  function getMetaContent(name) {
    const meta = document.querySelector(`meta[name="${name}"]`);
    return meta ? meta.getAttribute('content') || '' : '';
  }

  function convertUtcElements(root) {
    const context = root && typeof root.querySelectorAll === 'function' ? root : document;
    context.querySelectorAll('[data-utc]').forEach((element) => {
      const iso = element.getAttribute('data-utc');
      if (!iso) {
        return;
      }
      const date = window.MyPortalTime.toDate(iso);
      if (Number.isNaN(date.getTime())) {
        return;
      }
      element.textContent = date.toLocaleString();
    });
  }

  function getCsrfToken() {
    const metaToken = getMetaContent('csrf-token');
    if (metaToken) {
      return metaToken;
    }
    return getCookie('myportal_session_csrf');
  }

  function initialiseTicketPageClock() {
    const clock = document.querySelector('[data-ticket-page-clock]');
    if (!clock) return;

    const ticketId = clock.dataset.ticketId;
    const display = clock.querySelector('[data-ticket-page-clock-display]');
    const historyButton = document.querySelector('[data-ticket-page-clock-history]');
    const dialog = document.querySelector('[data-ticket-page-clock-dialog]');
    const historyContent = dialog && dialog.querySelector('[data-ticket-page-clock-history-content]');
    const closeButton = dialog && dialog.querySelector('[data-ticket-page-clock-close]');
    const replyForm = document.querySelector('#ticket-reply-form');
    const minutesInput = replyForm && replyForm.querySelector('[name="minutesSpent"]');
    let clockId = null;
    const openedAt = Date.now();

    const headers = () => {
      const result = { Accept: 'application/json' };
      const csrfToken = getCsrfToken();
      if (csrfToken) result['X-CSRF-Token'] = csrfToken;
      return result;
    };
    const formatDuration = (seconds) => {
      const total = Math.max(0, Math.floor(seconds));
      const hours = Math.floor(total / 3600);
      const minutes = Math.floor((total % 3600) / 60);
      const secs = total % 60;
      return `${hours}:${String(minutes).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
    };
    const tick = () => { if (display) display.textContent = formatDuration((Date.now() - openedAt) / 1000); };
    tick();
    window.setInterval(tick, 1000);
    if (replyForm && minutesInput) {
      replyForm.addEventListener('submit', () => {
        if (minutesInput.value.trim() === '') {
          minutesInput.value = String(Math.round((Date.now() - openedAt) / 60000));
        }
      });
    }

    async function send(path, keepalive) {
      return fetch(`/admin/tickets/${encodeURIComponent(ticketId)}/page-clocks${path}`, {
        method: 'POST', headers: headers(), keepalive: Boolean(keepalive), credentials: 'same-origin',
      });
    }
    async function start() {
      try {
        const response = await send('');
        if (!response.ok) return;
        const payload = await response.json();
        clockId = payload.clockId;
      } catch (error) { console.warn('Unable to start ticket clock:', error); }
    }
    function heartbeat() {
      if (clockId) send(`/${encodeURIComponent(clockId)}/heartbeat`).catch(() => {});
    }
    function stop() {
      if (clockId) send(`/${encodeURIComponent(clockId)}/stop`, true).catch(() => {});
    }
    start();
    window.setInterval(heartbeat, 60000);
    window.addEventListener('pagehide', stop, { once: true });

    // A screen wake lock reduces the chance of an actively viewed ticket page
    // being suspended. Browsers may still suspend background tabs by design.
    let wakeLock = null;
    async function requestWakeLock() {
      if (document.visibilityState !== 'visible' || !navigator.wakeLock) return;
      if (wakeLock) return;
      try {
        wakeLock = await navigator.wakeLock.request('screen');
        wakeLock.addEventListener('release', () => { wakeLock = null; }, { once: true });
      } catch (error) { /* permission/device dependent */ }
    }
    async function releaseWakeLock() {
      if (!wakeLock) return;
      const heldWakeLock = wakeLock;
      wakeLock = null;
      try { await heldWakeLock.release(); } catch (error) { /* browser dependent */ }
    }
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        requestWakeLock();
        return;
      }
      releaseWakeLock();
    });
    window.addEventListener('pagehide', () => { releaseWakeLock(); }, { once: true });
    requestWakeLock();

    if (historyButton && dialog && historyContent) {
      historyButton.addEventListener('click', async () => {
        dialog.showModal();
        historyContent.textContent = 'Loading clock history…';
        try {
          const response = await fetch(`/admin/tickets/${encodeURIComponent(ticketId)}/page-clocks`, { headers: headers(), credentials: 'same-origin' });
          if (!response.ok) throw new Error('Unable to load clock history.');
          const payload = await response.json();
          const rows = Array.isArray(payload.clocks) ? payload.clocks : [];
          if (!rows.length) { historyContent.textContent = 'No ticket clock history yet.'; return; }
          const table = document.createElement('table'); table.className = 'ticket-page-clock-history';
          table.innerHTML = '<thead><tr><th>Technician</th><th>Opened</th><th>Duration</th></tr></thead>';
          const body = document.createElement('tbody');
          rows.forEach((entry) => {
            const started = window.MyPortalTime.toDate(entry.started_at); const finished = window.MyPortalTime.toDate(entry.ended_at || entry.last_seen_at);
            const row = document.createElement('tr');
            [entry.user_display_name || entry.user_email || 'Unknown', Number.isNaN(started) ? '—' : started.toLocaleString(), Number.isNaN(started) || Number.isNaN(finished) ? '—' : formatDuration((finished - started) / 1000)].forEach((value) => { const cell = document.createElement('td'); cell.textContent = value; row.appendChild(cell); });
            body.appendChild(row);
          });
          table.appendChild(body); historyContent.replaceChildren(table);
        } catch (error) { historyContent.textContent = error.message || 'Unable to load clock history.'; }
      });
      closeButton.addEventListener('click', () => dialog.close());
    }
  }


  function initTicketRelated() {
    const panel = document.querySelector('[data-ticket-related]');
    if (!panel) {
      return;
    }
    const ticketId = panel.getAttribute('data-ticket-id');
    const autoScan = panel.getAttribute('data-auto-scan') === 'true';
    const refreshButton = panel.querySelector('[data-ticket-related-refresh]');
    const status = panel.querySelector('[data-ticket-related-status]');
    const list = panel.querySelector('[data-ticket-related-list]');
    let hasScanned = false;
    let isScanning = false;

    function setStatus(message) {
      if (status) {
        status.textContent = message || '';
        status.hidden = !message;
      }
    }

    function renderItems(items) {
      if (!list) {
        return;
      }
      list.innerHTML = '';
      if (!Array.isArray(items) || items.length === 0) {
        list.hidden = true;
        setStatus('No related MyPortal content was found for this ticket.');
        return;
      }
      items.forEach((item) => {
        const li = document.createElement('li');
        li.className = 'ticket-related__item';
        const link = document.createElement('a');
        link.className = 'ticket-related__link';
        link.href = item.url || '#';
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = item.label || item.url || 'Related item';
        link.title = link.textContent;
        if (item.relationship_id) {
          const meta = document.createElement('div');
          meta.className = 'ticket-related__meta';
          meta.appendChild(buildVoteControls(item.relationship_id, item.my_rating));
          li.appendChild(meta);
        }
        li.appendChild(link);
        list.appendChild(li);
      });
      list.hidden = false;
      setStatus('');
    }

    function buildVoteControls(relationshipId, myRating) {
      const group = document.createElement('span');
      group.className = 'ticket-related__vote';
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', 'Was this related item useful?');
      group.setAttribute('data-ticket-related-vote', '');
      group.setAttribute('data-relationship-id', String(relationshipId));
      [
        ['up', '👍', 'Useful for this ticket', 'Mark as useful'],
        ['down', '👎', 'Not relevant: hide from this ticket', 'Mark as not relevant and hide'],
      ].forEach(([vote, glyph, title, label]) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'ticket-related__vote-button';
        button.setAttribute('data-vote', vote);
        button.setAttribute('aria-pressed', vote === 'up' && myRating === 'up' ? 'true' : 'false');
        button.title = title;
        button.setAttribute('aria-label', label);
        button.textContent = glyph;
        group.appendChild(button);
      });
      return group;
    }

    async function sendVote(relationshipId, rating) {
      const headers = { Accept: 'application/json', 'Content-Type': 'application/json' };
      const csrfToken = getCsrfToken();
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }
      const response = await fetch(
        `/admin/tickets/${encodeURIComponent(ticketId)}/related/${encodeURIComponent(relationshipId)}/feedback`,
        { method: 'POST', headers, body: JSON.stringify({ rating }) },
      );
      if (!response.ok) {
        throw new Error(`Feedback failed (${response.status})`);
      }
    }

    function showHidden(item, group, relationshipId) {
      const original = Array.from(item.childNodes);
      const notice = document.createElement('span');
      notice.className = 'ticket-related__hidden';
      notice.textContent = 'Hidden from this ticket. ';
      const undo = document.createElement('button');
      undo.type = 'button';
      undo.className = 'ticket-related__undo';
      undo.textContent = 'Undo';
      undo.addEventListener('click', async () => {
        undo.disabled = true;
        try {
          await sendVote(relationshipId, null);
          item.replaceChildren(...original);
          group.querySelectorAll('[data-vote]').forEach((button) => {
            button.setAttribute('aria-pressed', 'false');
            button.disabled = false;
          });
        } catch (error) {
          console.error('Failed to undo related item feedback:', error);
          undo.disabled = false;
        }
      });
      notice.appendChild(undo);
      item.replaceChildren(notice);
    }

    if (list) {
      list.addEventListener('click', async (event) => {
        const button = event.target.closest('[data-vote]');
        const group = button ? button.closest('[data-ticket-related-vote]') : null;
        if (!button || !group || !list.contains(group)) {
          return;
        }
        event.preventDefault();
        const relationshipId = group.getAttribute('data-relationship-id');
        const vote = button.getAttribute('data-vote');
        const rating = button.getAttribute('aria-pressed') === 'true' ? null : vote;
        const buttons = group.querySelectorAll('[data-vote]');
        buttons.forEach((candidate) => { candidate.disabled = true; });
        try {
          await sendVote(relationshipId, rating);
          buttons.forEach((candidate) => {
            candidate.setAttribute('aria-pressed', candidate.getAttribute('data-vote') === rating ? 'true' : 'false');
          });
          const item = group.closest('.ticket-related__item');
          if (rating === 'down' && item) {
            showHidden(item, group, relationshipId);
          }
        } catch (error) {
          console.error('Failed to save related item feedback:', error);
          setStatus(error.message || 'Failed to save feedback.');
        } finally {
          buttons.forEach((candidate) => { candidate.disabled = false; });
        }
      });
    }

    async function scanRelated() {
      if (!ticketId || isScanning) {
        return;
      }
      isScanning = true;
      hasScanned = true;
      if (refreshButton) {
        refreshButton.disabled = true;
        refreshButton.classList.add('is-loading');
      }
      setStatus('Scanning this ticket for related MyPortal content...');
      try {
        const headers = { Accept: 'application/json' };
        const csrfToken = getCsrfToken();
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }
        const response = await fetch(`/admin/tickets/${encodeURIComponent(ticketId)}/related/rescan`, {
          method: 'POST',
          headers,
        });
        if (!response.ok) {
          throw new Error(`Scan failed (${response.status})`);
        }
        const payload = await response.json();
        if (payload.skipped && payload.reason) {
          renderItems([]);
          setStatus(payload.reason);
          return;
        }
        renderItems(payload.items || []);
      } catch (error) {
        console.error('Failed to scan ticket related content:', error);
        setStatus(error.message || 'Failed to scan related content.');
      } finally {
        isScanning = false;
        if (refreshButton) {
          refreshButton.disabled = false;
          refreshButton.classList.remove('is-loading');
        }
      }
    }

    if (refreshButton) {
      refreshButton.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        scanRelated();
      });
    }

    panel.addEventListener('toggle', () => {
      if (panel.open && autoScan && !hasScanned) {
        scanRelated();
      }
    });
  }

  function parseMinutesValue(value) {
    if (typeof value !== 'string' || value.trim() === '') {
      return null;
    }
    const parsed = Number.parseInt(value, 10);
    if (Number.isNaN(parsed) || parsed < 0) {
      return null;
    }
    return parsed;
  }

  function parseDisplayNumber(element) {
    if (!element) {
      return 0;
    }
    const text = element.textContent || '';
    const parsed = Number.parseInt(text, 10);
    return Number.isNaN(parsed) ? 0 : parsed;
  }

  function adjustTimeTotals(oldMinutes, oldBillable, newMinutes, newBillable) {
    const billableElement = document.querySelector('[data-ticket-billable-total]');
    const nonBillableElement = document.querySelector('[data-ticket-non-billable-total]');
    if (!billableElement || !nonBillableElement) {
      return;
    }

    let billableTotal = parseDisplayNumber(billableElement);
    let nonBillableTotal = parseDisplayNumber(nonBillableElement);

    if (typeof oldMinutes === 'number') {
      if (oldBillable) {
        billableTotal -= oldMinutes;
      } else {
        nonBillableTotal -= oldMinutes;
      }
    }

    if (typeof newMinutes === 'number') {
      if (newBillable) {
        billableTotal += newMinutes;
      } else {
        nonBillableTotal += newMinutes;
      }
    }

    billableTotal = Math.max(billableTotal, 0);
    nonBillableTotal = Math.max(nonBillableTotal, 0);

    billableElement.textContent = billableTotal.toString();
    nonBillableElement.textContent = nonBillableTotal.toString();
    // Re-apply the conversation history filters so billable/non-billable
    // selections reflect the edited time entry.
    document.querySelector('[data-ticket-timeline]')?.dispatchEvent(new Event('ticket-history-change'));
  }

  function parseJsonArray(value, fallback = []) {
    if (typeof value !== 'string' || value.trim() === '') {
      return Array.isArray(fallback) ? fallback : [];
    }
    try {
      const parsed = JSON.parse(value);
      return Array.isArray(parsed) ? parsed : Array.isArray(fallback) ? fallback : [];
    } catch (error) {
      console.warn('Failed to parse JSON dataset value', error);
      return Array.isArray(fallback) ? fallback : [];
    }
  }

  function normaliseIdList(values) {
    if (!Array.isArray(values)) {
      return [];
    }
    return values
      .map((value) => {
        if (typeof value === 'number') {
          return value.toString();
        }
        if (typeof value === 'string') {
          return value.trim();
        }
        if (value && typeof value === 'object' && 'id' in value) {
          return String(value.id);
        }
        return '';
      })
      .filter((value) => value !== '');
  }

  function formatAssetLabel(record) {
    if (!record || typeof record !== 'object') {
      return '';
    }
    const idValue = 'id' in record ? String(record.id) : '';
    let name = '';
    if (typeof record.label === 'string' && record.label.trim() !== '') {
      return record.label.trim();
    }
    if (typeof record.name === 'string' && record.name.trim() !== '') {
      name = record.name.trim();
    } else if (idValue) {
      name = `Asset ${idValue}`;
    }
    const serial = typeof record.serial_number === 'string' ? record.serial_number.trim() : '';
    const status = typeof record.status === 'string' ? record.status.trim() : '';
    const parts = [name];
    if (serial) {
      parts.push(`SN ${serial}`);
    }
    if (status) {
      const cleanedStatus = status
        .split('_')
        .map((segment) => segment.charAt(0).toUpperCase() + segment.slice(1))
        .join(' ');
      parts.push(cleanedStatus);
    }
    return parts.join(' · ');
  }


  function initialiseTicketDetailsAutosave() {
    const form = document.querySelector('[data-ticket-details-autosave]');
    if (!(form instanceof HTMLFormElement)) {
      return;
    }

    const statusElements = Array.from(document.querySelectorAll('[data-ticket-details-autosave-status]'));
    const externalSubmitButtons = form.id
      ? Array.from(document.querySelectorAll(`button[type="submit"][form="${form.id}"], input[type="submit"][form="${form.id}"]`))
      : [];
    const submitButtons = externalSubmitButtons.concat(
      Array.from(form.querySelectorAll('button[type="submit"], input[type="submit"]')),
    );
    let lastSavedSnapshot = new URLSearchParams(new FormData(form)).toString();
    let pendingTimer = null;
    let inFlight = null;
    let queued = false;

    function setStatus(message, state) {
      statusElements.forEach((element) => {
        element.textContent = message;
        element.classList.toggle('form-help--error', state === 'error');
      });
    }

    function currentSnapshot() {
      return new URLSearchParams(new FormData(form)).toString();
    }

    async function saveNow() {
      if (!form.reportValidity()) {
        setStatus('Fix the highlighted fields before changes can be saved.', 'error');
        return;
      }

      const snapshot = currentSnapshot();
      if (snapshot === lastSavedSnapshot) {
        return;
      }

      if (inFlight) {
        queued = true;
        return inFlight;
      }

      setStatus('Saving changes…', 'saving');
      submitButtons.forEach((button) => {
        button.disabled = true;
        button.setAttribute('aria-disabled', 'true');
      });

      inFlight = fetch(form.action, {
        method: form.method || 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: {
          Accept: 'text/html',
          'X-Requested-With': 'fetch',
        },
      })
        .then(async (response) => {
          if (!response.ok) {
            throw new Error((await response.text()) || `Save failed with status ${response.status}`);
          }
          lastSavedSnapshot = snapshot;
          setStatus('Saved.', 'saved');
        })
        .catch((error) => {
          console.error('Failed to autosave ticket details', error);
          setStatus('Autosave failed. Use Save changes to retry.', 'error');
        })
        .finally(() => {
          inFlight = null;
          submitButtons.forEach((button) => {
            button.disabled = false;
            button.removeAttribute('aria-disabled');
          });
          if (queued) {
            queued = false;
            scheduleSave(0);
          }
        });

      return inFlight;
    }

    function scheduleSave(delayMs = 250) {
      window.clearTimeout(pendingTimer);
      pendingTimer = window.setTimeout(() => {
        saveNow();
      }, delayMs);
    }

    function isAutosavedControl(target) {
      if (!(target instanceof HTMLInputElement || target instanceof HTMLSelectElement || target instanceof HTMLTextAreaElement)) {
        return false;
      }
      return target.form === form;
    }

    document.addEventListener('focusout', (event) => {
      if (isAutosavedControl(event.target)) {
        scheduleSave();
      }
    });

    document.addEventListener('change', (event) => {
      if (isAutosavedControl(event.target)) {
        scheduleSave();
      }
    });

    document.addEventListener('ticket:details-autosave', () => {
      scheduleSave();
    });
  }

  function initialiseShipmentWatchProviderDetection() {
    const urlInput = document.querySelector('[data-shipment-watch-url]');
    const providerLabel = document.querySelector('[data-shipment-watch-provider]');
    if (!(urlInput instanceof HTMLInputElement) || !(providerLabel instanceof HTMLElement)) {
      return;
    }

    let inFlight = null;

    async function detectProvider() {
      const url = urlInput.value.trim();
      if (!url) {
        providerLabel.textContent = 'Not detected';
        urlInput.setCustomValidity('');
        return;
      }

      if (inFlight) {
        return;
      }

      providerLabel.textContent = 'Detecting…';
      const csrfToken = getCsrfToken();
      const headers = { Accept: 'application/json' };
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }

      inFlight = fetch(`/api/tickets/shipment-watch/detect?url=${encodeURIComponent(url)}`, {
        method: 'GET',
        headers,
        credentials: 'same-origin',
      })
        .then(async (response) => {
          if (!response.ok) {
            const message = await getApiErrorMessage(response, 'Unable to validate tracking URL');
            throw new Error(message);
          }
          const payload = await response.json();
          if (!payload || !payload.supported || !payload.provider) {
            urlInput.setCustomValidity('Unsupported tracking provider URL.');
            providerLabel.textContent = 'Unsupported provider';
            return;
          }
          urlInput.setCustomValidity('');
          providerLabel.textContent = String(payload.provider || '').trim() || 'Not detected';
        })
        .catch((error) => {
          providerLabel.textContent = 'Invalid URL';
          urlInput.setCustomValidity(error instanceof Error ? error.message : 'Invalid tracking URL');
        })
        .finally(() => {
          inFlight = null;
        });

      return inFlight;
    }

    urlInput.addEventListener('blur', () => {
      detectProvider();
    });
    urlInput.addEventListener('change', () => {
      detectProvider();
    });
  }

  function initialiseAssetSelector() {
    const select = document.querySelector('[data-ticket-asset-selector]');
    if (!(select instanceof HTMLSelectElement)) {
      return;
    }

    const companySelect = document.getElementById('ticket-company-detail');
    if (!(companySelect instanceof HTMLSelectElement)) {
      return;
    }

    const linkedContainer = document.querySelector('[data-ticket-linked-assets]');
    if (!linkedContainer) {
      return;
    }

    const linkedList = linkedContainer.querySelector('[data-linked-assets-list]');
    const emptyState = linkedContainer.querySelector('[data-linked-assets-empty]');
    const helpElement = document.querySelector('[data-ticket-asset-help]');
    const endpointTemplate = select.dataset.assetsEndpointTemplate || '';
    const initialOptions = parseJsonArray(select.dataset.initialOptions, []);
    const initialSelection = normaliseIdList(parseJsonArray(select.dataset.selectedAssets, []));
    const initialLinkedRecords = parseJsonArray(linkedContainer.dataset.initialLinked, []);
    const emptyMessage = linkedContainer.dataset.emptyMessage || 'No assets are linked to this ticket yet.';
    const detailsFormId = linkedContainer.dataset.detailsFormId || '';
    const tacticalBaseUrlRaw = linkedContainer.dataset.tacticalBaseUrl || '';
    const tacticalEnabled = linkedContainer.dataset.tacticalEnabled === 'true';
    const initialCompanyId = select.dataset.initialCompanyId || '';
    const ticketNumber = (linkedContainer.dataset.ticketNumber || '').trim();
    const ticketSubject = (linkedContainer.dataset.ticketSubject || '').trim();
    // Requester opted out of AI processing: the troubleshooter must stay off.
    const aiOptedOut = linkedContainer.dataset.aiOptedOut === 'true';
    // RustDesk / MeshCentral buttons (handled by rmm_remote_control.js).
    const remoteProviders = parseJsonArray(linkedContainer.dataset.remoteControl, []);
    // Each asset's RMM agent ("connected" / "offline"); the buttons need one.
    let rmmAgents = {};
    try {
      rmmAgents = JSON.parse(linkedContainer.dataset.rmmAgents || '{}') || {};
    } catch (error) {
      rmmAgents = {};
    }
    const lookupButton = document.querySelector('[data-requester-assets-lookup]');
    const lookupResults = document.querySelector('[data-requester-assets-results]');
    const lookupStatus = document.querySelector('[data-requester-assets-status]');
    const lookupOptions = document.querySelector('[data-requester-assets-options]');
    const lookupLink = document.querySelector('[data-requester-assets-link]');

    const tacticalBaseUrl = tacticalBaseUrlRaw.replace(/\/+$/, '');
    const optionLookup = new Map();
    const linkedMap = new Map();
    let allOptions = [];
    let currentCompanyId = initialCompanyId || companySelect.value || '';

    function setHelpState(state, overrideMessage) {
      if (!helpElement) {
        return;
      }
      const enabledMessage = helpElement.dataset.helpEnabled || helpElement.textContent || '';
      const disabledMessage = helpElement.dataset.helpDisabled || enabledMessage;
      const emptyLabel = helpElement.dataset.helpEmpty || 'No assets are available for the linked company.';
      const exhaustedLabel = helpElement.dataset.helpExhausted || emptyLabel;
      let message = enabledMessage;
      let isError = false;

      if (state === 'disabled') {
        message = overrideMessage || disabledMessage;
      } else if (state === 'loading') {
        message = overrideMessage || 'Loading assets…';
      } else if (state === 'error') {
        message = overrideMessage || 'Unable to load assets. Please try again.';
        isError = true;
      } else if (state === 'empty') {
        message = overrideMessage || emptyLabel;
      } else if (state === 'exhausted') {
        message = overrideMessage || exhaustedLabel;
      } else if (overrideMessage) {
        message = overrideMessage;
      }

      helpElement.textContent = message;
      helpElement.classList.toggle('form-help--error', isError);
    }

    function normaliseOption(option) {
      if (!option || typeof option !== 'object') {
        return null;
      }
      const rawId = option.id ?? option.asset_id;
      if (rawId === null || rawId === undefined) {
        return null;
      }
      const idText = String(rawId).trim();
      if (!idText) {
        return null;
      }
      const serialNumber = typeof option.serial_number === 'string' ? option.serial_number.trim() : '';
      const statusValue = typeof option.status === 'string' ? option.status.trim() : '';
      const lastUser = typeof option.last_user === 'string' ? option.last_user.trim() : '';
      const tacticalIdRaw = option.tactical_asset_id ?? option.tactical_asset ?? option.tactical_id;
      const tacticalId =
        typeof tacticalIdRaw === 'string' || typeof tacticalIdRaw === 'number'
          ? String(tacticalIdRaw).trim()
          : '';
      const trayDeviceUidRaw = option.tray_device_uid ?? option.device_uid ?? option.trayDeviceUid;
      const trayDeviceUid =
        typeof trayDeviceUidRaw === 'string' || typeof trayDeviceUidRaw === 'number'
          ? String(trayDeviceUidRaw).trim()
          : '';
      let name = '';
      if (typeof option.name === 'string' && option.name.trim() !== '') {
        name = option.name.trim();
      }
      let label = '';
      if (typeof option.label === 'string' && option.label.trim() !== '') {
        label = option.label.trim();
      }
      if (!label) {
        label = formatAssetLabel({
          id: idText,
          name,
          serial_number: serialNumber,
          status: statusValue,
        });
      }
      if (!name) {
        name = label;
      }
      return {
        id: idText,
        label,
        name,
        serial_number: serialNumber || null,
        status: statusValue || null,
        last_user: lastUser || null,
        tactical_asset_id: tacticalId || null,
        tray_device_uid: trayDeviceUid || null,
      };
    }

    function normaliseLinkedRecord(record) {
      if (!record || typeof record !== 'object') {
        return null;
      }
      const base = normaliseOption(record);
      if (!base) {
        return null;
      }
      const assetId = record.asset_id ?? record.id ?? base.id;
      const assetIdInt = Number.parseInt(String(assetId), 10);
      return {
        ...base,
        asset_id: Number.isNaN(assetIdInt) ? base.id : assetIdInt,
      };
    }

    function setAvailableOptions(options) {
      optionLookup.clear();
      allOptions = [];
      options.forEach((option) => {
        const normalised = normaliseOption(option);
        if (!normalised) {
          return;
        }
        optionLookup.set(normalised.id, normalised);
        allOptions.push(normalised);
      });
    }

    function buildTacticalUrl(assetName) {
      if (!tacticalBaseUrl || typeof assetName !== 'string') {
        return null;
      }
      const trimmed = assetName.trim();
      if (!trimmed) {
        return null;
      }
      return `${tacticalBaseUrl}/?search=${encodeURIComponent(trimmed)}`;
    }

    function renderLinkedAssets() {
      if (!linkedList) {
        return;
      }
      linkedList.innerHTML = '';

      const entries = Array.from(linkedMap.values());
      entries.sort((a, b) => {
        const labelA = formatAssetLabel(a).toLowerCase();
        const labelB = formatAssetLabel(b).toLowerCase();
        if (labelA < labelB) {
          return -1;
        }
        if (labelA > labelB) {
          return 1;
        }
        return 0;
      });

      entries.forEach((record) => {
        const item = document.createElement('li');
        item.className = 'ticket-assets-linked__item ticket-assets-linked__item--actions';
        item.setAttribute('data-linked-asset', '');
        const assetIdValue = String(record.asset_id ?? record.id);
        item.setAttribute('data-asset-id', assetIdValue);
        if (record.tactical_asset_id) {
          item.setAttribute('data-tactical-id', record.tactical_asset_id);
        }

        const hiddenInput = document.createElement('input');
        hiddenInput.type = 'hidden';
        hiddenInput.name = 'assetIds';
        hiddenInput.value = assetIdValue;
        if (detailsFormId) {
          hiddenInput.setAttribute('form', detailsFormId);
        }
        item.appendChild(hiddenInput);

        const summary = document.createElement('div');
        summary.className = 'ticket-assets-linked__summary';
        item.appendChild(summary);

        const label = formatAssetLabel(record);
        const displayName = typeof record.name === 'string' && record.name.trim() ? record.name.trim() : label;
        const tacticalUrl = buildTacticalUrl(displayName);
        const nameElement = document.createElement('a');
        nameElement.className = 'ticket-assets-linked__name';
        nameElement.textContent = displayName;
        nameElement.setAttribute('data-linked-asset-name', '');
        nameElement.href = `/assets/${encodeURIComponent(assetIdValue)}`;
        nameElement.target = '_blank';
        nameElement.rel = 'noopener noreferrer';
        if (label && label !== displayName) {
          nameElement.title = label;
        }
        const agentState = Object.prototype.hasOwnProperty.call(rmmAgents, assetIdValue) ? rmmAgents[assetIdValue] : null;
        if (remoteProviders.length && window.MyPortalRmm && window.MyPortalRmm.agentIndicator) {
          summary.appendChild(window.MyPortalRmm.agentIndicator(agentState || 'missing'));
        }
        summary.appendChild(nameElement);

        const metaParts = [];
        if (record.status) {
          const cleanedStatus = record.status
            .split('_')
            .map((segment) => segment.charAt(0).toUpperCase() + segment.slice(1))
            .join(' ');
          metaParts.push(cleanedStatus);
        }
        if (record.last_user) {
          metaParts.push(record.last_user);
        }
        if (metaParts.length) {
          const metaElement = document.createElement('span');
          metaElement.className = 'ticket-assets-linked__meta';
          metaElement.textContent = metaParts.join(' · ');
          summary.appendChild(metaElement);
        }

        const actions = document.createElement('div');
        actions.className = 'ticket-assets-linked__actions';

        if (tacticalUrl) {
          const tacticalAction = document.createElement('a');
          tacticalAction.href = tacticalUrl;
          tacticalAction.target = '_blank';
          tacticalAction.rel = 'noreferrer noopener';
          tacticalAction.className = 'button button--ghost button--icon ticket-assets-linked__action';
          tacticalAction.title = 'Open in Tactical RMM';
          tacticalAction.setAttribute('aria-label', `Open ${displayName} in Tactical RMM`);
          tacticalAction.innerHTML = '<span aria-hidden="true">🖥️</span>';
          actions.appendChild(tacticalAction);
        } else if (tacticalEnabled) {
          const tacticalAction = document.createElement('button');
          tacticalAction.type = 'button';
          tacticalAction.className = 'button button--ghost button--icon ticket-assets-linked__action';
          tacticalAction.disabled = true;
          tacticalAction.setAttribute('aria-disabled', 'true');
          tacticalAction.title = 'Tactical RMM search is not configured';
          tacticalAction.setAttribute('aria-label', `Tactical RMM search is not configured for ${displayName}`);
          tacticalAction.innerHTML = '<span aria-hidden="true">🖥️</span>';
          actions.appendChild(tacticalAction);
        }

        // RustDesk / MeshCentral actions, built by rmm_remote_control.js.
        if (agentState && remoteProviders.length && window.MyPortalRmm && window.MyPortalRmm.assetActions) {
          actions.appendChild(window.MyPortalRmm.assetActions(assetIdValue, displayName, remoteProviders));
        }

        const chatButton = document.createElement('button');
        chatButton.type = 'button';
        chatButton.className = 'button button--ghost button--icon ticket-assets-linked__action';
        chatButton.setAttribute('data-linked-asset-chat', '');
        chatButton.setAttribute('data-asset-name', displayName);
        chatButton.title = 'Open chat';
        chatButton.setAttribute('aria-label', `Open chat with ${displayName}`);
        if (record.tray_device_uid) {
          chatButton.setAttribute('data-device-uid', record.tray_device_uid);
        } else {
          chatButton.disabled = true;
          chatButton.setAttribute('aria-disabled', 'true');
        }
        chatButton.innerHTML = '<span aria-hidden="true">💬</span>';
        actions.appendChild(chatButton);

        const troubleshootButton = document.createElement('button');
        troubleshootButton.type = 'button';
        troubleshootButton.className = 'button button--ghost button--icon ticket-assets-linked__action';
        troubleshootButton.setAttribute('data-linked-asset-troubleshoot', '');
        troubleshootButton.setAttribute('data-asset-id', assetIdValue);
        troubleshootButton.setAttribute('data-asset-name', displayName);
        if (aiOptedOut) {
          troubleshootButton.title = 'AI is turned off for this ticket because the requester opted out';
          troubleshootButton.setAttribute(
            'aria-label',
            `${aiAgentName} unavailable for ${displayName}: the requester opted out of AI`,
          );
        } else {
          troubleshootButton.title = `Run ${aiAgentName} on this asset`;
          troubleshootButton.setAttribute('aria-label', `Run ${aiAgentName} on ${displayName}`);
        }
        if (record.tray_device_uid) {
          troubleshootButton.setAttribute('data-device-uid', record.tray_device_uid);
        }
        if (!record.tray_device_uid || aiOptedOut) {
          troubleshootButton.disabled = true;
          troubleshootButton.setAttribute('aria-disabled', 'true');
        }
        troubleshootButton.innerHTML = '<span aria-hidden="true">🤖</span>';
        actions.appendChild(troubleshootButton);

        const removeButton = document.createElement('button');
        removeButton.type = 'button';
        removeButton.className = 'button button--ghost button--icon ticket-assets-linked__remove';
        removeButton.setAttribute('data-linked-asset-remove', '');
        removeButton.innerHTML = '<span class="visually-hidden">Remove asset</span>×';
        actions.appendChild(removeButton);
        item.appendChild(actions);

        linkedList.appendChild(item);
      });

      if (emptyState) {
        emptyState.hidden = entries.length > 0;
        if (!entries.length) {
          emptyState.textContent = emptyMessage;
        }
      }
    }

    function renderOptions() {
      const placeholder = select.dataset.placeholder || 'Select an asset to link';
      select.innerHTML = '';
      const placeholderOption = document.createElement('option');
      placeholderOption.value = '';
      placeholderOption.textContent = placeholder;
      select.appendChild(placeholderOption);

      let availableCount = 0;
      allOptions.forEach((option) => {
        if (linkedMap.has(option.id)) {
          return;
        }
        const optionElement = document.createElement('option');
        optionElement.value = option.id;
        optionElement.textContent = option.label;
        select.appendChild(optionElement);
        availableCount += 1;
      });

      if (availableCount === 0) {
        select.disabled = true;
        select.setAttribute('aria-disabled', 'true');
      } else {
        select.disabled = false;
        select.removeAttribute('aria-disabled');
      }

      if (!companySelect.value) {
        setHelpState('disabled');
      } else if (!allOptions.length) {
        setHelpState('empty');
      } else if (availableCount === 0) {
        setHelpState('exhausted');
      } else {
        setHelpState('enabled');
      }
    }

    function addLinkedAssetById(assetId) {
      const id = String(assetId || '').trim();
      if (!id || linkedMap.has(id)) {
        return;
      }
      const option = optionLookup.get(id);
      if (!option) {
        return;
      }
      const numericId = Number.parseInt(id, 10);
      linkedMap.set(id, {
        ...option,
        asset_id: Number.isNaN(numericId) ? id : numericId,
      });
      renderLinkedAssets();
      renderOptions();
      document.dispatchEvent(new CustomEvent('ticket:details-autosave'));
    }

    function removeLinkedAssetById(assetId) {
      const id = String(assetId || '').trim();
      if (!id) {
        return;
      }
      if (!linkedMap.has(id)) {
        return;
      }
      linkedMap.delete(id);
      renderLinkedAssets();
      renderOptions();
      document.dispatchEvent(new CustomEvent('ticket:details-autosave'));
    }

    function clearLinkedAssets() {
      if (!linkedMap.size) {
        return;
      }
      linkedMap.clear();
      renderLinkedAssets();
      renderOptions();
    }

    async function fetchAssets(companyId) {
      if (!endpointTemplate || !companyId) {
        return [];
      }
      const endpoint = endpointTemplate.replace('{companyId}', encodeURIComponent(companyId));
      const response = await fetch(endpoint, {
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) {
        throw new Error(`Request failed with status ${response.status}`);
      }
      const payload = await response.json();
      if (!Array.isArray(payload)) {
        return [];
      }
      return payload
        .map((record) => {
          if (!record || typeof record !== 'object') {
            return null;
          }
          return {
            id: record.id,
            label: formatAssetLabel(record),
            name: record.name,
            serial_number: record.serial_number,
            status: record.status,
            last_user: record.last_user,
            tactical_asset_id: record.tactical_asset_id,
            tray_device_uid: record.tray_device_uid,
          };
        })
        .filter((option) => option !== null);
    }

    async function reloadAssets(companyId) {
      if (!companyId) {
        setAvailableOptions([]);
        select.value = '';
        renderOptions();
        return;
      }

      select.disabled = true;
      select.setAttribute('aria-disabled', 'true');
      setHelpState('loading');

      try {
        const assets = await fetchAssets(companyId);
        setAvailableOptions(assets);
        renderOptions();
      } catch (error) {
        console.error('Failed to load company assets', error);
        setAvailableOptions([]);
        renderOptions();
        setHelpState('error');
      } finally {
        if (companySelect.value && allOptions.length) {
          select.disabled = false;
          select.removeAttribute('aria-disabled');
        }
      }
    }

    setAvailableOptions(initialOptions);
    initialLinkedRecords.forEach((record) => {
      const normalised = normaliseLinkedRecord(record);
      if (!normalised) {
        return;
      }
      linkedMap.set(String(normalised.id), normalised);
    });
    initialSelection.forEach((assetId) => {
      const id = String(assetId || '').trim();
      if (!id || linkedMap.has(id)) {
        return;
      }
      const option = optionLookup.get(id);
      if (option) {
        const numericId = Number.parseInt(id, 10);
        linkedMap.set(id, {
          ...option,
          asset_id: Number.isNaN(numericId) ? id : numericId,
        });
      }
    });

    renderLinkedAssets();
    renderOptions();

    if (!companySelect.value) {
      select.disabled = true;
      select.setAttribute('aria-disabled', 'true');
      setHelpState('disabled');
    }

    select.addEventListener('change', () => {
      const selectedId = select.value;
      if (!selectedId) {
        return;
      }
      addLinkedAssetById(selectedId);
      select.value = '';
    });

    if (lookupButton && lookupResults && lookupStatus && lookupOptions && lookupLink) {
      lookupButton.addEventListener('click', async () => {
        lookupResults.hidden = false;
        lookupStatus.textContent = 'Looking up requester assets…';
        lookupOptions.innerHTML = '';
        lookupLink.hidden = true;
        lookupButton.disabled = true;
        try {
          const response = await fetch(lookupButton.dataset.endpoint || '', { headers: { Accept: 'application/json' } });
          if (!response.ok) throw new Error(`Request failed with status ${response.status}`);
          const assets = await response.json();
          assets.forEach((asset) => {
            const option = normaliseOption(asset);
            if (!option || linkedMap.has(option.id)) return;
            optionLookup.set(option.id, option);
            const label = document.createElement('label');
            label.className = 'ticket-assets-lookup__option';
            const checkbox = document.createElement('input');
            checkbox.type = 'checkbox';
            checkbox.value = option.id;
            checkbox.setAttribute('data-requester-asset-choice', '');
            const text = document.createElement('span');
            const reasons = Array.isArray(asset.match_reasons) ? asset.match_reasons.join(' · ') : '';
            text.textContent = reasons ? `${option.label} — ${reasons}` : option.label;
            label.append(checkbox, text);
            lookupOptions.appendChild(label);
          });
          const count = lookupOptions.querySelectorAll('[data-requester-asset-choice]').length;
          lookupStatus.textContent = count ? `${count} matching asset${count === 1 ? '' : 's'} found. Select assets to link.` : 'No assets associated with this requester were found.';
          lookupLink.hidden = count === 0;
        } catch (error) {
          console.error('Failed to look up requester assets', error);
          lookupStatus.textContent = 'Unable to look up requester assets. Please try again.';
        } finally {
          lookupButton.disabled = false;
        }
      });
      lookupLink.addEventListener('click', () => {
        lookupOptions.querySelectorAll('[data-requester-asset-choice]:checked').forEach((choice) => addLinkedAssetById(choice.value));
        lookupResults.hidden = true;
      });
    }

    linkedContainer.addEventListener('click', (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target) {
        return;
      }

      const chatButton = target.closest('[data-linked-asset-chat]');
      if (chatButton) {
        const uid = chatButton.getAttribute('data-device-uid') || '';
        if (!uid) {
          return;
        }
        const assetElement = chatButton.closest('[data-linked-asset]');
        const nameEl = assetElement ? assetElement.querySelector('[data-linked-asset-name]') : null;
        const assetName = (chatButton.getAttribute('data-asset-name') || (nameEl ? nameEl.textContent : '') || 'Asset').trim();
        const ticketLabel = ticketNumber ? `#${ticketNumber}` : 'ticket';
        const chatSubject = [assetName, ticketLabel, ticketSubject].filter(Boolean).join(' - ');
        chatButton.disabled = true;
        fetch(`/api/tray/${encodeURIComponent(uid)}/chat/start`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
            Accept: 'application/json',
          },
          body: JSON.stringify({ subject: chatSubject || 'Helpdesk chat' }),
        })
          .then(async (response) => {
            if (!response.ok) {
              throw new Error(await response.text());
            }
            return response.json();
          })
          .then((data) => {
            if (data.room_id) {
              if (window.__portalToast && typeof window.__portalToast.show === 'function') {
                window.__portalToast.show('Chat created successfully.', { variant: 'success' });
              }
              chatButton.disabled = false;
              return;
            }
            throw new Error('Chat room was not returned.');
          })
          .catch((error) => {
            console.error('Failed to open tray chat', error);
            window.MyPortalUI.notify(`Failed to open chat: ${error.message || 'Unknown error'}`);
            chatButton.disabled = false;
          });
        return;
      }

      const troubleshootButton = target.closest('[data-linked-asset-troubleshoot]');
      if (troubleshootButton) {
        const uid = troubleshootButton.getAttribute('data-device-uid') || '';
        if (!uid || troubleshootButton.disabled) {
          return;
        }
        const assetId = troubleshootButton.getAttribute('data-asset-id') || '';
        const assetName = (troubleshootButton.getAttribute('data-asset-name') || 'asset').trim();
        const ticketId = getTicketIdFromPath();
        if (!assetId || !ticketId) {
          return;
        }
        const showToast = (message, variant) => {
          if (window.__portalToast && typeof window.__portalToast.show === 'function') {
            window.__portalToast.show(message, { variant });
            return true;
          }
          return false;
        };
        troubleshootButton.disabled = true;
        fetch(`/api/tickets/${encodeURIComponent(ticketId)}/assets/${encodeURIComponent(assetId)}/troubleshoot`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
            Accept: 'application/json',
          },
          body: JSON.stringify({}),
        })
          .then(async (response) => {
            if (!response.ok) {
              throw new Error(await getApiErrorMessage(response, `Unable to start ${aiAgentName} for ${assetName}.`));
            }
            return response.json();
          })
          .then((data) => {
            const message = data.status === 'started'
              ? `${aiAgentName} started for ${assetName}. Articles, recommended steps and any log analysis will be posted to this ticket as internal notes.`
              : data.delivered
                ? `${aiAgentName} started on ${assetName}. Progress and the result will be posted to this ticket as internal notes.`
                : `${aiAgentName} queued for ${assetName}. It will start when the device next checks in; progress will be posted as internal notes.`;
            if (!showToast(message, 'success')) {
              window.MyPortalUI.notify(message);
            }
            troubleshootButton.disabled = false;
          })
          .catch((error) => {
            console.error(`Failed to start ${aiAgentName}`, error);
            const message = `Failed to start ${aiAgentName}: ${error.message || 'Unknown error'}`;
            if (!showToast(message, 'error')) {
              window.MyPortalUI.notify(message);
            }
            troubleshootButton.disabled = false;
          });
        return;
      }

      const removeButton = target.closest('[data-linked-asset-remove]');
      if (removeButton) {
        const parent = removeButton.closest('[data-linked-asset]');
        if (!parent) {
          return;
        }
        const assetId = parent.getAttribute('data-asset-id');
        removeLinkedAssetById(assetId);
      }
    });

    companySelect.addEventListener('change', () => {
      const companyId = companySelect.value;
      if (!companyId) {
        currentCompanyId = '';
        clearLinkedAssets();
        select.value = '';
        setAvailableOptions([]);
        renderOptions();
        return;
      }
      if (companyId !== currentCompanyId) {
        currentCompanyId = companyId;
        clearLinkedAssets();
      }
      reloadAssets(companyId);
    });
  }

  function initialiseRequesterSelector() {
    const companySelect = document.getElementById('ticket-company-detail');
    if (!(companySelect instanceof HTMLSelectElement)) {
      return;
    }

    const requesterSelect = document.querySelector('[data-ticket-requester-select]');
    if (!(requesterSelect instanceof HTMLSelectElement)) {
      return;
    }

    const helpElement = document.querySelector('[data-ticket-requester-help]');

    function setRequesterHelpState(state) {
      if (!helpElement) {
        return;
      }
      if (state === 'disabled') {
        helpElement.textContent = helpElement.dataset.helpDisabled || 'Link a company before selecting a requester.';
        helpElement.removeAttribute('hidden');
      } else if (state === 'empty') {
        helpElement.textContent = helpElement.dataset.helpEmpty || 'No enabled staff members are available for the linked company.';
        helpElement.removeAttribute('hidden');
      } else {
        helpElement.textContent = '';
        helpElement.setAttribute('hidden', '');
      }
    }

    async function reloadRequesterOptions(companyId) {
      requesterSelect.value = '';
      Array.from(requesterSelect.options).forEach((opt) => {
        if (opt.value !== '') {
          opt.remove();
        }
      });

      if (!companyId) {
        requesterSelect.disabled = true;
        requesterSelect.setAttribute('aria-disabled', 'true');
        setRequesterHelpState('disabled');
        return;
      }

      try {
        const response = await fetch(`/api/companies/${encodeURIComponent(companyId)}/staff-users`, {
          credentials: 'same-origin',
        });
        if (!response.ok) {
          setRequesterHelpState('empty');
          return;
        }
        const users = await response.json();
        if (!Array.isArray(users) || users.length === 0) {
          requesterSelect.disabled = false;
          requesterSelect.removeAttribute('aria-disabled');
          setRequesterHelpState('empty');
          return;
        }
        users.forEach((user) => {
          if (!user || !user.id || !user.email) {
            return;
          }
          const option = document.createElement('option');
          option.value = user.requester_value || (user.user_id ? `user:${user.user_id}` : `staff:${user.staff_id || user.id}`);
          const fullName = `${user.first_name || ''} ${user.last_name || ''}`.trim();
          option.textContent = fullName ? `${fullName} (${user.email})` : user.email;
          requesterSelect.appendChild(option);
        });
        requesterSelect.disabled = false;
        requesterSelect.removeAttribute('aria-disabled');
        setRequesterHelpState('hidden');
      } catch (_err) {
        setRequesterHelpState('empty');
      }
    }

    companySelect.addEventListener('change', () => {
      reloadRequesterOptions(companySelect.value);
    });
  }

  function initialiseReplyTroubleshooting() {
    const modal = document.getElementById('reply-troubleshoot-modal');
    const timeline = document.querySelector('[data-ticket-timeline]');
    if (!modal || !timeline) return;
    const form = modal.querySelector('[data-reply-troubleshoot-form]');
    const assetSelect = document.getElementById('reply-troubleshoot-asset');
    const feedback = document.getElementById('reply-troubleshoot-feedback');
    const error = modal.querySelector('[data-reply-troubleshoot-error]');
    const submit = modal.querySelector('[data-reply-troubleshoot-submit]');
    let trigger = null;
    let replyId = null;
    let pending = false;
    function setError(message) {
      error.textContent = message;
      error.hidden = !message;
    }
    function close() {
      if (pending) return;
      modal.hidden = true;
      modal.classList.remove('is-visible');
      document.removeEventListener('keydown', onKeydown);
      if (trigger) trigger.focus();
      trigger = null;
      replyId = null;
      form.reset();
    }
    function onKeydown(event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
      } else if (event.key === 'Tab') {
        const elements = Array.from(modal.querySelectorAll('button:not([disabled]), select:not([disabled]), textarea:not([disabled])'));
        const first = elements[0];
        const last = elements[elements.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    }
    timeline.addEventListener('click', (event) => {
      const button = event.target.closest('[data-reply-troubleshoot]');
      if (!button || button.disabled || pending) return;
      trigger = button;
      replyId = button.closest('[data-ticket-reply]').getAttribute('data-reply-id');
      assetSelect.replaceChildren();
      document.querySelectorAll('[data-linked-asset-troubleshoot]').forEach((asset) => {
        if (asset.disabled || !asset.dataset.deviceUid) return;
        const option = document.createElement('option');
        option.value = asset.dataset.assetId;
        option.textContent = asset.dataset.assetName || `Asset ${option.value}`;
        assetSelect.appendChild(option);
      });
      submit.disabled = !assetSelect.options.length;
      setError(assetSelect.options.length ? '' : 'Link an asset with an active tray device to continue troubleshooting.');
      modal.hidden = false;
      modal.classList.add('is-visible');
      document.addEventListener('keydown', onKeydown);
      (assetSelect.options.length > 1 ? assetSelect : feedback).focus();
    });
    modal.querySelectorAll('[data-troubleshoot-close]').forEach((button) => button.addEventListener('click', close));
    modal.addEventListener('click', (event) => { if (event.target === modal) close(); });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (pending || !replyId || !assetSelect.value) return;
      pending = true;
      submit.disabled = true;
      submit.textContent = 'Starting…';
      form.setAttribute('aria-busy', 'true');
      setError('');
      try {
        const ticketId = timeline.getAttribute('data-ticket-id');
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/replies/${encodeURIComponent(replyId)}/troubleshoot`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': getCsrfToken(), Accept: 'application/json' },
          body: JSON.stringify({ asset_id: Number(assetSelect.value), context: feedback.value.trim() || null }),
        });
        if (!response.ok) throw new Error(await getApiErrorMessage(response, 'Unable to continue AI troubleshooting.'));
        pending = false;
        close();
        const message = 'Read-only AI follow-up started. Results will appear as internal ticket notes.';
        if (window.__portalToast && typeof window.__portalToast.show === 'function') {
          window.__portalToast.show(message, { variant: 'success' });
        } else {
          window.MyPortalUI.notify(message);
        }
      } catch (err) {
        setError(err.message || 'Unable to continue AI troubleshooting.');
      } finally {
        pending = false;
        submit.disabled = false;
        submit.textContent = 'Continue troubleshooting';
        form.removeAttribute('aria-busy');
      }
    });
  }

  function initialiseReplyTimeEditing() {
    const modal = document.getElementById('reply-time-modal');
    const timeline = document.querySelector('[data-ticket-timeline]');
    if (!modal || !timeline) {
      return;
    }

    const ticketId = timeline.getAttribute('data-ticket-id');
    const form = modal.querySelector('[data-reply-time-form]');
    const minutesInput = modal.querySelector('[data-reply-time-minutes]');
    const billableCheckbox = modal.querySelector('[data-reply-time-billable]');
    const labourSelect = modal.querySelector('[data-reply-time-labour]');
    const errorMessage = modal.querySelector('[data-reply-time-error]');
    const submitButton = modal.querySelector('[data-reply-time-submit]');
    const triggers = document.querySelectorAll('[data-reply-edit]');
    if (
      !form ||
      !minutesInput ||
      !billableCheckbox ||
      !errorMessage ||
      !submitButton ||
      !labourSelect ||
      !triggers.length
    ) {
      return;
    }

    const focusableSelector =
      'a[href], button:not([disabled]), textarea, input:not([type="hidden"]):not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
    let activeTrigger = null;
    let activeReply = null;

    function setError(message) {
      if (!errorMessage) {
        return;
      }
      if (message) {
        errorMessage.textContent = message;
        errorMessage.hidden = false;
      } else {
        errorMessage.textContent = '';
        errorMessage.hidden = true;
      }
    }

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
      const [first] = getFocusableElements();
      if (first && typeof first.focus === 'function') {
        first.focus();
      }
    }

    function closeModal() {
      modal.classList.remove('is-visible');
      modal.hidden = true;
      modal.setAttribute('aria-hidden', 'true');
      document.removeEventListener('keydown', handleKeydown);
      setError('');
      if (activeTrigger && typeof activeTrigger.focus === 'function') {
        activeTrigger.focus();
      }
      activeTrigger = null;
      activeReply = null;
      form.reset();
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
      const current = document.activeElement;
      if (event.shiftKey) {
        if (current === first) {
          event.preventDefault();
          last.focus();
        }
      } else if (current === last) {
        event.preventDefault();
        first.focus();
      }
    }

    function openModal(trigger, replyArticle) {
      activeTrigger = trigger instanceof HTMLElement ? trigger : null;
      activeReply = replyArticle;
      modal.hidden = false;
      modal.classList.add('is-visible');
      modal.setAttribute('aria-hidden', 'false');
      document.addEventListener('keydown', handleKeydown);
      focusFirstElement();
    }

    function updateReplyDisplay(replyArticle, minutes, billable, summary, labourTypeId, labourTypeName) {
      if (!replyArticle) {
        return;
      }
      replyArticle.dataset.replyMinutes = typeof minutes === 'number' ? String(minutes) : '';
      replyArticle.dataset.replyBillable = billable ? 'true' : 'false';
      const billableToggle = replyArticle.querySelector('[data-reply-billable-toggle]');
      if (billableToggle) {
        billableToggle.value = billable ? 'nonbillable' : 'billable';
        billableToggle.textContent = billable ? 'Un-mark billable' : 'Mark billable';
      }
      replyArticle.dataset.replyLabour =
        typeof labourTypeId === 'number' && !Number.isNaN(labourTypeId) && labourTypeId > 0
          ? String(labourTypeId)
          : '';
      const summaryElement = replyArticle.querySelector('[data-reply-time-summary]');
      if (summaryElement) {
        const text = summary || formatTimeSummary(minutes, billable, labourTypeName);
        renderTimeSummary(summaryElement, minutes, billable, labourTypeName, text);
      }
    }

    triggers.forEach((button) => {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        if (!ticketId) {
          return;
        }
        const replyArticle = button.closest('[data-ticket-reply]');
        if (!(replyArticle instanceof HTMLElement)) {
          return;
        }
        const minutesValue = replyArticle.getAttribute('data-reply-minutes') || '';
        const billableValue = replyArticle.getAttribute('data-reply-billable') === 'true';
        const labourValue = replyArticle.getAttribute('data-reply-labour') || '';
        minutesInput.value = minutesValue;
        billableCheckbox.checked = billableValue;
        labourSelect.value = labourValue;
        setError('');
        openModal(button.closest('[data-history-menu]')?.querySelector('summary') || button, replyArticle);
      });
    });

    modal.addEventListener('click', (event) => {
      if (event.target === modal) {
        closeModal();
      }
    });

    modal.querySelectorAll('[data-modal-close]').forEach((button) => {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        closeModal();
      });
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!ticketId || !(activeReply instanceof HTMLElement)) {
        setError('Unable to determine which reply to update.');
        return;
      }
      const replyId = activeReply.getAttribute('data-reply-id');
      if (!replyId) {
        setError('Unable to determine which reply to update.');
        return;
      }

      const rawMinutes = minutesInput.value.trim();
      const labourValue = labourSelect.value.trim();
      let minutes = null;
      if (rawMinutes !== '') {
        const parsed = Number.parseInt(rawMinutes, 10);
        if (Number.isNaN(parsed)) {
          setError('Enter minutes as a whole number.');
          return;
        }
        if (parsed < 0) {
          setError('Minutes cannot be negative.');
          return;
        }
        if (parsed > 1440) {
          setError('Minutes cannot exceed 1440.');
          return;
        }
        minutes = parsed;
      }

      const isBillable = billableCheckbox.checked;
      let labourTypeId = null;
      if (labourValue !== '') {
        const parsedLabour = Number.parseInt(labourValue, 10);
        if (Number.isNaN(parsedLabour) || parsedLabour <= 0) {
          setError('Select a valid labour type.');
          return;
        }
        labourTypeId = parsedLabour;
      }
      const csrfToken = getCsrfToken();
      const headers = {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      };
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }

      const previousMinutes = parseMinutesValue(activeReply.getAttribute('data-reply-minutes'));
      const previousBillable = activeReply.getAttribute('data-reply-billable') === 'true';

      submitButton.disabled = true;
      submitButton.setAttribute('aria-busy', 'true');
      setError('');

      try {
        const response = await fetch(`/api/tickets/${ticketId}/replies/${replyId}`, {
          method: 'PATCH',
          credentials: 'same-origin',
          headers,
          body: JSON.stringify({
            minutes_spent: minutes,
            is_billable: isBillable,
            labour_type_id: labourTypeId,
          }),
        });

        if (!response.ok) {
          let detail = `${response.status} ${response.statusText}`;
          try {
            const payload = await response.json();
            if (payload && payload.detail) {
              detail = Array.isArray(payload.detail)
                ? payload.detail.map((entry) => entry.msg || entry).join(', ')
                : payload.detail;
            }
          } catch (error) {
            /* ignore parse errors */
          }
          throw new Error(detail);
        }

        const data = await response.json();
        const replyData = data && data.reply ? data.reply : null;
        if (!replyData) {
          throw new Error('No reply data returned.');
        }
        const updatedMinutes =
          typeof replyData.minutes_spent === 'number' ? replyData.minutes_spent : null;
        const updatedBillable = Boolean(replyData.is_billable);
        const summaryText = typeof replyData.time_summary === 'string' ? replyData.time_summary : '';
        const updatedLabourId =
          typeof replyData.labour_type_id === 'number' && replyData.labour_type_id > 0
            ? replyData.labour_type_id
            : null;
        const labourName =
          typeof replyData.labour_type_name === 'string' ? replyData.labour_type_name : '';

        updateReplyDisplay(
          activeReply,
          updatedMinutes,
          updatedBillable,
          summaryText,
          updatedLabourId,
          labourName,
        );
        adjustTimeTotals(previousMinutes, previousBillable, updatedMinutes, updatedBillable);
        closeModal();
      } catch (error) {
        const message = error instanceof Error ? error.message : 'Unable to update time entry.';
        setError(message);
      } finally {
        submitButton.disabled = false;
        submitButton.removeAttribute('aria-busy');
      }
    });
  }

  function initialiseTaskManagement() {
    const taskLists = document.querySelectorAll('[data-task-list]');
    if (!taskLists.length) {
      return;
    }

    taskLists.forEach((taskList) => {
      const ticketId = taskList.dataset.ticketId;
      if (!ticketId) {
        return;
      }

      const card = taskList.closest('[data-ticket-tasks-card]');
      const emptyMessage = card ? card.querySelector('[data-tasks-empty]') : null;
      const addButton = card ? card.querySelector('[data-add-task-button]') : null;
      const countBadge = card ? card.querySelector('[data-tasks-count-badge]') : null;

      async function loadTasks() {
        try {
          const response = await fetch(`/api/tickets/${ticketId}/tasks`, {
            headers: { Accept: 'application/json' },
            credentials: 'same-origin',
          });
          if (!response.ok) {
            throw new Error('Failed to load tasks');
          }
          const data = await response.json();
          renderTasks(data.items || []);
        } catch (error) {
          console.error('Failed to load tasks', error);
        }
      }

      function renderTasks(tasks) {
        taskList.innerHTML = '';
        if (!tasks || !tasks.length) {
          if (emptyMessage) {
            emptyMessage.hidden = false;
          }
          updateTaskCount(0, 0);
          return;
        }
        if (emptyMessage) {
          emptyMessage.hidden = true;
        }
        tasks.forEach((task) => {
          const li = createTaskElement(task);
          taskList.appendChild(li);
        });
        
        // Update task count badge
        const incompleteCount = tasks.filter(task => !task.is_completed).length;
        updateTaskCount(incompleteCount, tasks.length);
      }

      function updateTaskCount(incompleteCount, totalCount) {
        if (!countBadge) {
          return;
        }
        if (totalCount === 0) {
          countBadge.hidden = true;
          countBadge.textContent = '';
        } else if (incompleteCount > 0) {
          countBadge.hidden = false;
          countBadge.textContent = `(${incompleteCount})`;
        } else {
          countBadge.hidden = true;
          countBadge.textContent = '';
        }
      }

      function createTaskElement(task) {
        const li = document.createElement('li');
        li.className = 'task-list__item';
        li.dataset.taskId = task.id;

        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.className = 'task-list__checkbox';
        checkbox.checked = task.is_completed || false;
        checkbox.addEventListener('change', () => handleTaskToggle(task.id, checkbox.checked));

        const label = document.createElement('span');
        label.className = 'task-list__label';
        label.textContent = task.task_name || '';
        if (task.is_completed) {
          label.classList.add('task-list__label--completed');
        }

        const actions = document.createElement('div');
        actions.className = 'task-list__actions';

        const linkedTicketId = task.linked_ticket_id ? Number(task.linked_ticket_id) : null;
        const linkedButton = document.createElement('button');
        linkedButton.type = 'button';
        linkedButton.className = 'button button--ghost button--icon button--small';
        if (linkedTicketId) {
          linkedButton.innerHTML = '🎫';
          linkedButton.title = `Open linked ticket #${linkedTicketId}`;
          linkedButton.setAttribute('aria-label', `Open linked ticket #${linkedTicketId}`);
          linkedButton.addEventListener('click', () => {
            window.open(`/admin/tickets/${linkedTicketId}`, '_blank', 'noopener,noreferrer');
          });
        } else {
          linkedButton.innerHTML = '🔗';
          linkedButton.title = 'Create a linked ticket for this task';
          linkedButton.setAttribute('aria-label', 'Create linked ticket');
          linkedButton.addEventListener('click', () => handleCreateLinkedTicket(task, linkedButton));
        }

        const editButton = document.createElement('button');
        editButton.type = 'button';
        editButton.className = 'button button--ghost button--icon button--small';
        editButton.setAttribute('aria-label', 'Edit task');
        editButton.innerHTML = '✎';
        editButton.addEventListener('click', () => handleEditTask(task));

        const deleteButton = document.createElement('button');
        deleteButton.type = 'button';
        deleteButton.className = 'button button--ghost button--icon button--small';
        deleteButton.setAttribute('aria-label', 'Delete task');
        deleteButton.innerHTML = '×';
        deleteButton.addEventListener('click', () => handleDeleteTask(task.id));

        actions.appendChild(linkedButton);
        actions.appendChild(editButton);
        actions.appendChild(deleteButton);

        li.appendChild(checkbox);
        li.appendChild(label);
        li.appendChild(actions);

        return li;
      }

      async function handleTaskToggle(taskId, isCompleted) {
        const csrfToken = getCsrfToken();
        const headers = {
          'Content-Type': 'application/json',
          Accept: 'application/json',
        };
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }

        try {
          const response = await fetch(`/api/tickets/${ticketId}/tasks/${taskId}`, {
            method: 'PUT',
            credentials: 'same-origin',
            headers,
            body: JSON.stringify({ isCompleted }),
          });
          if (!response.ok) {
            throw new Error('Failed to update task');
          }
          await loadTasks();
        } catch (error) {
          console.error('Failed to update task', error);
          await loadTasks();
        }
      }

      async function handleEditTask(task) {
        const newName = await window.MyPortalUI.ask({ title: 'Rename task', label: 'Task name', value: task.task_name, maxLength: 255 });
        if (!newName || newName.trim() === '' || newName === task.task_name) {
          return;
        }

        const csrfToken = getCsrfToken();
        const headers = {
          'Content-Type': 'application/json',
          Accept: 'application/json',
        };
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }

        try {
          const response = await fetch(`/api/tickets/${ticketId}/tasks/${task.id}`, {
            method: 'PUT',
            credentials: 'same-origin',
            headers,
            body: JSON.stringify({ taskName: newName.trim() }),
          });
          if (!response.ok) {
            throw new Error('Failed to update task');
          }
          await loadTasks();
        } catch (error) {
          console.error('Failed to update task', error);
          window.MyPortalUI.notify('Failed to update task. Please try again.');
        }
      }

      async function handleDeleteTask(taskId) {
        if (!confirm('Delete this task? This cannot be undone.')) {
          return;
        }

        const csrfToken = getCsrfToken();
        const headers = { Accept: 'application/json' };
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }

        try {
          const response = await fetch(`/api/tickets/${ticketId}/tasks/${taskId}`, {
            method: 'DELETE',
            credentials: 'same-origin',
            headers,
          });
          if (!response.ok) {
            throw new Error('Failed to delete task');
          }
          await loadTasks();
        } catch (error) {
          console.error('Failed to delete task', error);
          window.MyPortalUI.notify('Failed to delete task. Please try again.');
        }
      }

      async function handleCreateLinkedTicket(task, button) {
        const csrfToken = getCsrfToken();
        const headers = { Accept: 'application/json' };
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }
        if (button) {
          button.disabled = true;
        }

        try {
          const response = await fetch(
            `/api/tickets/${ticketId}/tasks/${task.id}/linked-ticket`,
            {
              method: 'POST',
              credentials: 'same-origin',
              headers,
            },
          );
          if (!response.ok) {
            throw new Error('Failed to create linked ticket');
          }
          const data = await response.json();
          const url = data.admin_url || `/admin/tickets/${data.ticket_id}`;
          window.open(url, '_blank', 'noopener,noreferrer');
          await loadTasks();
        } catch (error) {
          console.error('Failed to create linked ticket', error);
          window.MyPortalUI.notify('Failed to create linked ticket. Please try again.');
        } finally {
          if (button) {
            button.disabled = false;
          }
        }
      }

      async function handleAddTask() {
        const taskName = await window.MyPortalUI.ask({ title: 'Add task', label: 'Task name', confirmLabel: 'Add task', maxLength: 255 });
        if (!taskName || taskName.trim() === '') {
          return;
        }

        const csrfToken = getCsrfToken();
        const headers = {
          'Content-Type': 'application/json',
          Accept: 'application/json',
        };
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }

        try {
          const response = await fetch(`/api/tickets/${ticketId}/tasks`, {
            method: 'POST',
            credentials: 'same-origin',
            headers,
            body: JSON.stringify({ taskName: taskName.trim(), sortOrder: 0 }),
          });
          if (!response.ok) {
            throw new Error('Failed to create task');
          }
          await loadTasks();
        } catch (error) {
          console.error('Failed to create task', error);
          window.MyPortalUI.notify('Failed to create task. Please try again.');
        }
      }

      if (addButton) {
        addButton.addEventListener('click', (event) => {
          event.preventDefault();
          event.stopPropagation();
          handleAddTask();
        });
      }

      loadTasks();
    });
  }

  function initialiseCallRecordingTimeEditing() {
    const modal = document.getElementById('recording-time-modal');
    const timeline = document.querySelector('[data-ticket-timeline]');
    if (!modal || !timeline) {
      return;
    }

    const ticketId = timeline.getAttribute('data-ticket-id');
    const form = modal.querySelector('[data-recording-time-form]');
    const minutesInput = modal.querySelector('[data-recording-time-minutes]');
    const billableCheckbox = modal.querySelector('[data-recording-time-billable]');
    const labourSelect = modal.querySelector('[data-recording-time-labour]');
    const errorMessage = modal.querySelector('[data-recording-time-error]');
    const submitButton = modal.querySelector('[data-recording-time-submit]');
    const triggers = document.querySelectorAll('[data-recording-edit]');
    if (
      !form ||
      !minutesInput ||
      !billableCheckbox ||
      !errorMessage ||
      !submitButton ||
      !labourSelect ||
      !triggers.length
    ) {
      return;
    }

    const focusableSelector =
      'a[href], button:not([disabled]), textarea, input:not([type="hidden"]):not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
    let activeTrigger = null;
    let activeRecording = null;

    function setError(message) {
      if (!errorMessage) {
        return;
      }
      if (message) {
        errorMessage.textContent = message;
        errorMessage.hidden = false;
      } else {
        errorMessage.textContent = '';
        errorMessage.hidden = true;
      }
    }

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
      const [first] = getFocusableElements();
      if (first && typeof first.focus === 'function') {
        first.focus();
      }
    }

    function closeModal() {
      modal.classList.remove('is-visible');
      modal.hidden = true;
      modal.setAttribute('aria-hidden', 'true');
      document.removeEventListener('keydown', handleKeydown);
      setError('');
      if (activeTrigger && typeof activeTrigger.focus === 'function') {
        activeTrigger.focus();
      }
      activeTrigger = null;
      activeRecording = null;
      form.reset();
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
      const current = document.activeElement;
      if (event.shiftKey) {
        if (current === first) {
          event.preventDefault();
          last.focus();
        }
      } else if (current === last) {
        event.preventDefault();
        first.focus();
      }
    }

    function openModal(trigger, recordingArticle) {
      activeTrigger = trigger instanceof HTMLElement ? trigger : null;
      activeRecording = recordingArticle;
      modal.hidden = false;
      modal.classList.add('is-visible');
      modal.setAttribute('aria-hidden', 'false');
      document.addEventListener('keydown', handleKeydown);
      focusFirstElement();
    }

    function updateRecordingDisplay(recordingArticle, minutes, billable, summary, labourTypeId, labourTypeName) {
      if (!recordingArticle) {
        return;
      }
      recordingArticle.dataset.recordingMinutes = typeof minutes === 'number' ? String(minutes) : '';
      recordingArticle.dataset.recordingBillable = billable ? 'true' : 'false';
      recordingArticle.dataset.recordingLabour =
        typeof labourTypeId === 'number' && !Number.isNaN(labourTypeId) && labourTypeId > 0
          ? String(labourTypeId)
          : '';
      const summaryElement = recordingArticle.querySelector('[data-recording-time-summary]');
      if (summaryElement) {
        const text = summary || formatTimeSummary(minutes, billable, labourTypeName);
        renderTimeSummary(summaryElement, minutes, billable, labourTypeName, text);
      }
    }

    triggers.forEach((button) => {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        if (!ticketId) {
          return;
        }
        const recordingArticle = button.closest('[data-call-recording]');
        if (!(recordingArticle instanceof HTMLElement)) {
          return;
        }
        const minutesValue = recordingArticle.getAttribute('data-recording-minutes') || '';
        const billableValue = recordingArticle.getAttribute('data-recording-billable') === 'true';
        const labourValue = recordingArticle.getAttribute('data-recording-labour') || '';
        minutesInput.value = minutesValue;
        billableCheckbox.checked = billableValue;
        labourSelect.value = labourValue;
        setError('');
        openModal(button.closest('[data-history-menu]')?.querySelector('summary') || button, recordingArticle);
      });
    });

    modal.addEventListener('click', (event) => {
      if (event.target === modal) {
        closeModal();
      }
    });

    modal.querySelectorAll('[data-modal-close]').forEach((button) => {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        closeModal();
      });
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!ticketId || !(activeRecording instanceof HTMLElement)) {
        setError('Unable to determine which call recording to update.');
        return;
      }
      const recordingId = activeRecording.getAttribute('data-recording-id');
      if (!recordingId) {
        setError('Unable to determine which call recording to update.');
        return;
      }

      const rawMinutes = minutesInput.value.trim();
      const labourValue = labourSelect.value.trim();
      let minutes = null;
      if (rawMinutes !== '') {
        const parsed = Number.parseInt(rawMinutes, 10);
        if (Number.isNaN(parsed)) {
          setError('Enter minutes as a whole number.');
          return;
        }
        if (parsed < 0) {
          setError('Minutes cannot be negative.');
          return;
        }
        if (parsed > 1440) {
          setError('Minutes cannot exceed 1440.');
          return;
        }
        minutes = parsed;
      }

      const isBillable = billableCheckbox.checked;
      let labourTypeId = null;
      if (labourValue !== '') {
        const parsedLabour = Number.parseInt(labourValue, 10);
        if (Number.isNaN(parsedLabour) || parsedLabour <= 0) {
          setError('Select a valid labour type.');
          return;
        }
        labourTypeId = parsedLabour;
      }
      const csrfToken = getCsrfToken();
      const headers = {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      };
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }

      const previousMinutes = parseMinutesValue(activeRecording.getAttribute('data-recording-minutes'));
      const previousBillable = activeRecording.getAttribute('data-recording-billable') === 'true';

      submitButton.disabled = true;
      submitButton.setAttribute('aria-busy', 'true');
      setError('');

      try {
        const response = await fetch(`/api/call-recordings/${recordingId}`, {
          method: 'PUT',
          credentials: 'same-origin',
          headers,
          body: JSON.stringify({
            minutesSpent: minutes,
            isBillable: isBillable,
            labourTypeId: labourTypeId,
          }),
        });

        if (!response.ok) {
          let detail = `${response.status} ${response.statusText}`;
          try {
            const payload = await response.json();
            if (payload && payload.detail) {
              detail = Array.isArray(payload.detail)
                ? payload.detail.map((entry) => entry.msg || entry).join(', ')
                : payload.detail;
            }
          } catch (error) {
            /* ignore parse errors */
          }
          throw new Error(detail);
        }

        const data = await response.json();
        if (!data) {
          throw new Error('No recording data returned.');
        }
        const updatedMinutes =
          typeof data.minutes_spent === 'number' ? data.minutes_spent : null;
        const updatedBillable = Boolean(data.is_billable);
        
        // Format the time summary manually since the API doesn't return it
        const labourName = typeof data.labour_type_name === 'string' ? data.labour_type_name : '';
        const summaryText = formatTimeSummary(updatedMinutes, updatedBillable, labourName);
        
        const updatedLabourId =
          typeof data.labour_type_id === 'number' && data.labour_type_id > 0
            ? data.labour_type_id
            : null;

        updateRecordingDisplay(
          activeRecording,
          updatedMinutes,
          updatedBillable,
          summaryText,
          updatedLabourId,
          labourName,
        );
        adjustTimeTotals(previousMinutes, previousBillable, updatedMinutes, updatedBillable);
        closeModal();
      } catch (error) {
        const message = error instanceof Error ? error.message : 'Unable to update time entry.';
        setError(message);
      } finally {
        submitButton.disabled = false;
        submitButton.removeAttribute('aria-busy');
      }
    });
  }

  function initialiseWatcherManagement() {
    const container = document.querySelector('[data-watchers-container]');
    if (!container) {
      return;
    }

    const selectElement = container.querySelector('[data-watcher-select]');
    const addButton = container.querySelector('[data-add-watcher]');
    const emailInput = container.querySelector('[data-watcher-email-input]');
    const addEmailButton = container.querySelector('[data-add-watcher-email]');
    const watchersList = container.querySelector('[data-watchers-list]');
    const emptyMessage = container.querySelector('[data-watchers-empty]');

    if (!selectElement || !addButton || !watchersList) {
      return;
    }

    const ticketId = getTicketIdFromPath();
    if (!ticketId) {
      return;
    }

    // Enable/disable add button based on selection
    selectElement.addEventListener('change', () => {
      addButton.disabled = !selectElement.value;
    });

    // Enable/disable email add button based on input
    if (emailInput && addEmailButton) {
      emailInput.addEventListener('input', () => {
        const email = emailInput.value.trim();
        addEmailButton.disabled = !email || !email.includes('@');
      });
    }

    // Handle add watcher by user ID
    addButton.addEventListener('click', async () => {
      const watcherValue = selectElement.value;
      if (!watcherValue) {
        return;
      }

      const selectedOption = selectElement.options[selectElement.selectedIndex];
      const watcherKind = selectedOption.dataset.watcherKind || 'user';
      const userEmail = selectedOption.textContent || '';
      const watcherUrl = watcherKind === 'email'
        ? `/api/tickets/${ticketId}/watchers/email?email=${encodeURIComponent(watcherValue)}`
        : `/api/tickets/${ticketId}/watchers/${watcherValue}`;

      addButton.disabled = true;
      addButton.setAttribute('aria-busy', 'true');

      try {
        const csrfToken = getCsrfToken();
        const response = await fetch(watcherUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': csrfToken,
          },
        });

        if (!response.ok) {
          throw new Error(await getApiErrorMessage(response, 'Failed to add watcher'));
        }

        // Remove the option from select
        selectedOption.remove();
        selectElement.value = '';

        // Add to watchers list
        addWatcherToList(
          watcherKind === 'user' ? watcherValue : null,
          userEmail,
          watcherKind === 'email' ? watcherValue : null,
        );
      } catch (error) {
        console.error('Failed to add watcher:', error);
        window.MyPortalUI.notify(error instanceof Error ? error.message : 'Failed to add watcher');
      } finally {
        addButton.disabled = !selectElement.value;
        addButton.removeAttribute('aria-busy');
      }
    });

    // Handle add watcher by email
    if (emailInput && addEmailButton) {
      addEmailButton.addEventListener('click', async () => {
        const email = emailInput.value.trim();
        if (!email || !email.includes('@')) {
          return;
        }

        addEmailButton.disabled = true;
        addEmailButton.setAttribute('aria-busy', 'true');

        try {
          const csrfToken = getCsrfToken();
          const response = await fetch(`/api/tickets/${ticketId}/watchers/email?email=${encodeURIComponent(email)}`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRF-Token': csrfToken,
            },
          });

          if (!response.ok) {
            throw new Error(await getApiErrorMessage(response, 'Failed to add watcher'));
          }

          // Clear the input
          emailInput.value = '';

          // Add to watchers list
          addWatcherToList(null, email, email);
        } catch (error) {
          console.error('Failed to add watcher by email:', error);
          window.MyPortalUI.notify(error instanceof Error ? error.message : 'Failed to add watcher');
        } finally {
          addEmailButton.disabled = true;
          addEmailButton.removeAttribute('aria-busy');
        }
      });

      // Handle Enter key in email input
      emailInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !addEmailButton.disabled) {
          e.preventDefault();
          addEmailButton.click();
        }
      });
    }

    // Helper function to add watcher to list
    function addWatcherToList(userId, displayText, watcherEmail) {
      const listItem = document.createElement('li');
      listItem.className = 'list__item';
      listItem.setAttribute('data-watcher-item', '');
      if (userId) {
        listItem.setAttribute('data-user-id', userId);
      }
      if (watcherEmail) {
        listItem.setAttribute('data-watcher-email', watcherEmail);
      }

      const now = new Date();
      const formattedDate = now.toLocaleString('en-CA', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).replace(',', '');

      // Create elements safely without using innerHTML
      const itemContainer = document.createElement('div');
      itemContainer.style.display = 'flex';
      itemContainer.style.alignItems = 'center';
      itemContainer.style.justifyContent = 'space-between';

      const infoContainer = document.createElement('div');
      
      const emailStrong = document.createElement('strong');
      emailStrong.textContent = displayText;
      
      const metaDiv = document.createElement('div');
      metaDiv.className = 'list__meta';
      metaDiv.textContent = `Watching since ${formattedDate}`;
      
      infoContainer.appendChild(emailStrong);
      infoContainer.appendChild(metaDiv);

      const removeButton = document.createElement('button');
      removeButton.type = 'button';
      removeButton.className = 'button button--small button--ghost';
      removeButton.setAttribute('data-remove-watcher', '');
      if (userId) {
        removeButton.setAttribute('data-user-id', userId);
      }
      if (watcherEmail) {
        removeButton.setAttribute('data-watcher-email', watcherEmail);
      }
      removeButton.setAttribute('data-user-display', displayText);
      removeButton.setAttribute('title', 'Remove watcher');
      removeButton.textContent = 'Remove';

      itemContainer.appendChild(infoContainer);
      itemContainer.appendChild(removeButton);
      listItem.appendChild(itemContainer);

      watchersList.appendChild(listItem);

      // Show list, hide empty message
      if (emptyMessage) {
        emptyMessage.style.display = 'none';
      }
      watchersList.style.display = '';

      // Attach remove handler to the new button
      attachRemoveHandler(removeButton);
    }

    // Handle remove watcher
    function attachRemoveHandler(button) {
      button.addEventListener('click', async () => {
        const userId = button.getAttribute('data-user-id');
        const watcherEmail = button.getAttribute('data-watcher-email');
        const displayText = button.getAttribute('data-user-display');

        if ((!userId && !watcherEmail) || !confirm(`Remove ${displayText} from watchers?`)) {
          return;
        }

        button.disabled = true;
        button.setAttribute('aria-busy', 'true');

        try {
          const csrfToken = getCsrfToken();
          let url;
          
          if (userId) {
            url = `/api/tickets/${ticketId}/watchers/${userId}`;
          } else if (watcherEmail) {
            url = `/api/tickets/${ticketId}/watchers/email/${encodeURIComponent(watcherEmail)}`;
          } else {
            throw new Error('No user ID or email found');
          }

          const response = await fetch(url, {
            method: 'DELETE',
            headers: {
              'X-CSRF-Token': csrfToken,
            },
          });

          if (!response.ok) {
            const errorData = await response.json().catch(() => ({}));
            throw new Error(errorData.detail || 'Failed to remove watcher');
          }

          // Remove from list
          const listItem = button.closest('[data-watcher-item]');
          if (listItem) {
            listItem.remove();
          }
          document.dispatchEvent(new CustomEvent('ticket-watcher-removed', {
            detail: { userId, watcherEmail },
          }));

          // Add back to select if it was a user ID
          if (userId && displayText) {
            const option = document.createElement('option');
            option.value = userId;
            option.textContent = displayText;
            selectElement.appendChild(option);

            // Sort options alphabetically
            const options = Array.from(selectElement.options).slice(1); // Skip first "Select..." option
            options.sort((a, b) => a.textContent.localeCompare(b.textContent));
            options.forEach(opt => selectElement.appendChild(opt));
          }

          // Show empty message if no watchers
          const remainingWatchers = watchersList.querySelectorAll('[data-watcher-item]');
          if (remainingWatchers.length === 0) {
            watchersList.style.display = 'none';
            if (emptyMessage) {
              emptyMessage.style.display = '';
            }
          }
        } catch (error) {
          console.error('Failed to remove watcher:', error);
          window.MyPortalUI.notify(error instanceof Error ? error.message : 'Failed to remove watcher');
        } finally {
          button.disabled = false;
          button.removeAttribute('aria-busy');
        }
      });
    }

    // Attach handlers to existing remove buttons
    const removeButtons = container.querySelectorAll('[data-remove-watcher]');
    removeButtons.forEach(button => attachRemoveHandler(button));
  }

  function initialiseAttachmentActions() {
    const container = document.querySelector('[data-attachments-grid]');
    if (!container) {
      return;
    }

    const ticketId = container.getAttribute('data-ticket-id');
    const emptyMessage = document.querySelector('[data-attachments-empty]');

    const imageLinks = container.querySelectorAll('[data-attachment-image-preview]');
    if (imageLinks.length) {
      const modal = document.createElement('dialog');
      modal.className = 'attachment-image-modal';
      modal.setAttribute('aria-labelledby', 'attachment-image-modal-title');
      modal.innerHTML = `
        <header class="attachment-image-modal__header">
          <h2 class="attachment-image-modal__title" id="attachment-image-modal-title"></h2>
          <button class="attachment-image-modal__close" type="button" aria-label="Close image preview">&times;</button>
        </header>
        <img class="attachment-image-modal__image" alt="">
      `;
      document.body.appendChild(modal);
      const modalImage = modal.querySelector('.attachment-image-modal__image');
      const modalTitle = modal.querySelector('.attachment-image-modal__title');
      modal.querySelector('.attachment-image-modal__close').addEventListener('click', () => modal.close());
      modal.addEventListener('click', (event) => {
        if (event.target === modal) modal.close();
      });
      imageLinks.forEach((link) => {
        link.addEventListener('click', (event) => {
          event.preventDefault();
          const thumbnail = link.querySelector('img');
          const name = thumbnail?.alt.replace(/^Preview of /, '') || 'Attachment preview';
          modalImage.src = thumbnail?.src || link.href;
          modalImage.alt = name;
          modalTitle.textContent = name;
          modal.showModal();
        });
      });
    }

    function updateEmptyState() {
      const remaining = container.querySelector('[data-attachment-id]');
      if (emptyMessage) {
        emptyMessage.hidden = Boolean(remaining);
      }
    }

    async function handleRemove(button) {
      const attachmentId = button.getAttribute('data-attachment-id');
      if (!attachmentId || !ticketId) {
        return;
      }

      if (!window.confirm('Remove this attachment?')) {
        return;
      }

      button.disabled = true;
      button.setAttribute('aria-busy', 'true');

      try {
        const response = await fetch(`/api/tickets/${ticketId}/attachments/${attachmentId}`, {
          method: 'DELETE',
          headers: {
            'X-CSRF-Token': getCsrfToken(),
          },
        });

        if (!response.ok) {
          let detail = 'Failed to remove attachment';
          try {
            const payload = await response.json();
            if (payload && payload.detail) {
              detail = payload.detail;
            }
          } catch (error) {
            /* ignore parse errors */
          }
          throw new Error(detail);
        }

        const card = button.closest('[data-attachment-id]');
        if (card) {
          card.remove();
        }
        updateEmptyState();
      } catch (error) {
        const message = error instanceof Error ? error.message : 'Failed to remove attachment';
        window.MyPortalUI.notify(message);
      } finally {
        button.disabled = false;
        button.removeAttribute('aria-busy');
      }
    }

    const removeButtons = container.querySelectorAll('[data-remove-attachment]');
    removeButtons.forEach((button) => {
      button.addEventListener('click', () => {
        handleRemove(button);
      });
    });

    const blockButtons = container.querySelectorAll('[data-block-attachment]');
    blockButtons.forEach((button) => {
      button.addEventListener('click', async () => {
        const attachmentId = button.getAttribute('data-attachment-id');
        if (!attachmentId || !ticketId || !window.confirm('Block this file content and discard this attachment? Future identical files will not be saved.')) return;
        const removeExisting = button.getAttribute('data-can-remove-existing') === 'true'
          && window.confirm('Also permanently remove identical attachments from all past tickets to reclaim storage?');
        button.disabled = true;
        try {
          const response = await fetch(`/api/tickets/${ticketId}/attachments/${attachmentId}/blocklist?remove_existing=${removeExisting}`, {
            method: 'POST',
            headers: {'X-CSRF-Token': getCsrfToken()},
          });
          if (!response.ok) {
            const payload = await response.json().catch(() => ({}));
            throw new Error(payload.detail || 'Failed to block attachment');
          }
          button.closest('[data-attachment-id]')?.remove();
          updateEmptyState();
        } catch (error) {
          window.MyPortalUI.notify(error instanceof Error ? error.message : 'Failed to block attachment');
          button.disabled = false;
        }
      });
    });
  }

  function getTicketIdFromPath() {
    const match = window.location.pathname.match(/\/admin\/tickets\/(\d+)/);
    return match ? match[1] : null;
  }

  function initialiseTicketSplit() {
    const timeline = document.querySelector('[data-ticket-timeline]');
    if (!timeline) return;
    const ticketId = timeline.getAttribute('data-ticket-id');
    const splitButton = document.querySelector('[data-split-selected]');
    const moveButton = document.querySelector('[data-move-selected]');
    const selectModeButton = document.querySelector('[data-ticket-select-mode]');
    const showHiddenButton = document.querySelector('[data-show-split-hidden]');
    const checkboxes = Array.from(document.querySelectorAll('[data-split-reply-checkbox]'));
    const recordingCheckboxes = Array.from(document.querySelectorAll('[data-split-recording-checkbox]'));
    const allCheckboxes = checkboxes.concat(recordingCheckboxes);
    const hiddenReplies = Array.from(document.querySelectorAll('[data-split-hidden="true"]'));

    if (selectModeButton) {
      selectModeButton.addEventListener('click', () => {
        const active = selectModeButton.getAttribute('aria-pressed') !== 'true';
        timeline.classList.toggle('is-selecting', active);
        selectModeButton.setAttribute('aria-pressed', active ? 'true' : 'false');
        selectModeButton.textContent = active ? 'Cancel selection' : 'Select messages';
        if (splitButton) splitButton.hidden = !active;
        if (moveButton) moveButton.hidden = !active;
        if (!active) {
          allCheckboxes.forEach((checkbox) => {
            checkbox.checked = false;
            checkbox.disabled = false;
          });
          if (splitButton) splitButton.disabled = true;
          if (moveButton) moveButton.disabled = true;
        }
      });
    }

    if (showHiddenButton && hiddenReplies.length > 0) {
      showHiddenButton.hidden = false;
      showHiddenButton.addEventListener('click', () => {
        const shouldShow = showHiddenButton.getAttribute('aria-pressed') !== 'true';
        showHiddenButton.setAttribute('aria-pressed', shouldShow ? 'true' : 'false');
        showHiddenButton.textContent = shouldShow ? 'Hide split history' : 'Show hidden split history';
        timeline.dispatchEvent(new Event('ticket-history-change'));
      });
    }

    if (!splitButton || !ticketId || allCheckboxes.length === 0) return;

    function checkedIds(boxes) {
      return boxes.filter((box) => box.checked).map((box) => Number.parseInt(box.value, 10)).filter(Number.isFinite);
    }

    function selectedCount() {
      return checkedIds(checkboxes).length + checkedIds(recordingCheckboxes).length;
    }

    function updateButton() {
      splitButton.disabled = selectedCount() === 0;
      if (moveButton) moveButton.disabled = selectedCount() === 0;
    }

    function syncRecordingSummaries(recordingBox) {
      checkboxes
        .filter((box) => box.dataset.splitCallRecording === recordingBox.value)
        .forEach((box) => {
          box.checked = recordingBox.checked;
          box.disabled = recordingBox.checked;
        });
    }

    checkboxes.forEach((box) => box.addEventListener('change', updateButton));
    recordingCheckboxes.forEach((box) => box.addEventListener('change', () => {
      syncRecordingSummaries(box);
      updateButton();
    }));

    if (moveButton) {
      initialiseTicketMove({
        ticketId,
        trigger: moveButton,
        getSelection: () => ({ replyIds: checkedIds(checkboxes), recordingIds: checkedIds(recordingCheckboxes) }),
      });
    }

    splitButton.addEventListener('click', async () => {
      const ids = checkedIds(checkboxes);
      const recordingIds = checkedIds(recordingCheckboxes);
      if (ids.length === 0 && recordingIds.length === 0) return;
      const subject = await window.MyPortalUI.ask({
        title: 'Split into a new ticket',
        label: 'Subject',
        help: 'The replies and call recordings you ticked move to the new ticket.',
        value: `Split from ticket #${ticketId}`,
        confirmLabel: 'Split ticket',
      });
      if (!subject || !subject.trim()) return;
      splitButton.disabled = true;
      const originalLabel = splitButton.textContent;
      splitButton.textContent = 'Splitting…';
      try {
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/split`, {
          method: 'POST',
          headers: {
            Accept: 'application/json',
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
          },
          body: JSON.stringify({ reply_ids: ids, call_recording_ids: recordingIds, new_subject: subject.trim() }),
        });
        if (!response.ok) {
          let message = 'Unable to split ticket.';
          try {
            const payload = await response.json();
            if (payload && payload.detail) message = typeof payload.detail === 'string' ? payload.detail : message;
          } catch (_err) {}
          throw new Error(message);
        }
        const payload = await response.json();
        const newId = payload && payload.new_ticket ? payload.new_ticket.id : null;
        window.MyPortalUI.notify(newId ? `Ticket split to #${newId}.` : 'Ticket split successfully.', 'success', { afterReload: true });
        window.location.reload();
      } catch (error) {
        window.MyPortalUI.notify(error instanceof Error ? error.message : 'Unable to split ticket.');
        splitButton.disabled = false;
        splitButton.textContent = originalLabel;
        updateButton();
      }
    });

    updateButton();
  }

  function initialiseTicketMove({ ticketId, trigger, getSelection }) {
    const modal = document.querySelector('[data-ticket-move-modal]');
    if (!modal) return;
    const form = modal.querySelector('[data-ticket-move-form]');
    const search = modal.querySelector('[data-ticket-move-search]');
    const results = modal.querySelector('[data-ticket-move-results]');
    const statusText = modal.querySelector('[data-ticket-move-status]');
    const summary = modal.querySelector('[data-ticket-move-summary]');
    const error = modal.querySelector('[data-ticket-move-error]');
    const submit = modal.querySelector('[data-ticket-move-submit]');
    const companyId = modal.dataset.companyId || '';
    let searchTimer = null;
    let requestSerial = 0;

    function plural(count, singular, pluralLabel) {
      return `${count} ${count === 1 ? singular : pluralLabel}`;
    }

    function setError(message) {
      if (!error) return;
      error.hidden = !message;
      error.textContent = message || '';
    }

    function selectedTargetId() {
      const checked = results.querySelector('input[name="ticket_move_target"]:checked');
      return checked ? Number.parseInt(checked.value, 10) : null;
    }

    function syncSelection() {
      results.querySelectorAll('.ticket-move-modal__option').forEach((option) => {
        option.classList.toggle('is-selected', Boolean(option.querySelector('input')?.checked));
      });
      submit.disabled = !selectedTargetId();
    }

    function renderResults(tickets, emptyMessage) {
      const sameTicket = String(ticketId);
      const candidates = tickets.filter((item) => item && String(item.id) !== sameTicket);
      results.innerHTML = '';
      if (candidates.length === 0) {
        statusText.textContent = emptyMessage;
        syncSelection();
        return;
      }
      statusText.textContent = `${plural(candidates.length, 'ticket', 'tickets')} found.`;
      candidates.forEach((item) => {
        const differentCompany = companyId && String(item.company_id ?? '') !== companyId;
        const option = document.createElement('label');
        option.className = 'ticket-move-modal__option';
        option.innerHTML = `
          <input type="radio" name="ticket_move_target" value="${escapeHtml(String(item.id))}" />
          <span class="ticket-move-modal__option-main">
            <span class="ticket-move-modal__option-title">#${escapeHtml(String(item.id))} · ${escapeHtml(item.subject || 'Untitled ticket')}</span>
            <span class="ticket-move-modal__option-meta">
              <span class="status status--neutral">${escapeHtml(item.status || 'unknown')}</span>
              ${differentCompany ? '<span class="status status--warning">Different company</span>' : ''}
            </span>
          </span>`;
        results.appendChild(option);
      });
      syncSelection();
    }

    async function fetchJson(url) {
      const response = await fetch(url, { headers: { Accept: 'application/json' }, credentials: 'same-origin' });
      if (!response.ok) return null;
      return response.json();
    }

    async function loadTickets(term) {
      const serial = ++requestSerial;
      statusText.textContent = 'Searching…';
      const params = new URLSearchParams({ limit: '15' });
      const trimmed = term.trim().replace(/^#/, '');
      if (trimmed) {
        params.set('search', trimmed);
      } else if (companyId) {
        params.set('company_id', companyId);
      }
      try {
        const lookups = [fetchJson(`/api/tickets/?${params.toString()}`)];
        if (/^\d+$/.test(trimmed)) {
          lookups.push(fetchJson(`/api/tickets/${encodeURIComponent(trimmed)}`));
        }
        const [list, direct] = await Promise.all(lookups);
        if (serial !== requestSerial) return;
        const items = Array.isArray(list?.items) ? list.items.slice() : [];
        if (direct && direct.id && !items.some((item) => String(item.id) === String(direct.id))) {
          items.unshift(direct);
        }
        renderResults(items, trimmed ? 'No tickets match that search.' : 'No other recent tickets for this company. Search to find a ticket.');
      } catch (_err) {
        if (serial !== requestSerial) return;
        results.innerHTML = '';
        statusText.textContent = 'Unable to load tickets. Try searching again.';
        syncSelection();
      }
    }

    function open() {
      const { replyIds, recordingIds } = getSelection();
      if (replyIds.length === 0 && recordingIds.length === 0) return;
      const parts = [];
      if (replyIds.length) parts.push(plural(replyIds.length, 'conversation entry', 'conversation entries'));
      if (recordingIds.length) parts.push(plural(recordingIds.length, 'call recording', 'call recordings'));
      if (summary) summary.textContent = `Move ${parts.join(' and ')} to the ticket they belong on.`;
      form.reset();
      setError('');
      results.innerHTML = '';
      syncSelection();
      modal.hidden = false;
      trigger.setAttribute('aria-expanded', 'true');
      search.focus();
      loadTickets('');
    }

    function close() {
      modal.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
      trigger.focus();
    }

    trigger.addEventListener('click', open);
    modal.querySelectorAll('[data-ticket-move-close]').forEach((button) => {
      button.addEventListener('click', close);
    });
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
      }
    });
    results.addEventListener('change', () => {
      setError('');
      syncSelection();
    });
    search.addEventListener('input', () => {
      window.clearTimeout(searchTimer);
      searchTimer = window.setTimeout(() => loadTickets(search.value), 250);
    });
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        window.clearTimeout(searchTimer);
        loadTickets(search.value);
      }
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const targetId = selectedTargetId();
      if (!targetId) {
        setError('Choose the ticket to move the entries to.');
        return;
      }
      const { replyIds, recordingIds } = getSelection();
      submit.disabled = true;
      const originalLabel = submit.textContent;
      submit.textContent = 'Moving…';
      setError('');
      try {
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/move-entries`, {
          method: 'POST',
          headers: {
            Accept: 'application/json',
            'Content-Type': 'application/json',
            'X-CSRF-Token': getCsrfToken(),
          },
          body: JSON.stringify({ target_ticket_id: targetId, reply_ids: replyIds, call_recording_ids: recordingIds }),
        });
        if (!response.ok) {
          let message = 'Unable to move the selected entries.';
          try {
            const payload = await response.json();
            if (payload && typeof payload.detail === 'string') message = payload.detail;
          } catch (_err) {}
          throw new Error(message);
        }
        window.location.reload();
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Unable to move the selected entries.');
        submit.textContent = originalLabel;
        syncSelection();
      }
    });
  }

  function initialiseTicketHistory() {
    const timeline = document.querySelector('[data-ticket-timeline]');
    const controls = document.querySelector('.ticket-history-filters');
    if (!controls) return;
    const messages = Array.from(timeline?.querySelectorAll('[data-ticket-reply]') || []);
    const loadButton = timeline?.querySelector('[data-history-load-earlier]');
    const emptyMessage = timeline?.querySelector('[data-history-empty]');
    const filters = Array.from(controls.querySelectorAll('[data-history-filter]'));
    const billingFilters = Array.from(controls.querySelectorAll('[data-history-billing-filter]'));
    const recordings = Array.from(timeline?.querySelectorAll('[data-call-recording]') || []);
    // Billing filters narrow the conversation to time entries and combine with
    // the reply type filters. They are not persisted between tickets.
    const activeBilling = new Set();
    const kinds = filters.map((button) => button.dataset.historyFilter).filter((kind) => kind !== 'all');
    const storageKey = `portal.tickets.history.${controls.dataset.historyUserId || 'anonymous'}`;
    const showHiddenButton = document.querySelector('[data-show-split-hidden]');
    let visibleLimit = 8;
    // Store exclusions so newly introduced reply types (such as AI) default
    // to visible. Retain unknown exclusions across mixed-version deployments.
    let hiddenKinds = new Set();
    try {
      const stored = JSON.parse(window.localStorage.getItem(storageKey));
      if (stored && Array.isArray(stored.hidden) && stored.hidden.every((kind) => typeof kind === 'string')) {
        hiddenKinds = new Set(stored.hidden);
      }
    } catch (error) {
      console.warn('Unable to read ticket conversation preferences:', error);
    }

    function matchesBilling(minutes, billable) {
      if (activeBilling.size === 0) return true;
      if (typeof minutes !== 'string' || minutes.trim() === '') return false;
      return activeBilling.has(billable === 'true' ? 'billable' : 'non-billable');
    }

    function render() {
      const showSplitHistory = showHiddenButton?.getAttribute('aria-pressed') === 'true';
      const eligible = messages.filter((message) => (message.dataset.splitHidden !== 'true' || showSplitHistory)
        && matchesBilling(message.dataset.replyMinutes, message.dataset.replyBillable));
      recordings.forEach((recording) => {
        recording.hidden = !matchesBilling(recording.dataset.recordingMinutes, recording.dataset.recordingBillable);
      });
      billingFilters.forEach((button) => {
        const active = activeBilling.has(button.dataset.historyBillingFilter);
        button.classList.toggle('stat-strip__stat--active', active);
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
      const matching = eligible.filter((message) => !hiddenKinds.has(message.dataset.messageKind));
      const visible = new Set(matching.slice(0, visibleLimit));
      messages.forEach((message) => {
        message.hidden = !visible.has(message);
      });
      filters.forEach((button) => {
        const kind = button.dataset.historyFilter;
        const active = kind === 'all' ? kinds.every((item) => !hiddenKinds.has(item)) : !hiddenKinds.has(kind);
        button.classList.toggle('stat-strip__stat--active', active);
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
        const count = button.querySelector('[data-history-count]');
        if (count) count.textContent = String(kind === 'all' ? eligible.length : eligible.filter((message) => message.dataset.messageKind === kind).length);
      });
      if (emptyMessage) emptyMessage.hidden = matching.length > 0;
      if (loadButton) {
        loadButton.hidden = matching.length <= visibleLimit;
        const remaining = Math.max(0, matching.length - visibleLimit);
        loadButton.textContent = `Load earlier messages (${remaining})`;
      }
    }

    filters.forEach((button) => button.addEventListener('click', () => {
      const kind = button.dataset.historyFilter;
      if (kind === 'all') {
        const hideAll = kinds.every((item) => !hiddenKinds.has(item));
        kinds.forEach((item) => {
          if (hideAll) hiddenKinds.add(item);
          else hiddenKinds.delete(item);
        });
      } else if (hiddenKinds.has(kind)) {
        hiddenKinds.delete(kind);
      } else {
        hiddenKinds.add(kind);
      }
      visibleLimit = 8;
      try {
        window.localStorage.setItem(storageKey, JSON.stringify({ hidden: Array.from(hiddenKinds) }));
      } catch (error) {
        console.warn('Unable to save ticket conversation preferences:', error);
      }
      render();
    }));
    billingFilters.forEach((button) => button.addEventListener('click', () => {
      const value = button.dataset.historyBillingFilter;
      if (activeBilling.has(value)) activeBilling.delete(value);
      else activeBilling.add(value);
      visibleLimit = 8;
      render();
    }));
    timeline?.addEventListener('ticket-history-change', render);
    loadButton?.addEventListener('click', () => {
      visibleLimit += 8;
      render();
    });
    render();
  }

  function initialiseReplyVisibility() {
    const form = document.querySelector('#ticket-reply-form');
    const internal = form && form.querySelector('input[name="isInternal"]');
    const visibility = document.querySelector('[data-reply-visibility]');
    const submit = document.querySelector('[data-reply-submit-label]');
    const error = form && form.querySelector('[data-ticket-reply-error]');
    const recipients = form && form.querySelector('[data-reply-email-recipients]');
    const recipientsHelp = form && form.querySelector('[data-reply-email-recipients-help]');
    if (!(form instanceof HTMLFormElement) || !(internal instanceof HTMLInputElement)) return;
    const assignmentError = () => {
      const hasCompany = form.dataset.hasCompany === 'true';
      const hasRequester = form.dataset.hasRequester === 'true';
      if (!hasCompany && !internal.checked && !hasRequester) {
        return 'Set a Company and Requester before sending a public reply.';
      }
      if (!hasCompany) {
        return `Set a Company before ${internal.checked ? 'adding an internal note' : 'sending a public reply'}.`;
      }
      if (!internal.checked && !hasRequester) {
        return 'Set a Requester before sending a public reply.';
      }
      return '';
    };
    const showError = (message) => {
      if (!(error instanceof HTMLElement)) return;
      error.textContent = message;
      error.hidden = !message;
    };
    const update = () => {
      if (visibility) visibility.innerHTML = `<strong>Visibility:</strong> ${internal.checked ? 'Internal only' : 'Public reply'}`;
      if (submit) submit.textContent = internal.checked ? 'Add internal note' : 'Send reply';
      if (recipients instanceof HTMLFieldSetElement) {
        recipients.disabled = internal.checked;
        if (recipientsHelp) {
          recipientsHelp.textContent = internal.checked
            ? 'Internal notes are not emailed.'
            : 'Untick Watchers when the reply is only meant for the requester.';
        }
      }
      showError(assignmentError());
      updateBlocklistWarning();
    };
    const blocklistWarning = form.querySelector('[data-reply-blocklist-warning]');
    const updateBlocklistWarning = () => {
      if (!(blocklistWarning instanceof HTMLElement)) return;
      const groupChecked = (name) => {
        const input = form.querySelector(`input[name="${name}"]`);
        return !(input instanceof HTMLInputElement) || input.checked;
      };
      const roleVisible = {
        requester: groupChecked('emailRequester'),
        watcher: groupChecked('emailWatchers'),
      };
      let visibleCount = 0;
      blocklistWarning.querySelectorAll('[data-reply-blocklist-item]').forEach((item) => {
        const visible = roleVisible[item.dataset.recipientRole] !== false;
        item.hidden = !visible;
        if (visible) visibleCount += 1;
      });
      blocklistWarning.hidden = internal.checked || visibleCount === 0;
    };
    form.querySelectorAll('input[name="emailRequester"], input[name="emailWatchers"]').forEach((input) => {
      input.addEventListener('change', updateBlocklistWarning);
    });
    document.addEventListener('ticket-watcher-removed', (event) => {
      if (!(blocklistWarning instanceof HTMLElement)) return;
      const { userId, watcherEmail } = event.detail || {};
      blocklistWarning.querySelectorAll('[data-reply-blocklist-item][data-recipient-role="watcher"]').forEach((item) => {
        const matchesUser = userId && item.dataset.watcherUserId === String(userId);
        const matchesEmail = watcherEmail && (item.dataset.watcherEmail || '').toLowerCase() === String(watcherEmail).toLowerCase();
        if (matchesUser || matchesEmail) item.remove();
      });
      updateBlocklistWarning();
    });
    form.addEventListener('submit', (event) => {
      const message = assignmentError();
      if (!message) return;
      event.preventDefault();
      showError(message);
      error?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
    internal.addEventListener('change', update);
    update();
    initialiseReplySubmitGuard(form, submit, update);
  }

  function initialiseReplySubmitGuard(form, label, restoreLabel) {
    const submitControls = () => Array.from(
      form.querySelectorAll('[data-ticket-reply-submit] button[type="submit"], [data-ticket-reply-submit] summary'),
    );
    let submitting = false;
    const setBusy = (busy) => {
      submitting = busy;
      form.toggleAttribute('aria-busy', busy);
      submitControls().forEach((control) => {
        if (control instanceof HTMLButtonElement) {
          control.disabled = busy;
        } else {
          control.setAttribute('aria-disabled', String(busy));
          control.style.pointerEvents = busy ? 'none' : '';
        }
      });
      const menu = form.querySelector('[data-ticket-reply-submit] details');
      if (busy && menu instanceof HTMLDetailsElement) menu.open = false;
      if (busy && label instanceof HTMLElement) {
        label.textContent = label.textContent.trim() === 'Add internal note' ? 'Adding note…' : 'Sending…';
      } else if (!busy) {
        restoreLabel();
      }
    };
    // Listen on the document so every form-level submit handler (validation,
    // editor sync) has already run and may have cancelled the submission.
    document.addEventListener('submit', (event) => {
      if (event.target !== form) return;
      if (submitting) {
        event.preventDefault();
        return;
      }
      if (event.defaultPrevented) return;
      submitting = true;
      // Disable after the browser has captured the form data for this submission.
      window.setTimeout(() => { if (submitting) setBusy(true); }, 0);
    });
    window.addEventListener('pageshow', (event) => {
      if (event.persisted) setBusy(false);
    });
  }


  function escapeHtml(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function formatAutomationHistoryDate(value) {
    if (!value) return '—';
    const date = window.MyPortalTime.toDate(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString();
  }

  function formatAutomationHistoryJson(value) {
    if (value === null || value === undefined || value === '') return '—';
    if (typeof value === 'string') return escapeHtml(value);
    try {
      return escapeHtml(JSON.stringify(value, null, 2));
    } catch (error) {
      return escapeHtml(String(value));
    }
  }

  function renderAutomationHistoryRows(tbody, rows) {
    if (!tbody) return;
    if (!Array.isArray(rows) || rows.length === 0) {
      tbody.innerHTML = '<tr><td colspan="6" class="table__empty">No automation audit trail has been recorded for this ticket yet.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((item) => {
      const automation = item.automation_name || (item.automation_id ? `#${item.automation_id}` : '—');
      const action = item.action_name || item.action_module || '—';
      const details = item.error_message || item.result_payload || null;
      return `
        <tr>
          <td data-label="When" data-column-key="occurred_at">${escapeHtml(formatAutomationHistoryDate(item.occurred_at))}</td>
          <td data-label="Automation" data-column-key="automation">${escapeHtml(automation)}</td>
          <td data-label="Action" data-column-key="action">${escapeHtml(action)}</td>
          <td data-label="Status" data-column-key="status">${escapeHtml(item.status || 'unknown')}</td>
          <td data-label="Previous values" data-column-key="previous"><code>${formatAutomationHistoryJson(item.previous_values)}</code></td>
          <td data-label="Details" data-column-key="details"><code>${formatAutomationHistoryJson(details)}</code></td>
        </tr>`;
    }).join('');
  }

  const AUTOMATION_CHECK_VARIANTS = new Set(['success', 'warning', 'danger', 'info', 'neutral']);

  function renderAutomationCheckRows(tbody, rows, skippedOnly) {
    if (!tbody) return;
    const list = Array.isArray(rows) ? rows : [];
    const visible = skippedOnly ? list.filter((item) => item.outcome !== 'queued') : list;
    if (visible.length === 0) {
      const message = list.length === 0
        ? 'No automation checks have been recorded for this ticket in the last 30 days.'
        : 'Every recorded automation ran for this ticket.';
      tbody.innerHTML = `<tr><td colspan="5" class="table__empty">${message}</td></tr>`;
      return;
    }
    tbody.innerHTML = visible.map((item) => {
      const automation = item.automation_name || (item.automation_id ? `#${item.automation_id}` : '—');
      const variant = AUTOMATION_CHECK_VARIANTS.has(item.outcome_variant) ? item.outcome_variant : 'neutral';
      const trigger = item.actor_type
        ? `${item.event_label || item.event_name || '—'} (by ${item.actor_type})`
        : (item.event_label || item.event_name || '—');
      return `
        <tr>
          <td data-label="When" data-column-key="checked_at">${escapeHtml(formatAutomationHistoryDate(item.checked_at))}</td>
          <td data-label="Trigger" data-column-key="event">${escapeHtml(trigger)}</td>
          <td data-label="Automation" data-column-key="automation">${escapeHtml(automation)}</td>
          <td data-label="Result" data-column-key="outcome"><span class="status status--${variant}">${escapeHtml(item.outcome_label || item.outcome || 'Unknown')}</span></td>
          <td data-label="Why" data-column-key="reason">${escapeHtml(item.reason || '—')}</td>
        </tr>`;
    }).join('');
  }

  function initialiseAutomationHistoryModal() {
    const modal = document.getElementById('ticket-automation-history-modal');
    const tbody = document.querySelector('[data-ticket-automation-history-rows]');
    const openButton = document.querySelector('[data-ticket-automation-history-open]');
    if (!modal || !tbody || !openButton) return;
    const checksBody = document.querySelector('[data-ticket-automation-checks-rows]');
    const skippedOnlyToggle = document.querySelector('[data-ticket-automation-checks-skipped-only]');
    let checkRows = [];
    const skippedOnly = () => Boolean(skippedOnlyToggle && skippedOnlyToggle.checked);
    if (skippedOnlyToggle) {
      skippedOnlyToggle.addEventListener('change', () => {
        renderAutomationCheckRows(checksBody, checkRows, skippedOnly());
      });
    }

    const closeModal = () => { modal.hidden = true; };
    const openModal = () => { modal.hidden = false; };

    document.querySelectorAll('[data-ticket-automation-history-close]').forEach((button) => {
      button.addEventListener('click', closeModal);
    });

    openButton.addEventListener('click', async () => {
      const ticketId = openButton.getAttribute('data-ticket-id');
      if (!ticketId) return;
      tbody.innerHTML = '<tr><td colspan="6" class="table__empty">Loading automation audit trail…</td></tr>';
      if (checksBody) {
        checksBody.innerHTML = '<tr><td colspan="5" class="table__empty">Loading automation checks…</td></tr>';
      }
      openModal();
      try {
        const response = await fetch(`/admin/tickets/${encodeURIComponent(ticketId)}/automation-history`, {
          headers: { Accept: 'application/json' },
          credentials: 'same-origin',
        });
        if (!response.ok) throw new Error(`Request failed with ${response.status}`);
        const payload = await response.json();
        renderAutomationHistoryRows(tbody, payload.history || []);
        checkRows = payload.checks || [];
        renderAutomationCheckRows(checksBody, checkRows, skippedOnly());
      } catch (error) {
        tbody.innerHTML = `<tr><td colspan="6" class="table__empty">Unable to load automation audit trail: ${escapeHtml(error.message)}</td></tr>`;
        if (checksBody) {
          checksBody.innerHTML = `<tr><td colspan="5" class="table__empty">Unable to load automation checks: ${escapeHtml(error.message)}</td></tr>`;
        }
      }
    });
  }



  function initialiseTicketMentions() {
    document.querySelectorAll('[data-ticket-mention-users]').forEach((editor) => {
      const surface = editor.querySelector('[data-rich-text-content]');
      const form = editor.closest('form');
      const hidden = form ? form.querySelector('[data-ticket-mention-user-ids]') : null;
      if (!(surface instanceof HTMLElement) || !(hidden instanceof HTMLInputElement)) {
        return;
      }

      let users = [];
      try {
        users = JSON.parse(editor.getAttribute('data-ticket-mention-users') || '[]');
      } catch (error) {
        users = [];
      }
      users = users
        .map((user) => ({
          id: Number(user.id),
          label: String(user.label || user.email || '').trim(),
          email: String(user.email || '').trim(),
        }))
        .filter((user) => Number.isInteger(user.id) && user.id > 0 && user.label);
      if (!users.length) {
        return;
      }

      const selected = new Set();
      const menu = document.createElement('div');
      menu.className = 'ticket-mention-menu';
      menu.setAttribute('role', 'listbox');
      menu.hidden = true;
      editor.appendChild(menu);

      let activeIndex = 0;
      let currentRange = null;
      let currentQuery = '';

      function syncHidden() {
        hidden.value = Array.from(selected).join(',');
      }

      function getMentionContext() {
        const selection = window.getSelection();
        if (!selection || selection.rangeCount === 0 || !surface.contains(selection.anchorNode)) {
          return null;
        }
        const range = selection.getRangeAt(0).cloneRange();
        const prefixRange = range.cloneRange();
        prefixRange.selectNodeContents(surface);
        prefixRange.setEnd(range.endContainer, range.endOffset);
        const text = prefixRange.toString();
        const match = text.match(/(^|\s)@([\p{L}\p{N}._'-]{0,40})$/u);
        if (!match) {
          return null;
        }
        return { query: match[2].toLowerCase(), length: match[2].length + 1 };
      }

      function matchingUsers(query) {
        return users.filter((user) => {
          const haystack = `${user.label} ${user.email}`.toLowerCase();
          return haystack.includes(query);
        }).slice(0, 8);
      }

      function positionMenu() {
        const rect = surface.getBoundingClientRect();
        menu.style.left = '0px';
        menu.style.top = `${rect.height + 6}px`;
      }

      function hideMenu() {
        menu.hidden = true;
        menu.innerHTML = '';
        currentRange = null;
      }

      function renderMenu(matches) {
        if (!matches.length) {
          hideMenu();
          return;
        }
        activeIndex = Math.min(activeIndex, matches.length - 1);
        menu.innerHTML = matches.map((user, index) => `
          <button type="button" class="ticket-mention-menu__item${index === activeIndex ? ' is-active' : ''}" data-mention-index="${index}" role="option" aria-selected="${index === activeIndex ? 'true' : 'false'}">
            <span class="ticket-mention-menu__name"></span>
            <span class="ticket-mention-menu__email"></span>
          </button>
        `).join('');
        menu.querySelectorAll('[data-mention-index]').forEach((button) => {
          const user = matches[Number(button.getAttribute('data-mention-index'))];
          button.querySelector('.ticket-mention-menu__name').textContent = user.label;
          button.querySelector('.ticket-mention-menu__email').textContent = user.email;
          button.addEventListener('mousedown', (event) => {
            event.preventDefault();
            confirmMention(user);
          });
        });
        menu.hidden = false;
        positionMenu();
      }

      function updateMenu() {
        const context = getMentionContext();
        if (!context) {
          hideMenu();
          return;
        }
        currentQuery = context.query;
        const selection = window.getSelection();
        currentRange = selection && selection.rangeCount ? selection.getRangeAt(0).cloneRange() : null;
        renderMenu(matchingUsers(currentQuery));
      }

      function confirmMention(user) {
        if (!currentRange) {
          return;
        }
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(currentRange);
        if (selection.modify) {
          for (let i = 0; i < currentQuery.length + 1; i += 1) {
            selection.modify('extend', 'backward', 'character');
          }
        }
        document.execCommand('insertText', false, `@${user.label} `);
        selected.add(user.id);
        syncHidden();
        surface.dispatchEvent(new Event('input', { bubbles: true }));
        hideMenu();
      }

      surface.addEventListener('input', updateMenu);
      surface.addEventListener('keyup', updateMenu);
      surface.addEventListener('blur', () => window.setTimeout(hideMenu, 150));
      surface.addEventListener('keydown', (event) => {
        if (menu.hidden) {
          return;
        }
        const matches = matchingUsers(currentQuery);
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          activeIndex = (activeIndex + (event.key === 'ArrowDown' ? 1 : -1) + matches.length) % matches.length;
          renderMenu(matches);
        } else if (event.key === 'Enter') {
          event.preventDefault();
          confirmMention(matches[activeIndex]);
        } else if (event.key === 'Escape') {
          event.preventDefault();
          hideMenu();
        }
      });
    });
  }


  async function postForRewrite(url, body) {
    const headers = { Accept: 'application/json', 'Content-Type': 'application/json' };
    const csrfToken = getCsrfToken();
    if (csrfToken) {
      headers['X-CSRF-Token'] = csrfToken;
    }
    const response = await fetch(url, { method: 'POST', headers, body: JSON.stringify(body) });
    if (!response.ok) {
      throw new Error(await getApiErrorMessage(response, 'The AI model could not rewrite the text.'));
    }
    return response.json();
  }

  function plainTextToHtml(text) {
    return String(text)
      .replace(/\r\n?/g, '\n')
      .trim()
      .split(/\n{2,}/)
      .map((paragraph) => `<p>${paragraph.split('\n').map((line) => escapeHtml(line)).join('<br>')}</p>`)
      .join('');
  }

  // Show, hide and keep keyboard focus inside a popup.
  function createPopup(modal, onClose) {
    let returnFocusTo = null;

    function handleKeydown(event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
        return;
      }
      if (event.key !== 'Tab') {
        return;
      }
      const focusable = Array.from(modal.querySelectorAll('a[href], button, input, select, summary, textarea'))
        .filter((item) => !item.disabled && item.getClientRects().length > 0);
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }

    function open(trigger, initialFocus) {
      returnFocusTo = trigger;
      modal.hidden = false;
      modal.classList.add('is-visible');
      document.addEventListener('keydown', handleKeydown);
      initialFocus.focus();
    }

    function close({ restoreFocus = true } = {}) {
      modal.hidden = true;
      modal.classList.remove('is-visible');
      document.removeEventListener('keydown', handleKeydown);
      onClose();
      if (restoreFocus && returnFocusTo instanceof HTMLElement) {
        returnFocusTo.focus();
      }
      returnFocusTo = null;
    }

    modal.querySelectorAll('[data-modal-close]').forEach((button) => {
      button.addEventListener('click', () => close());
    });
    return { open, close };
  }

  function openReplyComposer() {
    const composer = document.querySelector('.ticket-reply-composer');
    if (composer instanceof HTMLDetailsElement) {
      composer.open = true;
    }
  }

  // "Write with AI" drafts a reply, or improves the one being written, in a
  // popup. The reply only changes when the technician accepts the suggestion.
  function initialiseAiWriter() {
    const modal = document.querySelector('[data-ticket-ai-writer-modal]');
    const trigger = document.querySelector('[data-ticket-ai-writer-open]');
    if (!(modal instanceof HTMLElement) || !(trigger instanceof HTMLElement)) {
      return;
    }
    const editor = document.querySelector('#ticket-reply-form [data-rich-text-content]');
    const task = modal.querySelector('[data-ticket-ai-task]');
    const tone = modal.querySelector('[data-ticket-reply-tone]');
    const toneField = modal.querySelector('[data-ticket-ai-tone-field]');
    const language = modal.querySelector('[data-ticket-rewrite-language]');
    const languageField = modal.querySelector('[data-ticket-ai-language-field]');
    const notes = modal.querySelector('[data-ticket-ai-notes]');
    const notesField = modal.querySelector('[data-ticket-ai-notes-field]');
    const generate = modal.querySelector('[data-ticket-ai-generate]');
    const output = modal.querySelector('[data-ticket-ai-output]');
    const statusText = modal.querySelector('[data-ticket-ai-status]');
    const errorText = modal.querySelector('[data-ticket-ai-error]');
    const accept = modal.querySelector('[data-ticket-ai-accept]');
    const decline = modal.querySelector('[data-ticket-ai-decline]');
    const sourcesEl = modal.querySelector('[data-ticket-suggest-reply-sources]');
    const sourceList = modal.querySelector('[data-ticket-suggest-reply-source-list]');
    const ratingEl = modal.querySelector('[data-ticket-suggest-reply-rating]');
    const ticketUrl = `/admin/tickets/${encodeURIComponent(modal.dataset.ticketId || '')}`;
    // Raised to drop the answer to a request the technician has moved on from.
    let requestSerial = 0;

    function isImproving() {
      return task.selectedOptions[0]?.dataset.taskType === 'improve';
    }

    function showSuggestionRating(responseId) {
      if (!(ratingEl instanceof HTMLElement)) {
        return;
      }
      const form = ratingEl.querySelector('form[data-ai-rating]');
      const idInput = form ? form.querySelector('input[name="response_id"]') : null;
      if (!form || !idInput || !responseId) {
        ratingEl.hidden = true;
        return;
      }
      idInput.value = String(responseId);
      form.querySelectorAll('[data-ai-rating-vote]').forEach((vote) => vote.setAttribute('aria-pressed', 'false'));
      // A new draft starts a new rating: no reason or comment carries over from the last one.
      const why = form.querySelector('[data-ai-rating-why]');
      if (why) {
        why.open = false;
      }
      form.querySelectorAll('[data-ai-rating-reason]').forEach((reason) => { reason.checked = false; });
      const comment = form.querySelector('[data-ai-rating-comment]');
      if (comment) {
        comment.value = '';
      }
      const status = form.querySelector('[data-ai-rating-status]');
      if (status) {
        status.textContent = '';
      }
      ratingEl.hidden = false;
      if (window.MyPortalAiRating) {
        window.MyPortalAiRating.init(ratingEl);
      }
    }
    function renderSources(sources) {
      sourceList.replaceChildren();
      sources.forEach((source) => {
        const item = document.createElement('li');
        const reference = document.createElement('code');
        reference.textContent = source.reference || '';
        item.appendChild(reference);
        item.appendChild(document.createTextNode(' '));
        const link = document.createElement('a');
        const url = String(source.url || '');
        link.href = url.startsWith('/') && !url.startsWith('//') ? url : '#';
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = source.title || source.reference || 'Source';
        item.appendChild(link);
        if (source.relationship_label) {
          item.appendChild(document.createTextNode(` (${source.relationship_label})`));
        }
        sourceList.appendChild(item);
      });
      sourcesEl.hidden = sources.length === 0;
    }

    // Sources are listed under the text; the customer should not see markers.
    function withoutCitations(text) {
      return String(text).replace(/[ \t]*\[(?:KB|Ticket):[^\]\n]+\]/g, '');
    }

    function setError(message) {
      errorText.hidden = !message;
      errorText.textContent = message || '';
    }

    function clearOutput() {
      requestSerial += 1;
      output.value = '';
      output.disabled = true;
      accept.disabled = true;
      generate.disabled = false;
      decline.textContent = 'Cancel';
      statusText.textContent = '';
      setError('');
      renderSources([]);
      showSuggestionRating(null);
    }

    function showOptions() {
      const improving = isImproving();
      toneField.hidden = improving;
      notesField.hidden = improving;
      languageField.hidden = task.value !== 'translate';
      generate.textContent = improving ? 'Improve my text' : 'Draft reply';
      accept.textContent = improving ? 'Accept and replace my text' : 'Accept and add to reply';
    }

    async function requestSuggestion() {
      if (!isImproving()) {
        const draft = await postForRewrite(`${ticketUrl}/suggest-reply`, {
          kind: task.value,
          tone: tone.value,
          notes: notes.value.trim(),
        });
        return {
          text: withoutCitations(draft.draft || '').trim(),
          sources: Array.isArray(draft.sources) ? draft.sources : [],
          responseId: draft.quality_response_id,
        };
      }
      const text = editor instanceof HTMLElement ? editor.innerText.trim() : '';
      if (!text) {
        throw new Error('Write your reply first, then improve it.');
      }
      if (editor.querySelector('img, table')) {
        throw new Error('This reply has pictures or a table, which rewriting would remove. Take them out first.');
      }
      const rewritten = await postForRewrite(`${ticketUrl}/rewrite`, {
        text,
        change: task.value,
        language: task.value === 'translate' ? language.value : '',
      });
      return { text: String(rewritten.text || ''), sources: [], responseId: null };
    }

    const popup = createPopup(modal, clearOutput);

    trigger.addEventListener('click', () => {
      clearOutput();
      showOptions();
      popup.open(trigger, task);
    });
    [task, tone, language].forEach((select) => select.addEventListener('change', () => {
      clearOutput();
      showOptions();
    }));

    generate.addEventListener('click', async () => {
      clearOutput();
      const serial = requestSerial;
      generate.disabled = true;
      statusText.textContent = isImproving() ? 'Improving your text…' : 'Drafting a reply…';
      try {
        const suggestion = await requestSuggestion();
        if (serial !== requestSerial) {
          return;
        }
        output.value = suggestion.text;
        output.disabled = false;
        output.scrollTop = 0;
        accept.disabled = !suggestion.text;
        decline.textContent = 'Decline';
        statusText.textContent = 'Check the suggestion, and edit it if you need to, before accepting.';
        renderSources(suggestion.sources);
        showSuggestionRating(suggestion.responseId);
      } catch (error) {
        if (serial !== requestSerial) {
          return;
        }
        statusText.textContent = '';
        setError(error instanceof Error ? error.message : 'The AI model could not write the text.');
      } finally {
        if (serial === requestSerial) {
          generate.disabled = false;
        }
      }
    });

    output.addEventListener('input', () => {
      accept.disabled = !output.value.trim();
    });

    accept.addEventListener('click', () => {
      const text = output.value.trim();
      const replace = isImproving();
      if (!replace) {
        // Used now; until then they survive closing the popup.
        notes.value = '';
      }
      popup.close({ restoreFocus: false });
      openReplyComposer();
      if (replace) {
        editor.innerHTML = '';
      }
      appendToReplyEditor(plainTextToHtml(text), text);
    });
  }

  // "Translate…" in an entry's menu opens a popup; the ticket is not changed.
  function initialiseReplyTranslation() {
    const modal = document.querySelector('[data-ticket-translate-modal]');
    if (!(modal instanceof HTMLElement)) {
      return;
    }
    const form = modal.querySelector('[data-ticket-translate-form]');
    const from = modal.querySelector('[data-ticket-translate-from]');
    const to = modal.querySelector('[data-ticket-translate-to]');
    const original = modal.querySelector('[data-ticket-translate-original]');
    const result = modal.querySelector('[data-ticket-translate-result]');
    const statusText = modal.querySelector('[data-ticket-translate-status]');
    const errorText = modal.querySelector('[data-ticket-translate-error]');
    const submit = modal.querySelector('[data-ticket-translate-submit]');
    const copy = modal.querySelector('[data-ticket-translate-copy]');
    const insert = modal.querySelector('[data-ticket-translate-insert]');
    let replyId = '';
    // Raised to drop the answer to a request the technician has moved on from.
    let requestSerial = 0;

    function setError(message) {
      errorText.hidden = !message;
      errorText.textContent = message || '';
    }

    function clearResult() {
      requestSerial += 1;
      result.value = '';
      statusText.textContent = '';
      setError('');
      copy.disabled = true;
      insert.disabled = true;
      submit.disabled = false;
    }

    const popup = createPopup(modal, clearResult);

    document.addEventListener('click', (event) => {
      const button = event.target instanceof Element ? event.target.closest('[data-reply-translate]') : null;
      const reply = button ? button.closest('[data-ticket-reply]') : null;
      if (!reply) {
        return;
      }
      const content = reply.querySelector('[data-timeline-message-content]');
      replyId = reply.dataset.replyId || '';
      clearResult();
      from.value = 'auto';
      original.value = content instanceof HTMLElement ? content.innerText.trim() : '';
      popup.open(button.closest('[data-history-menu]')?.querySelector('summary') || button, submit);
      original.scrollTop = 0;
    });
    [from, to].forEach((select) => select.addEventListener('change', clearResult));

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      clearResult();
      if (from.value === to.value) {
        setError('Choose two different languages.');
        return;
      }
      const serial = requestSerial;
      submit.disabled = true;
      statusText.textContent = 'Translating…';
      try {
        const answer = await postForRewrite(
          `/admin/tickets/${encodeURIComponent(modal.dataset.ticketId || '')}/replies/${encodeURIComponent(replyId)}/translate`,
          { source: from.value, language: to.value },
        );
        if (serial !== requestSerial) {
          return;
        }
        result.value = String(answer.text || '');
        result.scrollTop = 0;
        copy.disabled = false;
        insert.disabled = false;
        statusText.textContent = answer.detected_language
          ? `Detected language: ${answer.detected_language}. Check the translation before you rely on it.`
          : 'Translated. Check the translation before you rely on it.';
      } catch (error) {
        if (serial !== requestSerial) {
          return;
        }
        statusText.textContent = '';
        setError(error instanceof Error ? error.message : 'The entry could not be translated.');
      } finally {
        if (serial === requestSerial) {
          submit.disabled = false;
        }
      }
    });

    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(result.value);
        statusText.textContent = 'Translation copied.';
      } catch (error) {
        result.focus();
        result.select();
        statusText.textContent = 'Press Ctrl+C or Command+C to copy the selected translation.';
      }
    });

    insert.addEventListener('click', () => {
      const text = result.value;
      popup.close({ restoreFocus: false });
      openReplyComposer();
      appendToReplyEditor(plainTextToHtml(text), text);
    });
  }

  function appendToReplyEditor(html, text) {
    const editor = document.querySelector('#ticket-reply-form [data-rich-text-content]');
    const fallback = document.querySelector('#ticket-reply-form [data-rich-text-value]');
    if (editor instanceof HTMLElement) {
      const current = editor.innerHTML.trim();
      editor.innerHTML = current ? `${current}${html}` : html;
      editor.dispatchEvent(new Event('input', { bubbles: true }));
      editor.focus();
      return;
    }
    if (fallback instanceof HTMLTextAreaElement) {
      fallback.value = fallback.value.trim() ? `${fallback.value}\n\n${text}` : text;
      fallback.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  function initialiseTriageQuestions() {
    const button = document.querySelector('[data-ticket-triage-ask]');
    if (!(button instanceof HTMLButtonElement)) {
      return;
    }
    button.addEventListener('click', () => {
      let questions = [];
      try {
        questions = JSON.parse(button.getAttribute('data-questions') || '[]');
      } catch (error) {
        questions = [];
      }
      questions = Array.isArray(questions) ? questions.map((item) => String(item)).filter(Boolean) : [];
      if (!questions.length) {
        return;
      }
      const intro = 'To help us look into this, could you let us know:';
      const html = `<p>${escapeHtml(intro)}</p><ul>${questions.map((item) => `<li>${escapeHtml(item)}</li>`).join('')}</ul>`;
      const text = `${intro}\n${questions.map((item) => `- ${item}`).join('\n')}`;
      const internal = document.querySelector('#ticket-reply-form input[name="isInternal"]');
      if (internal instanceof HTMLInputElement && internal.checked) {
        internal.checked = false;
        internal.dispatchEvent(new Event('change', { bubbles: true }));
      }
      appendToReplyEditor(html, text);
      const composer = document.querySelector('.ticket-reply-composer');
      if (composer instanceof HTMLDetailsElement) {
        composer.open = true;
      }
    });
  }

  function initialiseTimeEntryDraft() {
    const button = document.querySelector('[data-ticket-time-entry-draft]');
    if (!(button instanceof HTMLButtonElement)) {
      return;
    }
    const ticketId = button.getAttribute('data-ticket-id') || '';
    const statusEl = document.querySelector('[data-ticket-time-entry-status]');
    const form = document.getElementById('ticket-reply-form');

    function setStatus(message) {
      if (statusEl instanceof HTMLElement) {
        statusEl.textContent = message;
      }
    }

    button.addEventListener('click', async () => {
      if (!ticketId || button.disabled || !(form instanceof HTMLFormElement)) {
        return;
      }
      button.disabled = true;
      button.classList.add('is-loading');
      setStatus('Drafting a time entry from your recent activity...');
      try {
        const headers = { Accept: 'application/json' };
        const csrfToken = getCsrfToken();
        if (csrfToken) {
          headers['X-CSRF-Token'] = csrfToken;
        }
        const response = await fetch(`/admin/tickets/${encodeURIComponent(ticketId)}/time-entry-draft`, {
          method: 'POST',
          headers,
        });
        if (!response.ok) {
          throw new Error(await getApiErrorMessage(response, 'Unable to draft a time entry.'));
        }
        const draft = await response.json();
        const note = String(draft.note || '');
        appendToReplyEditor(`<p>${escapeHtml(note)}</p>`, note);
        const internal = form.querySelector('input[name="isInternal"]');
        if (internal instanceof HTMLInputElement && !internal.checked) {
          internal.checked = true;
          internal.dispatchEvent(new Event('change', { bubbles: true }));
        }
        const minutes = form.querySelector('input[name="minutesSpent"]');
        if (minutes instanceof HTMLInputElement && Number.isFinite(Number(draft.minutes))) {
          minutes.value = String(draft.minutes);
          minutes.dispatchEvent(new Event('input', { bubbles: true }));
          minutes.dispatchEvent(new Event('change', { bubbles: true }));
        }
        const labour = form.querySelector('select[name="labourTypeId"]');
        if (labour instanceof HTMLSelectElement && draft.labour_type_id) {
          labour.value = String(draft.labour_type_id);
          labour.dispatchEvent(new Event('change', { bubbles: true }));
        }
        setStatus(`${String(draft.basis || '')} Check the note and minutes, then post it as an internal note.`.trim());
      } catch (error) {
        setStatus(error instanceof Error ? error.message : 'Unable to draft a time entry.');
      } finally {
        button.disabled = false;
        button.classList.remove('is-loading');
      }
    });
  }

  function initialiseCannedResponses() {
    const pickerModal = document.querySelector('[data-canned-responses-modal]');
    const createModal = document.querySelector('[data-canned-response-create-modal]');
    const editor = document.querySelector('[data-rich-text-content]');
    const fallback = document.querySelector('[data-rich-text-value]');
    const ticketId = pickerModal ? pickerModal.getAttribute('data-ticket-id') : '';
    let loadedResponses = null;

    function show(modal) {
      if (modal instanceof HTMLElement) {
        modal.hidden = false;
      }
    }

    function hide(modal) {
      if (modal instanceof HTMLElement) {
        modal.hidden = true;
      }
    }

    async function loadResponses() {
      if (loadedResponses || !ticketId) {
        return loadedResponses || [];
      }
      const response = await fetch(`/admin/tickets/${ticketId}/canned-responses`, {
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) {
        throw new Error(await getApiErrorMessage(response, 'Unable to load canned responses.'));
      }
      const data = await response.json();
      loadedResponses = Array.isArray(data.responses) ? data.responses : [];
      return loadedResponses;
    }

    function cannedResponseTextToHtml(text) {
      return String(text)
        .replace(/\r\n?/g, '\n')
        .trim()
        .split(/\n{2,}/)
        .map((paragraph) => paragraph
          .split('\n')
          .map((line) => escapeHtml(line))
          .join('<br>'))
        .map((paragraph) => `<p>${paragraph || '<br>'}</p>`)
        .join('');
    }

    function appendResponse(text) {
      const responseText = typeof text === 'string' ? text.replace(/\r\n?/g, '\n').trim() : '';
      if (!responseText) {
        return;
      }
      if (editor instanceof HTMLElement) {
        const current = editor.innerHTML.trim();
        const responseHtml = cannedResponseTextToHtml(responseText);
        editor.innerHTML = current ? `${current}${responseHtml}` : responseHtml;
        editor.dispatchEvent(new Event('input', { bubbles: true }));
        editor.focus();
        return;
      }
      if (fallback instanceof HTMLTextAreaElement) {
        fallback.value = fallback.value.trim() ? `${fallback.value}\n\n${responseText}` : responseText;
        fallback.dispatchEvent(new Event('input', { bubbles: true }));
      }
    }

    document.querySelectorAll('[data-canned-responses-open]').forEach((button) => {
      button.addEventListener('click', async () => {
        show(pickerModal);
        const error = pickerModal ? pickerModal.querySelector('[data-canned-responses-error]') : null;
        if (error instanceof HTMLElement) {
          error.hidden = true;
          error.textContent = '';
        }
        try {
          await loadResponses();
        } catch (loadError) {
          if (error instanceof HTMLElement) {
            error.textContent = loadError instanceof Error ? loadError.message : 'Unable to load canned responses.';
            error.hidden = false;
          }
        }
      });
    });

    document.querySelectorAll('[data-canned-response-insert]').forEach((button) => {
      button.addEventListener('click', async () => {
        const id = button.getAttribute('data-response-id');
        try {
          const responses = await loadResponses();
          const selected = responses.find((response) => String(response.id) === String(id));
          appendResponse(selected ? selected.body : '');
          hide(pickerModal);
        } catch (error) {
          console.error('Unable to insert canned response:', error);
        }
      });
    });

    document.querySelectorAll('[data-canned-responses-close]').forEach((button) => {
      button.addEventListener('click', () => hide(pickerModal));
    });
    document.querySelectorAll('[data-canned-response-create-open]').forEach((button) => {
      button.addEventListener('click', () => show(createModal));
    });
    document.querySelectorAll('[data-canned-response-create-close]').forEach((button) => {
      button.addEventListener('click', () => hide(createModal));
    });
  }

  function formatCallDuration(totalSeconds) {
    const seconds = Number(totalSeconds);
    if (!Number.isFinite(seconds) || seconds <= 0) {
      return '';
    }
    const minutes = Math.floor(seconds / 60);
    const remainder = Math.floor(seconds % 60);
    return `${minutes}m ${String(remainder).padStart(2, '0')}s`;
  }

  function renderCallTranscriptLines(container, transcription) {
    container.replaceChildren();
    const lines = String(transcription || '').split('\n');
    lines.forEach((line) => {
      const row = document.createElement('div');
      row.className = 'call-transcript__line';
      const match = line.match(/^\s*(?:\[[^\]]*\]\s*)?\*\*(Caller|Callee):\*\*/i);
      if (match) {
        row.classList.add(`call-transcript__line--${match[1].toLowerCase()}`);
      }
      const parts = line.split(/\*\*(Caller|Callee):\*\*/i);
      parts.forEach((part, index) => {
        if (index % 2 === 1) {
          const speaker = document.createElement('strong');
          speaker.textContent = `${part}:`;
          row.appendChild(speaker);
        } else if (part) {
          row.appendChild(document.createTextNode(part));
        }
      });
      if (!line.trim()) {
        row.classList.add('call-transcript__line--blank');
      }
      container.appendChild(row);
    });
  }

  function initialiseCallTranscripts() {
    const modal = document.getElementById('call-transcript-modal');
    const triggers = document.querySelectorAll('[data-call-transcript-open]');
    if (!modal || !triggers.length) {
      return;
    }
    const titleElement = modal.querySelector('[data-call-transcript-title]');
    const metaElement = modal.querySelector('[data-call-transcript-meta]');
    const contentElement = modal.querySelector('[data-call-transcript-content]');
    if (!titleElement || !metaElement || !contentElement) {
      return;
    }
    let activeTrigger = null;

    function closeModal() {
      modal.hidden = true;
      modal.classList.remove('is-visible');
      modal.setAttribute('aria-hidden', 'true');
      document.removeEventListener('keydown', handleKeydown);
      if (activeTrigger && typeof activeTrigger.focus === 'function') {
        activeTrigger.focus();
      }
      activeTrigger = null;
    }

    function handleKeydown(event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeModal();
      }
    }

    function renderTranscript(trigger, data) {
      renderCallTranscriptLines(contentElement, data.transcription);
      if (modal.dataset.callTranscriptCanRedact !== 'true' || !window.MyPortalTranscriptRedaction) {
        return;
      }
      window.MyPortalTranscriptRedaction.attach(contentElement, {
        recordingId: data.recording_id,
        transcription: data.transcription,
        onUpdate: (recording) => {
          data.transcription = recording.transcription || '';
          data.ai_summary = recording.ai_summary;
          const preview = trigger.parentElement?.querySelector('[data-call-transcript-preview]');
          if (preview) {
            preview.textContent = data.transcription;
          }
          renderTranscript(trigger, data);
        },
      });
    }

    function openModal(trigger, data) {
      activeTrigger = trigger;
      titleElement.textContent = data.title || 'Call transcription';
      const meta = [];
      if (data.call_date) {
        const parsed = new Date(data.call_date);
        if (!Number.isNaN(parsed.getTime())) {
          meta.push(parsed.toLocaleString());
        }
      }
      const duration = formatCallDuration(data.duration_seconds);
      if (duration) {
        meta.push(duration);
      }
      if (data.file_name) {
        meta.push(data.file_name);
      }
      metaElement.textContent = meta.join(' · ');
      renderTranscript(trigger, data);
      if (window.MyPortalCallSummary) {
        window.MyPortalCallSummary.mount(modal.querySelector('[data-call-summary]'), {
          recordingId: data.recording_id,
          hasTranscription: Boolean(data.transcription),
          summary: data.ai_summary,
          status: data.ai_summary_status,
          canGenerate: modal.dataset.callSummaryCanGenerate === 'true',
          onUpdate: (recording) => {
            data.ai_summary = recording.ai_summary;
            data.ai_summary_status = recording.ai_summary_status;
          },
        });
      }
      modal.hidden = false;
      modal.classList.add('is-visible');
      modal.setAttribute('aria-hidden', 'false');
      document.addEventListener('keydown', handleKeydown);
      contentElement.scrollTop = 0;
      if (contentElement.parentElement) {
        contentElement.parentElement.scrollTop = 0;
      }
      const closeButton = modal.querySelector('button[data-call-transcript-close]');
      if (closeButton) {
        closeButton.focus();
      }
    }

    modal.querySelectorAll('[data-call-transcript-close]').forEach((element) => {
      element.addEventListener('click', closeModal);
    });

    triggers.forEach((trigger) => {
      const dataElement = trigger.parentElement?.querySelector('[data-call-transcript-data]');
      if (!dataElement) {
        return;
      }
      let data = null;
      try {
        data = JSON.parse(dataElement.textContent || '{}');
      } catch (error) {
        console.error('Unable to read call transcription:', error);
        return;
      }
      trigger.hidden = false;
      trigger.addEventListener('click', (event) => {
        event.preventDefault();
        openModal(trigger, data || {});
      });
    });
  }

  function ready() {
    const messageWrappers = document.querySelectorAll('[data-timeline-message]');

    messageWrappers.forEach((wrapper) => {
      const toggle = wrapper.parentElement?.querySelector('[data-timeline-message-toggle]');
      if (!(toggle instanceof HTMLButtonElement)) {
        return;
      }

      initialiseTimelineMessage(wrapper, toggle);
    });

    initialisePersistentTicketSections();
    initialiseTicketSplit();
    initialiseTicketHistory();
    initialiseReplyVisibility();
    initialiseReplyTimeEditing();
    initialiseReplyTroubleshooting();
    initialiseCallRecordingTimeEditing();
    initialiseCallTranscripts();
    initialiseTicketDetailsAutosave();
    initialiseShipmentWatchProviderDetection();
    initialiseAssetSelector();
    initialiseRequesterSelector();
    initialiseTaskManagement();
    initialiseWatcherManagement();
    initialiseTicketMentions();
    initialiseCannedResponses();
    initialiseAiWriter();
    initialiseReplyTranslation();
    initialiseTriageQuestions();
    initialiseTimeEntryDraft();
    initialiseAttachmentActions();
    initTicketRelated();
    convertUtcElements();
    initialiseBookingModal();
    initialiseAutomationHistoryModal();
  }

  function initialiseBookingModal() {
    // Find all booking buttons with cal.com links and configure them to open in new tabs
    const bookingButtons = document.querySelectorAll('[data-cal-link]');
    
    if (!bookingButtons.length) {
      return;
    }

    bookingButtons.forEach((button) => {
      const calLink = button.dataset.calLink;
      const ticketId = button.dataset.ticketId;
      const ticketSubject = button.dataset.ticketSubject || '';
      const userName = button.dataset.userName || '';
      const userEmail = button.dataset.userEmail || '';
      const userPhone = button.dataset.userPhone || '';

      if (!calLink) {
        return;
      }

      // Build ticket URL for additional notes (use current page URL)
      const ticketUrl = window.location.href;

      try {
        // Build Cal.com URL with query parameters for prefill
        // Cal.com supports query parameters: name, email, phone, notes, etc.
        const url = new URL(calLink);
        
        // Add name if available
        if (userName && userName.trim()) {
          url.searchParams.set('name', userName.trim());
        }
        
        // Add email if available
        if (userEmail && userEmail.trim()) {
          url.searchParams.set('email', userEmail.trim());
        }

        // Add phone if available
        if (userPhone && userPhone.trim()) {
          url.searchParams.set('phone', userPhone.trim());
        }

        // Add ticket-specific parameters for Cal.com
        if (ticketId) {
          // Add TicketNumber parameter
          url.searchParams.set('TicketNumber', ticketId);
          
          // Add title parameter with format: {ticketId} - {ticketSubject}
          const trimmedSubject = ticketSubject ? ticketSubject.trim() : '';
          url.searchParams.set('title', trimmedSubject ? `${ticketId} - ${trimmedSubject}` : ticketId);
          
          // Add TicketURL parameter with direct link to ticket
          url.searchParams.set('TicketURL', ticketUrl);
        }

        // Build notes with ticket information using array for cleaner handling
        const noteParts = [];
        if (ticketId && ticketSubject) {
          noteParts.push(`Ticket #${ticketId} - ${ticketSubject}`);
        } else if (ticketId) {
          noteParts.push(`Ticket #${ticketId}`);
        }
        noteParts.push(`Ticket URL: ${ticketUrl}`);
        
        const notes = noteParts.join('\n\n');
        if (notes) {
          url.searchParams.set('notes', notes);
        }

        // Store the final URL with prefill parameters as the data-cal-link
        button.setAttribute('data-cal-link', url.toString());
        
        // Add click handler to open link in new tab
        button.addEventListener('click', (event) => {
          event.preventDefault();
          const finalUrl = button.getAttribute('data-cal-link');
          if (finalUrl) {
            window.open(finalUrl, '_blank', 'noopener,noreferrer');
          }
        });
      } catch (error) {
        // Log error if URL construction fails, but don't break the page
        console.error('Failed to build Cal.com booking URL:', error);
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { ready(); initialiseTicketPageClock(); });
  } else {
    ready();
    initialiseTicketPageClock();
  }
})();
