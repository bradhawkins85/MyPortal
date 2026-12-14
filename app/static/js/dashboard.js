(() => {
  const app = document.querySelector('[data-dashboard-app]');
  if (!app) return;

  const grid = app.querySelector('[data-dashboard-grid]');
  const source = app.querySelector('[data-dashboard-source]');
  const dialog = document.querySelector('[data-dashboard-builder]');
  const builderForm = dialog?.querySelector('form');
  const file = document.querySelector('[data-dashboard-file]');
  let state;
  let catalog;
  let editable = false;
  let canEdit = false;
  let canAssign = false;
  let canManageLibrary = false;
  let viewSource = null;
  let libraryItem = null;
  let libraryItems = [];
  let dragged;
  let editingId = null;
  let dirty = false;
  const editButton = document.querySelector('[data-dashboard-edit-layout]');
  const assignButton = document.querySelector('[data-dashboard-assign]');
  const editActions = Array.from(document.querySelectorAll('[data-dashboard-add], [data-dashboard-import], [data-dashboard-save]'));
  const saveButton = document.querySelector('[data-dashboard-save]');
  const exportButton = document.querySelector('[data-dashboard-export]');
  const libraryButton = document.querySelector('[data-dashboard-library-modal-open]');
  const libraryExitButton = document.querySelector('[data-dashboard-library-exit]');
  const saveAsButton = document.querySelector('[data-dashboard-save-as-modal-open]');
  const libraryModal = document.querySelector('[data-dashboard-library]');
  const libraryList = libraryModal?.querySelector('[data-dashboard-library-list]');
  const librarySearch = libraryModal?.querySelector('[data-dashboard-library-search]');
  const libraryStatus = libraryModal?.querySelector('[data-dashboard-library-status]');
  const saveAsModal = document.querySelector('[data-dashboard-save-as]');
  const saveAsForm = saveAsModal?.querySelector('form');
  const assignModal = document.querySelector('[data-dashboard-assign-modal]');
  const assignForm = assignModal?.querySelector('form');
  const assignList = assignModal?.querySelector('[data-dashboard-assign-list]');
  const assignSearch = assignModal?.querySelector('[data-dashboard-assign-search]');
  let assignLayoutId = null;

  const esc = value => String(value ?? '').replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[character]);
  const api = async (url, options = {}) => {
    const response = await fetch(url, {headers: {'Content-Type': 'application/json'}, ...options});
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || 'Request failed');
    return response.json();
  };

  function chart(panel) {
    const data = panel.chart_data || {};
    const labels = data.labels || [];
    const series = data.series || [];
    if (!labels.length || !series.length) return '<p>No numeric graph data.</p>';
    const values = series.flatMap(item => item.values.map(Number).filter(Number.isFinite));
    const max = Math.max(1, ...values);
    const colours = series.map((_, index) => `hsl(${215 + index * 55} 75% 55%)`);
    const plot = {left: 12, right: 96, top: 8, bottom: 72};
    const xAt = index => plot.left + (labels.length === 1 ? (plot.right - plot.left) / 2 : index * (plot.right - plot.left) / (labels.length - 1));
    const yAt = value => plot.bottom - Number(value || 0) / max * (plot.bottom - plot.top);
    let marks = '';
    for (let tick = 0; tick <= 4; tick += 1) {
      const y = plot.bottom - tick * (plot.bottom - plot.top) / 4;
      marks += `<line class="dashboard-chart__grid" x1="${plot.left}" x2="${plot.right}" y1="${y}" y2="${y}"/><text x="10" y="${y + 2}" text-anchor="end">${esc((max * tick / 4).toLocaleString(undefined, {maximumFractionDigits: 1}))}</text>`;
    }
    labels.forEach((label, index) => { marks += `<text x="${xAt(index)}" y="80" text-anchor="middle">${esc(label)}</text>`; });
    if (panel.chart === 'bar') {
      const group = (plot.right - plot.left) / labels.length;
      labels.forEach((label, index) => series.forEach((item, seriesIndex) => {
        const value = Number(item.values[index]) || 0;
        const width = Math.max(1.5, group / series.length - 1.5);
        const x = plot.left + index * group + seriesIndex * group / series.length + .75;
        marks += `<rect x="${x}" y="${yAt(value)}" width="${width}" height="${plot.bottom - yAt(value)}" rx="1" fill="${colours[seriesIndex]}"><title>${esc(label)} · ${esc(item.name)}: ${value}</title></rect>`;
      }));
    } else if (panel.chart === 'doughnut') {
      const totals = series.map(item => item.values.reduce((sum, value) => sum + (Number(value) || 0), 0));
      const total = totals.reduce((sum, value) => sum + value, 0) || 1;
      let offset = 0;
      totals.forEach((value, index) => {
        const length = value / total * 100;
        marks += `<circle class="dashboard-chart__doughnut" cx="54" cy="40" r="24" pathLength="100" stroke="${colours[index]}" stroke-dasharray="${length} ${100 - length}" stroke-dashoffset="${-offset}"><title>${esc(series[index].name)}: ${value}</title></circle>`;
        offset += length;
      });
    } else {
      series.forEach((item, seriesIndex) => {
        const points = item.values.map((value, index) => `${xAt(index)},${yAt(value)}`).join(' ');
        if (panel.chart === 'area') marks += `<polygon points="${xAt(0)},${plot.bottom} ${points} ${xAt(labels.length - 1)},${plot.bottom}" fill="${colours[seriesIndex]}" opacity=".22"/>`;
        marks += `<polyline points="${points}" fill="none" stroke="${colours[seriesIndex]}" stroke-width="1.8" vector-effect="non-scaling-stroke"/>`;
        item.values.forEach((value, index) => { marks += `<circle cx="${xAt(index)}" cy="${yAt(value)}" r="1.5" fill="${colours[seriesIndex]}"><title>${esc(labels[index])} · ${esc(item.name)}: ${Number(value) || 0}</title></circle>`; });
      });
    }
    const legend = series.map((item, index) => `<span><i style="--legend-colour:${colours[index]}"></i>${esc(item.name)}</span>`).join('');
    return `<div class="dashboard-chart-wrap"><svg class="dashboard-chart" viewBox="0 0 100 85" role="img" aria-label="${esc(panel.title)} ${esc(panel.chart)} graph">${marks}</svg><div class="dashboard-chart__legend" aria-label="Graph legend">${legend}</div></div>`;
  }

  const canEditCurrent = () => canEdit || Boolean(libraryItem);

  function openModal(modal, focusTarget) {
    if (!modal) return;
    modal.hidden = false;
    (focusTarget || modal.querySelector('input, select, button:not(.modal__close)'))?.focus();
  }

  const closeModal = modal => { if (modal) modal.hidden = true; };

  [dialog, libraryModal, saveAsModal, assignModal].forEach(modal => {
    modal?.addEventListener('click', event => {
      if (!event.target.closest('[data-modal-close]')) return;
      event.preventDefault();
      if (modal === dialog) editingId = null;
      closeModal(modal);
    });
  });

  function describeSource() {
    if (!source || !state) return;
    if (libraryItem) {
      const count = libraryItem.assigned_count || 0;
      const used = count === 1 ? 'used by 1 company' : `used by ${count} companies`;
      source.textContent = `Editing shared layout “${libraryItem.name}” · ${libraryItem.is_default ? 'default layout · ' : ''}${used}`;
      return;
    }
    const label = {
      personal: 'your personal layout',
      assigned: 'assigned to this company',
      company: 'company layout',
      default: 'default layout',
      'built-in': 'standard layout'
    }[viewSource] || `${viewSource} layout`;
    source.textContent = `${state.title} · ${label}`;
  }

  function setToolbarVisibility() {
    if (editButton) {
      editButton.hidden = !canEditCurrent();
      editButton.textContent = editable ? 'Finish Editing' : 'Edit Layout';
      editButton.setAttribute('aria-pressed', String(editable));
    }
    editActions.forEach(button => {
      button.hidden = !editable;
      button.disabled = !editable || (button === saveButton && !dirty);
    });
    if (exportButton) exportButton.hidden = !canEditCurrent();
    if (assignButton) assignButton.hidden = !canAssign || Boolean(libraryItem);
    if (libraryButton) libraryButton.hidden = !canManageLibrary;
    if (saveAsButton) saveAsButton.hidden = !canManageLibrary;
    if (libraryExitButton) libraryExitButton.hidden = !libraryItem;
    if (saveButton) saveButton.textContent = libraryItem ? 'Save Shared Layout' : 'Save Layout';
  }

  function setDirty(value = true) {
    dirty = value;
    setToolbarVisibility();
  }

  const automaticHeights = new Map();
  const panelHeight = panel => panel.h === 0 ? (automaticHeights.get(panel.id) || 1) : panel.h;
  const overlaps = (a, b) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + panelHeight(b) && a.y + panelHeight(a) > b.y;
  function makeRoom(moved) {
    const queue = [moved];
    while (queue.length) {
      const active = queue.shift();
      state.panels.filter(panel => panel !== active && overlaps(active, panel)).forEach(panel => {
        panel.y = Math.min(500, active.y + panelHeight(active));
        queue.push(panel);
      });
    }
  }

  // Viewers see the tiles packed up and to the left, so tiles hidden from
  // them leave no empty rows or columns. Editors see the saved positions.
  function packedPositions() {
    const placed = [];
    const positions = new Map();
    const collides = box => placed.some(other => box.x < other.x + other.w && box.x + box.w > other.x && box.y < other.y + other.h && box.y + box.h > other.y);
    [...state.panels].sort((a, b) => a.y - b.y || a.x - b.x).forEach(panel => {
      const box = {x: Math.min(panel.x, 12 - panel.w), y: panel.y, w: panel.w, h: panelHeight(panel)};
      let moved = true;
      while (moved) {
        moved = false;
        while (box.y > 0 && !collides({...box, y: box.y - 1})) { box.y -= 1; moved = true; }
        while (box.x > 0 && !collides({...box, x: box.x - 1})) { box.x -= 1; moved = true; }
      }
      placed.push(box);
      positions.set(panel.id, box);
    });
    return positions;
  }

  function placePanels() {
    const positions = editable ? null : packedPositions();
    state.panels.forEach(panel => {
      const element = grid.querySelector(`[data-id="${CSS.escape(panel.id)}"]`);
      if (!element) return;
      const box = positions?.get(panel.id) || panel;
      element.style.setProperty('--panel-h', panelHeight(panel));
      element.style.gridColumn = `${box.x + 1} / span ${panel.w}`;
      element.style.gridRow = `${box.y + 1} / span ${panelHeight(panel)}`;
    });
  }

  function gridPosition(event, panel) {
    const bounds = grid.getBoundingClientRect();
    const style = getComputedStyle(grid);
    const gap = parseFloat(style.columnGap) || 0;
    const column = (bounds.width - gap * 11) / 12;
    const row = parseFloat(style.gridAutoRows) || 72;
    return {
      x: Math.max(0, Math.min(12 - panel.w, Math.floor((event.clientX - bounds.left) / (column + gap)))),
      y: Math.max(0, Math.min(500, Math.floor((event.clientY - bounds.top) / (row + gap))))
    };
  }

  function countColour(panel) {
    if (panel.type === 'status' && !panel.restricted && !panel.error) {
      return panel.status === 'positive' ? panel.positive_colour : panel.status === 'negative' ? panel.negative_colour : '';
    }
    if (panel.type !== 'stat' || panel.function !== 'count' || !Number.isFinite(Number(panel.value))) return '';
    const value = Number(panel.value);
    const target = Number(panel.compare_value) || 0;
    return value < target ? panel.less_colour : value > target ? panel.greater_colour : panel.equal_colour;
  }

  function table(panel) {
    const data = panel.table_data || {};
    const columns = data.columns || [];
    const rows = data.rows || [];
    if (!columns.length) return '<p>No tabular data.</p>';
    const head = columns.map(column => `<th scope="col">${esc(column)}</th>`).join('');
    const body = rows.map(row => `<tr>${columns.map((_, index) => `<td>${esc(row[index])}</td>`).join('')}</tr>`).join('');
    return `<div class="dashboard-panel__table-wrap"><table class="dashboard-panel__table"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
  }

  function statStrip(panel) {
    const items = panel.stat_strip_data || [];
    if (!items.length) return '<p>No stat strip data.</p>';
    return `<div class="stat-strip dashboard-panel__stat-strip">${items.map(item => `<div class="stat-strip__stat stat-strip__stat--${esc(item.variant || 'neutral')}"><span class="stat-strip__stat-label">${esc(item.label)}</span><span class="stat-strip__stat-value">${esc(item.value)}</span></div>`).join('')}</div>`;
  }

  function roleNames(panel) {
    const names = new Map((catalog?.roles || []).map(role => [role.id, role.name]));
    return (panel.roles || []).map(id => names.get(id) || `Role ${id}`);
  }

  function render() {
    grid.innerHTML = '';
    state.panels.forEach(panel => {
      const element = document.createElement('article');
      element.className = 'dashboard-panel';
      element.dataset.id = panel.id;
      element.draggable = editable;
      element.style.setProperty('--panel-w', panel.w);
      element.classList.toggle('dashboard-panel--auto-height', panel.h === 0);
      const background = countColour(panel);
      if (background) element.style.setProperty('--panel-background', background);

      let body = '';
      if (panel.restricted) body = `<p class="text-muted">${esc(panel.error)}</p>`;
      else if (panel.error) body = `<p class="error">${esc(panel.error)}</p>`;
      else if (panel.type === 'link') body = `<a class="dashboard-panel__link" href="${esc(panel.url)}"><span class="button">${esc(panel.label)}</span></a>`;
      else if (panel.type === 'graph') body = chart(panel);
      else if (panel.type === 'stat_strip') body = statStrip(panel);
      else if (panel.type === 'status') body = `<div class="dashboard-panel__status">${esc(panel.value)}</div>`;
      else if (panel.table_data) body = table(panel);
      else if (Array.isArray(panel.value)) body = `<ul class="dashboard-panel__list">${panel.value.map(value => `<li>${esc(value)}</li>`).join('')}</ul>`;
      else body = `<div class="dashboard-panel__value">${esc(panel.value)}</div>`;

      const action = panel.action?.url
        ? `<div class="dashboard-panel__action"><a class="button button--small" href="${esc(panel.action.url)}"${/^https?:/i.test(panel.action.url) ? ' rel="noopener noreferrer"' : ''}>${esc(panel.action.label || 'Open')}</a></div>`
        : '';
      const controls = editable ? '<div class="dashboard-panel__controls"><button class="button button--secondary dashboard-panel__edit" type="button" aria-label="Edit panel">Edit</button><button class="dashboard-panel__remove" type="button" aria-label="Remove panel">×</button></div>' : '';
      const audience = editable && panel.roles?.length ? `<p class="dashboard-panel__roles">Shown to: ${esc(roleNames(panel).join(', '))}</p>` : '';
      const title = `<h2>${esc(panel.title)}</h2>${audience}`;
      if (panel.type === 'stat' && panel.detail_url) {
        element.classList.add('dashboard-panel--linked');
        element.innerHTML = `<div class="dashboard-panel__top">${controls}</div><a class="dashboard-panel__detail-link" href="${esc(panel.detail_url)}" aria-label="Open ${esc(panel.title)} report">${title}${body}</a>${action}`;
      } else {
        element.innerHTML = `<div class="dashboard-panel__top">${title}${controls}</div>${body}${action}`;
      }
      element.querySelector('.dashboard-panel__edit')?.addEventListener('click', () => openBuilder(panel));
      element.querySelector('.dashboard-panel__remove')?.addEventListener('click', () => {
        state.panels = state.panels.filter(item => item.id !== panel.id);
        setDirty();
        render();
      });
      element.addEventListener('dragstart', event => {
        if (event.target.closest('button')) return event.preventDefault();
        dragged = panel;
        element.classList.add('is-dragging');
      });
      element.addEventListener('dragend', () => { element.classList.remove('is-dragging'); dragged = null; });
      grid.append(element);
    });
    placePanels();
    requestAnimationFrame(resizeAutomaticPanels);
  }

  function resizeAutomaticPanels() {
    const style = getComputedStyle(grid);
    const row = parseFloat(style.gridAutoRows) || 72;
    const gap = parseFloat(style.rowGap) || 0;
    let changed = false;
    state.panels.filter(panel => panel.h === 0).forEach(panel => {
      const element = grid.querySelector(`[data-id="${CSS.escape(panel.id)}"]`);
      if (!element) return;
      // The visible panel is already constrained to its current grid span and
      // its list/table children are scroll containers. Measuring that element
      // therefore reports the assigned height rather than the content height.
      const measurement = element.cloneNode(true);
      Object.assign(measurement.style, {
        position: 'absolute',
        visibility: 'hidden',
        pointerEvents: 'none',
        width: `${element.getBoundingClientRect().width}px`,
        height: 'auto',
        maxHeight: 'none',
        overflow: 'visible',
        gridColumn: 'auto',
        gridRow: 'auto'
      });
      measurement.querySelectorAll('.dashboard-panel__list, .dashboard-panel__table-wrap').forEach(child => {
        child.style.overflow = 'visible';
        child.style.maxHeight = 'none';
      });
      grid.append(measurement);
      const contentHeight = measurement.scrollHeight;
      measurement.remove();
      const height = Math.max(1, Math.min(6, Math.ceil((contentHeight + gap) / (row + gap))));
      if (automaticHeights.get(panel.id) !== height) { automaticHeights.set(panel.id, height); changed = true; }
    });
    if (!changed) return;
    state.panels.filter(panel => panel.h === 0).forEach(makeRoom);
    placePanels();
  }

  function updateBuilderVisibility() {
    const type = builderForm.elements.type.value;
    const func = builderForm.elements.function.value;
    dialog.querySelector('[data-panel-report]').hidden = !['stat', 'stat_strip', 'status', 'graph'].includes(type);
    dialog.querySelector('[data-panel-status]').hidden = type !== 'status';
    dialog.querySelector('[data-panel-status-match]').hidden = builderForm.elements.status_rule.value !== 'equals';
    dialog.querySelector('[data-panel-action-status]').hidden = type !== 'status';
    dialog.querySelector('[data-panel-function]').hidden = type !== 'stat';
    dialog.querySelector('[data-panel-detail-report]').hidden = type !== 'stat';
    dialog.querySelector('[data-panel-count-colours]').hidden = type !== 'stat' || func !== 'count';
    dialog.querySelector('[data-panel-chart]').hidden = type !== 'graph';
    dialog.querySelector('[data-panel-variable]').hidden = type !== 'variable';
    dialog.querySelector('[data-panel-link]').hidden = type !== 'link';
    dialog.querySelector('[data-panel-action]').hidden = type === 'link';
    dialog.querySelector('[data-panel-action-outcomes]').hidden = type !== 'stat' || func !== 'count';
  }

  function openBuilder(panel = null) {
    const reports = builderForm.elements.report;
    const detailReports = builderForm.elements.detail_report;
    const variables = builderForm.elements.variable;
    builderForm.reset();
    // Build the report choices once so the detail-report picker always mirrors
    // the Reporting query picker. Resetting first is important: some browsers
    // restore a select's original markup when a dialog form is reset.
    const reportOptions = (catalog?.reports || []).map(report => `<option value="${esc(report.slug)}">${esc(report.name)}</option>`).join('');
    reports.innerHTML = reportOptions;
    detailReports.innerHTML = '<option value="">No linked report</option>' + reportOptions;
    variables.innerHTML = (catalog?.variables || []).map(variable => `<option value="${esc(variable.name)}">${esc(variable.name)}</option>`).join('');
    editingId = panel?.id || null;
    dialog.querySelector('[data-panel-dialog-title]').textContent = panel ? 'Edit panel' : 'Add a panel';
    dialog.querySelector('[data-panel-confirm]').textContent = panel ? 'Update panel' : 'Add panel';
    const defaults = panel || {type: 'stat', title: 'New panel', w: 4, h: 2};
    for (const [name, value] of Object.entries(defaults)) {
      if (builderForm.elements[name] && value !== undefined) builderForm.elements[name].value = value;
    }
    renderRoleChoices(panel?.roles || []);
    updateBuilderVisibility();
    openModal(dialog, builderForm.elements.type);
  }

  function renderRoleChoices(selected) {
    const list = dialog.querySelector('[data-panel-role-list]');
    const roles = catalog?.roles || [];
    list.innerHTML = roles.length
      ? roles.map(role => `<label class="dashboard-builder__role"><input type="checkbox" name="panel_role" value="${esc(role.id)}"${selected.includes(role.id) ? ' checked' : ''}>${esc(role.name)}</label>`).join('')
      : '<p class="text-muted">No roles are available to choose from.</p>';
    updateRoleSummary();
  }

  function selectedRoles() {
    return Array.from(dialog.querySelectorAll('input[name="panel_role"]:checked')).map(input => Number(input.value));
  }

  function updateRoleSummary() {
    const names = roleNames({roles: selectedRoles()});
    dialog.querySelector('[data-panel-role-summary]').textContent = names.length
      ? `Shown only to: ${names.join(', ')} (and super admins).`
      : 'Shown to everyone.';
  }

  async function load() {
    try {
      const data = await api('/api/dashboard');
      state = data.layout;
      libraryItem = null;
      viewSource = data.source;
      canEdit = data.editable;
      editable = false;
      canAssign = data.can_assign_company;
      canManageLibrary = Boolean(data.can_manage_library);
      setToolbarVisibility();
      describeSource();
      // Populate the builder before exposing edit controls for existing panels.
      if ((canEdit || canManageLibrary) && !catalog) catalog = await api('/api/dashboard/catalog');
      render();
      setDirty(false);
    } catch (error) {
      grid.innerHTML = `<div class="dashboard-loading">${esc(error.message)}</div>`;
    }
  }

  async function resolveState() {
    const data = await api('/api/dashboard/resolve', {method: 'POST', body: JSON.stringify(state)});
    state = data.layout;
  }

  editButton?.addEventListener('click', () => {
    editable = !editable;
    setToolbarVisibility();
    render();
  });
  assignButton?.addEventListener('click', async () => {
    const id = prompt('Company ID to receive this layout');
    if (id) await api(`/api/dashboard/companies/${encodeURIComponent(id)}`, {method: 'PUT', body: JSON.stringify(state)});
  });
  saveButton?.addEventListener('click', async () => {
    try {
      if (libraryItem) {
        libraryItem = {...libraryItem, ...await api(`/api/dashboard/library/${libraryItem.id}`, {
          method: 'PUT',
          body: JSON.stringify({name: libraryItem.name, description: libraryItem.description, layout: state})
        })};
        describeSource();
      } else {
        await api('/api/dashboard', {method: 'PUT', body: JSON.stringify(state)});
        viewSource = 'personal';
        source.textContent = `${state.title} · personal layout saved`;
      }
      setDirty(false);
    } catch (error) {
      alert(`Unable to save the layout: ${error.message}`);
    }
  });
  exportButton?.addEventListener('click', () => {
    const anchor = document.createElement('a');
    anchor.href = URL.createObjectURL(new Blob([JSON.stringify(state, null, 2)], {type: 'application/json'}));
    anchor.download = 'myportal-dashboard.json';
    anchor.click();
    URL.revokeObjectURL(anchor.href);
  });
  document.querySelector('[data-dashboard-import]')?.addEventListener('click', () => file.click());
  file?.addEventListener('change', async () => {
    try {
      state = JSON.parse(await file.files[0].text());
      await resolveState();
      setDirty();
      render();
    } catch (error) {
      alert(`Invalid dashboard JSON: ${error.message}`);
    }
  });
  document.querySelector('[data-dashboard-add]')?.addEventListener('click', () => openBuilder());
  builderForm?.elements.type.addEventListener('change', updateBuilderVisibility);
  builderForm?.elements.function.addEventListener('change', updateBuilderVisibility);
  builderForm?.elements.status_rule.addEventListener('change', updateBuilderVisibility);
  dialog?.querySelector('[data-panel-role-list]')?.addEventListener('change', updateRoleSummary);
  builderForm?.addEventListener('submit', async event => {
    event.preventDefault();
    if (!builderForm.reportValidity()) return;
    const form = new FormData(builderForm);
    const type = form.get('type');
    const previous = state.panels.find(panel => panel.id === editingId);
    const panel = {
      id: previous?.id || `panel-${Date.now()}`,
      type,
      title: form.get('title'),
      x: previous?.x || 0,
      y: previous?.y ?? state.panels.length,
      w: Number(form.get('w')),
      h: Number(form.get('h'))
    };
    if (type === 'link') Object.assign(panel, {label: form.get('label'), url: form.get('url')});
    if (type === 'variable') panel.variable = form.get('variable');
    if (type === 'stat') Object.assign(panel, {
      report: form.get('report'), function: form.get('function'),
      detail_report: form.get('detail_report'),
      compare_value: Number(form.get('compare_value')), less_colour: form.get('less_colour'),
      equal_colour: form.get('equal_colour'), greater_colour: form.get('greater_colour')
    });
    if (type === 'stat_strip') panel.report = form.get('report');
    if (type === 'status') Object.assign(panel, {
      report: form.get('report'), status_rule: form.get('status_rule'),
      match_value: String(form.get('match_value') || '').trim(),
      positive_label: form.get('positive_label'), positive_colour: form.get('positive_colour'),
      negative_label: form.get('negative_label'), negative_colour: form.get('negative_colour')
    });
    panel.roles = selectedRoles();
    if (type === 'graph') Object.assign(panel, {report: form.get('report'), chart: form.get('chart')});
    if (type !== 'link') {
      const actionFields = ['action_label', 'action_url'];
      if (type === 'stat' && panel.function === 'count') {
        ['less', 'equal', 'greater'].forEach(outcome => actionFields.push(`${outcome}_action_label`, `${outcome}_action_url`));
      }
      if (type === 'status') {
        ['positive', 'negative'].forEach(outcome => actionFields.push(`${outcome}_action_label`, `${outcome}_action_url`));
      }
      actionFields.forEach(name => { panel[name] = String(form.get(name) || '').trim(); });
    }
    if (previous) state.panels[state.panels.indexOf(previous)] = panel;
    else state.panels.push(panel);
    makeRoom(panel);
    try {
      await resolveState();
      editingId = null;
      closeModal(dialog);
      setDirty();
      render();
    } catch (error) {
      alert(`Unable to load panel data: ${error.message}`);
    }
  });
  grid.addEventListener('dragover', event => { if (editable && dragged) event.preventDefault(); });
  grid.addEventListener('drop', event => {
    if (!editable || !dragged) return;
    event.preventDefault();
    Object.assign(dragged, gridPosition(event, dragged));
    makeRoom(dragged);
    dragged = null;
    setDirty();
    render();
  });

  // ---- Shared layout library -------------------------------------------

  const confirmDiscard = () => !dirty || confirm('You have unsaved changes to this layout. Discard them?');
  const plural = (count, one, many = `${one}s`) => `${count} ${count === 1 ? one : many}`;

  function setLibraryStatus(message) {
    if (libraryStatus) libraryStatus.textContent = message || '';
  }

  function renderLibrary() {
    if (!libraryList) return;
    const query = (librarySearch?.value || '').trim().toLowerCase();
    const shown = libraryItems.filter(item => !query || `${item.name} ${item.description || ''}`.toLowerCase().includes(query));
    libraryList.innerHTML = shown.map(item => {
      const chips = [
        item.is_default ? '<li class="dash-lib__chip dash-lib__chip--default">Default</li>' : '',
        libraryItem?.id === item.id ? '<li class="dash-lib__chip dash-lib__chip--open">Open now</li>' : '',
        `<li class="dash-lib__chip">${esc(plural(item.assigned_count, 'company', 'companies'))}</li>`,
        `<li class="dash-lib__chip">${esc(plural(item.panel_count, 'panel'))}</li>`
      ].join('');
      const defaultAction = item.is_default
        ? '<button type="button" class="dash-lib__menu-item" role="menuitem" data-lib-action="undefault">Stop using as default</button>'
        : '<button type="button" class="dash-lib__menu-item" role="menuitem" data-lib-action="default">Make default</button>';
      return `<li class="dash-lib__item${libraryItem?.id === item.id ? ' dash-lib__item--current' : ''}" data-lib-id="${item.id}">
        <div class="dash-lib__main">
          <button type="button" class="dash-lib__name" data-lib-action="open">${esc(item.name)}</button>
          ${item.description ? `<p class="dash-lib__description">${esc(item.description)}</p>` : ''}
          <ul class="dash-lib__chips" aria-label="Layout summary">${chips}</ul>
        </div>
        <div class="dash-lib__actions">
          <button type="button" class="button button--small" data-lib-action="open">Open</button>
          <button type="button" class="button button--ghost button--small" data-lib-action="assign" aria-haspopup="dialog" aria-controls="dashboard-assign-modal">Assign…</button>
          <details class="dash-lib__menu" data-floating-menu>
            <summary class="button button--ghost button--small dash-lib__menu-toggle" aria-label="More actions for ${esc(item.name)}">Actions <span aria-hidden="true">▾</span></summary>
            <div class="dash-lib__menu-panel" data-floating-menu-panel role="menu" aria-label="Actions for ${esc(item.name)}">
              <button type="button" class="dash-lib__menu-item" role="menuitem" data-lib-action="clone">Duplicate</button>
              ${defaultAction}
              <button type="button" class="dash-lib__menu-item dash-lib__menu-item--danger" role="menuitem" data-lib-action="delete">Delete…</button>
            </div>
          </details>
        </div>
      </li>`;
    }).join('');
    libraryModal.querySelector('[data-dashboard-library-empty]').hidden = libraryItems.length > 0;
    libraryModal.querySelector('[data-dashboard-library-no-results]').hidden = !libraryItems.length || shown.length > 0;
  }

  async function refreshLibrary() {
    const data = await api('/api/dashboard/library');
    libraryItems = data.layouts || [];
    if (libraryItem) {
      const current = libraryItems.find(item => item.id === libraryItem.id);
      if (current) libraryItem = {...libraryItem, ...current};
      describeSource();
    }
    renderLibrary();
  }

  async function openLibrary() {
    openModal(libraryModal, librarySearch);
    setLibraryStatus('Loading layouts…');
    try {
      await refreshLibrary();
      setLibraryStatus('');
    } catch (error) {
      setLibraryStatus(`Unable to load layouts: ${error.message}`);
    }
  }

  async function openLibraryLayout(id) {
    if (!confirmDiscard()) return;
    const data = await api(`/api/dashboard/library/${id}`);
    libraryItem = {id: data.id, name: data.name, description: data.description, is_default: data.is_default, assigned_count: data.assigned_count};
    state = data.layout;
    editable = true;
    automaticHeights.clear();
    closeModal(libraryModal);
    setDirty(false);
    describeSource();
    render();
  }

  async function libraryAction(action, id) {
    const item = libraryItems.find(entry => entry.id === id);
    if (!item) return;
    try {
      if (action === 'open') return await openLibraryLayout(id);
      if (action === 'assign') return await openAssign(item);
      if (action === 'clone') {
        const copy = await api(`/api/dashboard/library/${id}/clone`, {method: 'POST', body: '{}'});
        setLibraryStatus(`Created “${copy.name}”.`);
      } else if (action === 'default') {
        await api(`/api/dashboard/library/${id}/default`, {method: 'PUT'});
        setLibraryStatus(`“${item.name}” is now the default for companies with no layout assigned.`);
      } else if (action === 'undefault') {
        await api(`/api/dashboard/library/${id}/default`, {method: 'DELETE'});
        setLibraryStatus('No default layout. Companies with no layout assigned see the standard dashboard.');
      } else if (action === 'delete') {
        const warning = item.assigned_count ? ` ${plural(item.assigned_count, 'company', 'companies')} using it will go back to the default layout.` : '';
        if (!confirm(`Delete “${item.name}”?${warning}`)) return;
        await api(`/api/dashboard/library/${id}`, {method: 'DELETE'});
        if (libraryItem?.id === id) {
          dirty = false;
          await load();
        }
        setLibraryStatus(`Deleted “${item.name}”.`);
      }
      await refreshLibrary();
    } catch (error) {
      setLibraryStatus(`Unable to update the layout: ${error.message}`);
    }
  }

  libraryList?.addEventListener('click', event => {
    const control = event.target.closest('[data-lib-action]');
    if (!control) return;
    control.closest('details')?.removeAttribute('open');
    libraryAction(control.dataset.libAction, Number(control.closest('[data-lib-id]').dataset.libId));
  });
  librarySearch?.addEventListener('input', renderLibrary);
  libraryButton?.addEventListener('click', openLibrary);
  libraryExitButton?.addEventListener('click', () => {
    if (!confirmDiscard()) return;
    dirty = false;
    load();
  });

  function openSaveAs() {
    if (!saveAsForm) return;
    saveAsForm.reset();
    saveAsForm.elements.name.value = libraryItem ? `${libraryItem.name} (copy)` : (state?.title && state.title !== 'My dashboard' ? state.title : '');
    saveAsModal.querySelector('[data-dashboard-save-as-error]').hidden = true;
    openModal(saveAsModal, saveAsForm.elements.name);
  }

  saveAsButton?.addEventListener('click', openSaveAs);
  libraryModal?.querySelectorAll('[data-dashboard-library-save-current]').forEach(button => button.addEventListener('click', () => {
    closeModal(libraryModal);
    openSaveAs();
  }));
  saveAsForm?.addEventListener('submit', async event => {
    event.preventDefault();
    const error = saveAsModal.querySelector('[data-dashboard-save-as-error]');
    const name = saveAsForm.elements.name.value.trim();
    if (!name) {
      error.textContent = 'Give the layout a name.';
      error.hidden = false;
      saveAsForm.elements.name.focus();
      return;
    }
    try {
      const created = await api('/api/dashboard/library', {
        method: 'POST',
        body: JSON.stringify({name, description: saveAsForm.elements.description.value.trim() || null, layout: state})
      });
      closeModal(saveAsModal);
      dirty = false;
      await openLibraryLayout(created.id);
    } catch (problem) {
      error.textContent = problem.message;
      error.hidden = false;
    }
  });

  function updateAssignCount() {
    const ticked = assignList.querySelectorAll('input[type="checkbox"]:checked').length;
    assignModal.querySelector('[data-dashboard-assign-count]').textContent = `${plural(ticked, 'company', 'companies')} will see this layout.`;
  }

  function filterAssign() {
    const query = (assignSearch.value || '').trim().toLowerCase();
    let shown = 0;
    assignList.querySelectorAll('[data-company-name]').forEach(row => {
      row.hidden = Boolean(query) && !row.dataset.companyName.includes(query);
      if (!row.hidden) shown += 1;
    });
    assignModal.querySelector('[data-dashboard-assign-no-results]').hidden = shown > 0;
  }

  async function openAssign(item) {
    assignLayoutId = item.id;
    assignModal.querySelector('[data-dashboard-assign-layout]').textContent = item.name;
    assignModal.querySelector('[data-dashboard-assign-error]').hidden = true;
    assignSearch.value = '';
    assignList.innerHTML = '<p class="dash-lib__empty">Loading companies…</p>';
    closeModal(libraryModal);
    openModal(assignModal, assignSearch);
    const names = new Map(libraryItems.map(entry => [entry.id, entry.name]));
    const defaultName = libraryItems.find(entry => entry.is_default)?.name;
    const data = await api('/api/dashboard/library-companies');
    assignList.innerHTML = (data.companies || []).map(company => {
      const current = company.layout_id === item.id ? ''
        : company.layout_id ? `Currently: ${names.get(company.layout_id) || 'another layout'}`
        : `Currently: ${defaultName ? `${defaultName} (default)` : 'standard dashboard'}`;
      return `<label class="dash-lib__company" data-company-name="${esc(company.name.toLowerCase())}">
        <input type="checkbox" name="company_ids" value="${company.id}"${company.layout_id === item.id ? ' checked' : ''}>
        <span class="dash-lib__company-name">${esc(company.name)}</span>
        ${current ? `<span class="dash-lib__company-current">${esc(current)}</span>` : ''}
      </label>`;
    }).join('');
    filterAssign();
    updateAssignCount();
  }

  assignSearch?.addEventListener('input', filterAssign);
  assignList?.addEventListener('change', updateAssignCount);
  const tickShown = value => {
    assignList.querySelectorAll('[data-company-name]:not([hidden]) input').forEach(input => { input.checked = value; });
    updateAssignCount();
  };
  assignModal?.querySelector('[data-dashboard-assign-all]')?.addEventListener('click', () => tickShown(true));
  assignModal?.querySelector('[data-dashboard-assign-none]')?.addEventListener('click', () => tickShown(false));
  assignForm?.addEventListener('submit', async event => {
    event.preventDefault();
    const companyIds = Array.from(assignList.querySelectorAll('input:checked')).map(input => Number(input.value));
    try {
      await api(`/api/dashboard/library/${assignLayoutId}/companies`, {method: 'PUT', body: JSON.stringify({company_ids: companyIds})});
      closeModal(assignModal);
      await openLibrary();
      setLibraryStatus('Assignments saved.');
    } catch (error) {
      const message = assignModal.querySelector('[data-dashboard-assign-error]');
      message.textContent = error.message;
      message.hidden = false;
    }
  });

  window.addEventListener('beforeunload', event => {
    if (!dirty) return;
    event.preventDefault();
    event.returnValue = '';
  });

  load();
})();
