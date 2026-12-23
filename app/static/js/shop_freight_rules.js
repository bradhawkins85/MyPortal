const pageData = JSON.parse(document.getElementById('shop-freight-rules-data').textContent);

(function () {
  const HINTS = {
    product_id: 'Comma-separated product IDs.',
    cart_total: 'Use dollar values with no upper limit, e.g. between 0,5000 for $0.00-$5,000.00 or gte 5000.',
    item_size: 'Allowed values: small, medium, large. Set per product in the product editor; Digital Delivery items are never charged freight.',
    item_weight: 'Match max item weight in kilograms for the shipment.',
    quantity: 'Match shipment quantity.',
    dispatch_warehouse: 'Warehouse code: NSW, QLD, VIC, SA, WA, or UNALLOCATED.',
  };
  const RESTRICTED_OPERATORS = {
    product_id: ['in', 'equals'],
    cart_total: ['between', 'gte', 'lte', 'equals'],
    item_size: ['in', 'equals'],
    item_weight: ['between', 'gte', 'lte', 'equals'],
    quantity: ['between', 'gte', 'lte', 'equals'],
    dispatch_warehouse: ['equals', 'in'],
  };
  const RULES_BASE_PATH = '/admin/shop/freight-rules';

  const modal = document.getElementById('freight-rule-modal');
  const form = document.getElementById('freight-rule-form');
  const title = document.getElementById('freight-rule-modal-title');
  const submitButton = document.getElementById('rule-submit-btn');
  const nameInput = document.getElementById('rule-name');
  const priorityInput = document.getElementById('rule-priority');
  const freightAmountInput = document.getElementById('rule-freight-amount');
  const isActiveInput = document.getElementById('rule-is-active');
  const isDefaultInput = document.getElementById('rule-is-default');
  const stopProcessingInput = document.getElementById('rule-stop-processing');
  const conditionsList = document.getElementById('conditions-list');
  const template = document.getElementById('condition-row-template');
  const addConditionButton = document.getElementById('add-condition-btn');
  const conditionsFieldset = document.getElementById('conditions-fieldset');

  if (!modal || !form || !title || !submitButton || !conditionsList || !template || !addConditionButton) {
    return;
  }

  let nextIndex = document.querySelectorAll('#conditions-list .condition-row').length;

  function toggleConditionsFieldset() {
    const hideConditions = isDefaultInput && isDefaultInput.checked;
    if (!conditionsFieldset) return;
    conditionsFieldset.hidden = hideConditions;
    conditionsFieldset.querySelectorAll('input, select, button, textarea').forEach((el) => {
      el.disabled = hideConditions;
      if (el.classList && el.classList.contains('condition-type-select')) {
        if (hideConditions) {
          el.removeAttribute('required');
        } else {
          el.setAttribute('required', 'required');
        }
      }
    });
  }

  function updateRow(row) {
    const typeSelect = row.querySelector('.condition-type-select');
    const opSelect = row.querySelector('.condition-operator-select');
    const hint = row.querySelector('.condition-hint');
    const ctype = typeSelect ? typeSelect.value : '';

    if (hint) hint.textContent = HINTS[ctype] || '';
    if (!opSelect) return;
    const allowed = RESTRICTED_OPERATORS[ctype] || ['equals', 'in', 'between', 'gte', 'lte'];
    Array.from(opSelect.options).forEach(opt => {
      opt.hidden = !allowed.includes(opt.value);
    });
    if (!allowed.includes(opSelect.value)) {
      opSelect.value = allowed[0];
    }
  }

  function attachRow(row) {
    const typeSelect = row.querySelector('.condition-type-select');
    if (typeSelect) {
      typeSelect.addEventListener('change', () => updateRow(row));
      updateRow(row);
    }
    const removeBtn = row.querySelector('.remove-condition-btn');
    if (removeBtn) {
      removeBtn.addEventListener('click', () => {
        row.remove();
        reindex();
      });
    }
  }

  function reindex() {
    document.querySelectorAll('#conditions-list .condition-row').forEach((row, idx) => {
      row.dataset.conditionIndex = idx;
      row.querySelectorAll('[name]').forEach(el => {
        el.name = el.name.replace(/conditions\[\d+\]/, 'conditions[' + idx + ']');
      });
    });
    nextIndex = document.querySelectorAll('#conditions-list .condition-row').length;
  }

  function addConditionRow(condition) {
    const html = template.innerHTML.replace(/__INDEX__/g, nextIndex);
    const wrapper = document.createElement('div');
    wrapper.innerHTML = html;
    const row = wrapper.firstElementChild;
    conditionsList.appendChild(row);
    if (condition) {
      const type = row.querySelector('.condition-type-select');
      const operator = row.querySelector('.condition-operator-select');
      const value = row.querySelector('.condition-value-input');
      if (type && condition.type) type.value = condition.type;
      if (operator && condition.operator) operator.value = condition.operator;
      if (value && condition.value) value.value = condition.value;
    }
    attachRow(row);
    nextIndex++;
  }

  function clearConditions() {
    conditionsList.innerHTML = '';
    nextIndex = 0;
  }

  function openModal() {
    modal.hidden = false;
    modal.classList.add('is-visible');
    modal.setAttribute('aria-hidden', 'false');
    if (nameInput) {
      nameInput.focus();
    }
  }

  function closeModal() {
    modal.classList.remove('is-visible');
    modal.hidden = true;
    modal.setAttribute('aria-hidden', 'true');
  }

  function setCreateState() {
    form.action = RULES_BASE_PATH;
    form.reset();
    if (priorityInput) priorityInput.value = '10';
    if (freightAmountInput) freightAmountInput.value = '0.00';
    if (isActiveInput) isActiveInput.checked = true;
    if (isDefaultInput) isDefaultInput.checked = false;
    if (stopProcessingInput) stopProcessingInput.checked = false;
    clearConditions();
    toggleConditionsFieldset();
    title.textContent = 'New rule';
    submitButton.textContent = 'Create rule';
  }

  function setEditState(button) {
    const id = button.dataset.ruleId;
    if (!id) return;
    form.action = RULES_BASE_PATH + '/' + encodeURIComponent(id);
    if (nameInput) nameInput.value = button.dataset.ruleName || '';
    if (priorityInput) priorityInput.value = button.dataset.rulePriority || '0';
    if (freightAmountInput) freightAmountInput.value = button.dataset.ruleFreightAmount || '0.00';
    if (isActiveInput) isActiveInput.checked = button.dataset.ruleIsActive === '1';
    if (isDefaultInput) isDefaultInput.checked = button.dataset.ruleIsDefault === '1';
    if (stopProcessingInput) stopProcessingInput.checked = button.dataset.ruleStopProcessing === '1';
    clearConditions();
    let conditions = [];
    try {
      conditions = JSON.parse(button.dataset.ruleConditions || '[]');
    } catch (_err) {
      conditions = [];
    }
    conditions.forEach((condition) => addConditionRow(condition));
    toggleConditionsFieldset();
    title.textContent = 'Edit rule';
    submitButton.textContent = 'Update rule';
  }

  document.querySelectorAll('#conditions-list .condition-row').forEach(row => attachRow(row));
  addConditionButton.addEventListener('click', () => addConditionRow());
  if (isDefaultInput) {
    isDefaultInput.addEventListener('change', toggleConditionsFieldset);
    toggleConditionsFieldset();
  }
  document.querySelectorAll('[data-new-rule-modal-open]').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.preventDefault();
      setCreateState();
      openModal();
    });
  });
  document.querySelectorAll('[data-edit-rule-modal-open]').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.preventDefault();
      setEditState(button);
      openModal();
    });
  });
  modal.addEventListener('click', (event) => {
    if (event.target === modal) closeModal();
  });
  modal.querySelectorAll('[data-modal-close]').forEach((closeButton) => {
    closeButton.addEventListener('click', (event) => {
      event.preventDefault();
      closeModal();
    });
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !modal.hidden) closeModal();
  });
  document.querySelectorAll('form[data-delete-confirm]').forEach((deleteForm) => {
    deleteForm.addEventListener('submit', (event) => {
      const message = deleteForm.dataset.confirmMessage || 'Delete this rule?';
      if (!window.confirm(message)) {
        event.preventDefault();
      }
    });
  });

  if (pageData.isEditing) {
    title.textContent = 'Edit rule';
    submitButton.textContent = 'Update rule';
    openModal();
  }
})();
