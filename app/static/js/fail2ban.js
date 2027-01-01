/*
 * Fail2ban page (/admin/fail2ban): the Recent connections row actions.
 *
 * - "View log lines" fetches /admin/fail2ban/address?ip=… and lists the
 *   address's entries from the last 24 hours in #f2b-lines-modal.
 * - "Check reputation" posts to /admin/fail2ban/reputation and shows what
 *   Shodan knows about the address in #f2b-rep-modal (a fresh lookup spends
 *   one Shodan credit; recent results are reused for free).
 * - "View WHOIS" gets /admin/fail2ban/whois?ip=… (the saved answer, no
 *   query) and shows the ISP, network, country and full record in
 *   #f2b-whois-modal; "Refresh WHOIS" (and "Look up now" when nothing is
 *   saved) posts to /admin/fail2ban/whois, which queries the registry within
 *   its daily limit.
 * - "Block…" opens #f2b-block-modal, which posts to
 *   /admin/fail2ban/block/options to look the address up in WHOIS and offers
 *   to block just the address or the whole range it belongs to. The form posts
 *   to /admin/fail2ban/block, and a root job on the server does the blocking.
 *   Nothing here can unblock; the modal shows the command for that.
 *
 * Addresses come from server-rendered data-ip attributes that the server has
 * already validated as IP addresses; everything is written with textContent.
 */
