(function () {
  'use strict';

  var BODY_OPEN_CLASS = 'sms-modal-open';
  var lastTrigger = null;

  function openModal(modal) {
    if (!(modal instanceof HTMLElement)) {
      return;
    }
    modal.hidden = false;
    modal.removeAttribute('aria-hidden');
    document.body.classList.add(BODY_OPEN_CLASS);
    var target = modal.querySelector('[data-modal-close]');
    if (target instanceof HTMLElement) {
      target.focus();
    }
  }

  function closeModal(modal) {
    if (!(modal instanceof HTMLElement)) {
      return;
    }
    modal.hidden = true;
    modal.setAttribute('aria-hidden', 'true');
    modal.style.display = '';
    if (!document.querySelector('.modal:not([hidden])')) {
      document.body.classList.remove(BODY_OPEN_CLASS);
    }
    if (lastTrigger instanceof HTMLElement && document.contains(lastTrigger)) {
      lastTrigger.focus();
    }
    lastTrigger = null;
  }

  function wireModal(modal) {
    modal.querySelectorAll('[data-modal-close]').forEach(function (button) {
      button.addEventListener('click', function () {
        closeModal(modal);
      });
    });
    modal.addEventListener('click', function (event) {
      if (event.target === modal) {
        closeModal(modal);
      }
    });
  }

  function setBanner(banner, state, message) {
    var text = banner.querySelector('[data-sms-banner-text]');
    banner.setAttribute('data-state', state);
    if (text) {
      text.textContent = message;
    }
    banner.hidden = state === 'ok' || state === 'checking';
  }

  function loadBanner() {
    var banner = document.querySelector('[data-sms-banner]');
    var url = banner && banner.getAttribute('data-sms-banner-url');
    if (!banner || !url) {
      return;
    }
    fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (response) {
        return response.ok ? response.json() : null;
      })
      .then(function (data) {
        if (data && typeof data.state === 'string' && typeof data.message === 'string') {
          setBanner(banner, data.state, data.message);
        }
      })
      .catch(function () {
        /* leave the banner as rendered */
      });
  }

  function wireFilters() {
    document.querySelectorAll('[data-table-toolbar-for="sms-messages"] select').forEach(function (select) {
      select.addEventListener('change', function () {
        if (select.form) {
          select.form.submit();
        }
      });
    });
  }

  function detailParts(modal) {
    return {
      direction: modal.querySelector('[data-sms-detail-direction]'),
      title: modal.querySelector('[data-sms-detail-title]'),
      time: modal.querySelector('[data-sms-detail-time]'),
      state: modal.querySelector('[data-sms-detail-state]'),
      statusRow: modal.querySelector('[data-sms-detail-status-row]'),
      status: modal.querySelector('[data-sms-detail-status]'),
      ticketRow: modal.querySelector('[data-sms-detail-ticket-row]'),
      ticket: modal.querySelector('[data-sms-detail-ticket]'),
      error: modal.querySelector('[data-sms-detail-error]'),
      body: modal.querySelector('[data-sms-detail-body]'),
      media: modal.querySelector('[data-sms-detail-media]'),
    };
  }

  function resetDetail(parts) {
    parts.direction.textContent = 'Message';
    parts.title.textContent = 'Message';
    parts.time.textContent = '';
    parts.status.textContent = '';
    parts.statusRow.hidden = true;
    parts.ticketRow.hidden = true;
    parts.error.hidden = true;
    parts.error.textContent = '';
    parts.body.textContent = '';
    parts.media.textContent = '';
    parts.state.textContent = '';
  }

  function formatTime(value) {
    if (!value) {
      return '';
    }
    if (window.MyPortalTime && typeof window.MyPortalTime.format === 'function') {
      return window.MyPortalTime.format(value, 'datetime') || value;
    }
    return value;
  }

  function isSafeMediaUrl(url) {
    return typeof url === 'string' && url.charAt(0) === '/' && url.charAt(1) !== '/';
  }

  function statusLabel(status) {
    var holder = document.querySelector('[data-sms-status-labels]');
    var labels = {};
    try {
      labels = JSON.parse((holder && holder.textContent) || '{}') || {};
    } catch (error) {
      labels = {};
    }
    return labels[status] || status.charAt(0).toUpperCase() + status.slice(1);
  }

  function fillDetail(parts, data) {
    var outbound = data.direction === 'outbound';
    parts.direction.textContent = outbound ? 'Sent by us' : 'Received';
    if (!data.readable) {
      parts.title.textContent = 'Unknown contact';
      parts.state.textContent = "This message can't be read. It was saved with an encryption key that is no longer available.";
    } else {
      parts.title.textContent = data.contact_name ? data.contact_name + ' (' + (data.number || '') + ')' : data.number || 'Unknown contact';
      parts.body.textContent = data.body || '';
    }
    parts.time.textContent = formatTime(data.occurred_at);
    if (data.status) {
      parts.status.textContent = statusLabel(data.status);
      parts.statusRow.hidden = false;
    }
    if (data.error) {
      parts.error.textContent = data.error;
      parts.error.hidden = false;
    }
    if (data.ticket_id) {
      parts.ticket.textContent = '#' + data.ticket_id;
      parts.ticket.setAttribute('href', '/admin/tickets/' + encodeURIComponent(String(data.ticket_id)));
      parts.ticketRow.hidden = false;
    }
    if (data.pictures_missing) {
      var note = document.createElement('p');
      note.className = 'sms-detail__note';
      note.textContent = "Pictures weren't kept for this message.";
      parts.media.appendChild(note);
    }
    (data.media || []).forEach(function (item) {
      if (!item || !isSafeMediaUrl(item.url)) {
        return;
      }
      var img = document.createElement('img');
      img.className = 'sms-detail__picture';
      img.src = item.url;
      img.alt = item.filename || 'Picture in this message';
      img.loading = 'lazy';
      parts.media.appendChild(img);
    });
  }

  function wireDetail() {
    var modal = document.getElementById('sms-detail-modal');
    if (!modal) {
      return;
    }
    wireModal(modal);
    var parts = detailParts(modal);
    var requestId = 0;
    document.querySelectorAll('[data-sms-detail-open]').forEach(function (button) {
      button.addEventListener('click', function () {
        var id = button.getAttribute('data-message-id');
        if (!id) {
          return;
        }
        var current = ++requestId;
        lastTrigger = button;
        resetDetail(parts);
        parts.state.textContent = 'Loading…';
        openModal(modal);
        fetch('/api/sms/messages/' + encodeURIComponent(id), {
          credentials: 'same-origin',
          headers: { Accept: 'application/json' },
        })
          .then(function (response) {
            if (!response.ok) {
              throw new Error('status ' + response.status);
            }
            return response.json();
          })
          .then(function (data) {
            if (current !== requestId) {
              return;
            }
            parts.state.textContent = '';
            fillDetail(parts, data);
          })
          .catch(function () {
            if (current === requestId) {
              parts.state.textContent = "Couldn't load this message. Close this window and try again.";
            }
          });
      });
    });
  }

  function init() {
    wireFilters();
    wireDetail();
    loadBanner();
  }

  window.MyPortalSmsInbox = { openModal: openModal, closeModal: closeModal, wireModal: wireModal };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
