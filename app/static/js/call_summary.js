(function () {
  'use strict';

  // Renders the AI summary of a call (overview and each party's
  // responsibilities) above a transcription. Shared by the Call Recordings
  // page and the ticket timeline. When a transcribed call has never been
  // summarised and the viewer may generate one, the summary is written on
  // first view.

  const NOT_SUMMARISED = 'No AI summary has been written for this call yet.';

  function readCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) {
      return meta.content;
    }
    const match = document.cookie.match(/(?:^|;\s*)myportal_session_csrf=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = text;
    }
    return node;
  }

  function renderSummary(body, summary) {
    body.replaceChildren();
    body.appendChild(element('p', 'call-summary__overview', summary.overview || ''));

    const heading = element('h4', 'call-summary__subtitle', 'Responsibilities');
    body.appendChild(heading);

    const parties = Array.isArray(summary.responsibilities) ? summary.responsibilities : [];
    if (!parties.length) {
      body.appendChild(element('p', 'call-summary__empty', 'Nobody took on any follow-up actions in this call.'));
      return;
    }
    const list = element('dl', 'call-summary__parties');
    parties.forEach((party) => {
      const actions = Array.isArray(party.actions) ? party.actions : [];
      if (!party.party || !actions.length) {
        return;
      }
      list.appendChild(element('dt', 'call-summary__party', party.party));
      const detail = element('dd', 'call-summary__actions');
      const items = element('ul', 'call-summary__action-list');
      actions.forEach((action) => {
        items.appendChild(element('li', null, action));
      });
      detail.appendChild(items);
      list.appendChild(detail);
    });
    body.appendChild(list);
  }

  function mount(section, options) {
    if (!section) {
      return;
    }
    const body = section.querySelector('[data-call-summary-body]');
    const statusText = section.querySelector('[data-call-summary-status]');
    const button = section.querySelector('[data-call-summary-generate]');
    if (!body || !statusText) {
      return;
    }
    const settings = options || {};
    const token = (section._callSummaryToken || 0) + 1;
    section._callSummaryToken = token;

    function setStatus(text) {
      statusText.textContent = text || '';
      statusText.hidden = !text;
    }

    function setButton(label) {
      if (!button) {
        return;
      }
      button.hidden = !(settings.canGenerate && label);
      button.disabled = false;
      if (label) {
        button.textContent = label;
      }
    }

    function show(summary, status) {
      section.hidden = false;
      section.classList.remove('call-summary--busy');
      if (summary && summary.overview) {
        renderSummary(body, summary);
        setStatus('');
        setButton('Regenerate');
        return;
      }
      body.replaceChildren();
      if (status === 'skipped') {
        setStatus('Not summarised: a party to this call opted out of AI processing.');
        setButton('');
      } else if (status === 'failed') {
        setStatus('The AI summary could not be written for this call.');
        setButton('Try again');
      } else {
        setStatus(NOT_SUMMARISED);
        setButton('Generate summary');
      }
    }

    async function generate() {
      if (!settings.recordingId) {
        return;
      }
      section.classList.add('call-summary--busy');
      if (button) {
        button.disabled = true;
      }
      setStatus('Writing the AI summary…');
      try {
        const response = await fetch(`/api/call-recordings/${encodeURIComponent(settings.recordingId)}/summarize`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': readCsrfToken(),
          },
          body: JSON.stringify({ force: true }),
        });
        const payload = await response.json().catch(() => ({}));
        if (section._callSummaryToken !== token) {
          return;
        }
        if (!response.ok) {
          show(null, 'failed');
          setStatus(typeof payload.detail === 'string' ? payload.detail : 'The AI summary could not be written for this call.');
          return;
        }
        show(payload.ai_summary, payload.ai_summary_status);
        if (typeof settings.onUpdate === 'function') {
          settings.onUpdate(payload);
        }
      } catch (error) {
        if (section._callSummaryToken !== token) {
          return;
        }
        console.error('Unable to write the call summary:', error);
        show(null, 'failed');
      }
    }

    if (button) {
      button.onclick = (event) => {
        event.preventDefault();
        generate();
      };
    }

    if (!settings.hasTranscription) {
      section.hidden = true;
      return;
    }

    show(settings.summary, settings.status);
    if (!(settings.summary && settings.summary.overview) && !settings.status && settings.canGenerate) {
      generate();
    }
  }

  window.MyPortalCallSummary = { mount, renderSummary };
})();
