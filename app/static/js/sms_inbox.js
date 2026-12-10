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

  function sameDay(left, right) {
    return (
      left.getFullYear() === right.getFullYear() &&
      left.getMonth() === right.getMonth() &&
      left.getDate() === right.getDate()
    );
  }

  function shortenListTimes(root) {
    var time = window.MyPortalTime;
    if (!time || typeof time.parse !== 'function' || typeof time.localise !== 'function') {
      return;
    }
    var now = new Date();
    root.querySelectorAll('[data-sms-when]').forEach(function (element) {
      var date = time.parse(element.getAttribute('data-utc'));
      if (date) {
        element.setAttribute('data-utc-format', sameDay(date, now) ? 'time' : 'date');
      }
    });
    time.localise(root);
  }

  function wireConversationSearch() {
    var input = document.querySelector('[data-sms-search]');
    var none = document.querySelector('[data-sms-convos-none]');
    var items = Array.prototype.slice.call(document.querySelectorAll('[data-sms-convo]'));
    if (!input || !items.length) {
      return;
    }
    input.addEventListener('input', function () {
      var needle = input.value.trim().toLowerCase();
      var digits = needle.replace(/\D/g, '');
      var shown = 0;
      items.forEach(function (link) {
        var text = (link.getAttribute('data-sms-convo-text') || '').toLowerCase();
        var match =
          !needle ||
          text.indexOf(needle) !== -1 ||
          (digits.length >= 3 && text.replace(/\D/g, '').indexOf(digits) !== -1);
        var item = link.parentElement || link;
        item.hidden = !match;
        if (match) {
          shown += 1;
        }
      });
      if (none) {
        none.hidden = shown > 0;
      }
    });
  }

  function scrollThreadToEnd() {
    var thread = document.querySelector('[data-sms-thread]');
    if (thread) {
      thread.scrollTop = thread.scrollHeight;
    }
  }

  function wireReply() {
    var form = document.querySelector('[data-sms-reply]');
    if (!form) {
      return;
    }
    var text = form.querySelector('[data-sms-reply-text]');
    var pictures = form.querySelector('[data-sms-reply-pictures]');
    var note = form.querySelector('[data-sms-reply-files]');
    var send = form.querySelector('[data-sms-reply-send]');
    var sending = false;

    function hasContent() {
      var count = pictures && pictures.files ? pictures.files.length : 0;
      return (text && text.value.trim().length > 0) || count > 0;
    }

    function grow() {
      if (!text) {
        return;
      }
      text.style.height = 'auto';
      text.style.height = Math.min(text.scrollHeight, 160) + 'px';
    }

    function refresh() {
      if (send && !send.hasAttribute('data-sms-locked')) {
        send.disabled = sending || !hasContent() || (text && text.disabled);
      }
      if (note && pictures) {
        var count = pictures.files ? pictures.files.length : 0;
        note.textContent = count ? count + (count === 1 ? ' picture' : ' pictures') + ' attached.' : '';
        note.hidden = !count;
      }
    }

    if (send && send.disabled) {
      send.setAttribute('data-sms-locked', '');
    }
    if (text) {
      text.addEventListener('input', function () {
        grow();
        refresh();
      });
      text.addEventListener('keydown', function (event) {
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
          event.preventDefault();
          if (hasContent() && !sending && send && !send.disabled) {
            if (typeof form.requestSubmit === 'function') {
              form.requestSubmit(send);
            } else {
              form.submit();
            }
          }
        }
      });
    }
    if (pictures) {
      pictures.addEventListener('change', refresh);
    }
    form.addEventListener('submit', function (event) {
      if (sending || !hasContent()) {
        event.preventDefault();
        return;
      }
      sending = true;
      if (send) {
        send.disabled = true;
        send.setAttribute('aria-busy', 'true');
      }
    });
    refresh();
  }

  function readId(element, name) {
    var value = parseInt(element.getAttribute(name) || '', 10);
    return isFinite(value) && value > 0 ? value : 0;
  }

  function pictureUrls(link) {
    var pictureId = readId(link, 'data-sms-picture-id');
    if (!pictureId) {
      return null;
    }
    if (link.getAttribute('data-sms-picture-kind') === 'ticket') {
      var ticketId = readId(link, 'data-sms-ticket-id');
      if (!ticketId) {
        return null;
      }
      var ticketUrl = '/api/tickets/' + ticketId + '/attachments/' + pictureId + '/download';
      return { view: ticketUrl + '?preview=true', save: ticketUrl };
    }
    var messageId = readId(link, 'data-sms-message-id');
    if (!messageId) {
      return null;
    }
    var smsUrl = '/api/sms/messages/' + messageId + '/media/' + pictureId;
    return { view: smsUrl, save: smsUrl + '?download=1' };
  }

  function wirePictureViewer() {
    var modal = document.querySelector('[data-sms-viewer]');
    var links = document.querySelectorAll('[data-sms-picture]');
    if (!modal || !links.length) {
      return;
    }
    var image = modal.querySelector('[data-sms-viewer-image]');
    var title = modal.querySelector('[data-sms-viewer-title]');
    var caption = modal.querySelector('[data-sms-viewer-caption]');
    var download = modal.querySelector('[data-sms-viewer-download]');
    if (!image || !title || !download) {
      return;
    }
    wireModal(modal);

    function close() {
      closeModal(modal);
      image.removeAttribute('src');
    }

    modal.querySelectorAll('[data-modal-close]').forEach(function (button) {
      button.addEventListener('click', function () {
        image.removeAttribute('src');
      });
    });
    modal.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' || event.key === 'Esc') {
        event.preventDefault();
        close();
      }
    });

    links.forEach(function (link) {
      link.addEventListener('click', function (event) {
        var urls = pictureUrls(link);
        if (!urls) {
          return;
        }
        event.preventDefault();
        var name = link.getAttribute('data-sms-picture-name') || 'Picture';
        lastTrigger = link;
        image.src = urls.view;
        image.alt = name;
        title.textContent = name;
        if (caption) {
          caption.textContent = link.getAttribute('data-sms-picture-caption') || '';
        }
        download.setAttribute('href', urls.save);
        download.setAttribute('aria-label', 'Download ' + name);
        openModal(modal);
      });
    });
  }

  function init() {
    wirePictureViewer();
    var list = document.querySelector('[data-sms-convos]');
    if (list) {
      shortenListTimes(list);
    }
    wireConversationSearch();
    wireReply();
    scrollThreadToEnd();
    loadBanner();
  }

  window.MyPortalSmsInbox = { openModal: openModal, closeModal: closeModal, wireModal: wireModal };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