(function () {
  'use strict';

  const MANUAL_JAIL = 'myportal-manual';

  function openModal(modal, trigger) {
    if (!modal) return;
    modal.hidden = false;
    modal._f2bTrigger = trigger || null;
    const focusTarget = modal.querySelector('.modal__close');
    if (focusTarget) focusTarget.focus();
  }

  // main.js only clicks a modal's close button on Escape; each page closes
  // its own modals, so handle the X, Close and Escape here.
  function closeModal(modal) {
    if (!modal || modal.hidden) return;
    modal.hidden = true;
    const trigger = modal._f2bTrigger;
    const menu = trigger && trigger.closest('details');
    const focusTarget = menu ? menu.querySelector('summary') : trigger;
    if (focusTarget && document.contains(focusTarget)) focusTarget.focus();
  }

  document.querySelectorAll('#f2b-lines-modal, #f2b-block-modal, #f2b-rep-modal, #f2b-whois-modal').forEach((modal) => {
    modal.addEventListener('click', (event) => {
      if (event.target.closest('[data-modal-close]')) {
        event.preventDefault();
        closeModal(modal);
      }
    });
  });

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
  let blockRequest = 0;
  let blockIp = '';
  let blockRange = null;

  function renderUnblock() {
    const whole = blockRange && blockModal.querySelector('[name="scope"][value="range"]').checked;
    const networks = whole ? blockRange.networks : [blockIp];
    blockModal.querySelector('[data-f2b-unblock-command]').textContent =
      `sudo fail2ban-client set ${MANUAL_JAIL} unbanip ${networks.join(' ')}`;
    const warning = blockModal.querySelector('[data-f2b-block-range-warning]');
    warning.textContent = whole && blockRange.customers
      ? `${blockRange.customers === 1 ? 'One of your customers\u2019 addresses is' : `${blockRange.customers} of your customers\u2019 addresses are`} in this range. Blocking it cuts them off.`
      : '';
    warning.hidden = !warning.textContent;
  }

  function blockWarning(data) {
    if (data.known === 'current') {
      return 'Your tray agents report this address as their public IP right now. Blocking it cuts off those devices and anyone else on that network.';
    }
    if (data.known === 'historical') {
      return 'Your tray agents used this address before. Check it no longer belongs to a customer before blocking it.';
    }
    if (data.blocked === 'true') {
      return 'Fail2ban is already blocking this address.';
    }
    return '';
  }

  function setBlockWarning(text) {
    const warning = blockModal.querySelector('[data-f2b-block-warning]');
    warning.textContent = text;
    warning.hidden = !text;
  }

  function setBlockStatus(text) {
    const status = blockModal.querySelector('[data-f2b-block-status]');
    status.textContent = text;
    status.hidden = !text;
  }

  function renderBlockOptions(result) {
    const submit = blockModal.querySelector('[data-f2b-block-submit]');
    const owner = result.isp ? `, registered to ${result.isp}` : '';
    if (result.refused) {
      submit.disabled = true;
      setBlockStatus('');
      setBlockWarning(`This address can\u2019t be blocked. ${result.refused}.`);
      return;
    }
    if (!result.range) {
      setBlockStatus('WHOIS has no range for this address, so only the address can be blocked.');
      return;
    }
    const names = result.range.networks;
    const shown = names.length > 3 ? `${names.slice(0, 3).join(', ')} and ${names.length - 3} more` : names.join(', ');
    if (result.range.refused) {
      setBlockStatus(`The range ${shown}${owner} can\u2019t be blocked. ${result.range.refused}.`);
      return;
    }
    blockRange = result.range;
    const size = result.range.addresses ? ` (${result.range.addresses.toLocaleString()} addresses)` : '';
    blockModal.querySelector('[data-f2b-block-range-text]').textContent = `${shown}${size}${owner}`;
    blockModal.querySelector('[data-f2b-block-range]').hidden = false;
    setBlockStatus('');
  }

  async function loadBlockOptions() {
    const requestId = ++blockRequest;
    setBlockStatus('Looking up the range in WHOIS\u2026 You can block just the address without waiting.');
    try {
      const response = await fetch(blockModal.getAttribute('data-f2b-block-url'), {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
        credentials: 'same-origin',
        body: JSON.stringify({ ip: blockIp }),
      });
      const result = await response.json().catch(() => ({}));
      if (requestId !== blockRequest) return;
      if (!response.ok) {
        setBlockStatus(result.detail || 'The range couldn\u2019t be looked up. You can still block just the address.');
        return;
      }
      renderBlockOptions(result);
    } catch (error) {
      if (requestId === blockRequest) setBlockStatus('The range couldn\u2019t be looked up. You can still block just the address.');
    }
  }

  function openBlock(trigger, data) {
    if (!blockModal || !data.ip) return;
    blockIp = data.ip;
    blockRange = null;
    blockModal.querySelector('[data-f2b-block-title]').textContent = `Block ${data.ip}`;
    blockModal.querySelector('[data-f2b-block-ip]').value = data.ip;
    blockModal.querySelector('[data-f2b-block-address]').textContent = data.ip;
    blockModal.querySelector('[name="scope"][value="address"]').checked = true;
    blockModal.querySelector('[data-f2b-block-range]').hidden = true;
    blockModal.querySelector('[data-f2b-block-submit]').disabled = false;
    blockModal.querySelector('[data-f2b-copy-status]').textContent = '';
    setBlockWarning(blockWarning(data));
    renderUnblock();
    openModal(blockModal, trigger);
    loadBlockOptions();
  }

  if (blockModal) blockModal.addEventListener('change', renderUnblock);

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

  /* ----------------------------------------------------------- reputation */

  const repModal = document.getElementById('f2b-rep-modal');
  let repRequest = 0;
  let repData = null;

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') || '' : '';
  }

  function setRepStatus(text) {
    const status = repModal.querySelector('[data-f2b-rep-status]');
    if (status) {
      status.textContent = text;
      status.hidden = !text;
    }
  }

  function fillList(list, items) {
    list.textContent = '';
    items.forEach((text) => {
      const item = document.createElement('li');
      item.textContent = text;
      list.append(item);
    });
    list.hidden = items.length === 0;
  }

  function renderRep(result) {
    const rep = result.reputation || {};
    const summary = result.summary || {};
    const verdict = repModal.querySelector('[data-f2b-rep-verdict]');
    verdict.className = `status status--${rep.level || 'neutral'}`;
    verdict.textContent = rep.label || 'Unknown';
    fillList(repModal.querySelector('[data-f2b-rep-reasons]'), rep.reasons || []);
    const facts = [];
    if (summary.org) facts.push(['Organisation', summary.org]);
    if (summary.isp && summary.isp !== summary.org) facts.push(['Provider', summary.isp]);
    if (summary.country) facts.push(['Location', [summary.city, summary.country].filter(Boolean).join(', ')]);
    if ((summary.hostnames || []).length) facts.push(['Host names', summary.hostnames.slice(0, 5).join(', ')]);
    if ((result.tags || []).length) facts.push(['Shodan tags', result.tags.join(', ')]);
    if ((summary.ports || []).length) facts.push(['Open ports', summary.ports.slice(0, 30).join(', ')]);
    if ((summary.vulns || []).length) facts.push(['Known CVEs', String(summary.vulns.length)]);
    const list = repModal.querySelector('[data-f2b-rep-facts]');
    list.textContent = '';
    facts.forEach(([label, value]) => {
      const wrap = document.createElement('div');
      const term = document.createElement('dt');
      term.textContent = label;
      const detail = document.createElement('dd');
      detail.textContent = value;
      wrap.append(term, detail);
      list.append(wrap);
    });
    list.hidden = facts.length === 0;
    repModal.querySelector('[data-f2b-rep-body]').hidden = false;
    const when = result.looked_up_at ? formatTime(result.looked_up_at.endsWith('Z') ? result.looked_up_at : `${result.looked_up_at}Z`) : '';
    setRepStatus(result.from_cache ? `Saved result from ${when}. Check again to spend a credit on a fresh lookup.` : `Looked up just now (${when}).`);
    const refresh = repModal.querySelector('[data-f2b-rep-refresh]');
    if (refresh) refresh.hidden = !result.from_cache;
  }

  async function loadRep(refresh) {
    if (!repData) return;
    const requestId = ++repRequest;
    repModal.querySelector('[data-f2b-rep-body]').hidden = true;
    setRepStatus('Checking Shodan…');
    try {
      const response = await fetch(repModal.getAttribute('data-f2b-rep-url'), {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
        credentials: 'same-origin',
        body: JSON.stringify({ ip: repData.ip, refresh: Boolean(refresh) }),
      });
      const result = await response.json().catch(() => ({}));
      if (requestId !== repRequest) return;
      if (!response.ok) {
        setRepStatus(result.detail || 'Shodan could not be checked.');
        return;
      }
      renderRep(result);
    } catch (error) {
      if (requestId === repRequest) setRepStatus('Shodan could not be checked. Check your connection and try again.');
    }
  }

  function openRep(trigger, data) {
    if (!repModal || !data.ip) return;
    repData = data;
    const title = repModal.querySelector('[data-f2b-rep-title]');
    if (title) title.textContent = data.ip;
    const blockButton = repModal.querySelector('[data-f2b-rep-block]');
    if (blockButton) blockButton.hidden = !data.blockable;
    openModal(repModal, trigger);
    loadRep(false);
  }

  if (repModal) {
    const refresh = repModal.querySelector('[data-f2b-rep-refresh]');
    if (refresh) refresh.addEventListener('click', () => loadRep(true));
    const blockButton = repModal.querySelector('[data-f2b-rep-block]');
    if (blockButton) {
      blockButton.addEventListener('click', () => {
        if (!repData) return;
        repModal.hidden = true;
        openBlock(repModal._f2bTrigger, repData);
      });
    }
  }

  /* ---------------------------------------------------------------- whois */

  const whoisModal = document.getElementById('f2b-whois-modal');
  let whoisRequest = 0;
  let whoisIp = '';

  function setWhoisStatus(text) {
    const status = whoisModal.querySelector('[data-f2b-whois-status]');
    if (status) {
      status.textContent = text;
      status.hidden = !text;
    }
  }

  function whoisTime(value) {
    if (!value) return '';
    return formatTime(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
  }

  function renderWhois(saved) {
    const summary = saved.summary || {};
    const facts = [];
    if (saved.status !== 'found') {
      facts.push(['Result', 'The registry has no network record for this address.']);
    }
    if (summary.isp) facts.push(['ISP', summary.isp]);
    if (summary.upstream) facts.push(['Network', summary.upstream]);
    if (summary.asn) facts.push(['AS number', summary.route ? `${summary.asn} (route ${summary.route})` : summary.asn]);
    if (summary.country) {
      facts.push(['Country', summary.country_name ? `${summary.country_name} (${summary.country})` : summary.country]);
    }
    if (summary.netname) facts.push(['Network name', summary.netname]);
    if (summary.description && summary.description !== summary.isp) facts.push(['Description', summary.description]);
    if (summary.range) facts.push(['Address range', summary.range]);
    if (summary.abuse_email) facts.push(['Report abuse to', summary.abuse_email]);
    if (saved.registry || saved.server) facts.push(['Registry', [saved.registry, saved.server].filter(Boolean).join(' · ')]);
    const list = whoisModal.querySelector('[data-f2b-whois-facts]');
    list.textContent = '';
    facts.forEach(([label, value]) => {
      const wrap = document.createElement('div');
      const term = document.createElement('dt');
      term.textContent = label;
      const detail = document.createElement('dd');
      detail.textContent = value;
      wrap.append(term, detail);
      list.append(wrap);
    });
    list.hidden = facts.length === 0;
    const raw = whoisModal.querySelector('[data-f2b-whois-raw]');
    const rawWrap = whoisModal.querySelector('[data-f2b-whois-raw-wrap]');
    raw.textContent = saved.raw_text || '';
    rawWrap.hidden = !saved.raw_text;
    whoisModal.querySelector('[data-f2b-whois-body]').hidden = false;
    const when = whoisTime(saved.looked_up_at);
    let note;
    if (!saved.from_cache) note = `Looked up just now (${when}).`;
    else if (saved.source_ip) note = `Saved from the lookup of ${saved.source_ip} in the same network range, ${when}.`;
    else note = `Saved result from ${when}.`;
    setWhoisStatus(note);
    whoisModal.querySelector('[data-f2b-whois-refresh]').hidden = false;
    whoisModal.querySelector('[data-f2b-whois-lookup]').hidden = true;
  }

  async function loadWhois(mode) {
    if (!whoisIp) return;
    const requestId = ++whoisRequest;
    whoisModal.querySelector('[data-f2b-whois-body]').hidden = true;
    whoisModal.querySelector('[data-f2b-whois-refresh]').hidden = true;
    whoisModal.querySelector('[data-f2b-whois-lookup]').hidden = true;
    const url = new URL(whoisModal.getAttribute('data-f2b-whois-url'), window.location.origin);
    let options;
    if (mode === 'view') {
      setWhoisStatus('Loading…');
      url.searchParams.set('ip', whoisIp);
      options = { headers: { Accept: 'application/json' }, credentials: 'same-origin' };
    } else {
      setWhoisStatus('Asking the registry…');
      options = {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
        credentials: 'same-origin',
        body: JSON.stringify({ ip: whoisIp, refresh: mode === 'refresh' }),
      };
    }
    try {
      const response = await fetch(url.toString(), options);
      const result = await response.json().catch(() => ({}));
      if (requestId !== whoisRequest) return;
      if (!response.ok) {
        setWhoisStatus(result.detail || 'WHOIS could not be loaded.');
        whoisModal.querySelector('[data-f2b-whois-refresh]').hidden = mode === 'view';
        return;
      }
      if (!result.saved) {
        setWhoisStatus('MyPortal hasn\u2019t looked this address up yet. It will in the background soon, or look it up now.');
        whoisModal.querySelector('[data-f2b-whois-lookup]').hidden = false;
        return;
      }
      renderWhois(result.saved);
    } catch (error) {
      if (requestId === whoisRequest) setWhoisStatus('WHOIS could not be loaded. Check your connection and try again.');
    }
  }

  function openWhois(trigger, ip, refresh) {
    if (!whoisModal || !ip) return;
    whoisIp = ip;
    const title = whoisModal.querySelector('[data-f2b-whois-title]');
    if (title) title.textContent = ip;
    openModal(whoisModal, trigger);
    loadWhois(refresh ? 'refresh' : 'view');
  }

  if (whoisModal) {
    whoisModal.querySelector('[data-f2b-whois-refresh]').addEventListener('click', () => loadWhois('refresh'));
    whoisModal.querySelector('[data-f2b-whois-lookup]').addEventListener('click', () => loadWhois('lookup'));
  }

  /* ----------------------------------------------------------------- ISPs */

  // "Details" opens the blocked ISP below the table instead of changing the
  // page's section, which follows the address bar's hash.
  document.addEventListener('click', (event) => {
    const link = event.target.closest('a[href^="#f2b-isp-"]');
    const details = link && document.getElementById(link.getAttribute('href').slice(1));
    if (!details) return;
    event.preventDefault();
    details.open = true;
    details.scrollIntoView({ block: 'nearest' });
    details.querySelector('summary').focus();
  });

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
    const rep = event.target.closest('[data-f2b-rep-open]');
    if (rep) {
      event.preventDefault();
      closeMenu(rep);
      openRep(rep, blockDataFor(rep.getAttribute('data-ip') || ''));
      return;
    }
    const whoisTrigger = event.target.closest('[data-f2b-whois-open]');
    if (whoisTrigger) {
      event.preventDefault();
      closeMenu(whoisTrigger);
      openWhois(whoisTrigger, whoisTrigger.getAttribute('data-ip') || '', whoisTrigger.getAttribute('data-refresh') === 'true');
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
