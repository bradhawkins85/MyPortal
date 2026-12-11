// Talk contacts: link, add or remove Unifi Talk contacts not linked to staff.
document.addEventListener('DOMContentLoaded', function () {
  var root = document.querySelector('[data-talk-contacts]');
  // "Include ex-staff" reloads the list as soon as it is ticked or cleared.
  var exStaffPage = root && root.querySelector('[data-tcr-ex-staff-page]');
  if (exStaffPage) {
    exStaffPage.addEventListener('change', function () {
      if (exStaffPage.form) exStaffPage.form.submit();
    });
  }
  var dataNode = document.getElementById('tcr-data');
  if (!root || !dataNode) return;

  var data;
  try {
    data = JSON.parse(dataNode.textContent || '{}');
  } catch (error) {
    return;
  }
  var contacts = {};
  (data.contacts || []).forEach(function (contact) { contacts[contact.uuid] = contact; });
  var staff = {};
  (data.staff || []).forEach(function (person) { staff[String(person.id)] = person; });

  var openModal = null;
  var activeTrigger = null;
  var current = null;

  function focusable(modal) {
    return modal.querySelectorAll('button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), [href]');
  }

  function onKeydown(event) {
    if (!openModal) return;
    if (event.key === 'Escape') {
      if (event.defaultPrevented) return;
      event.preventDefault();
      close();
    } else if (event.key === 'Tab') {
      var items = focusable(openModal);
      if (!items.length) return;
      var first = items[0];
      var last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
  }

  function setSelect(select, value) {
    if (!select) return;
    select.value = value == null ? '' : String(value);
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function show(modal, trigger, focusTarget) {
    if (openModal) close();
    openModal = modal;
    activeTrigger = trigger || null;
    modal.hidden = false;
    modal.style.display = '';
    modal.classList.add('is-visible');
    modal.setAttribute('aria-hidden', 'false');
    document.addEventListener('keydown', onKeydown);
    var target = focusTarget || modal.querySelector('[data-modal-close]');
    if (target) target.focus();
  }

  function close() {
    if (!openModal) return;
    openModal.classList.remove('is-visible');
    openModal.hidden = true;
    openModal.setAttribute('aria-hidden', 'true');
    openModal = null;
    current = null;
    document.removeEventListener('keydown', onKeydown);
    if (activeTrigger && typeof activeTrigger.focus === 'function') activeTrigger.focus();
    activeTrigger = null;
  }

  function fill(modal, contact) {
    modal.querySelectorAll('[data-tcr-name]').forEach(function (node) { node.textContent = contact.name; });
    modal.querySelectorAll('[data-tcr-uuid]').forEach(function (input) { input.value = contact.uuid; });
    modal.querySelectorAll('[data-tcr-error]').forEach(function (node) { node.hidden = true; });
  }

  // ---- Link ---------------------------------------------------------------
  var linkModal = document.getElementById('tcr-link-modal');
  var linkSelect = linkModal && linkModal.querySelector('[data-tcr-staff]');
  var linkPreview = linkModal && linkModal.querySelector('[data-tcr-link-preview]');
  var allowExStaff = linkModal && linkModal.querySelector('[data-tcr-allow-ex-staff]');

  // Ex-staff are only offered while "Include ex-staff" is ticked.
  function applyExStaffFilter() {
    if (!linkSelect) return;
    var allowed = !allowExStaff || allowExStaff.checked;
    linkSelect.querySelectorAll('[data-tcr-ex-staff]').forEach(function (option) {
      option.hidden = !allowed;
      option.disabled = !allowed;
    });
    var group = linkSelect.querySelector('[data-tcr-ex-staff-group]');
    if (group) group.hidden = !allowed || !group.children.length;
    var chosen = linkSelect.selectedOptions[0];
    if (chosen && chosen.disabled) setSelect(linkSelect, '');
  }
  var fillable = [
    { key: 'email', talk: 'email', label: 'Email' },
    { key: 'job_title', talk: 'title', label: 'Job title' }
  ];

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function digits(value) {
    return String(value || '').replace(/\D/g, '');
  }

  // Talk numbers the staff member does not already hold, as the server adds them.
  function talkNumbersToAdd(person) {
    var held = [person.mobile, person.landline].concat(person.numbers || []).map(digits).filter(Boolean);
    var added = [];
    (current.numbers || []).forEach(function (number) {
      var key = digits(number.did);
      if (!key || held.some(function (h) { return h === key || (h.length >= 9 && key.length >= 9 && h.slice(-9) === key.slice(-9)); })) return;
      held.push(key);
      added.push(number);
    });
    return added;
  }

  function renderLinkPreview() {
    if (!linkPreview) return;
    linkPreview.textContent = '';
    var person = linkSelect ? staff[linkSelect.value] : null;
    if (!current || !person) {
      linkPreview.appendChild(element('p', 'tcr-muted', 'Choose a staff member to see which of their details are filled in from Talk.'));
      return;
    }
    var filled = fillable.filter(function (field) {
      return !String(person[field.key] || '').trim() && String(current[field.talk] || '').trim();
    });
    var newNumbers = talkNumbersToAdd(person);
    if (newNumbers.length) {
      linkPreview.appendChild(element('p', null, 'These Talk numbers are added to ' + person.label + "'s phone numbers; their existing numbers are kept:"));
      var numberList = element('ul', 'tcr-preview__list');
      newNumbers.forEach(function (number) {
        var item = element('li');
        item.appendChild(element('strong', null, (number.label || 'Other') + ': '));
        item.appendChild(document.createTextNode(number.did));
        numberList.appendChild(item);
      });
      linkPreview.appendChild(numberList);
      if (!digits(person.mobile)) {
        linkPreview.appendChild(element('p', 'tcr-muted', 'They have no primary number yet, so ' + (current.mobile || newNumbers[0].did) + ' becomes their primary number.'));
      }
    }
    if (filled.length) {
      linkPreview.appendChild(element('p', null, 'These blank details are copied from Talk to ' + person.label + ':'));
      var list = element('ul', 'tcr-preview__list');
      filled.forEach(function (field) {
        var item = element('li');
        item.appendChild(element('strong', null, field.label + ': '));
        item.appendChild(document.createTextNode(current[field.talk]));
        list.appendChild(item);
      });
      linkPreview.appendChild(list);
    } else if (!newNumbers.length) {
      linkPreview.appendChild(element('p', null, 'Nothing is copied: ' + person.label + ' already has these details, or Talk has none to add.'));
    }
    linkPreview.appendChild(element('p', 'tcr-muted', 'From then on MyPortal is the source of truth, and the Talk contact is updated from their staff record.'));
    if (person.ex_staff) {
      linkPreview.appendChild(element('p', 'tcr-warning', person.label + ' is ex-staff. The contact stays in Talk with "(Ex Staff)" after their surname, so calls from it are still recognised.'));
    }
    if (person.linked) {
      linkPreview.appendChild(element('p', 'tcr-warning', 'They are already linked to another Talk contact; that link moves to this one.'));
    }
  }

  if (linkSelect) linkSelect.addEventListener('change', renderLinkPreview);
  if (allowExStaff) {
    allowExStaff.addEventListener('change', function () {
      applyExStaffFilter();
      renderLinkPreview();
    });
  }

  // ---- Add ----------------------------------------------------------------
  var addModal = document.getElementById('tcr-add-modal');

  function prepareAdd(contact) {
    addModal.querySelectorAll('[data-tcr-field]').forEach(function (input) {
      input.value = contact[input.getAttribute('data-tcr-field')] || '';
    });
    setSelect(addModal.querySelector('[data-tcr-company]'), contact.suggested_company_id);
    var help = addModal.querySelector('[data-tcr-company-help]');
    if (help) {
      help.textContent = contact.suggested_company_id
        ? (contact.suggested_company_reason === 'phone'
          ? 'Pre-selected because this contact shares a phone number with ' + contact.suggested_company_name + '.'
          : 'Pre-selected because the Talk Organization is "' + contact.organization + '".')
        : (contact.organization
          ? 'No company is named "' + contact.organization + '"; choose one.'
          : 'This contact has no Organization in Talk; choose a company.');
    }
  }

  // ---- Add number to company ----------------------------------------------
  var phoneModal = document.getElementById('tcr-company-phone-modal');
  var phoneCompany = phoneModal && phoneModal.querySelector('[data-tcr-phone-company]');
  var phoneNumber = phoneModal && phoneModal.querySelector('[data-tcr-phone-number]');
  var phoneLabel = phoneModal && phoneModal.querySelector('[data-tcr-phone-label]');
  var phonePreview = phoneModal && phoneModal.querySelector('[data-tcr-phone-preview]');

  function capitalise(text) {
    text = String(text || '').trim();
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : '';
  }

  function renderPhonePreview() {
    if (!phonePreview) return;
    phonePreview.textContent = '';
    var option = phoneCompany && phoneCompany.selectedOptions[0];
    var companyName = phoneCompany && phoneCompany.value && option ? option.textContent : '';
    if (!companyName || !phoneNumber.value || !phoneLabel.value.trim()) {
      phonePreview.appendChild(element('p', 'tcr-muted', 'Choose a company, number and label.'));
      return;
    }
    var line = element('p');
    line.appendChild(element('strong', null, phoneNumber.value));
    line.appendChild(document.createTextNode(' is added to ' + companyName + ' as "' + phoneLabel.value.trim() + '".'));
    phonePreview.appendChild(line);
    phonePreview.appendChild(element('p', 'tcr-muted', 'Talk contacts with this number are then suggested for ' + companyName + '. The contact itself stays in Talk unchanged.'));
  }

  function preparePhone(contact) {
    phoneNumber.textContent = '';
    (contact.numbers || []).forEach(function (number) {
      var option = document.createElement('option');
      option.value = number.did;
      option.textContent = number.did + (number.label ? ' (' + number.label + ')' : '');
      option.setAttribute('data-label', number.label || '');
      phoneNumber.appendChild(option);
    });
    var first = (contact.numbers || [])[0];
    phoneLabel.value = first ? capitalise(first.label) : '';
    setSelect(phoneCompany, contact.suggested_company_id);
    renderPhonePreview();
  }

  if (phoneModal) {
    phoneNumber.addEventListener('change', function () {
      var option = phoneNumber.selectedOptions[0];
      if (option && !phoneLabel.value.trim()) phoneLabel.value = capitalise(option.getAttribute('data-label'));
      renderPhonePreview();
    });
    phoneCompany.addEventListener('change', renderPhonePreview);
    phoneLabel.addEventListener('input', renderPhonePreview);
  }

  // ---- Remove -------------------------------------------------------------
  var removeModal = document.getElementById('tcr-remove-modal');

  function prepareRemove(contact) {
    var holder = removeModal.querySelector('[data-tcr-remove-uuids]');
    holder.textContent = '';
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'talk_uuid';
    input.value = contact.uuid;
    holder.appendChild(input);
  }

  function openFor(kind, uuid, trigger) {
    var contact = contacts[uuid];
    if (!contact) return;
    var menu = trigger && trigger.closest('details');
    if (menu) menu.open = false;
    if (kind === 'link' && linkModal) {
      fill(linkModal, contact);
      current = contact;
      if (allowExStaff) allowExStaff.checked = Boolean(data.include_ex_staff || contact.suggested_staff_ex);
      applyExStaffFilter();
      setSelect(linkSelect, contact.suggested_staff_id);
      renderLinkPreview();
      show(linkModal, menu ? menu.querySelector('summary') : trigger, linkSelect);
      current = contact;
    } else if (kind === 'add' && addModal) {
      fill(addModal, contact);
      prepareAdd(contact);
      show(addModal, menu ? menu.querySelector('summary') : trigger, addModal.querySelector('[data-tcr-company]'));
      current = contact;
    } else if (kind === 'company-phone' && phoneModal) {
      fill(phoneModal, contact);
      preparePhone(contact);
      show(phoneModal, menu ? menu.querySelector('summary') : trigger, phoneCompany);
      current = contact;
    } else if (kind === 'remove' && removeModal) {
      fill(removeModal, contact);
      prepareRemove(contact);
      show(removeModal, menu ? menu.querySelector('summary') : trigger);
      current = contact;
    }
  }

  // ---- Link contacts that match ex-staff --------------------------------
  var exPlanModal = document.getElementById('tcr-ex-plan-modal');
  var exPlanButton = root.querySelector('[data-tcr-open-ex-plan]');
  if (exPlanModal && exPlanButton) {
    exPlanButton.hidden = false;
    exPlanButton.addEventListener('click', function () {
      show(exPlanModal, exPlanButton, exPlanModal.querySelector('button[type="submit"]'));
    });
  }

  root.addEventListener('click', function (event) {
    var trigger = event.target.closest('[data-tcr-open]');
    if (!trigger) return;
    event.preventDefault();
    openFor(trigger.getAttribute('data-tcr-open'), trigger.getAttribute('data-uuid'), trigger);
  });
  // Floating menu panels can be moved out of the table, so listen document-wide too.
  document.addEventListener('click', function (event) {
    var trigger = event.target.closest('[data-tcr-open]');
    if (!trigger || root.contains(trigger)) return;
    event.preventDefault();
    openFor(trigger.getAttribute('data-tcr-open'), trigger.getAttribute('data-uuid'), trigger);
  });

  document.querySelectorAll('.tcr-modal').forEach(function (modal) {
    modal.querySelectorAll('[data-modal-close]').forEach(function (button) {
      button.addEventListener('click', close);
    });
    modal.addEventListener('click', function (event) {
      if (event.target === modal) close();
    });
    var form = modal.querySelector('[data-tcr-form]');
    if (!form) return;
    form.addEventListener('submit', function (event) {
      var kind = form.getAttribute('data-tcr-form');
      var error = form.querySelector('[data-tcr-error]');
      var invalid = false;
      if (kind === 'link') invalid = !linkSelect.value;
      if (kind === 'add') {
        var company = form.querySelector('[data-tcr-company]');
        var first = form.querySelector('[data-tcr-field="first_name"]');
        invalid = !company.value || !first.value.trim();
      }
      if (kind === 'company-phone') {
        invalid = !phoneCompany.value || !phoneNumber.value || !phoneLabel.value.trim();
      }
      if (invalid) {
        event.preventDefault();
        if (error) error.hidden = false;
        return;
      }
      var submit = form.querySelector('button[type="submit"]');
      if (submit) window.setTimeout(function () { submit.disabled = true; }, 0);
    });
  });

  // ---- Bulk selection -----------------------------------------------------
  var bulkForm = document.getElementById('tcr-bulk-form');
  var boxes = Array.prototype.slice.call(root.querySelectorAll('[data-tcr-select]'));
  var selectAll = root.querySelector('[data-tcr-select-all]');
  var countNode = root.querySelector('[data-tcr-selected-count]');
  var bulkError = root.querySelector('[data-tcr-bulk-error]');

  function visibleBoxes() {
    return boxes.filter(function (box) {
      var row = box.closest('tr');
      return row && !row.hidden && row.style.display !== 'none';
    });
  }

  function updateCount() {
    var selected = boxes.filter(function (box) { return box.checked; }).length;
    if (countNode) countNode.textContent = selected ? selected + ' selected' : '';
    if (selectAll) {
      var visible = visibleBoxes();
      selectAll.checked = visible.length > 0 && visible.every(function (box) { return box.checked; });
      selectAll.indeterminate = !selectAll.checked && visible.some(function (box) { return box.checked; });
    }
    if (selected && bulkError) bulkError.hidden = true;
  }

  boxes.forEach(function (box) { box.addEventListener('change', updateCount); });
  if (selectAll) {
    selectAll.addEventListener('change', function () {
      visibleBoxes().forEach(function (box) { box.checked = selectAll.checked; });
      updateCount();
    });
  }

  if (bulkForm) {
    bulkForm.addEventListener('submit', function (event) {
      var selected = boxes.filter(function (box) { return box.checked; }).length;
      if (!selected) {
        event.preventDefault();
        if (bulkError) bulkError.hidden = false;
        return;
      }
      var submitter = event.submitter;
      var action = submitter ? submitter.getAttribute('formaction') || '' : bulkForm.getAttribute('action');
      if (action.indexOf('/remove') !== -1) {
        var message = 'Remove ' + selected + ' contact' + (selected === 1 ? '' : 's') +
          ' from Unifi Talk? This cannot be undone.';
        if (!window.confirm(message)) event.preventDefault();
      }
    });
  }
  updateCount();
});
