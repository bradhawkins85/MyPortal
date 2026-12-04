// Customer booking page (templates/scheduling/public_booking.html). Without
// JavaScript the month calendar's links reload the page with
// ?kind=&duration=&month=&day=; this script loads a month in place from
// /public/book/{token}/slots?month= and switches days without a round trip.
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
  const calendar = form.querySelector('[data-pb-calendar]');
  const weeks = form.querySelector('[data-pb-weeks]');
  const monthTitle = form.querySelector('[data-pb-month-title]');
  const dayHeading = form.querySelector('[data-pb-day-heading]');
  const clockToggle = form.querySelector('[data-pb-clock-toggle]');
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const CLOCK_KEY = 'myportal.publicBooking.clock';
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
    const activeDay = view && view.days.find((day) => day.date === dayInput.value);
    setSummary('day', activeDay ? activeDay.label : '', 'Not chosen yet');
    setSummary('time', timeLabel(form.querySelector('[name="start"]:checked')), 'Pick a time');
  }

  function clock() {
    return form.getAttribute('data-pb-clock') === '24' ? '24' : '12';
  }

  function timeLabel(input) {
    const label = input && input.closest('.pb-time');
    const text = label && label.querySelector(clock() === '24' ? '.pb-time__24' : '.pb-time__12');
    return text ? text.textContent.trim() : '';
  }

  function setClock(value, remember) {
    form.setAttribute('data-pb-clock', value);
    if (clockToggle) {
      clockToggle.querySelectorAll('[data-pb-clock-option]').forEach((button) => {
        button.setAttribute('aria-pressed', String(button.getAttribute('data-pb-clock-option') === value));
      });
    }
    if (remember) {
      try { window.localStorage.setItem(CLOCK_KEY, value); } catch (error) { /* preference not kept */ }
    }
    updateSummary();
  }

  function pageLink(params) {
    const kind = selectedKind();
    const query = new URLSearchParams({ kind: kind ? kind.key : '', duration: selectedDuration(), ...params });
    return `/public/book/${encodeURIComponent(token)}?${query}`;
  }

  function renderCalendar(view) {
    if (!calendar || !weeks || !view) return;
    if (monthTitle) {
      const name = document.createElement('strong');
      name.textContent = view.month_name;
      const year = document.createElement('span');
      year.textContent = String(view.year);
      monthTitle.replaceChildren(name, ' ', year);
    }
    const nav = calendar.querySelector('.pb-cal__nav');
    if (nav) {
      nav.replaceChildren(arrow(view.prev_month, 'Previous month', '‹'),
        arrow(view.next_month, 'Next month', '›'));
    }
    const caption = calendar.querySelector('caption');
    if (caption) caption.textContent = `Days in ${view.month_name} ${view.year}`;
    weeks.replaceChildren(...view.weeks.map((week) => {
      const row = document.createElement('tr');
      week.forEach((cell) => {
        const td = document.createElement('td');
        if (cell) td.append(dayCell(cell, view.month));
        row.append(td);
      });
      return row;
    }));
  }

  function arrow(month, label, symbol) {
    if (!month) {
      const span = document.createElement('span');
      span.className = 'pb-cal__arrow is-disabled';
      span.setAttribute('aria-hidden', 'true');
      span.textContent = symbol;
      return span;
    }
    const link = document.createElement('a');
    link.className = 'pb-cal__arrow';
    link.href = pageLink({ month });
    link.setAttribute('data-pb-month', month);
    link.setAttribute('aria-label', label);
    link.textContent = symbol;
    return link;
  }

  function dayCell(cell, month) {
    const selected = cell.date === dayInput.value;
    const node = document.createElement(cell.available ? 'a' : 'span');
    node.className = 'pb-cal__day' + (cell.available ? ' pb-cal__day--free' : '')
      + (cell.available && selected ? ' pb-cal__day--active' : '') + (cell.today ? ' pb-cal__day--today' : '');
    node.textContent = String(cell.number);
    node.setAttribute('aria-label', `${cell.label}, ${cell.available ? 'free times' : 'no free times'}`);
    if (cell.available) {
      node.href = pageLink({ month, day: cell.date });
      node.setAttribute('data-pb-day', cell.date);
      if (selected) node.setAttribute('aria-current', 'date');
    }
    return node;
  }

  function renderHeading(day) {
    if (!dayHeading) return;
    const strong = document.createElement('strong');
    if (!day) {
      strong.textContent = 'No day chosen';
      dayHeading.replaceChildren(strong);
      return;
    }
    const parts = String(day.heading || day.label).split(' ');
    strong.textContent = parts.shift();
    dayHeading.replaceChildren(strong, ` ${parts.join(' ')}`);
  }

  function renderTimes(day, view) {
    renderHeading(day);
    const starts = day ? day.starts : [];
    if (!starts.length) {
      const empty = document.createElement('p');
      empty.className = 'pb-muted';
      if (view && !view.days.length) {
        empty.textContent = `No free times in ${view.month_name}. `;
        if (view.next_month) {
          const link = document.createElement('a');
          link.href = pageLink({ month: view.next_month });
          link.setAttribute('data-pb-month', view.next_month);
          link.textContent = 'Show next month';
          empty.append(link);
        }
      } else {
        empty.textContent = 'Choose a highlighted day to see its times.';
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
      const body = document.createElement('span');
      body.className = 'pb-time__body';
      const dot = document.createElement('span');
      dot.className = 'pb-time__dot';
      dot.setAttribute('aria-hidden', 'true');
      const twelve = document.createElement('span');
      twelve.className = 'pb-time__12';
      twelve.textContent = start.label_12 || start.label;
      const twentyFour = document.createElement('span');
      twentyFour.className = 'pb-time__24';
      twentyFour.textContent = start.label;
      body.append(dot, twelve, twentyFour);
      label.append(input, body);
      return label;
    }));
  }

  function showDay(date) {
    if (!view) return;
    dayInput.value = date;
    renderCalendar(view);
    renderTimes(view.days.find((day) => day.date === date), view);
    updateSummary();
  }

  async function load(params) {
    const kind = selectedKind();
    if (!kind) return;
    const id = ++request;
    const query = new URLSearchParams({ kind: kind.key, duration: selectedDuration(), ...params });
    if (status) status.textContent = 'Finding free times…';
    if (calendar) calendar.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(`/public/book/${encodeURIComponent(token)}/slots?${query}`, {
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
      });
      if (!response.ok) throw new Error(String(response.status));
      const result = await response.json();
      if (id !== request) return;
      if (!result.calendar) throw new Error('no calendar');
      view = result.calendar;
      if (status) status.textContent = '';
      showDay(view.day || '');
    } catch (error) {
      if (id === request && status) status.textContent = 'Times could not be loaded. Use "Show times" to try again.';
      if (refresh) refresh.hidden = false;
    } finally {
      if (id === request && calendar) calendar.removeAttribute('aria-busy');
    }
  }

  let view = null;
  try {
    view = JSON.parse((document.getElementById('pb-calendar-data') || {}).textContent || 'null');
  } catch (error) {
    view = null;
  }

  function currentMonth() {
    return view ? view.month : String(dayInput.value || '').slice(0, 7);
  }

  form.addEventListener('change', (event) => {
    const target = event.target;
    if (target.name === 'kind') {
      showKind(selectedKind());
      load({ month: currentMonth(), day: dayInput.value });
    } else if (target.name === 'duration') {
      load({ month: currentMonth(), day: dayInput.value });
    }
    updateSummary();
  });

  if (calendar) {
    calendar.addEventListener('click', (event) => {
      const monthLink = event.target.closest('[data-pb-month]');
      if (monthLink) {
        event.preventDefault();
        load({ month: monthLink.getAttribute('data-pb-month') });
        return;
      }
      const link = event.target.closest('[data-pb-day]');
      if (!link) return;
      event.preventDefault();
      const date = link.getAttribute('data-pb-day');
      if (view && view.days.some((day) => day.date === date)) {
        showDay(date);
        if (window.matchMedia('(max-width: 40rem)').matches) {
          times.scrollIntoView({ block: 'nearest', behavior: reducedMotion ? 'auto' : 'smooth' });
        }
      } else {
        load({ month: currentMonth(), day: date });
      }
    });
  }

  if (clockToggle) {
    clockToggle.hidden = false;
    clockToggle.addEventListener('click', (event) => {
      const button = event.target.closest('[data-pb-clock-option]');
      if (button) setClock(button.getAttribute('data-pb-clock-option'), true);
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

  let savedClock = null;
  try { savedClock = window.localStorage.getItem(CLOCK_KEY); } catch (error) { savedClock = null; }
  const kind = selectedKind();
  if (kind) showKind(kind);
  setClock(savedClock === '24' ? '24' : '12', false);
})();
