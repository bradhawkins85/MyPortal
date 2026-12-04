// Customer booking page (templates/scheduling/public_booking.html). Without
// JavaScript the page reloads with ?kind=&duration=&day= to show times; this
// script loads them in place from /public/book/{token}/slots instead.
(function () {
  'use strict';

  const form = document.querySelector('[data-pb-form]');
  const dataBlock = document.getElementById('pb-data');
  if (!form || !dataBlock) return;
  let data;
  try {
    data = JSON.parse(dataBlock.textContent || '{}');
  } catch (error) {
    return;
  }
  const token = String(data.token || '');
  const kinds = Array.isArray(data.kinds) ? data.kinds : [];
  const times = form.querySelector('[data-pb-times]');
  const days = form.querySelector('.pb-days');
  const dayInput = form.querySelector('[data-pb-day-input]');
  const status = form.querySelector('[data-pb-status]');
  const contact = form.querySelector('[data-pb-contact]');
  const phone = form.querySelector('[data-pb-phone]');
  const address = form.querySelector('[data-pb-address]');
  const refresh = form.querySelector('[data-pb-refresh]');
  const timeStep = form.querySelector('[data-pb-time-step]');
  const summary = {};
  form.querySelectorAll('[data-pb-summary]').forEach((node) => {
    summary[node.getAttribute('data-pb-summary')] = node;
  });
  if (refresh) refresh.hidden = true;
  let request = 0;

  function selectedKind() {
    const input = form.querySelector('[name="kind"]:checked');
    return kinds.find((kind) => kind.key === (input && input.value)) || kinds[0];
  }

  function selectedDuration() {
    const input = form.querySelector('[name="duration"]:checked:not(:disabled)');
    return input ? input.value : '';
  }

  function toggleField(wrapper, show) {
    if (!wrapper) return;
    wrapper.hidden = !show;
    wrapper.querySelectorAll('input').forEach((input) => { input.disabled = !show; });
  }

  function showKind(kind) {
    form.querySelectorAll('[data-pb-durations]').forEach((group) => {
      const active = group.getAttribute('data-pb-durations') === kind.key;
      group.hidden = !active;
      group.querySelectorAll('input').forEach((input) => { input.disabled = !active; });
      if (active && !group.querySelector('input:checked')) {
        const fallback = group.querySelector(`input[value="${CSS.escape(String(kind.default_duration))}"]`)
          || group.querySelector('input');
        if (fallback) fallback.checked = true;
      }
    });
    toggleField(phone, Boolean(kind.needs_phone));
    toggleField(address, Boolean(kind.needs_address));
    if (contact) contact.hidden = !(kind.needs_phone || kind.needs_address);
    if (timeStep) timeStep.textContent = (kind.needs_phone || kind.needs_address) ? '4' : '3';
  }

  function setSummary(key, text, placeholder) {
    const node = summary[key];
    if (!node) return;
    node.textContent = text || placeholder;
    node.classList.toggle('is-placeholder', !text);
  }

  function checkedLabel(selector) {
    const input = form.querySelector(selector);
    const text = input && input.nextElementSibling;
    return text ? text.textContent.trim() : '';
  }

  function updateSummary() {
    const kind = selectedKind();
    setSummary('kind', kind ? kind.label : '', 'Not chosen yet');
    setSummary('duration', checkedLabel('[name="duration"]:checked:not(:disabled)'), 'Not chosen yet');
    const activeDay = days && days.querySelector('.pb-day--active > span');
    setSummary('day', activeDay ? activeDay.textContent.trim() : '', 'Not chosen yet');
    setSummary('time', checkedLabel('[name="start"]:checked'), 'Pick a time');
  }

  function renderDays(list) {
    if (!days) return;
    days.replaceChildren(...list.map((day) => {
      const link = document.createElement('a');
      link.className = 'pb-day' + (day.date === dayInput.value ? ' pb-day--active' : '');
      link.href = `/public/book/${encodeURIComponent(token)}?day=${encodeURIComponent(day.date)}`;
      link.setAttribute('data-pb-day', day.date);
      if (day.date === dayInput.value) link.setAttribute('aria-current', 'date');
      const label = document.createElement('span');
      label.textContent = day.label;
      const count = document.createElement('span');
      count.className = 'pb-day__count';
      count.textContent = `${day.starts.length} free`;
      link.append(label, count);
      return link;
    }));
  }

  function laterDay(startDay) {
    const date = new Date(`${startDay}T00:00:00Z`);
    if (Number.isNaN(date.getTime())) return '';
    date.setUTCDate(date.getUTCDate() + 7);
    return date.toISOString().slice(0, 10);
  }

  function renderTimes(day, startDay) {
    const starts = day ? day.starts : [];
    if (!starts.length) {
      const empty = document.createElement('p');
      empty.className = 'pb-muted';
      const later = !day && startDay ? laterDay(startDay) : '';
      if (later) {
        empty.textContent = 'No free times in the next 7 days. ';
        const kind = selectedKind();
        const params = new URLSearchParams({ kind: kind ? kind.key : '', duration: selectedDuration(), day: later });
        const link = document.createElement('a');
        link.href = `/public/book/${encodeURIComponent(token)}?${params}`;
        link.textContent = 'Show later dates';
        empty.append(link);
      } else {
        empty.textContent = 'No free times on this day. Try another day.';
      }
      times.replaceChildren(empty);
      return;
    }
    times.replaceChildren(...starts.map((start) => {
      const label = document.createElement('label');
      label.className = 'pb-time';
      const input = document.createElement('input');
      input.type = 'radio';
      input.name = 'start';
      input.value = start.utc;
      const text = document.createElement('span');
      text.textContent = start.label;
      label.append(input, text);
      return label;
    }));
  }

  async function load(startDay) {
    const kind = selectedKind();
    if (!kind) return;
    const id = ++request;
    const params = new URLSearchParams({ kind: kind.key, duration: selectedDuration(), from: startDay });
    if (status) status.textContent = 'Finding free times…';
    try {
      const response = await fetch(`/public/book/${encodeURIComponent(token)}/slots?${params}`, {
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
      });
      if (!response.ok) throw new Error(String(response.status));
      const result = await response.json();
      if (id !== request) return;
      const list = Array.isArray(result.days) ? result.days : [];
      if (!list.some((day) => day.date === dayInput.value) && list.length) dayInput.value = list[0].date;
      renderDays(list);
      renderTimes(list.find((day) => day.date === dayInput.value), list.length ? '' : startDay);
      if (status) status.textContent = '';
      updateSummary();
      cache = { from: startDay, days: list };
    } catch (error) {
      if (id === request && status) status.textContent = 'Times could not be loaded. Use "Show times" to try again.';
      if (refresh) refresh.hidden = false;
    }
  }

  let cache = null;

  form.addEventListener('change', (event) => {
    const target = event.target;
    if (target.name === 'kind') {
      showKind(selectedKind());
      load(dayInput.value);
    } else if (target.name === 'duration') {
      load(dayInput.value);
    }
    updateSummary();
  });

  if (days) {
    days.addEventListener('click', (event) => {
      const link = event.target.closest('[data-pb-day]');
      if (!link) return;
      event.preventDefault();
      dayInput.value = link.getAttribute('data-pb-day');
      if (cache && cache.days.some((day) => day.date === dayInput.value)) {
        renderDays(cache.days);
        renderTimes(cache.days.find((day) => day.date === dayInput.value));
        updateSummary();
      } else {
        load(dayInput.value);
      }
    });
  }

  form.addEventListener('submit', (event) => {
    if (event.submitter && event.submitter.hasAttribute('formmethod')) return;
    if (!form.querySelector('[name="start"]:checked')) {
      event.preventDefault();
      if (status) status.textContent = 'Pick a time first.';
      times.scrollIntoView({ block: 'nearest' });
      return;
    }
    // One confirm per click: the server also refuses a second booking.
    form.querySelectorAll('button[type="submit"]:not([formmethod])').forEach((button) => {
      button.disabled = true;
    });
  });

  const kind = selectedKind();
  if (kind) showKind(kind);
  updateSummary();
})();
