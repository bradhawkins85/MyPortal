(function () {
  const HINTS = {
    company_name: 'Match on the customer\'s company name.',
    contact_name: 'Match on the full name of the user who opened the chat.',
    subject: 'Match on the chat room subject/title.',
    time_between: 'Value: HH:MM-HH:MM in UTC, e.g. 09:00-17:00. Wraps midnight when start > end.',
    day_of_week: 'Comma-separated short day names: mon, tue, wed, thu, fri, sat, sun',
  };
  const RESTRICTED_OPERATORS = {
    time_between: ['between'],
    day_of_week: ['in'],
  };
  const STRING_OPERATORS = ['contains', 'equals', 'starts_with'];
  const RULES_BASE_PATH = '/chat/auto-assign/rules';

  const modal = document.getElementById('rule-modal');
  const form = document.getElementById('rule-form');
  const title = document.getElementById('rule-modal-title');
  const submitButton = document.getElementById('rule-submit-btn');
  const nameInput = document.getElementById('rule-name');
  const priorityInput = document.getElementById('rule-priority');
  const assignedTechSelect = document.getElementById('rule-assigned-tech-user-id');
  const isActiveInput = document.getElementById('rule-is-active');
  const isDefaultInput = document.getElementById('rule-is-default');
  const conditionsList = document.getElementById('conditions-list');
  const template = document.getElementById('condition-row-template');
  const addConditionButton = document.getElementById('add-condition-btn');

  if (!modal || !form || !title || !submitButton || !conditionsList || !template || !addConditionButton) {
    console.warn('Matrix chat auto-assign rule modal could not initialize: required elements are missing.');
    return;
  }

  let nextIndex = document.querySelectorAll('#conditions-list .condition-row').length;
  const defaultCheckbox = isDefaultInput;
  const conditionsFieldset = document.getElementById('conditions-fieldset');

  function toggleConditionsFieldset() {
    if (!defaultCheckbox || !conditionsFieldset) return;
    const hideConditions = defaultCheckbox.checked;
    conditionsFieldset.hidden = hideConditions;
    conditionsFieldset
      .querySelectorAll('input, select, button, textarea')
      .forEach((el) => {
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

    if (opSelect) {
      const allowed = RESTRICTED_OPERATORS[ctype] || STRING_OPERATORS;
      Array.from(opSelect.options).forEach(opt => {
        opt.hidden = !allowed.includes(opt.value);
      });
      if (!allowed.includes(opSelect.value)) {
        opSelect.value = allowed[0];
      }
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

  function openModal(trigger) {
    modal.hidden = false;
    modal.classList.add('is-visible');
    modal.setAttribute('aria-hidden', 'false');
    if (trigger) {
      trigger.setAttribute('aria-expanded', 'true');
    }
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
    if (priorityInput) {
      priorityInput.value = '10';
    }
    if (isActiveInput) {
      isActiveInput.checked = true;
    }
    if (isDefaultInput) {
      isDefaultInput.checked = false;
    }
    if (assignedTechSelect) {
      assignedTechSelect.value = '';
    }
    clearConditions();
    toggleConditionsFieldset();
    title.textContent = 'New rule';
    submitButton.textContent = 'Create rule';
  }

  function setEditState(button) {
    const id = button.dataset.ruleId;
    if (!id) {
      return;
    }
    form.action = RULES_BASE_PATH + '/' + encodeURIComponent(id);
    if (nameInput) {
      nameInput.value = button.dataset.ruleName || '';
    }
    if (priorityInput) {
      priorityInput.value = button.dataset.rulePriority || '0';
    }
    if (assignedTechSelect) {
      assignedTechSelect.value = button.dataset.ruleAssignedTechUserId || '';
    }
    if (isActiveInput) {
      isActiveInput.checked = button.dataset.ruleIsActive === '1';
    }
    if (isDefaultInput) {
      isDefaultInput.checked = button.dataset.ruleIsDefault === '1';
    }

    clearConditions();
    let conditions = [];
    try {
      conditions = JSON.parse(button.dataset.ruleConditions || '[]');
    } catch (err) {
      console.warn('Failed to parse rule conditions from row action payload.', err);
      conditions = [];
    }
    conditions.forEach((condition) => addConditionRow(condition));
    toggleConditionsFieldset();

    title.textContent = 'Edit rule';
    submitButton.textContent = 'Update rule';
  }

  document.querySelectorAll('#conditions-list .condition-row').forEach(row => attachRow(row));

  addConditionButton.addEventListener('click', () => {
    addConditionRow();
  });

  if (defaultCheckbox) {
    defaultCheckbox.addEventListener('change', toggleConditionsFieldset);
    toggleConditionsFieldset();
  }
  document.querySelectorAll('[data-new-rule-modal-open]').forEach((button) => {
    button.setAttribute('aria-expanded', 'false');
    button.addEventListener('click', (event) => {
      event.preventDefault();
      setCreateState();
      openModal(button);
    });
  });

  document.querySelectorAll('[data-edit-rule-modal-open]').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.preventDefault();
      setEditState(button);
      openModal(button);
    });
  });

  modal.addEventListener('click', (event) => {
    if (event.target === modal) {
      closeModal();
    }
  });

  modal.querySelectorAll('[data-modal-close]').forEach((closeButton) => {
    closeButton.addEventListener('click', (event) => {
      event.preventDefault();
      closeModal();
    });
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !modal.hidden) {
      closeModal();
    }
  });

  document.querySelectorAll('[data-header-menu]').forEach((menu) => {
    const wrapper = menu.closest('.table-wrapper');
    if (!wrapper) return;
    menu.addEventListener('toggle', function () {
      wrapper.style.overflow = menu.open ? 'visible' : '';
    });
  });

  if (modal.dataset.isEditing === 'true') {
    title.textContent = 'Edit rule';
    submitButton.textContent = 'Update rule';
    openModal();
  }
})();
