// NOC wallboard (/rmm/wallboard and kiosk links). Refreshes the board from
// its data URL every minute without reloading, keeps a clock, and shows the
// last good data with a note if a refresh fails. Text is only ever set with
// textContent. Without JavaScript the page reloads itself every minute.
(function () {
  'use strict';

  const root = document.querySelector('[data-wallboard]');
  if (!root) return;
  const url = root.getAttribute('data-wallboard-url');
  const refresh = Math.max(15, Number(root.getAttribute('data-wallboard-refresh')) || 60) * 1000;
  const clock = root.querySelector('[data-wb-clock]');
  const updated = root.querySelector('[data-wb-updated]');
  const error = root.querySelector('[data-wb-error]');

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function localTime(iso) {
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
  }

  function item(variant, title, line, detail, when) {
    const node = el('li', `wb-item wb-item--${variant}`);
    node.appendChild(el('strong', 'wb-item__title', title));
    if (line) node.appendChild(el('span', 'wb-item__line', line));
    if (detail) node.appendChild(el('span', 'wb-item__detail', detail));
    if (when) node.appendChild(el('span', 'wb-item__when', when));
    return node;
  }

  const builders = {
    checks: (row) => item('danger', row.check, [row.device, row.company].filter(Boolean).join(' · '), row.result, row.since_label),
    offline: (row) => item('warning', row.device, [row.company, row.os].filter(Boolean).join(' · '), '', `Last seen ${row.last_seen_label}`),
    tickets: (row) => item(row.state === 'breached' ? 'danger' : 'warning', `#${row.number} ${row.subject}`,
      [row.company, row.priority, row.assigned].filter(Boolean).join(' · '), '', row.state_label + (row.paused ? ' (paused)' : '')),
  };

  function render(data) {
    const title = root.querySelector('[data-wb-title]');
    if (title && data.title) title.textContent = data.title;
    Object.keys(builders).forEach((key) => {
      const list = root.querySelector(`[data-wb-list="${key}"]`);
      if (!list) return;
      const rows = Array.isArray(data[key]) ? data[key] : [];
      list.replaceChildren(...(rows.length ? rows.map(builders[key])
        : [el('li', 'wb-item wb-item--empty', list.getAttribute('data-wb-empty'))]));
    });
    const counts = data.counts || {};
    Object.keys(counts).forEach((key) => {
      const target = root.querySelector(`[data-wb-count="${key}"]`);
      if (target) target.textContent = String(counts[key]);
    });
    const variants = { failing_checks: 'danger', offline: 'warning', breached: 'danger', at_risk: 'warning' };
    Object.keys(variants).forEach((key) => {
      const tile = root.querySelector(`[data-wb-kpi="${key}"]`);
      if (tile) tile.className = `wb-kpi wb-kpi--${counts[key] ? variants[key] : 'success'}`;
    });
    if (updated && data.generated_at) updated.textContent = localTime(data.generated_at);
  }

  async function load() {
    try {
      const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' }, cache: 'no-store' });
      if (!response.ok) throw new Error(String(response.status));
      render(await response.json());
      if (error) error.hidden = true;
    } catch (err) {
      if (error) error.hidden = false;
    }
  }

  function tick() {
    if (clock) clock.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  if (updated) updated.textContent = localTime(updated.getAttribute('data-utc'));
  tick();
  window.setInterval(tick, 15000);
  window.setInterval(load, refresh);
})();
