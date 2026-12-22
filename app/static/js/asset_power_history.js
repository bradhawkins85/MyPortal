// Draws the asset page's 7-day power and sign-in chart: one row per local day
// (newest first), with a bar for each stretch the device was on, shaded by
// whether someone was signed in. Data comes from [data-asset-power-data].
(function () {
  'use strict';

  const DAY_FORMAT = { weekday: 'short', day: 'numeric', month: 'short' };
  const TIME_FORMAT = { hour: '2-digit', minute: '2-digit' };

  function parseData(root) {
    const node = root.querySelector('[data-asset-power-data]');
    if (!node) return null;
    try {
      return JSON.parse(node.textContent || '{}');
    } catch (error) {
      return null;
    }
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function describe(start, end, user, ongoing) {
    const sameDay = start.toDateString() === end.toDateString();
    const from = start.toLocaleString(undefined, { ...DAY_FORMAT, ...TIME_FORMAT });
    const to = ongoing
      ? 'now'
      : end.toLocaleString(undefined, sameDay ? TIME_FORMAT : { ...DAY_FORMAT, ...TIME_FORMAT });
    return `On ${from} – ${to}. ${user ? `Signed in: ${user}` : 'Nobody signed in'}`;
  }

  function axis() {
    const row = el('div', 'asset-power__row asset-power__row--axis');
    row.setAttribute('aria-hidden', 'true');
    row.appendChild(el('span', 'asset-power__day', 'Day'));
    const scale = el('div', 'asset-power__scale');
    [0, 3, 6, 9, 12, 15, 18, 21, 24].forEach((hour) => {
      const tick = el('span', 'asset-power__tick', String(hour).padStart(2, '0'));
      tick.style.left = `${(hour / 24) * 100}%`;
      scale.appendChild(tick);
    });
    row.appendChild(scale);
    return row;
  }

  function render(root) {
    const data = parseData(root);
    const chart = root.querySelector('[data-asset-power-chart]');
    if (!data || !chart) return;
    const now = new Date(data.now);
    const sessions = (data.sessions || []).map((item) => ({
      start: new Date(item.start),
      end: new Date(item.end),
      user: item.user || '',
      ongoing: Boolean(item.ongoing),
    }));
    const days = Number(data.days) || 7;
    const list = el('div', 'asset-power__rows');
    list.setAttribute('role', 'list');
    chart.replaceChildren(axis(), list);

    for (let offset = 0; offset < days; offset += 1) {
      // Local midnights, so a row is a whole day even across DST changes.
      const dayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate() - offset);
      const dayEnd = new Date(now.getFullYear(), now.getMonth(), now.getDate() - offset + 1);
      const span = dayEnd - dayStart;
      const label = dayStart.toLocaleDateString(undefined, DAY_FORMAT);

      const row = el('div', 'asset-power__row');
      row.setAttribute('role', 'listitem');
      row.appendChild(el('span', 'asset-power__day', label));
      const track = el('div', 'asset-power__track');
      track.setAttribute('role', 'group');
      track.setAttribute('aria-label', label);

      let count = 0;
      sessions.forEach((session) => {
        const from = Math.max(session.start, dayStart);
        const to = Math.min(session.end, dayEnd);
        if (to < from || (to === from && session.start < dayStart)) return;
        const bar = el('span', `asset-power__bar asset-power__bar--${session.user ? 'user' : 'idle'}`);
        bar.style.left = `${((from - dayStart) / span) * 100}%`;
        bar.style.width = `${((to - from) / span) * 100}%`;
        const text = describe(session.start, session.end, session.user, session.ongoing);
        bar.title = text;
        bar.tabIndex = 0;
        bar.setAttribute('role', 'img');
        bar.setAttribute('aria-label', text);
        track.appendChild(bar);
        count += 1;
      });
      if (offset === 0) {
        const marker = el('span', 'asset-power__now');
        marker.style.left = `${((now - dayStart) / span) * 100}%`;
        marker.title = 'Now';
        track.appendChild(marker);
        const future = el('span', 'asset-power__future');
        future.style.left = marker.style.left;
        track.appendChild(future);
      }
      if (!count) {
        track.appendChild(el('span', 'visually-hidden', 'Off or offline all day'));
      }
      row.appendChild(track);
      list.appendChild(row);
    }
  }

  function init() {
    document.querySelectorAll('[data-asset-power]').forEach(render);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
