// The asset page's Power-on alert section: fetches who can be chosen, adds and
// removes people, and saves through the API so mistakes are explained next to
// the field without losing what was typed. Without this script the same form
// posts normally (see assets/_power_on_alert.html).
(function () {
  'use strict';

  const FAILED = 'Could not save the alert. Check your connection and try again.';

  function start(form) {
    const api = form.dataset.alertApi;
    const maxContacts = Number(form.dataset.alertMax) || 10;
    const status = form.querySelector('[data-alert-status]');
    const saveButton = form.querySelector('[data-alert-save]');
    const contacts = form.querySelector('[data-alert-contacts]');
    const template = form.querySelector('[data-alert-contact-template]');
    const addContact = form.querySelector('[data-alert-add-contact]');
    const lists = { user_ids: [], staff_ids: [] };
    let saved = '';

    const values = (name) => Array.from(
      form.querySelectorAll('input[name="' + name + '"]:checked'), (input) => input.value);

    function read() {
      return {
        mode: values('mode')[0] || 'off',
        min_offline_minutes: Number(form.elements.min_offline_minutes.value),
        channels: values('channels'),
        user_ids: values('user_ids').map(Number),
        staff_ids: values('staff_ids').map(Number),
        contacts: Array.from(form.querySelectorAll('[data-alert-contact]'), (row) => ({
          name: row.querySelector('[name="contact_name"]').value.trim(),
          email: row.querySelector('[name="contact_email"]').value.trim(),
          mobile: row.querySelector('[name="contact_mobile"]').value.trim(),
        })).filter((contact) => contact.name || contact.email || contact.mobile),
      };
    }

    const isDirty = () => JSON.stringify(read()) !== saved;

    function refresh() {
      const count = values('staff_ids').length + form.querySelectorAll('[data-alert-contact]').length;
      addContact.disabled = count >= maxContacts;
      status.textContent = isDirty() ? 'Unsaved changes' : '';
    }

    function showErrors(field, message) {
      form.querySelectorAll('[data-alert-error]').forEach((node) => {
        const mine = node.dataset.alertError === field;
        node.hidden = !mine;
        node.textContent = mine ? message : '';
        if (mine) node.scrollIntoView({ block: 'center' });
      });
    }

    // People ----------------------------------------------------------------

    function fillSelect(name) {
      const select = form.querySelector('[data-alert-add="' + name + '"] select');
      const shown = new Set(Array.from(
        form.querySelectorAll('[data-alert-people="' + name + '"] input'), (input) => input.value));
      select.length = 1;
      lists[name].forEach((person) => {
        if (shown.has(String(person.id))) return;
        const label = person.email && person.email !== person.name ? person.name + ' (' + person.email + ')' : person.name;
        select.add(new Option(label, String(person.id)));
      });
      select.closest('[data-alert-add]').hidden = select.length < 2;
    }

    function addPerson(name, person) {
      const item = document.createElement('li');
      item.className = 'asset-alert__person';
      const label = document.createElement('label');
      label.className = 'checkbox';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.name = name;
      input.value = String(person.id);
      input.checked = true;
      const text = document.createElement('span');
      const strong = document.createElement('strong');
      strong.textContent = person.name;
      const note = document.createElement('span');
      note.className = 'text-muted';
      note.textContent = [
        person.email !== person.name ? person.email : '',
        person.has_mobile ? 'has a mobile' : 'no mobile number',
      ].filter(Boolean).join(', ');
      text.append(strong, ' ', note);
      label.append(input, text);
      item.append(label);
      form.querySelector('[data-alert-people="' + name + '"]').append(item);
    }

    Object.keys(lists).forEach((name) => {
      const select = form.querySelector('[data-alert-add="' + name + '"] select');
      // Chosen people are listed as checkboxes; the select only adds to them.
      select.removeAttribute('name');
      select.addEventListener('change', () => {
        const person = lists[name].find((item) => String(item.id) === select.value);
        if (!person) return;
        addPerson(name, person);
        fillSelect(name);
        refresh();
      });
    });

    async function loadPeople() {
      try {
        const response = await fetch(api + '/people', { headers: { Accept: 'application/json' }, credentials: 'same-origin' });
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const people = await response.json();
        lists.user_ids = people.users;
        lists.staff_ids = people.contacts;
        Object.keys(lists).forEach(fillSelect);
      } catch (error) {
        showErrors('recipients', 'Could not load who can be chosen. Reload the page to try again.');
      }
    }

    // The list is only needed once the section is opened.
    if ('IntersectionObserver' in window) {
      const observer = new IntersectionObserver((entries) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        observer.disconnect();
        loadPeople();
      });
      observer.observe(form);
    } else {
      loadPeople();
    }

    // Typed contacts --------------------------------------------------------

    addContact.hidden = false;
    form.querySelectorAll('[data-alert-remove]').forEach((button) => { button.hidden = false; });
    addContact.addEventListener('click', () => {
      contacts.append(template.content.cloneNode(true));
      const row = contacts.lastElementChild;
      row.querySelector('[data-alert-remove]').hidden = false;
      row.querySelector('input').focus();
      refresh();
    });
    contacts.addEventListener('click', (event) => {
      const button = event.target.closest('[data-alert-remove]');
      if (!button) return;
      button.closest('[data-alert-contact]').remove();
      refresh();
      addContact.focus();
    });

    // Saving ----------------------------------------------------------------

    form.addEventListener('input', refresh);
    form.addEventListener('change', refresh);
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      showErrors('', '');
      const settings = read();
      saveButton.disabled = true;
      status.textContent = 'Saving…';
      try {
        const response = await fetch(api, {
          method: 'PUT',
          credentials: 'same-origin',
          headers: {
            Accept: 'application/json',
            'Content-Type': 'application/json',
            'X-CSRF-Token': form.elements._csrf.value,
          },
          body: JSON.stringify(settings),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) {
          const detail = body.detail || {};
          status.textContent = detail.message ? 'Not saved' : FAILED;
          if (detail.message) showErrors(detail.field, detail.message);
          return;
        }
        saved = JSON.stringify(settings);
        const gone = document.querySelector('[data-alert-gone]');
        if (gone) gone.remove();
        const pill = document.querySelector('[data-alert-state]');
        const chosen = form.querySelector('input[name="mode"]:checked');
        pill.textContent = chosen.closest('label').querySelector('strong').textContent;
        pill.className = 'status status--' + (settings.mode === 'off' ? 'neutral' : 'success');
        status.textContent = isDirty() ? 'Unsaved changes' : 'Saved';
      } catch (error) {
        status.textContent = FAILED;
      } finally {
        saveButton.disabled = false;
      }
    });
    window.addEventListener('beforeunload', (event) => {
      if (!isDirty()) return;
      event.preventDefault();
      event.returnValue = '';
    });

    saved = JSON.stringify(read());
    refresh();
  }

  document.querySelectorAll('[data-asset-alert]').forEach(start);
})();
