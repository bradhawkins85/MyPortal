(function () {
  'use strict';

  var PAGE_URL = '/admin/sms';
  var MB = 1024 * 1024;
  var SEPARATOR = /[,;\r\n]/;

  function plural(count, one, many) {
    return count + ' ' + (count === 1 ? one : many);
  }

  function setText(element, text) {
    if (element) {
      element.textContent = text;
    }
  }

  function showNote(element, text) {
    if (!element) {
      return;
    }
    element.textContent = text;
    element.hidden = !text;
  }

  function readInt(modal, name, fallback) {
    var value = parseInt(modal.getAttribute(name) || '', 10);
    return isFinite(value) && value > 0 ? value : fallback;
  }

  function formatSize(bytes) {
    if (bytes >= MB) {
      return (bytes / MB).toFixed(1) + ' MB';
    }
    return Math.max(1, Math.round(bytes / 1024)) + ' KB';
  }

  function init() {
    var modal = document.getElementById('sms-new-modal');
    var inbox = window.MyPortalSmsInbox;
    var utils = window.MyPortalSms;
    if (!modal || !inbox || !utils) {
      return;
    }
    var form = modal.querySelector('[data-sms-compose-form]');
    var numbersInput = modal.querySelector('#sms-new-numbers');
    var chipList = modal.querySelector('[data-sms-chips]');
    var tagBox = modal.querySelector('[data-sms-tags]');
    var numbersNote = modal.querySelector('[data-sms-numbers-note]');
    var textarea = modal.querySelector('#sms-new-message');
    var countLine = modal.querySelector('[data-sms-count]');
    var fileInput = modal.querySelector('#sms-new-pictures');
    var fileList = modal.querySelector('[data-sms-files]');
    var picturesNote = modal.querySelector('[data-sms-pictures-note]');
    var errorBox = modal.querySelector('[data-sms-error]');
    var sendButton = modal.querySelector('[data-sms-send]');
    var previewText = modal.querySelector('[data-sms-preview-text]');
    var previewPictures = modal.querySelector('[data-sms-preview-pictures]');
    var previewEmpty = modal.querySelector('[data-sms-preview-empty]');
    var summary = modal.querySelector('[data-sms-summary]');
    var suggestBox = modal.querySelector('[data-sms-suggest]');
    var suggestStatus = modal.querySelector('[data-sms-suggest-status]');
    var contactsUrl = numbersInput.getAttribute('data-sms-contacts-url') || '';
    if (!form || !numbersInput || !chipList || !textarea || !fileInput || !sendButton) {
      return;
    }

    var maxChars = readInt(modal, 'data-sms-max-chars', 1600);
    var maxPictures = readInt(modal, 'data-sms-max-pictures', 5);
    var maxPictureBytes = readInt(modal, 'data-sms-max-picture-mb', 10) * MB;
    var maxRecipients = readInt(modal, 'data-sms-max-recipients', 20);
    var imageTypes = (modal.getAttribute('data-sms-image-types') || '')
      .split(',')
      .map(function (item) {
        return item.trim().toLowerCase();
      })
      .filter(Boolean);
    var canSend = modal.getAttribute('data-sms-can-send') === 'true';
    var canDrag = typeof DataTransfer === 'function';

    var chips = [];
    var files = [];
    var busy = false;
    var trigger = null;
    var suggestions = [];
    var activeSuggestion = -1;
    var suggestTimer = null;
    var suggestRequest = 0;

    var hiddenNumbers = document.createElement('input');
    hiddenNumbers.type = 'hidden';
    hiddenNumbers.name = 'numbers';
    numbersInput.removeAttribute('name');
    numbersInput.removeAttribute('required');
    form.appendChild(hiddenNumbers);
    form.noValidate = true;
    if (tagBox) {
      tagBox.classList.add('sms-tags--enhanced');
    }

    function digitsOf(value) {
      return utils.digitsOf ? utils.digitsOf(value) : value.replace(/\D/g, '');
    }

    function validChips() {
      return chips.filter(function (chip) {
        return chip.valid;
      });
    }

    function hasChip(value, valid) {
      var key = digitsOf(value);
      return chips.some(function (chip) {
        return valid ? chip.valid && digitsOf(chip.value) === key : !chip.valid && chip.value === value;
      });
    }

    function addFromText(text) {
      var parts = utils.splitNumbers(text);
      parts.valid.forEach(function (value) {
        if (!hasChip(value, true)) {
          chips.push({ value: value, valid: true });
        }
      });
      parts.invalid.forEach(function (value) {
        if (!hasChip(value, false)) {
          chips.push({ value: value, valid: false });
        }
      });
      renderChips();
    }

    function commitPending() {
      var text = numbersInput.value;
      if (text.trim()) {
        addFromText(text);
      }
      numbersInput.value = '';
    }

    function renderChips() {
      chipList.textContent = '';
      chips.forEach(function (chip, index) {
        var item = document.createElement('li');
        item.className = 'sms-chip' + (chip.valid ? '' : ' sms-chip--invalid');
        if (!chip.valid) {
          item.setAttribute('aria-invalid', 'true');
        }
        var label = document.createElement('span');
        label.className = 'sms-chip__text';
        label.textContent = chip.label || chip.value;
        if (chip.label) {
          label.title = chip.value;
          var number = document.createElement('span');
          number.className = 'sms-chip__number';
          number.textContent = chip.value;
          label.appendChild(document.createTextNode(' '));
          label.appendChild(number);
        }
        var remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'sms-chip__remove';
        remove.setAttribute('aria-label', 'Remove ' + (chip.label ? chip.label + ', ' : '') + chip.value);
        remove.textContent = '×';
        remove.addEventListener('click', function () {
          chips.splice(index, 1);
          renderChips();
          numbersInput.focus();
        });
        item.appendChild(label);
        item.appendChild(remove);
        chipList.appendChild(item);
      });
      update();
    }

    function pendingParts() {
      if (hasLetters(numbersInput.value)) {
        return { valid: [], invalid: [numbersInput.value.trim()] };
      }
      return utils.splitNumbers(numbersInput.value);
    }

    function hasLetters(text) {
      return /[^\d\s+().,;-]/.test(text || '');
    }

    function setSuggestStatus(text) {
      setText(suggestStatus, text);
    }

    function hideSuggestions() {
      suggestions = [];
      activeSuggestion = -1;
      if (suggestBox) {
        suggestBox.textContent = '';
        suggestBox.hidden = true;
      }
      numbersInput.setAttribute('aria-expanded', 'false');
      numbersInput.removeAttribute('aria-activedescendant');
    }

    function highlightSuggestion(index) {
      if (!suggestBox) {
        return;
      }
      activeSuggestion = index;
      Array.prototype.forEach.call(suggestBox.querySelectorAll('[role="option"]'), function (option, position) {
        var selected = position === index;
        option.setAttribute('aria-selected', selected ? 'true' : 'false');
        option.classList.toggle('sms-suggest__option--active', selected);
        if (selected) {
          numbersInput.setAttribute('aria-activedescendant', option.id);
          if (typeof option.scrollIntoView === 'function') {
            option.scrollIntoView({ block: 'nearest' });
          }
        }
      });
      if (index < 0) {
        numbersInput.removeAttribute('aria-activedescendant');
      }
    }

    function chooseSuggestion(index) {
      var contact = suggestions[index];
      if (!contact) {
        return;
      }
      var valid = utils.splitNumbers(contact.number).valid.length === 1;
      if (!hasChip(contact.number, valid)) {
        chips.push({ value: contact.number, valid: valid, label: contact.name || '' });
      }
      numbersInput.value = '';
      hideSuggestions();
      renderChips();
      setSuggestStatus((contact.name || contact.number) + ' added.');
      numbersInput.focus();
    }

    function renderSuggestions(list, query) {
      if (!suggestBox) {
        return;
      }
      suggestBox.textContent = '';
      suggestions = list;
      if (!list.length) {
        if (!hasLetters(query)) {
          hideSuggestions();
          return;
        }
        var none = document.createElement('li');
        none.className = 'sms-suggest__none';
        none.setAttribute('role', 'presentation');
        none.textContent = 'No MyPortal contacts match. Type a phone number instead.';
        suggestBox.appendChild(none);
        suggestBox.hidden = false;
        numbersInput.setAttribute('aria-expanded', 'true');
        setSuggestStatus('No contacts match.');
        return;
      }
      list.forEach(function (contact, index) {
        var option = document.createElement('li');
        option.className = 'sms-suggest__option';
        option.id = 'sms-new-suggestion-' + index;
        option.setAttribute('role', 'option');
        option.setAttribute('aria-selected', 'false');
        var name = document.createElement('span');
        name.className = 'sms-suggest__name';
        name.textContent = contact.name || contact.number;
        var detail = document.createElement('span');
        detail.className = 'sms-suggest__detail';
        detail.textContent = contact.number + (contact.company_name ? ' · ' + contact.company_name : '');
        option.appendChild(name);
        option.appendChild(detail);
        option.addEventListener('mousedown', function (event) {
          event.preventDefault();
        });
        option.addEventListener('click', function () {
          chooseSuggestion(index);
        });
        suggestBox.appendChild(option);
      });
      suggestBox.hidden = false;
      numbersInput.setAttribute('aria-expanded', 'true');
      highlightSuggestion(0);
      setSuggestStatus(plural(list.length, 'contact', 'contacts') + ' found. Use the arrow keys and Enter to pick one.');
    }

    function lookupContacts() {
      var query = numbersInput.value.trim();
      var current = ++suggestRequest;
      if (!contactsUrl || query.length < 2 || SEPARATOR.test(query)) {
        hideSuggestions();
        return;
      }
      fetch(contactsUrl + '?q=' + encodeURIComponent(query), {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      })
        .then(function (response) {
          return response.ok ? response.json() : [];
        })
        .then(function (data) {
          if (current !== suggestRequest || numbersInput.value.trim() !== query) {
            return;
          }
          var list = (Array.isArray(data) ? data : []).filter(function (item) {
            return item && typeof item.number === 'string' && item.number;
          });
          renderSuggestions(list, query);
        })
        .catch(function () {
          if (current === suggestRequest) {
            hideSuggestions();
          }
        });
    }

    function scheduleLookup() {
      if (suggestTimer) {
        window.clearTimeout(suggestTimer);
      }
      suggestTimer = window.setTimeout(lookupContacts, 200);
    }

    function recipientState() {
      var pending = pendingParts();
      var keys = {};
      validChips().forEach(function (chip) {
        keys[digitsOf(chip.value)] = true;
      });
      pending.valid.forEach(function (value) {
        keys[digitsOf(value)] = true;
      });
      var invalidChips = chips.filter(function (chip) {
        return !chip.valid;
      });
      return {
        count: Object.keys(keys).length,
        invalid: invalidChips.length,
        invalidValues: invalidChips.map(function (chip) {
          return chip.value;
        }),
        pendingInvalid: pending.invalid.length,
      };
    }

    function setPictureNote(messages) {
      showNote(picturesNote, messages.join(' '));
    }

    function revoke(entry) {
      try {
        URL.revokeObjectURL(entry.url);
      } catch (error) {
        /* nothing to release */
      }
    }

    function syncFileInput() {
      if (!canDrag) {
        return;
      }
      var transfer = new DataTransfer();
      files.forEach(function (entry) {
        transfer.items.add(entry.file);
      });
      fileInput.files = transfer.files;
    }

    function renderFiles() {
      fileList.textContent = '';
      previewPictures.textContent = '';
      files.forEach(function (entry, index) {
        var item = document.createElement('li');
        item.className = 'sms-file';
        var thumb = document.createElement('img');
        thumb.className = 'sms-file__thumb';
        thumb.src = entry.url;
        thumb.alt = '';
        var name = document.createElement('span');
        name.className = 'sms-file__name';
        name.textContent = entry.file.name;
        var size = document.createElement('span');
        size.className = 'sms-file__size';
        size.textContent = formatSize(entry.file.size);
        var remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'sms-file__remove';
        remove.setAttribute('aria-label', 'Remove picture ' + entry.file.name);
        remove.textContent = '×';
        remove.addEventListener('click', function () {
          revoke(entry);
          files.splice(index, 1);
          syncFileInput();
          renderFiles();
          setPictureNote([]);
          fileInput.focus();
        });
        item.appendChild(thumb);
        item.appendChild(name);
        item.appendChild(size);
        item.appendChild(remove);
        fileList.appendChild(item);

        var preview = document.createElement('img');
        preview.className = 'sms-bubble__picture';
        preview.src = entry.url;
        preview.alt = 'Picture ' + (index + 1) + ' of ' + files.length;
        previewPictures.appendChild(preview);
      });
      update();
    }

    function typeAllowed(file) {
      var type = (file.type || '').toLowerCase();
      return type.indexOf('image/') === 0 && (!imageTypes.length || imageTypes.indexOf(type) !== -1);
    }

    function addFiles(list) {
      var notes = [];
      Array.prototype.forEach.call(list, function (file) {
        var duplicate = files.some(function (entry) {
          return (
            entry.file.name === file.name &&
            entry.file.size === file.size &&
            entry.file.lastModified === file.lastModified
          );
        });
        if (duplicate) {
          return;
        }
        if (!typeAllowed(file)) {
          notes.push(file.name + " isn't a supported picture type.");
        } else if (file.size > maxPictureBytes) {
          notes.push(file.name + ' is larger than ' + Math.floor(maxPictureBytes / MB) + ' MB.');
        } else if (files.length >= maxPictures) {
          if (notes.indexOf('You can attach up to ' + plural(maxPictures, 'picture', 'pictures') + '.') === -1) {
            notes.push('You can attach up to ' + plural(maxPictures, 'picture', 'pictures') + '.');
          }
        } else {
          files.push({ file: file, url: URL.createObjectURL(file) });
        }
      });
      syncFileInput();
      renderFiles();
      setPictureNote(notes);
    }

    function clearFiles() {
      files.forEach(revoke);
      files = [];
      syncFileInput();
      fileList.textContent = '';
      previewPictures.textContent = '';
    }

    function countLabel(text) {
      var chars = Array.from(text).length;
      if (chars > maxChars) {
        return {
          over: true,
          text: plural(chars, 'character', 'characters') + ', which is over the limit of ' + maxChars + '. Shorten the message.',
        };
      }
      if (!chars) {
        return {
          over: false,
          text: files.length ? 'No text. The pictures will be sent on their own.' : 'Up to ' + maxChars + ' characters.',
        };
      }
      if (files.length) {
        return { over: false, text: plural(chars, 'character', 'characters') + ' · sent as a picture message' };
      }
      var info = utils.countSegments(text);
      return {
        over: false,
        text:
          plural(chars, 'character', 'characters') +
          ' · ' +
          plural(info.segments, 'message part', 'message parts') +
          ' (' +
          info.encoding +
          ')',
      };
    }

    function summaryText(recipients, text) {
      var hasText = text.trim().length > 0;
      var count = recipients.count;
      if (!count && !hasText && !files.length) {
        return 'Add a number and a message to see what will be sent.';
      }
      if (!count) {
        return 'Add at least one number to send this message.';
      }
      if (!hasText && !files.length) {
        return 'Add a message or a picture to send.';
      }
      var kind = files.length ? 'picture message' : 'text message';
      var line =
        count === 1
          ? 'Will send 1 ' + kind + ' to 1 number.'
          : 'Will send ' + count + ' ' + kind + 's, one to each of the ' + count + ' numbers.';
      if (files.length) {
        line += ' It includes ' + plural(files.length, 'picture', 'pictures') + '.';
      } else {
        var info = utils.countSegments(text);
        if (info.segments > 1) {
          line += ' Each is sent in ' + info.segments + ' parts.';
        }
      }
      return line;
    }

    function update() {
      var text = utils.normaliseNewlines ? utils.normaliseNewlines(textarea.value) : textarea.value;
      var recipients = recipientState();
      var tooMany = recipients.count > maxRecipients;
      var counted = countLabel(text);

      hiddenNumbers.value = validChips()
        .map(function (chip) {
          return chip.value;
        })
        .join(', ');

      var problem = '';
      if (recipients.invalid) {
        problem =
          plural(recipients.invalid, 'number', 'numbers') +
          " can't be used: " +
          recipients.invalidValues.join(', ') +
          '. Remove or fix ' +
          (recipients.invalid === 1 ? 'it' : 'them') +
          '. A number needs 6 to 15 digits and can only use digits, spaces and + - ( ) .';
      } else if (tooMany) {
        problem = 'You can send to up to ' + plural(maxRecipients, 'number', 'numbers') + ' at once.';
      }
      showNote(numbersNote, problem);
      if (tagBox) {
        tagBox.classList.toggle('sms-tags--error', !!problem);
      }
      numbersInput.setAttribute('aria-invalid', problem ? 'true' : 'false');

      setText(countLine, counted.text);
      if (countLine) {
        countLine.classList.toggle('sms-compose__count--over', counted.over);
      }
      setText(previewText, text);
      if (previewEmpty) {
        previewEmpty.hidden = !!text.trim() || files.length > 0;
      }
      setText(summary, summaryText(recipients, text));

      var ready =
        canSend &&
        !busy &&
        recipients.count >= 1 &&
        !recipients.invalid &&
        !recipients.pendingInvalid &&
        !tooMany &&
        !counted.over &&
        (text.trim().length > 0 || files.length > 0);
      sendButton.disabled = !ready;
    }

    function isDirty() {
      return chips.length > 0 || numbersInput.value.trim() !== '' || textarea.value.trim() !== '' || files.length > 0;
    }

    function showError(message) {
      errorBox.textContent = message;
      errorBox.hidden = !message;
    }

    function resetForm() {
      clearFiles();
      chips = [];
      numbersInput.value = '';
      hideSuggestions();
      textarea.value = '';
      chipList.textContent = '';
      showError('');
      setPictureNote([]);
      update();
    }

    function stripComposeParam() {
      try {
        var url = new URL(window.location.href);
        if (url.searchParams.has('compose')) {
          url.searchParams.delete('compose');
          window.history.replaceState(null, '', url.pathname + url.search + url.hash);
        }
      } catch (error) {
        /* leave the address as it is */
      }
    }

    function closeCompose(force) {
      if (busy) {
        return;
      }
      if (!force && isDirty() && !window.confirm('Discard this message?')) {
        return;
      }
      resetForm();
      inbox.closeModal(modal);
      stripComposeParam();
      if (trigger instanceof HTMLElement && document.contains(trigger)) {
        trigger.focus();
      }
      trigger = null;
    }

    function openCompose(from) {
      trigger = from || null;
      inbox.openModal(modal);
      update();
      numbersInput.focus();
    }

    function failureMessage(status, data) {
      if (data && typeof data === 'object') {
        if (typeof data.detail === 'string' && data.detail) {
          return data.detail;
        }
        if (typeof data.message === 'string' && data.message) {
          return status === 200 ? "The message couldn't be sent: " + data.message : data.message;
        }
      }
      if (status === 413) {
        return 'The upload is too large. Attach fewer or smaller pictures.';
      }
      if (status === 403) {
        return "Your session may have expired, or you don't have access. Reload the page and try again.";
      }
      if (status === 503) {
        return "SMS Gate isn't set up yet, so messages can't be sent.";
      }
      return "The message couldn't be sent. Try again.";
    }

    function sendMessage() {
      busy = true;
      showError('');
      sendButton.textContent = 'Sending…';
      update();
      var formData = new FormData(form);
      var status = 0;
      var redirected = false;
      fetch(form.getAttribute('action') || PAGE_URL + '/send', {
        method: 'POST',
        body: formData,
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      })
        .then(function (response) {
          status = response.status;
          redirected = response.redirected;
          return response.json().catch(function () {
            return null;
          });
        })
        .then(function (data) {
          if (redirected || status === 401 || (status === 200 && !data)) {
            showError('Your session has expired. Reload the page and sign in again.');
            return;
          }
          if (status === 200 && data && data.status === 'queued') {
            busy = false;
            closeCompose(true);
            var conversation = parseInt(data.conversation_id, 10);
            if (data.count === 1 && isFinite(conversation) && conversation > 0) {
              window.location.href = PAGE_URL + '?c=' + conversation;
            } else {
              window.location.reload();
            }
            return;
          }
          showError(failureMessage(status, data));
        })
        .catch(function () {
          showError("Couldn't reach the server. Check your connection and try again.");
        })
        .then(function () {
          busy = false;
          sendButton.textContent = 'Send';
          update();
        });
    }

    numbersInput.addEventListener('keydown', function (event) {
      var open = suggestBox && !suggestBox.hidden && suggestions.length > 0;
      if (open && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
        event.preventDefault();
        var step = event.key === 'ArrowDown' ? 1 : -1;
        highlightSuggestion((activeSuggestion + step + suggestions.length) % suggestions.length);
        return;
      }
      if (event.key === 'Escape' && suggestBox && !suggestBox.hidden) {
        event.preventDefault();
        event.stopPropagation();
        hideSuggestions();
        return;
      }
      if (open && event.key === 'Enter' && activeSuggestion >= 0) {
        event.preventDefault();
        chooseSuggestion(activeSuggestion);
        return;
      }
      if (event.key === 'Enter' || event.key === ',' || event.key === ';') {
        event.preventDefault();
        commitPending();
        update();
      } else if (event.key === 'Backspace' && !numbersInput.value && chips.length) {
        chips.pop();
        renderChips();
      }
    });
    numbersInput.addEventListener('input', function () {
      if (SEPARATOR.test(numbersInput.value)) {
        commitPending();
        hideSuggestions();
      } else {
        scheduleLookup();
      }
      update();
    });
    numbersInput.addEventListener('paste', function (event) {
      var data = event.clipboardData && event.clipboardData.getData('text');
      if (!data) {
        return;
      }
      event.preventDefault();
      addFromText(numbersInput.value + data);
      numbersInput.value = '';
    });
    numbersInput.addEventListener('blur', function () {
      hideSuggestions();
      if (!hasLetters(numbersInput.value)) {
        commitPending();
      }
      update();
    });
    if (tagBox) {
      tagBox.addEventListener('click', function (event) {
        if (event.target === tagBox || event.target === chipList) {
          numbersInput.focus();
        }
      });
    }

    textarea.addEventListener('input', update);
    fileInput.addEventListener('change', function () {
      if (!canDrag) {
        update();
        return;
      }
      var chosen = Array.prototype.slice.call(fileInput.files || []);
      syncFileInput();
      addFiles(chosen);
    });

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      if (busy) {
        return;
      }
      commitPending();
      update();
      if (sendButton.disabled) {
        return;
      }
      sendMessage();
    });

    modal.querySelectorAll('[data-modal-close]').forEach(function (button) {
      button.addEventListener('click', function (event) {
        event.preventDefault();
        closeCompose(false);
      });
    });

    document.querySelectorAll('[data-sms-compose-open]').forEach(function (button) {
      button.addEventListener('click', function (event) {
        event.preventDefault();
        openCompose(button);
      });
    });

    window.addEventListener('pagehide', function () {
      files.forEach(revoke);
    });

    update();
    if (!modal.hidden) {
      openCompose(null);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
