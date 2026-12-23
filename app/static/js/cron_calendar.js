(function () {
  const root = document.querySelector('[data-cron-calendar]');
  if (!root) return;

  const MIN_AVAILABLE_MINUTES = 180;
  const state = { view: 'week', anchor: new Date(), events: [], search: '', includeInactive: false };
  const grid = root.querySelector('[data-calendar-grid]');
  const rangeLabel = root.querySelector('[data-calendar-range]');
  const countLabel = root.querySelector('[data-calendar-count]');
  const statusBox = root.querySelector('[data-calendar-status]');
  const repeatingSection = root.querySelector('[data-calendar-repeating]');
  const repeatingList = root.querySelector('[data-calendar-repeating-list]');
  // Filters and navigation render in the page header bar, outside root.
  const searchInput = document.querySelector('[data-calendar-search]');
  document.querySelector('[data-calendar-filters]')?.addEventListener('submit', (event) => event.preventDefault());
  const inactiveInput = document.querySelector('[data-calendar-inactive]');

  function startOfDay(date) { const result = new Date(date); result.setHours(0, 0, 0, 0); return result; }
  function addDays(date, days) { const result = new Date(date); result.setDate(result.getDate() + days); return result; }
  function startOfWeek(date) { const result = startOfDay(date); result.setDate(result.getDate() - result.getDay()); return result; }
  function escapeHtml(value) { return String(value || '').replace(/[&<>'"]/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char])); }
  function formatDate(date, options) { return new Intl.DateTimeFormat(undefined, options).format(date); }
  function formatTime(date) { return new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' }).format(date); }
  function isSameDay(left, right) { return startOfDay(left).getTime() === startOfDay(right).getTime(); }
  function durationLabel(minutes) {
    if (minutes < 60) return `${minutes} min`;
    const hours = Math.floor(minutes / 60);
    const remainder = minutes % 60;
    return remainder ? `${hours} hr ${remainder} min` : `${hours} hr`;
  }

  function rangeForView() {
    if (state.view === 'week') { const start = startOfWeek(state.anchor); return { start, end: addDays(start, 7) }; }
    if (state.view === 'list') { const start = startOfDay(state.anchor); return { start, end: addDays(start, 30) }; }
    const start = startOfDay(state.anchor); return { start, end: addDays(start, 1) };
  }

  function setError(message) {
    statusBox.hidden = !message;
    statusBox.textContent = message || '';
  }

  function updateRangeLabel() {
    const { start, end } = rangeForView();
    rangeLabel.textContent = state.view === 'day'
      ? formatDate(start, { dateStyle: 'full' })
      : `${formatDate(start, { month: 'short', day: 'numeric' })} – ${formatDate(addDays(end, -1), { month: 'short', day: 'numeric', year: 'numeric' })}`;
  }

  let requestNumber = 0;
  async function loadEvents() {
    const current = ++requestNumber;
    const { start, end } = rangeForView();
    updateRangeLabel();
    setError('');
    grid.setAttribute('aria-busy', 'true');
    countLabel.textContent = 'Loading…';
    const params = new URLSearchParams({ start: start.toISOString(), end: end.toISOString(), include_inactive: state.includeInactive ? 'true' : 'false', group_repeating: 'true' });
    try {
      const response = await fetch(`/scheduler/calendar?${params}`, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
      if (!response.ok) throw new Error('The calendar could not be loaded. Refresh the page to try again.');
      const events = await response.json();
      if (current !== requestNumber) return;
      state.events = events;
    } catch (error) {
      if (current !== requestNumber) return;
      state.events = [];
      setError(error.message || 'The calendar could not be loaded. Refresh the page to try again.');
    }
    render();
  }

  function filteredEvents() {
    const term = state.search.trim().toLowerCase();
    if (!term) return state.events;
    return state.events.filter(event => [event.title, event.command, event.cron, event.companyName].some(value => String(value || '').toLowerCase().includes(term)));
  }

  function scheduleText(cron) {
    return (window.MyPortalCron && window.MyPortalCron.describeCron(cron)) || cron;
  }

  // Task names often start with the company, so only name it when they don't.
  function companyText(event) {
    const company = event.companyName || 'All companies';
    return event.title.startsWith(company) ? '' : company;
  }

  const pausedChip = '<span class="scf-chip scf-chip--muted">Paused</span>';

  function eventHtml(event) {
    const startsAt = new Date(event.start);
    const company = companyText(event);
    return `<li><a class="cron-calendar__event" href="${escapeHtml(event.url)}" title="${escapeHtml(scheduleText(event.cron))}">
      <time datetime="${escapeHtml(startsAt.toISOString())}">${escapeHtml(formatTime(startsAt))}</time>
      <strong>${escapeHtml(event.title)}</strong>
      ${company ? `<span>${escapeHtml(company)}</span>` : ''}
      ${event.active ? '' : pausedChip}
    </a></li>`;
  }

  function availabilityHtml(start, end) {
    const minutes = Math.floor((end - start) / 60000);
    if (minutes < MIN_AVAILABLE_MINUTES) return '';
    return `<li class="cron-calendar__free">${escapeHtml(formatTime(start))} – ${escapeHtml(formatTime(end))}<span>Free for ${durationLabel(minutes)}</span></li>`;
  }

  function dayHtml(day, events, showAvailability) {
    const sorted = [...events].sort((left, right) => new Date(left.start) - new Date(right.start));
    let schedule = '';
    let cursor = startOfDay(day);
    const dayEnd = addDays(cursor, 1);
    if (sorted.length) {
      sorted.forEach(event => {
        const startsAt = new Date(event.start);
        if (showAvailability) schedule += availabilityHtml(cursor, startsAt);
        schedule += eventHtml(event);
        cursor = new Date(Math.max(cursor.getTime(), startsAt.getTime()));
      });
      if (showAvailability) schedule += availabilityHtml(cursor, dayEnd);
    }
    const today = isSameDay(day, new Date());
    return `<section class="cron-calendar__day${today ? ' cron-calendar__day--today' : ''}">
      <h3 class="cron-calendar__day-header"><span>${escapeHtml(formatDate(day, { weekday: 'short', month: 'short', day: 'numeric' }))}${today ? '<span class="cron-calendar__today">Today</span>' : ''}</span><small>${sorted.length} ${sorted.length === 1 ? 'run' : 'runs'}</small></h3>
      ${schedule ? `<ul class="cron-calendar__schedule">${schedule}</ul>` : '<p class="cron-calendar__none">Nothing scheduled.</p>'}
    </section>`;
  }

  function renderRepeating(events) {
    const byTask = new Map();
    events.forEach(event => { if (!byTask.has(event.taskId)) byTask.set(event.taskId, event); });
    const tasks = [...byTask.values()].sort((left, right) => left.title.localeCompare(right.title));
    repeatingSection.hidden = !tasks.length;
    repeatingList.innerHTML = tasks.map(event => {
      const company = companyText(event);
      return `<li><a class="cron-calendar__event" href="${escapeHtml(event.url)}">
        <time>${escapeHtml(scheduleText(event.cron))}</time>
        <strong>${escapeHtml(event.title)}</strong>
        ${company ? `<span>${escapeHtml(company)}</span>` : ''}
        ${event.active ? '' : pausedChip}
      </a></li>`;
    }).join('');
    return tasks.length;
  }

  function render() {
    const events = filteredEvents();
    const runs = events.filter(event => !event.repeating);
    const repeatingCount = renderRepeating(events.filter(event => event.repeating));
    const { start, end } = rangeForView();
    const numberOfDays = Math.round((end - start) / 86400000);
    const byDay = new Map();
    runs.forEach(event => {
      const key = startOfDay(new Date(event.start)).getTime();
      if (!byDay.has(key)) byDay.set(key, []);
      byDay.get(key).push(event);
    });
    const days = Array.from({ length: numberOfDays }, (_, index) => addDays(start, index));
    countLabel.textContent = `${runs.length} ${runs.length === 1 ? 'run' : 'runs'}${repeatingCount ? `, plus ${repeatingCount} ${repeatingCount === 1 ? 'task' : 'tasks'} running through the day` : ''}.`;
    grid.className = `cron-calendar__grid cron-calendar__grid--${state.view}`;
    grid.innerHTML = days.map(day => dayHtml(day, byDay.get(day.getTime()) || [], state.view !== 'list')).join('');
    grid.setAttribute('aria-busy', 'false');
  }

  document.querySelectorAll('[data-calendar-view]').forEach(button => {
    const active = button.dataset.calendarView === state.view;
    button.classList.toggle('button--primary', active);
    button.classList.toggle('button--ghost', !active);
    button.setAttribute('aria-pressed', String(active));
    button.addEventListener('click', () => {
      state.view = button.dataset.calendarView;
      document.querySelectorAll('[data-calendar-view]').forEach(item => {
        const selected = item === button;
        item.classList.toggle('button--primary', selected);
        item.classList.toggle('button--ghost', !selected);
        item.setAttribute('aria-pressed', String(selected));
      });
      loadEvents();
    });
  });
  document.querySelector('[data-calendar-prev]').addEventListener('click', () => { state.anchor = addDays(state.anchor, state.view === 'week' ? -7 : state.view === 'list' ? -30 : -1); loadEvents(); });
  document.querySelector('[data-calendar-next]').addEventListener('click', () => { state.anchor = addDays(state.anchor, state.view === 'week' ? 7 : state.view === 'list' ? 30 : 1); loadEvents(); });
  document.querySelector('[data-calendar-today]').addEventListener('click', () => { state.anchor = new Date(); loadEvents(); });
  searchInput.addEventListener('input', () => { state.search = searchInput.value || ''; render(); });
  inactiveInput.addEventListener('change', () => { state.includeInactive = inactiveInput.checked; loadEvents(); });
  loadEvents();
}());
