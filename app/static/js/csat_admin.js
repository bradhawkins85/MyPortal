// Customer satisfaction report (/admin/csat): the period and company filters
// in the page header apply as soon as they change. Without JavaScript the
// <noscript> Apply button submits them instead.
(function () {
  'use strict';

  document.querySelectorAll('[data-submit-on-change]').forEach(function (input) {
    input.addEventListener('change', function () {
      if (input.form) {
        input.form.requestSubmit();
      }
    });
  });
})();

// Survey rule sets (#csat-rules): a searchable list, and a modal editor that
// builds each rule set's conditions as "[field] [comparison] [value]" rows from
// the ticket automation filter fields. The rows are sent as JSON in
// conditions_json; the server turns them into an automation filter.
(function () {
  'use strict';

  var modal = document.getElementById('csat-rule-modal');
  var configEl = document.getElementById('csat-rule-builder-config');
  var dataEl = document.getElementById('csat-rule-sets');
  if (!modal || !configEl) {
    return;
  }

  function readJson(el, fallback) {
    try {
      return JSON.parse(el ? el.textContent : '') || fallback;
    } catch (error) {
      return fallback;
    }
  }

  var config = readJson(configEl, {});
  var ruleSets = readJson(dataEl, []);
  var fields = config.fields || [];
  var fieldsByPath = {};
  fields.forEach(function (field) { fieldsByPath[field.path] = field; });
  var CUSTOM = '__custom__';
  var maxConditions = config.maxConditions || 20;

  var form = modal.querySelector('[data-csat-rule-form]');
  var list = modal.querySelector('[data-csat-conditions]');
  var addButton = modal.querySelector('[data-csat-condition-add]');
  var output = modal.querySelector('[data-csat-rule-conditions-out]');
  var titleEl = modal.querySelector('[data-csat-rule-title]');
  var summaryEl = modal.querySelector('[data-csat-rule-summary]');
  var deleteButton = modal.querySelector('[data-csat-rule-delete]');
  var deleteForm = modal.querySelector('[data-csat-rule-delete-form-modal]');
  var nameInput = form.querySelector('[data-csat-rule-input="name"]');
  var descriptionInput = form.querySelector('[data-csat-rule-input="description"]');
  var enabledInput = form.querySelector('[data-csat-rule-input="enabled"]');
  var percentageInput = form.querySelector('[data-csat-rule-input="send_percentage"]');
  var delayOut = form.querySelector('[data-csat-rule-input="delay_minutes"]');
  var delayAmount = form.querySelector('[data-csat-rule-delay-amount]');
  var delayUnit = form.querySelector('[data-csat-rule-delay-unit]');
  var maxDelay = config.maxDelayMinutes || 10080;

  var rows = [];
  var snapshot = '';
  var lastTrigger = null;
  var uid = 0;

  function fieldType(path) {
    var field = fieldsByPath[path];
    return field ? field.type : 'text';
  }

  function optionsFor(field) {
    if (!field) {
      return null;
    }
    if (field.options) {
      return field.options;
    }
    if (field.suggest === 'companies') {
      return (config.companies || []).map(function (company) { return [String(company[0]), company[1]]; });
    }
    return null;
  }

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) { node.setAttribute(key, attrs[key]); });
    if (text !== undefined) {
      node.textContent = text;
    }
    return node;
  }

  // The wait is edited as an amount and a unit, and posted in minutes.
  function delayMinutes() {
    var amount = Number(delayAmount.value);
    if (delayAmount.value === '' || !Number.isInteger(amount) || amount < 0) {
      return NaN;
    }
    return amount * Number(delayUnit.value || 1);
  }

  function setDelay(minutes) {
    var total = Number.isInteger(minutes) && minutes >= 0 ? minutes : 60;
    var unit = total > 0 && total % 1440 === 0 ? 1440 : (total > 0 && total % 60 === 0 ? 60 : 1);
    delayUnit.value = String(unit);
    delayAmount.value = String(total / unit);
  }

  function describeDelay(minutes) {
    if (minutes === 0) {
      return 'straight away';
    }
    var parts = [];
    var rest = minutes;
    [[1440, 'day'], [60, 'hour'], [1, 'minute']].forEach(function (pair) {
      var count = Math.floor(rest / pair[0]);
      rest -= count * pair[0];
      if (count) {
        parts.push(count + ' ' + pair[1] + (count === 1 ? '' : 's'));
      }
    });
    return parts.slice(0, 2).join(' ') + ' after it is resolved';
  }

  function serialise() {
    return JSON.stringify({
      name: nameInput.value,
      description: descriptionInput.value,
      enabled: enabledInput.checked,
      percentage: percentageInput.value,
      delay: delayMinutes(),
      rows: rows,
    });
  }

  function describeRow(row) {
    var field = fieldsByPath[row.field];
    var label = field ? field.label : (row.field || '').replace(/^ticket\./, '');
    if (!row.field) {
      return '';
    }
    if (field && field.type === 'boolean') {
      return label + ': ' + (row.value === 'false' ? 'no' : 'yes');
    }
    var value = String(row.value || '');
    var options = optionsFor(field);
    if (options) {
      var names = {};
      options.forEach(function (option) { names[String(option[0])] = option[1]; });
      value = value.split(',').map(function (part) { return names[part.trim()] || part.trim(); }).filter(Boolean).join(', ');
    }
    return label + ' ' + ((config.operators || {})[row.operator] || row.operator) + ' “' + value + '”';
  }

  function updateSummary() {
    var share = percentageInput.value || '0';
    var minutes = delayMinutes();
    if (Number.isFinite(minutes)) {
      delayOut.value = String(minutes);
    }
    var parts = rows.map(describeRow).filter(Boolean);
    var text = 'Survey ' + share + '% of resolved tickets';
    text += parts.length ? ' where ' + parts.join(', and ') : ' (every resolved ticket matches)';
    text += Number.isFinite(minutes) ? ', ' + describeDelay(minutes) + '.' : '.';
    if (!enabledInput.checked) {
      text += ' This rule set is off, so it is not used.';
    }
    summaryEl.textContent = text;
    output.value = JSON.stringify(rows);
    addButton.disabled = rows.length >= maxConditions;
  }

  function buildValueControl(row, index) {
    var field = fieldsByPath[row.field];
    var type = fieldType(row.field);
    var id = 'csat-condition-value-' + uid;
    var control;
    if (type === 'boolean') {
      control = el('select', { class: 'form-input', id: id });
      [['true', 'Yes'], ['false', 'No']].forEach(function (option) {
        var opt = el('option', { value: option[0] }, option[1]);
        if (String(row.value) === option[0]) { opt.selected = true; }
        control.appendChild(opt);
      });
      if (row.value !== 'false') { row.value = 'true'; }
    } else if (optionsFor(field) && (row.operator === 'in' || row.operator === 'not_in')) {
      control = el('select', { class: 'form-input csat-conditions__multi', id: id, multiple: 'multiple', size: '4' });
      var selected = String(row.value || '').split(',').map(function (part) { return part.trim(); });
      optionsFor(field).forEach(function (option) {
        var opt = el('option', { value: String(option[0]) }, option[1]);
        if (selected.indexOf(String(option[0])) !== -1) { opt.selected = true; }
        control.appendChild(opt);
      });
      control.addEventListener('change', function () {
        rows[index].value = Array.prototype.filter.call(control.options, function (o) { return o.selected; })
          .map(function (o) { return o.value; }).join(', ');
        updateSummary();
      });
      return control;
    } else if (optionsFor(field)) {
      control = el('select', { class: 'form-input', id: id });
      control.appendChild(el('option', { value: '' }, 'Choose…'));
      optionsFor(field).forEach(function (option) {
        var opt = el('option', { value: String(option[0]) }, option[1]);
        if (String(row.value) === String(option[0])) { opt.selected = true; }
        control.appendChild(opt);
      });
    } else {
      control = el('input', { class: 'form-input', id: id, type: type === 'number' ? 'number' : 'text', autocomplete: 'off' });
      if (type === 'number') { control.setAttribute('step', 'any'); }
      control.placeholder = row.operator === 'in' || row.operator === 'not_in' ? 'Comma-separated values' : 'Value';
      if (field && field.suggest === 'categories' && (config.categories || []).length) {
        control.setAttribute('list', 'csat-category-options');
      }
      control.value = row.value || '';
    }
    control.addEventListener(control.tagName === 'SELECT' ? 'change' : 'input', function () {
      rows[index].value = control.value;
      updateSummary();
    });
    return control;
  }

  function renderRows() {
    list.textContent = '';
    if (!rows.length) {
      list.appendChild(el('li', { class: 'form-help csat-conditions__empty' }, 'No conditions: every resolved ticket matches.'));
    }
    rows.forEach(function (row, index) {
      uid += 1;
      var item = el('li', { class: 'csat-conditions__row' });
      var isCustom = row.field && !fieldsByPath[row.field];

      var fieldSelect = el('select', { class: 'form-input', 'aria-label': 'Ticket field' });
      var groups = {};
      fields.forEach(function (field) {
        if (!groups[field.group]) {
          groups[field.group] = el('optgroup', { label: field.group });
          fieldSelect.appendChild(groups[field.group]);
        }
        var opt = el('option', { value: field.path }, field.label);
        if (field.path === row.field) { opt.selected = true; }
        groups[field.group].appendChild(opt);
      });
      var customOpt = el('option', { value: CUSTOM }, 'Other automation field…');
      if (isCustom) { customOpt.selected = true; }
      fieldSelect.appendChild(customOpt);

      var customInput = el('input', {
        class: 'form-input scf-mono', type: 'text', placeholder: 'ticket.custom_fields.region',
        'aria-label': 'Automation field path', spellcheck: 'false', autocomplete: 'off',
      });
      customInput.value = isCustom ? row.field : '';
      customInput.hidden = !isCustom;
      customInput.addEventListener('input', function () {
        rows[index].field = customInput.value.trim();
        updateSummary();
      });

      var operatorSelect = el('select', { class: 'form-input', 'aria-label': 'Comparison' });
      var operators = (config.typeOperators || {})[fieldType(row.field)] || [];
      if (operators.indexOf(row.operator) === -1) { row.operator = operators[0] || 'equals'; }
      operators.forEach(function (op) {
        var opt = el('option', { value: op }, (config.operators || {})[op] || op);
        if (op === row.operator) { opt.selected = true; }
        operatorSelect.appendChild(opt);
      });

      fieldSelect.addEventListener('change', function () {
        var value = fieldSelect.value;
        rows[index] = { field: value === CUSTOM ? '' : value, operator: 'equals', value: '' };
        renderRows();
      });
      operatorSelect.addEventListener('change', function () {
        var before = rows[index].operator;
        rows[index].operator = operatorSelect.value;
        var multi = function (op) { return op === 'in' || op === 'not_in'; };
        if (multi(before) !== multi(operatorSelect.value)) {
          renderRows();
        } else {
          updateSummary();
        }
      });

      var remove = el('button', { type: 'button', class: 'button button--ghost button--small' });
      remove.appendChild(el('span', { 'aria-hidden': 'true' }, '×'));
      remove.appendChild(el('span', { class: 'visually-hidden' }, 'Remove condition'));
      remove.addEventListener('click', function () {
        rows.splice(index, 1);
        renderRows();
      });

      item.appendChild(el('span', { class: 'csat-conditions__joiner' }, index === 0 ? 'When' : 'and'));
      var fieldWrap = el('div', { class: 'csat-conditions__field' });
      fieldWrap.appendChild(fieldSelect);
      fieldWrap.appendChild(customInput);
      item.appendChild(fieldWrap);
      item.appendChild(operatorSelect);
      item.appendChild(buildValueControl(row, index));
      item.appendChild(remove);
      list.appendChild(item);
    });
    updateSummary();
  }

  function showError(key, message) {
    var target = form.querySelector('[data-csat-rule-error="' + key + '"]');
    if (target) {
      target.textContent = message || '';
      target.hidden = !message;
    }
  }

  function validate() {
    var ok = true;
    showError('name', '');
    showError('conditions', '');
    showError('send_percentage', '');
    showError('delay_minutes', '');
    if (!nameInput.value.trim()) {
      showError('name', 'Give the rule set a name.');
      ok = false;
    }
    var incomplete = rows.some(function (row) {
      return !/^ticket(\.[A-Za-z0-9_]+){1,7}$/.test(row.field || '') || String(row.value || '').trim() === '';
    });
    if (incomplete) {
      showError('conditions', 'Choose a field and a value for every condition, or remove it.');
      ok = false;
    }
    var pct = Number(percentageInput.value);
    if (percentageInput.value === '' || !Number.isInteger(pct) || pct < 0 || pct > 100) {
      showError('send_percentage', 'Use a whole number from 0 to 100.');
      ok = false;
    }
    var minutes = delayMinutes();
    if (!Number.isFinite(minutes) || minutes > maxDelay) {
      showError('delay_minutes', 'Use a whole number, up to 7 days.');
      ok = false;
    }
    return ok;
  }

  function openEditor(trigger, ruleSet, duplicate) {
    lastTrigger = trigger || null;
    // Only a positive whole-number id ever goes into a form URL.
    var ruleId = ruleSet ? parseInt(String(ruleSet.id), 10) : NaN;
    var editing = Boolean(ruleSet) && !duplicate && Number.isInteger(ruleId) && ruleId > 0;
    form.setAttribute('action', editing ? '/admin/csat/rule-sets/' + ruleId : '/admin/csat/rule-sets');
    titleEl.textContent = editing ? 'Edit rule set' : (duplicate ? 'Duplicate rule set' : 'Add rule set');
    nameInput.value = ruleSet ? (duplicate ? ruleSet.name + ' (copy)' : ruleSet.name) : '';
    descriptionInput.value = ruleSet ? ruleSet.description || '' : '';
    enabledInput.checked = ruleSet ? Boolean(ruleSet.enabled) : true;
    var hasShare = ruleSet && ruleSet.send_percentage !== null && ruleSet.send_percentage !== undefined;
    percentageInput.value = hasShare ? ruleSet.send_percentage : 100;
    var hasDelay = ruleSet && ruleSet.delay_minutes !== null && ruleSet.delay_minutes !== undefined;
    setDelay(hasDelay ? Number(ruleSet.delay_minutes) : 60);
    rows = ruleSet ? (ruleSet.rows || []).map(function (row) {
      return { field: row.field, operator: row.operator, value: row.value };
    }) : [{ field: 'ticket.category', operator: 'equals', value: '' }];
    deleteButton.hidden = !editing;
    if (editing && deleteForm) {
      deleteForm.setAttribute('action', '/admin/csat/rule-sets/' + ruleId + '/delete');
    }
    ['name', 'conditions', 'send_percentage', 'delay_minutes'].forEach(function (key) { showError(key, ''); });
    renderRows();
    modal.hidden = false;
    modal.classList.add('is-visible');
    modal.setAttribute('aria-hidden', 'false');
    document.body.classList.add('scf-modal-open');
    snapshot = serialise();
    window.requestAnimationFrame(function () { nameInput.focus(); });
  }

  function closeEditor(force) {
    if (!force && serialise() !== snapshot && !window.confirm('Discard your unsaved changes to this rule set?')) {
      return;
    }
    modal.hidden = true;
    modal.classList.remove('is-visible');
    modal.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('scf-modal-open');
    if (lastTrigger && typeof lastTrigger.focus === 'function') {
      lastTrigger.focus();
    }
  }

  if ((config.categories || []).length && !document.getElementById('csat-category-options')) {
    var datalist = el('datalist', { id: 'csat-category-options' });
    config.categories.forEach(function (category) { datalist.appendChild(el('option', { value: category })); });
    document.body.appendChild(datalist);
  }

  modal.querySelectorAll('[data-modal-close]').forEach(function (button) {
    button.addEventListener('click', function (event) {
      event.preventDefault();
      event.stopImmediatePropagation();
      closeEditor(false);
    });
  });
  modal.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeEditor(false);
    }
  });

  addButton.addEventListener('click', function () {
    if (rows.length < maxConditions) {
      rows.push({ field: 'ticket.category', operator: 'equals', value: '' });
      renderRows();
    }
  });
  [nameInput, descriptionInput, percentageInput, delayAmount].forEach(function (input) {
    input.addEventListener('input', updateSummary);
  });
  delayUnit.addEventListener('change', updateSummary);
  enabledInput.addEventListener('change', updateSummary);

  form.addEventListener('submit', function (event) {
    if (event.submitter === deleteButton) {
      return;
    }
    updateSummary();
    if (!validate()) {
      event.preventDefault();
      return;
    }
    snapshot = serialise();
  });
  if (deleteForm) {
    deleteForm.addEventListener('submit', function (event) {
      if (!window.confirm('Delete the rule set “' + nameInput.value + '”? Tickets it picked out will no longer be surveyed unless another rule set matches them.')) {
        event.preventDefault();
        return;
      }
      snapshot = serialise();
    });
  }
  window.addEventListener('beforeunload', function (event) {
    if (!modal.hidden && serialise() !== snapshot) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  function findRuleSet(id) {
    return ruleSets.find(function (rule) { return String(rule.id) === String(id); });
  }

  document.querySelectorAll('[data-csat-rule-add]').forEach(function (button) {
    button.hidden = false;
    button.addEventListener('click', function () { openEditor(button, null, false); });
  });
  document.querySelectorAll('[data-csat-rule-edit]').forEach(function (button) {
    button.hidden = false;
    button.addEventListener('click', function () {
      var rule = findRuleSet(button.getAttribute('data-csat-rule-edit'));
      if (rule) { openEditor(button, rule, false); }
    });
  });
  document.querySelectorAll('[data-csat-rule-duplicate]').forEach(function (button) {
    button.hidden = false;
    button.addEventListener('click', function () {
      var rule = findRuleSet(button.getAttribute('data-csat-rule-duplicate'));
      if (rule) { openEditor(button, rule, true); }
    });
  });
  document.querySelectorAll('[data-csat-rule-delete-form]').forEach(function (deleteListForm) {
    deleteListForm.addEventListener('submit', function (event) {
      if (!window.confirm('Delete this rule set?')) {
        event.preventDefault();
      }
    });
  });

  var search = document.querySelector('[data-csat-rule-search]');
  if (search) {
    var items = document.querySelectorAll('[data-csat-rule-item]');
    var empty = document.querySelector('[data-csat-rule-no-results]');
    search.addEventListener('input', function () {
      var term = search.value.trim().toLowerCase();
      var shown = 0;
      items.forEach(function (item) {
        var match = !term || (item.getAttribute('data-csat-rule-search-text') || '').toLowerCase().indexOf(term) !== -1;
        item.hidden = !match;
        if (match) { shown += 1; }
      });
      if (empty) { empty.hidden = shown > 0; }
    });
  }
})();
