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
// builds each rule set's conditions from the ticket automation filter fields.
// Conditions are "[field] [comparison] [value]" rows inside groups that match
// all or any of their items, and groups can hold groups, so admins can say
// "Category is Printer and (Billable time > 0 or VIP company)". The tree is
// sent as JSON in conditions_json; the server turns it into an automation
// filter.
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
  var maxDepth = config.maxGroupDepth || 3;

  var form = modal.querySelector('[data-csat-rule-form]');
  var list = modal.querySelector('[data-csat-conditions]');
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

  var tree = { match: 'all', items: [] };
  var snapshot = '';
  var lastTrigger = null;
  var uid = 0;

  function fieldType(path) {
    var field = fieldsByPath[path];
    return field ? field.type : 'custom';
  }

  function isGroup(item) {
    return Boolean(item) && Array.isArray(item.items);
  }

  function countConditions(group) {
    return group.items.reduce(function (total, item) {
      return total + (isGroup(item) ? countConditions(item) : 1);
    }, 0);
  }

  function newCondition() {
    return { field: 'ticket.category', operator: 'equals', value: '' };
  }

  function operatorLabel(op) {
    var label = (config.operators || {})[op] || op;
    var symbol = (config.operatorSymbols || {})[op];
    return symbol ? label + ' (' + symbol + ')' : label;
  }

  function copyTree(group) {
    return {
      match: group.match === 'any' ? 'any' : 'all',
      items: (group.items || []).map(function (item) {
        return isGroup(item) ? copyTree(item) : { field: item.field, operator: item.operator, value: item.value };
      }),
    };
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
      tree: tree,
    });
  }

  function describeCondition(row) {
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

  function describeItem(item, nested) {
    if (!isGroup(item)) {
      return describeCondition(item);
    }
    var parts = item.items.map(function (child) { return describeItem(child, true); }).filter(Boolean);
    var text = parts.join(item.match === 'any' ? ' or ' : ', and ');
    return nested && parts.length > 1 ? '(' + text + ')' : text;
  }

  function updateSummary() {
    var share = percentageInput.value || '0';
    var minutes = delayMinutes();
    if (Number.isFinite(minutes)) {
      delayOut.value = String(minutes);
    }
    var where = describeItem(tree, false);
    var text = 'Survey ' + share + '% of resolved tickets';
    text += where ? ' where ' + where : ' (every resolved ticket matches)';
    text += Number.isFinite(minutes) ? ', ' + describeDelay(minutes) + '.' : '.';
    if (!enabledInput.checked) {
      text += ' This rule set is off, so it is not used.';
    }
    summaryEl.textContent = text;
    output.value = JSON.stringify(tree);
    var full = countConditions(tree) >= maxConditions;
    list.querySelectorAll('[data-csat-condition-add], [data-csat-group-add]').forEach(function (button) {
      button.disabled = full;
    });
  }

  function buildValueControl(row) {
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
        row.value = Array.prototype.filter.call(control.options, function (o) { return o.selected; })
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
      row.value = control.value;
      updateSummary();
    });
    return control;
  }

  function buildConditionRow(row, parent, position) {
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
    if (isCustom || !row.field) { customOpt.selected = true; }
    fieldSelect.appendChild(customOpt);

    var customInput = el('input', {
      class: 'form-input scf-mono', type: 'text', placeholder: 'ticket.custom_fields.region',
      'aria-label': 'Automation field path', spellcheck: 'false', autocomplete: 'off',
    });
    customInput.value = isCustom ? row.field : '';
    customInput.hidden = !(isCustom || !row.field);
    customInput.addEventListener('input', function () {
      row.field = customInput.value.trim();
      updateSummary();
    });

    var operatorSelect = el('select', { class: 'form-input', 'aria-label': 'Comparison' });
    var operators = (config.typeOperators || {})[fieldType(row.field)] || [];
    if (operators.indexOf(row.operator) === -1) { row.operator = operators[0] || 'equals'; }
    operators.forEach(function (op) {
      var opt = el('option', { value: op }, operatorLabel(op));
      if (op === row.operator) { opt.selected = true; }
      operatorSelect.appendChild(opt);
    });

    fieldSelect.addEventListener('change', function () {
      var value = fieldSelect.value;
      row.field = value === CUSTOM ? '' : value;
      row.operator = 'equals';
      row.value = '';
      render();
    });
    operatorSelect.addEventListener('change', function () {
      var before = row.operator;
      row.operator = operatorSelect.value;
      var multi = function (op) { return op === 'in' || op === 'not_in'; };
      if (multi(before) !== multi(operatorSelect.value)) {
        render();
      } else {
        updateSummary();
      }
    });

    var remove = el('button', { type: 'button', class: 'button button--ghost button--small' });
    remove.appendChild(el('span', { 'aria-hidden': 'true' }, '×'));
    remove.appendChild(el('span', { class: 'visually-hidden' }, 'Remove condition'));
    remove.addEventListener('click', function () {
      parent.items.splice(parent.items.indexOf(row), 1);
      render();
    });

    item.appendChild(el('span', { class: 'csat-conditions__joiner' }, joinerText(parent, position)));
    var fieldWrap = el('div', { class: 'csat-conditions__field' });
    fieldWrap.appendChild(fieldSelect);
    fieldWrap.appendChild(customInput);
    item.appendChild(fieldWrap);
    item.appendChild(operatorSelect);
    item.appendChild(buildValueControl(row));
    item.appendChild(remove);
    return item;
  }

  function joinerText(parent, position) {
    if (position === 0) {
      return parent === tree ? 'When' : '';
    }
    return parent.match === 'any' ? 'or' : 'and';
  }

  // "Match [all|any] of these": a segmented pair of radio buttons.
  function buildMatchToggle(group, labelText) {
    uid += 1;
    var name = 'csat-match-' + uid;
    var wrap = el('div', { class: 'csat-match', role: 'radiogroup', 'aria-label': labelText });
    wrap.appendChild(el('span', { class: 'csat-match__label', 'aria-hidden': 'true' }, labelText));
    [['all', 'all'], ['any', 'any']].forEach(function (choice) {
      var label = el('label', { class: 'csat-match__choice' });
      var input = el('input', { type: 'radio', name: name, value: choice[0] });
      input.checked = group.match === choice[0];
      input.addEventListener('change', function () {
        if (input.checked) {
          group.match = choice[0];
          render();
        }
      });
      label.appendChild(input);
      label.appendChild(el('span', {}, choice[1]));
      wrap.appendChild(label);
    });
    wrap.appendChild(el('span', { class: 'csat-match__label', 'aria-hidden': 'true' }, 'of these'));
    return wrap;
  }

  function buildAddButtons(group, depth) {
    var actions = el('div', { class: 'csat-conditions__actions' });
    var addCondition = el('button', { type: 'button', class: 'button button--ghost button--small', 'data-csat-condition-add': '' }, '+ Add condition');
    addCondition.addEventListener('click', function () {
      if (countConditions(tree) < maxConditions) {
        group.items.push(newCondition());
        render();
      }
    });
    actions.appendChild(addCondition);
    if (depth < maxDepth) {
      var addGroup = el('button', { type: 'button', class: 'button button--ghost button--small', 'data-csat-group-add': '' }, '+ Add group');
      addGroup.title = 'A group matches all or any of its own conditions, like brackets in a sentence.';
      addGroup.addEventListener('click', function () {
        if (countConditions(tree) < maxConditions) {
          group.items.push({ match: group.match === 'any' ? 'all' : 'any', items: [newCondition()] });
          render();
        }
      });
      actions.appendChild(addGroup);
    }
    return actions;
  }

  function buildItems(group, depth) {
    var items = el('ol', { class: 'csat-conditions__items' });
    group.items.forEach(function (item, position) {
      items.appendChild(isGroup(item) ? buildGroup(item, group, position, depth + 1) : buildConditionRow(item, group, position));
    });
    return items;
  }

  function buildGroup(group, parent, position, depth) {
    var item = el('li', { class: 'csat-conditions__group' });
    var header = el('div', { class: 'csat-conditions__group-header' });
    header.appendChild(el('span', { class: 'csat-conditions__joiner' }, joinerText(parent, position)));
    header.appendChild(buildMatchToggle(group, 'Match'));
    var remove = el('button', { type: 'button', class: 'button button--ghost button--small csat-conditions__group-remove' }, 'Remove group');
    remove.addEventListener('click', function () {
      parent.items.splice(parent.items.indexOf(group), 1);
      render();
    });
    header.appendChild(remove);
    item.appendChild(header);
    item.appendChild(buildItems(group, depth));
    item.appendChild(buildAddButtons(group, depth));
    return item;
  }

  function render() {
    list.textContent = '';
    var header = el('div', { class: 'csat-conditions__root-header' });
    header.appendChild(buildMatchToggle(tree, 'Survey tickets that match'));
    list.appendChild(header);
    if (!tree.items.length) {
      list.appendChild(el('p', { class: 'form-help csat-conditions__empty' }, 'No conditions: every resolved ticket matches.'));
    } else {
      list.appendChild(buildItems(tree, 1));
    }
    list.appendChild(buildAddButtons(tree, 1));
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
    var incomplete = false;
    var emptyGroup = false;
    (function walk(group) {
      group.items.forEach(function (item) {
        if (isGroup(item)) {
          emptyGroup = emptyGroup || !item.items.length;
          walk(item);
        } else if (!/^ticket(\.[A-Za-z0-9_]+){1,7}$/.test(item.field || '') || String(item.value || '').trim() === '') {
          incomplete = true;
        }
      });
    })(tree);
    if (incomplete) {
      showError('conditions', 'Choose a field and a value for every condition, or remove it.');
      ok = false;
    } else if (emptyGroup) {
      showError('conditions', 'Add a condition to every group, or remove the empty group.');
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
    tree = ruleSet && ruleSet.tree ? copyTree(ruleSet.tree) : { match: 'all', items: [newCondition()] };
    deleteButton.hidden = !editing;
    if (editing && deleteForm) {
      deleteForm.setAttribute('action', '/admin/csat/rule-sets/' + ruleId + '/delete');
    }
    ['name', 'conditions', 'send_percentage', 'delay_minutes'].forEach(function (key) { showError(key, ''); });
    render();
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
