/*
 * Redact part of a call transcription line, and optionally teach MyPortal to
 * redact similar information in future.
 *
 * Usage, after rendering one element per transcript line into `container`:
 *
 *   window.MyPortalTranscriptRedaction.attach(container, {
 *     recordingId, transcription, onUpdate(recording) { ... re-render ... },
 *   });
 *
 * The modal markup lives in templates/partials/transcript_redaction_modal.html.
 */
(function () {
  'use strict';

  const MARKER_RE = /\[REDACTED [A-Z][A-Z ]*\]/;
  const TOKEN_RE = /\[REDACTED [A-Z][A-Z ]*\]|\S+/g;
  const PREFIX_RE = /^\s*(?:\[\d[\d:.]*\]\s*)?(?:\*\*(?:Caller|Callee):\*\*\s*)?/i;
  const SPEAKER_RE = /\*\*(Caller|Callee):\*\*/i;
  const TIME_RE = /^\s*\[(\d[\d:.]*)\]/;
  const EDGE_PUNCTUATION = '"\'`.,;:!?()[]{}<>';
  const STOP_WORDS = new Set([
    'a', 'an', 'and', 'are', 'be', 'is', 'it', "it's", 'its', 'my', 'of', 'our', 'that', "that's",
    'the', 'their', 'this', 'to', 'was', 'were', 'your', 'um', 'uh', 'so', 'yeah', 'ok', 'okay',
  ]);
  const MARKERS = {
    card: '[REDACTED CARD NUMBER]',
    bank: '[REDACTED BANK ACCOUNT NUMBER]',
    id: '[REDACTED ID NUMBER]',
    password: '[REDACTED PASSWORD]',
    personal: '[REDACTED PERSONAL DETAILS]',
    other: '[REDACTED INFORMATION]',
  };

  function readCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) {
      return meta.content;
    }
    const match = document.cookie.match(/(?:^|;\s*)myportal_session_csrf=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function toast(message, variant) {
    if (window.__portalToast && typeof window.__portalToast.show === 'function') {
      window.__portalToast.show(message, { variant });
    }
  }

  function isEdge(char) {
    return EDGE_PUNCTUATION.includes(char);
  }

  function trimEdges(word) {
    let start = 0;
    let end = word.length;
    while (start < end && isEdge(word[start])) start += 1;
    while (end > start && isEdge(word[end - 1])) end -= 1;
    return word.slice(start, end);
  }

  // Mirrors app.services.transcript_redaction.text_shape.
  function textShape(text) {
    const pieces = [];
    const separators = ' ./-';
    for (const char of text.trim()) {
      if (/\d/.test(char)) {
        pieces.push('9');
      } else if (/\p{L}/u.test(char)) {
        pieces.push('A');
      } else if (/\s/.test(char) || separators.includes(char)) {
        if (pieces.length && !separators.includes(pieces[pieces.length - 1])) {
          pieces.push(/\s/.test(char) ? ' ' : char);
        }
      } else {
        pieces.push(char);
      }
    }
    while (pieces.length && separators.includes(pieces[pieces.length - 1])) {
      pieces.pop();
    }
    return pieces.join('');
  }

  function shapeIsDistinctive(shape) {
    const digits = (shape.match(/9/g) || []).length;
    const total = (shape.match(/[9A]/g) || []).length;
    return digits >= 4 && total >= 8;
  }

  function markerFor(category, label) {
    if (category === 'other') {
      const cleaned = String(label || '')
        .replace(/[^A-Za-z ]+/g, ' ')
        .split(/\s+/)
        .filter(Boolean)
        .join(' ')
        .toUpperCase()
        .slice(0, 40)
        .trim();
      if (cleaned) {
        return `[REDACTED ${cleaned}]`;
      }
    }
    return MARKERS[category] || MARKERS.other;
  }

  function tokenise(line) {
    const prefix = (line.match(PREFIX_RE) || [''])[0];
    const tokens = [];
    TOKEN_RE.lastIndex = 0;
    let match;
    const content = line.slice(prefix.length);
    while ((match = TOKEN_RE.exec(content)) !== null) {
      tokens.push({
        text: match[0],
        start: prefix.length + match.index,
        end: prefix.length + match.index + match[0].length,
        isMarker: MARKER_RE.test(match[0]) && match[0].startsWith('[REDACTED'),
      });
    }
    return { prefix, tokens };
  }

  function suggestKeyword(tokens, fromIndex) {
    const words = [];
    for (let i = fromIndex - 1; i >= 0 && words.length < 4; i -= 1) {
      if (tokens[i].isMarker) break;
      const word = trimEdges(tokens[i].text).toLowerCase();
      if (word) words.unshift(word);
    }
    while (words.length && STOP_WORDS.has(words[words.length - 1])) words.pop();
    while (words.length && STOP_WORDS.has(words[0])) words.shift();
    return words.slice(-3).join(' ');
  }

  function init() {
    const modal = document.querySelector('[data-trx-modal]');
    if (!modal) {
      return null;
    }
    const form = modal.querySelector('[data-trx-form]');
    const subtitle = modal.querySelector('[data-trx-subtitle]');
    const wordsBox = modal.querySelector('[data-trx-words]');
    const labelField = modal.querySelector('[data-trx-label-field]');
    const labelInput = modal.querySelector('#trx-label');
    const labelPreview = modal.querySelector('[data-trx-label-preview]');
    const keywordField = modal.querySelector('[data-trx-keyword-field]');
    const keywordInput = modal.querySelector('#trx-keyword');
    const shapeCode = modal.querySelector('[data-trx-shape]');
    const shapeChoice = modal.querySelector('[data-trx-shape-choice]');
    const shapeInput = shapeChoice ? shapeChoice.querySelector('input') : null;
    const shapeHelp = modal.querySelector('[data-trx-shape-help]');
    const preview = modal.querySelector('[data-trx-preview]');
    const summary = modal.querySelector('[data-trx-summary]');
    const submit = modal.querySelector('[data-trx-submit]');
    const errors = {};
    modal.querySelectorAll('[data-trx-error]').forEach((el) => {
      errors[el.dataset.trxError] = el;
    });
    const shapeHelpDefault = shapeHelp ? shapeHelp.textContent : '';

    let state = null;

    function setError(name, message) {
      const el = errors[name];
      if (!el) return;
      el.textContent = message || '';
      el.hidden = !message;
    }

    function clearErrors() {
      Object.keys(errors).forEach((name) => setError(name, ''));
    }

    function selected() {
      if (!state || state.from === null) return null;
      const first = state.tokens[state.from];
      const last = state.tokens[state.to];
      let start = first.start;
      let end = last.end;
      while (start < end && isEdge(state.line[start])) start += 1;
      while (end > start && isEdge(state.line[end - 1])) end -= 1;
      if (start >= end) return null;
      const includesMarker = state.tokens.slice(state.from, state.to + 1).some((token) => token.isMarker);
      return { start, end, text: state.line.slice(start, end), includesMarker };
    }

    function choice(name) {
      const input = form.querySelector(`input[name="${name}"]:checked`);
      return input ? input.value : '';
    }

    function syncChoiceCards() {
      form.querySelectorAll('.trx-choice').forEach((card) => {
        const input = card.querySelector('input');
        card.classList.toggle('is-selected', Boolean(input && input.checked));
        card.classList.toggle('is-disabled', Boolean(input && input.disabled));
      });
    }

    function render() {
      if (!state) return;
      const selection = selected();
      const category = choice('category');
      const marker = markerFor(category, labelInput.value);
      const shape = selection ? textShape(selection.text) : '';
      const distinctive = shape && shapeIsDistinctive(shape);

      labelField.hidden = category !== 'other';
      labelPreview.textContent = marker.slice(10, -1);

      if (shapeInput) {
        shapeInput.disabled = Boolean(selection) && !distinctive;
        if (shapeInput.disabled && shapeInput.checked) {
          form.querySelector('input[name="learn"][value="context"]').checked = true;
        }
        if (shapeHelp) {
          shapeHelp.textContent = selection && !distinctive
            ? 'Too common to hide everywhere: needs at least 4 digits and 8 letters or digits'
            : shapeHelpDefault;
        }
      }
      const learn = choice('learn');
      keywordField.hidden = learn !== 'context';
      shapeCode.textContent = shape || '—';

      wordsBox.querySelectorAll('[data-trx-token]').forEach((button) => {
        const index = Number(button.dataset.trxToken);
        const on = state.from !== null && index >= state.from && index <= state.to;
        button.classList.toggle('is-selected', on);
        button.setAttribute('aria-pressed', on ? 'true' : 'false');
      });

      preview.replaceChildren();
      const content = state.line.slice(state.prefix.length);
      if (selection) {
        const offset = state.prefix.length;
        preview.append(document.createTextNode(content.slice(0, selection.start - offset)));
        const mark = document.createElement('mark');
        mark.className = 'trx-preview__marker';
        mark.textContent = marker;
        preview.append(mark);
        preview.append(document.createTextNode(content.slice(selection.end - offset)));
      } else {
        preview.textContent = content;
      }

      let message = 'Select the words to hide.';
      if (selection && selection.includesMarker) {
        message = 'The selection includes text that is already redacted. Choose other words.';
      } else if (selection) {
        const shapeText = `${shape} (A is a letter, 9 a digit)`;
        const keyword = keywordInput.value.trim();
        if (learn === 'once') {
          message = `Only this call changes: the words become ${marker}. MyPortal won't look for them elsewhere.`;
        } else if (learn === 'phrase') {
          message = `This exact text becomes ${marker} in this call, in stored transcripts and in every future call.`;
        } else if (learn === 'context') {
          message = keyword
            ? `In every transcript, text shaped like ${shapeText} said soon after “${keyword}” becomes ${marker}.`
            : 'Enter the words that come just before this information.';
        } else if (learn === 'shape') {
          message = `In every transcript, anything shaped like ${shapeText} becomes ${marker}.`;
        }
      }
      summary.textContent = message;
      submit.disabled = !selection || selection.includesMarker || state.busy;
      syncChoiceCards();
    }

    function renderWords() {
      wordsBox.replaceChildren();
      state.tokens.forEach((token, index) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = token.isMarker ? 'trx-word trx-word--redacted' : 'trx-word';
        button.textContent = token.text;
        button.dataset.trxToken = String(index);
        button.setAttribute('aria-pressed', 'false');
        if (token.isMarker) {
          button.disabled = true;
          button.title = 'Already redacted';
        }
        wordsBox.append(button);
      });
      if (!state.tokens.length) {
        const empty = document.createElement('p');
        empty.className = 'text-muted';
        empty.textContent = 'This line has no words to redact.';
        wordsBox.append(empty);
      }
    }

    function pick(index) {
      if (state.from === null || state.from !== state.to) {
        state.from = index;
        state.to = index;
      } else if (index === state.from) {
        state.from = null;
        state.to = null;
      } else {
        state.to = Math.max(state.from, index);
        state.from = Math.min(state.from, index);
      }
      if (state.from !== null && !state.keywordEdited) {
        keywordInput.value = suggestKeyword(state.tokens, state.from);
      }
      setError('selection', '');
      render();
    }

    function open(options) {
      const line = options.line || '';
      const { prefix, tokens } = tokenise(line);
      state = {
        recordingId: options.recordingId,
        lineIndex: options.lineIndex,
        line,
        prefix,
        tokens,
        from: null,
        to: null,
        keywordEdited: false,
        busy: false,
        trigger: options.trigger || null,
        onUpdate: options.onUpdate,
      };
      form.reset();
      clearErrors();
      keywordInput.value = '';
      const speaker = line.match(SPEAKER_RE);
      const time = line.match(TIME_RE);
      subtitle.textContent = [
        `Line ${options.lineIndex + 1}`,
        speaker ? speaker[1] : '',
        time ? time[1] : '',
      ].filter(Boolean).join(' · ');
      renderWords();

      // Start from text the technician had already highlighted in this line.
      const highlighted = options.highlighted ? options.highlighted.trim() : '';
      if (highlighted) {
        const at = line.indexOf(highlighted, prefix.length);
        if (at >= 0) {
          const end = at + highlighted.length;
          const first = tokens.findIndex((token) => token.end > at);
          let last = -1;
          tokens.forEach((token, index) => {
            if (token.start < end) last = index;
          });
          if (first >= 0 && last >= first) {
            state.from = first;
            state.to = last;
            keywordInput.value = suggestKeyword(tokens, first);
          }
        }
      }

      render();
      modal.hidden = false;
      modal.classList.add('is-visible');
      const focusTarget = wordsBox.querySelector('.trx-word:not([disabled])') || submit;
      focusTarget.focus();
    }

    function close({ force = false } = {}) {
      if (!state) {
        modal.hidden = true;
        return;
      }
      if (!force && state.from !== null && !state.busy) {
        // eslint-disable-next-line no-alert
        if (!window.confirm('Discard this redaction? Nothing has been hidden yet.')) {
          return;
        }
      }
      const trigger = state.trigger;
      state = null;
      modal.hidden = true;
      modal.classList.remove('is-visible');
      if (trigger && typeof trigger.focus === 'function' && document.contains(trigger)) {
        trigger.focus();
      }
    }

    wordsBox.addEventListener('click', (event) => {
      const button = event.target.closest('[data-trx-token]');
      if (button && !button.disabled && state) {
        pick(Number(button.dataset.trxToken));
      }
    });

    form.addEventListener('change', () => render());
    labelInput.addEventListener('input', () => render());
    keywordInput.addEventListener('input', () => {
      if (state) state.keywordEdited = true;
      setError('learn', '');
      render();
    });

    modal.querySelectorAll('[data-trx-close]').forEach((button) => {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        close();
      });
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!state || state.busy) return;
      clearErrors();
      const selection = selected();
      if (!selection) {
        setError('selection', 'Select the words to hide.');
        return;
      }
      const learn = choice('learn');
      const keyword = keywordInput.value.trim();
      if (learn === 'context' && !keyword) {
        setError('learn', 'Enter the words that come just before this information.');
        keywordInput.focus();
        return;
      }
      const category = choice('category');
      const payload = {
        lineIndex: state.lineIndex,
        start: selection.start,
        end: selection.end,
        text: selection.text,
        category,
        label: category === 'other' ? labelInput.value.trim() : null,
        learn,
        keyword: learn === 'context' ? keyword : null,
      };
      const current = state;
      current.busy = true;
      submit.setAttribute('aria-busy', 'true');
      render();
      try {
        const response = await fetch(`/api/call-recordings/${encodeURIComponent(current.recordingId)}/redactions`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-CSRF-Token': readCsrfToken(),
          },
          body: JSON.stringify(payload),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) {
          const detail = typeof body.detail === 'string' ? body.detail : 'Unable to redact this text. Try again.';
          throw new Error(detail);
        }
        close({ force: true });
        toast(
          body.learned
            ? 'Redacted. MyPortal will hide similar information in other calls too.'
            : 'Redacted in this call.',
          'success',
        );
        if (typeof current.onUpdate === 'function') {
          current.onUpdate(body.recording);
        }
      } catch (error) {
        setError('form', error.message || 'Unable to redact this text. Try again.');
      } finally {
        current.busy = false;
        submit.removeAttribute('aria-busy');
        if (state === current) render();
      }
    });

    return { open };
  }

  let controller;

  function getController() {
    if (controller === undefined) {
      controller = init();
    }
    return controller;
  }

  function highlightedIn(element) {
    const selection = window.getSelection ? window.getSelection() : null;
    if (!selection || selection.isCollapsed || !selection.rangeCount) return '';
    const range = selection.getRangeAt(0);
    return element.contains(range.commonAncestorContainer) ? selection.toString() : '';
  }

  /**
   * Add a "Redact" button to each line element in `container`. Children must
   * be one element per line of `transcription`, in order.
   */
  function attach(container, options) {
    if (!container || !options || !options.recordingId || !getController()) return;
    const lines = String(options.transcription || '').split('\n');
    Array.from(container.children).forEach((row, index) => {
      const line = lines[index];
      if (line === undefined || !tokenise(line).tokens.some((token) => !token.isMarker)) return;
      row.classList.add('trx-line');
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'button button--ghost button--small trx-line__redact';
      button.setAttribute('aria-haspopup', 'dialog');
      button.setAttribute('aria-controls', 'transcript-redact-modal');
      button.innerHTML = 'Redact<span class="visually-hidden"></span>';
      button.querySelector('.visually-hidden').textContent = ` line ${index + 1}`;
      // Keep any text the technician highlighted in this line.
      button.addEventListener('mousedown', (event) => event.preventDefault());
      button.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        getController().open({
          recordingId: options.recordingId,
          lineIndex: index,
          line,
          highlighted: highlightedIn(row),
          trigger: button,
          onUpdate: options.onUpdate,
        });
      });
      row.append(button);
    });
  }

  window.MyPortalTranscriptRedaction = {
    attach,
    _internal: { textShape, shapeIsDistinctive, markerFor, tokenise, suggestKeyword },
  };
})();
