/* Call recordings page: the list, its filters, and the ticket and transcript modals. */
(function () {
    'use strict';

    function showGlobalToast(message, variant = 'info', options = {}) {
      if (window.__portalToast && typeof window.__portalToast.show === 'function') {
        window.__portalToast.show(message, { variant, ...options });
        return;
      }
    }

    // State
    let currentPage = 1;
    const pageSize = 50;
    let currentRecordingId = null;
    let currentSearch = '';
    let currentStatusFilter = '';
    let currentLinkedFilter = '';
    let statusSummaryRequestId = 0;

    // "needs_ticket" lists unlinked calls the AI says should have become a
    // ticket; the status summary counts all unlinked calls for it.
    function appendLinkedFilter(params, { summary = false } = {}) {
      if (currentLinkedFilter === 'needs_ticket') {
        if (summary) {
          params.append('linkedTicketId', '0');
        } else {
          params.append('shouldCreateTicket', 'true');
        }
      } else if (currentLinkedFilter) {
        params.append('linkedTicketId', currentLinkedFilter);
      }
    }

    const STATUS_SUMMARY_KEYS = ['total', 'completed', 'pending', 'processing', 'failed', 'unknown'];

    function renderStatusSummary(summary, { loading = false } = {}) {
      const container = document.getElementById('status-summary');
      if (!container) return;

      STATUS_SUMMARY_KEYS.forEach((key) => {
        const el = container.querySelector(`[data-status="${key}"]`);
        if (!el) return;

        if (loading) {
          el.textContent = '—';
          el.setAttribute('aria-busy', 'true');
          return;
        }

        const value = summary && typeof summary[key] === 'number' ? summary[key] : null;
        if (value === null) {
          el.textContent = '—';
          el.removeAttribute('aria-busy');
        } else {
          el.textContent = value.toLocaleString();
          el.removeAttribute('aria-busy');
        }
      });
    }

    async function loadStatusSummary() {
      const container = document.getElementById('status-summary');
      if (!container) return;

      const requestId = ++statusSummaryRequestId;
      renderStatusSummary(null, { loading: true });

      try {
        const params = new URLSearchParams();
        if (currentSearch) params.append('search', currentSearch);
        appendLinkedFilter(params, { summary: true });

        const queryString = params.toString();
        const response = await fetch(queryString ? `/api/call-recordings/status-summary?${queryString}` : '/api/call-recordings/status-summary');
        if (!response.ok) {
          throw new Error(`Failed to load status summary: ${response.status}`);
        }

        const summary = await response.json();
        if (requestId === statusSummaryRequestId) {
          renderStatusSummary(summary);
        }
      } catch (error) {
        console.error('Error loading status summary:', error);
        if (requestId === statusSummaryRequestId) {
          renderStatusSummary(null);
        }
      }
    }

    // Extract the last [MM:SS] timestamp from a transcription and return
    // {display: "MM:SS", seconds: N}, or null if none found.
    function getTranscriptionDuration(transcription) {
      if (!transcription) return null;
      const re = /\[(\d{2,}:\d{2})\]/g;
      let last = null;
      let m;
      while ((m = re.exec(transcription)) !== null) {
        last = m[1];
      }
      if (!last) return null;
      const parts = last.split(':');
      const seconds = parseInt(parts[0], 10) * 60 + parseInt(parts[1], 10);
      return { display: last, seconds };
    }

    // Format date as yyyy-mm-dd hh:MM (in local timezone)
    function formatDateTime(dateString) {
      if (!dateString) return 'N/A';
      // Append 'Z' if the string has no timezone info so JS treats it as UTC
      const normalized = /Z|[+-]\d{2}:\d{2}$/.test(dateString) ? dateString : dateString + 'Z';
      const date = new Date(normalized);
      if (isNaN(date.getTime())) return 'N/A';
      
      const year = date.getFullYear();
      const month = String(date.getMonth() + 1).padStart(2, '0');
      const day = String(date.getDate()).padStart(2, '0');
      const hours = String(date.getHours()).padStart(2, '0');
      const minutes = String(date.getMinutes()).padStart(2, '0');
      
      return `${year}-${month}-${day} ${hours}:${minutes}`;
    }

    // Load recordings
    async function loadRecordings() {
      const tbody = document.getElementById('recordings-tbody');
      tbody.innerHTML = '<tr><td colspan="10" class="table__empty">Loading...</td></tr>';

      loadStatusSummary();

      try {
        const params = new URLSearchParams({
          limit: pageSize,
          offset: (currentPage - 1) * pageSize,
        });
        
        if (currentSearch) params.append('search', currentSearch);
        if (currentStatusFilter) params.append('transcriptionStatus', currentStatusFilter);
        appendLinkedFilter(params);

        const response = await fetch(`/api/call-recordings?${params}`);
        if (!response.ok) {
          console.error('API error:', response.status, response.statusText);
          throw new Error(`Failed to load recordings: ${response.status} ${response.statusText}`);
        }
        
        const recordings = await response.json();
        console.log('Loaded recordings:', recordings.length);
        
        if (recordings.length === 0) {
          tbody.innerHTML = '<tr><td colspan="10" class="table__empty">No recordings found</td></tr>';
          return;
        }

        tbody.innerHTML = recordings.map(rec => {
          try {
            // Display staff name if available, otherwise show phone number
            let displayName = rec.phone_number_e164 || rec.phone_number || 'Unknown';
            if (rec.caller_first_name && rec.caller_last_name) {
              displayName = `${rec.caller_first_name} ${rec.caller_last_name}`;
              if (rec.phone_number_e164 || rec.phone_number) {
                displayName += ` (${rec.phone_number_e164 || rec.phone_number})`;
              }
            } else if (rec.callee_first_name && rec.callee_last_name) {
              displayName = `${rec.callee_first_name} ${rec.callee_last_name}`;
              if (rec.phone_number_e164 || rec.phone_number) {
                displayName += ` (${rec.phone_number_e164 || rec.phone_number})`;
              }
            }
            
            const date = formatDateTime(rec.call_date);
            const dateValue = rec.call_date || '';
            const transcriptDur = getTranscriptionDuration(rec.transcription);
            const duration = transcriptDur
              ? transcriptDur.display
              : (rec.duration_seconds ? `${Math.floor(rec.duration_seconds / 60)}:${String(rec.duration_seconds % 60).padStart(2, '0')}` : 'N/A');
            const durationValue = transcriptDur ? transcriptDur.seconds : (rec.duration_seconds || 0);
            const statusBadge = getStatusBadge(rec.transcription_status);
            const redacted = getRedactedCell(rec);
            const linkedTicket = getLinkedTicketCell(rec);
            const shouldCreate = getShouldCreateTicketCell(rec);
            const participants = getParticipantsCell(rec);
            const aiMatch = getAiMatchCell(rec);

            return `
              <tr>
                <td data-column-key="datetime" data-label="Date/Time" data-value="${escapeHtml(dateValue)}">${date}</td>
                <td data-column-key="phone_number" data-label="Phone Number" data-mobile-title data-value="${escapeHtml(displayName)}">${escapeHtml(displayName)}</td>
                <td data-column-key="participants" data-label="People on Call" data-value="${escapeHtml(participants.value)}">${participants.html}</td>
                <td data-column-key="duration" data-label="Duration" data-value="${durationValue}">${duration}</td>
                <td data-column-key="transcription_status" data-label="Transcription Status" data-value="${escapeHtml(rec.transcription_status || '')}">${statusBadge}</td>
                <td data-column-key="transcription_redacted" data-label="Redacted" data-value="${redacted.value}">${redacted.html}</td>
                <td data-column-key="linked_ticket" data-label="Linked Ticket" data-value="${escapeHtml(linkedTicket.value)}">${linkedTicket.html}</td>
                <td data-column-key="should_create_ticket" data-label="Should Create Ticket" data-value="${escapeHtml(shouldCreate.value)}">${shouldCreate.html}</td>
                <td data-column-key="ai_ticket_match" data-label="AI Ticket Match" data-value="${escapeHtml(aiMatch.value)}">${aiMatch.html}</td>
                <td data-column-key="actions" class="table__actions">
                  <div class="header-menu" data-header-menu>
                    <button type="button"
                            class="button button--ghost button--small header-menu__button"
                            data-header-menu-toggle
                            aria-haspopup="menu"
                            aria-expanded="false"
                            aria-controls="rec-menu-${rec.id}">
                      <span>Actions</span>
                      <svg class="header-menu__chevron" aria-hidden="true" viewBox="0 0 20 20" width="14" height="14">
                        <path fill="currentColor" d="M5.5 7.5 10 12l4.5-4.5z" />
                      </svg>
                    </button>
                    <div id="rec-menu-${rec.id}"
                         class="header-menu__panel"
                         role="menu"
                         data-header-menu-panel
                         hidden>
                      ${rec.transcription ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="viewTranscript" data-rec-id="${rec.id}">View Transcript</button>` : ''}
                      ${rec.transcription && !rec.linked_ticket_id ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="createTicket" data-rec-id="${rec.id}">Create Ticket</button>` : ''}
                      ${!rec.linked_ticket_id ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="linkToTicket" data-rec-id="${rec.id}">Link to Ticket</button>` : ''}
                      ${rec.transcription && !rec.linked_ticket_id ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="assessTicketNeed" data-rec-id="${rec.id}">Check if ticket needed</button>` : ''}
                      ${rec.transcription ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="identifyParticipants" data-rec-id="${rec.id}">Find names in call</button>` : ''}
                      ${rec.transcription ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="draftArticle" data-rec-id="${rec.id}">Draft knowledge base article</button>` : ''}
                      ${rec.transcription_status !== 'completed' ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="transcribe" data-rec-id="${rec.id}" data-rec-force="false">Transcribe</button>` : ''}
                      ${rec.transcription ? `<button type="button" class="header-menu__item" role="menuitem" data-rec-action="transcribe" data-rec-id="${rec.id}" data-rec-force="true">Re-transcribe</button>` : ''}
                    </div>
                  </div>
                </td>
              </tr>
            `;
          } catch (err) {
            console.error('Error rendering recording row:', rec, err);
            return `<tr><td colspan="10" class="text-center text-danger">Error rendering recording ID ${rec.id || 'unknown'}</td></tr>`;
          }
        }).join('');
        
        // Update pagination info
        document.getElementById('page-info').textContent = `Page ${currentPage}`;
        document.getElementById('prev-page').disabled = currentPage <= 1;
        document.getElementById('next-page').disabled = recordings.length < pageSize;
        
        // Trigger table update event for sorting/filtering to re-attach
        const table = document.getElementById('recordings-table');
        if (table) {
          table.dispatchEvent(new CustomEvent('table:rows-updated'));
        }

        // Re-initialise row-level header menus injected by the template above.
        if (window.MyPortalHeaderMenu) {
          window.MyPortalHeaderMenu.init();
        }
      } catch (error) {
        console.error('Error loading recordings:', error);
        tbody.innerHTML = '<tr><td colspan="10" class="text-center text-danger">Error loading recordings</td></tr>';
      }
    }

    function draftArticle(recordingId) {
      const form = document.getElementById('call-kb-draft-form');
      form.action = `/admin/call-recordings/${encodeURIComponent(recordingId)}/kb-draft`;
      form.submit();
    }

    function escapeHtml(value) {
      return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
      }[ch]));
    }

    // Tickets raised in MyPortal have no separate number, so fall back to the id.
    function getLinkedTicketCell(rec) {
      if (!rec.linked_ticket_id) {
        return { value: '', html: '<span class="text-muted">—</span>' };
      }
      const number = rec.linked_ticket_number || rec.linked_ticket_id;
      return {
        value: String(number),
        html: `<a href="/admin/tickets/${encodeURIComponent(rec.linked_ticket_id)}" class="cr-ticket-link">#${escapeHtml(number)}</a>`,
      };
    }

    // Names people gave at the start of the call (CALL_NAME_DETECTION_SECONDS).
    const NAME_DETECTION_SECONDS = Number(globalThis.document?.querySelector('[data-name-detection-seconds]')?.dataset.nameDetectionSeconds) || 60;
    const NAME_DETECTION_WINDOW = NAME_DETECTION_SECONDS % 60 === 0
      ? (NAME_DETECTION_SECONDS === 60 ? 'first minute' : `first ${NAME_DETECTION_SECONDS / 60} minutes`)
      : `first ${NAME_DETECTION_SECONDS} seconds`;
    const PARTICIPANT_ROLES = { caller: 'caller', callee: 'answered' };

    function getParticipantsCell(rec) {
      const people = Array.isArray(rec.ai_participant_names) ? rec.ai_participant_names : null;
      if (rec.ai_participant_names_status === 'skipped') {
        return { value: '', html: '<span class="text-muted" title="A party to the call opted out of AI processing">AI opted out</span>' };
      }
      if (!people) {
        return { value: '', html: '<span class="text-muted">—</span>' };
      }
      if (people.length === 0) {
        return { value: '', html: `<span class="text-muted" title="Nobody gave a name in the ${NAME_DETECTION_WINDOW}">No names given</span>` };
      }
      const items = people.map((person) => {
        const details = [PARTICIPANT_ROLES[person.role], person.organisation].filter(Boolean);
        const detailText = details.length ? ` (${details.join(', ')})` : '';
        return `<li class="cr-participants__item" title="${escapeHtml(person.name + detailText)}">${escapeHtml(person.name)}${person.organisation ? ` <span class="text-muted">${escapeHtml(person.organisation)}</span>` : ''}</li>`;
      });
      return {
        value: people.map((person) => person.name).join(', '),
        html: `<ul class="cr-participants">${items.join('')}</ul>`,
      };
    }

    // AI view of whether a call no ticket covers should have become one.
    function getShouldCreateTicketCell(rec) {
      const reason = rec.ai_should_create_ticket_reason
        ? ` title="${escapeHtml(rec.ai_should_create_ticket_reason)}"`
        : '';
      if (rec.linked_ticket_id) {
        return { value: 'linked', html: '<span class="text-muted" title="Already linked to a ticket">Has ticket</span>' };
      }
      if (rec.ai_should_create_ticket === true) {
        return {
          value: 'yes',
          html: `<span class="status status--warning"${reason}>Yes<span class="visually-hidden">, create a ticket${rec.ai_should_create_ticket_reason ? `: ${escapeHtml(rec.ai_should_create_ticket_reason)}` : ''}</span></span>`,
        };
      }
      if (rec.ai_should_create_ticket === false) {
        return { value: 'no', html: `<span class="status status--neutral"${reason}>No</span>` };
      }
      if (rec.ai_should_create_ticket_at) {
        return { value: 'unknown', html: `<span class="text-muted"${reason}>Not assessed</span>` };
      }
      return { value: '', html: '<span class="text-muted">—</span>' };
    }

    // Outcome of the automatic "file this call into a related open ticket" step.
    function getAiMatchCell(rec) {
      const status = rec.ai_match_status || '';
      const reason = rec.ai_match_reason ? ` title="${escapeHtml(rec.ai_match_reason)}"` : '';
      if (status === 'matched' || status === 'ticket_created') {
        // Prefer the ticket the AI filed into; it survives the link being cleared.
        const label = status === 'matched' ? 'Filed' : 'New ticket';
        const ticketId = rec.ai_matched_ticket_id || rec.linked_ticket_id;
        const ticketNumber = (rec.ai_matched_ticket_id ? rec.ai_matched_ticket_number : rec.linked_ticket_number) || ticketId;
        if (ticketId) {
          return {
            value: `${status} ${ticketNumber}`,
            html: `<a href="/admin/tickets/${encodeURIComponent(ticketId)}" class="badge badge--success cr-ticket-badge"${reason} aria-label="${escapeHtml(label)}: ticket #${escapeHtml(ticketNumber)}">#${escapeHtml(ticketNumber)}</a>`,
          };
        }
        return { value: status, html: `<span class="badge badge--success"${reason}>${label}</span>` };
      }
      const labels = {
        no_match: ['No matching ticket', ''],
        no_candidates: ['No open tickets', ''],
        already_linked: ['Already linked', ''],
        opted_out: ['AI opted out', ''],
        disabled: ['Off', ''],
        failed: ['Failed', ' badge--danger'],
      };
      if (labels[status]) {
        const [label, variant] = labels[status];
        return { value: status, html: `<span class="badge${variant}"${reason}>${label}</span>` };
      }
      return { value: '', html: '<span class="text-muted">—</span>' };
    }

    function getRedactedCell(rec) {
      if (rec.transcription_redacted) {
        return {
          value: 'yes',
          html: '<span class="status status--info" title="Card, passport, licence or similar numbers were removed from this transcription">Redacted</span>',
        };
      }
      return { value: 'no', html: '<span class="text-muted">No</span>' };
    }

    function getStatusBadge(status) {
      const badges = {
        pending: '<span class="status status--warning">Pending</span>',
        processing: '<span class="status status--info">Processing</span>',
        completed: '<span class="status status--success">Completed</span>',
        failed: '<span class="status status--danger">Failed</span>',
      };
      return badges[status] || '<span class="status status--neutral">Unknown</span>';
    }

    function renderTranscriptLines(content, recordingId, rawTranscript) {
      if (!rawTranscript) {
        content.innerHTML = '<p class="text-muted">No transcription available</p>';
        return;
      }
      const lines = rawTranscript.split('\n');
      content.innerHTML = lines.map(line => {
        const isCaller = /\*\*Caller:\*\*/i.test(line);
        const isCallee = /\*\*Callee:\*\*/i.test(line);
        const cls = isCaller ? 'transcript-line transcript-line--caller'
                  : isCallee ? 'transcript-line transcript-line--callee'
                  : 'transcript-line';
        // Use placeholder to safely inject <strong> tags after HTML escaping
        const marked = line.replace(/\*\*(Caller|Callee):\*\*/gi, '\x00BOLD_$1\x00');
        const escaped = marked
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;');
        const formatted = escaped.replace(/\x00BOLD_(Caller|Callee)\x00/gi, '<strong>$1:</strong>');
        return `<div class="${cls}">${formatted}</div>`;
      }).join('');
      if (window.MyPortalTranscriptRedaction) {
        window.MyPortalTranscriptRedaction.attach(content, {
          recordingId,
          transcription: rawTranscript,
          onUpdate: (updated) => {
            renderTranscriptLines(content, updated.id, updated.transcription || '');
            loadRecordings();
            if (window.MyPortalRedactionRules) window.MyPortalRedactionRules.reload();
          },
        });
      }
    }

    async function viewTranscript(recordingId) {
      try {
        const response = await fetch(`/api/call-recordings/${recordingId}`);
        if (!response.ok) throw new Error('Failed to load recording');
        
        const recording = await response.json();
        
        const modal = document.getElementById('transcript-modal');
        const info = document.getElementById('transcript-info');
        const content = document.getElementById('transcript-content');
        
        // Display staff name if available
        let staffName = 'Unknown';
        if (recording.caller_first_name && recording.caller_last_name) {
          staffName = `${recording.caller_first_name} ${recording.caller_last_name}`;
        } else if (recording.callee_first_name && recording.callee_last_name) {
          staffName = `${recording.callee_first_name} ${recording.callee_last_name}`;
        }
        
        const date = formatDateTime(recording.call_date);
        const phoneNumber = recording.phone_number_e164 || recording.phone_number || 'Unknown';
        const modalTranscriptDur = getTranscriptionDuration(recording.transcription);
        const modalDuration = modalTranscriptDur
          ? modalTranscriptDur.display
          : (recording.duration_seconds ? Math.floor(recording.duration_seconds / 60) + ':' + String(recording.duration_seconds % 60).padStart(2, '0') : 'N/A');
        
        info.innerHTML = `
          <p><strong>Date:</strong> ${date}</p>
          <p><strong>Phone Number:</strong> ${escapeHtml(phoneNumber)}</p>
          <p><strong>Staff:</strong> ${escapeHtml(staffName)}</p>
          <p><strong>Duration:</strong> ${modalDuration}</p>
        `;
        
        const rawTranscript = recording.transcription || '';
        renderTranscriptLines(content, recording.id, rawTranscript);
        
        window.MyPortalCallSummary.mount(modal.querySelector('[data-call-summary]'), {
          recordingId: recording.id,
          hasTranscription: Boolean(rawTranscript),
          summary: recording.ai_summary,
          status: recording.ai_summary_status,
          canGenerate: true,
        });

        modal.hidden = false;
      } catch (error) {
        console.error('Error viewing transcript:', error);
        showGlobalToast('Failed to load transcript', 'error');
      }
    }

    async function createTicket(recordingId) {
      currentRecordingId = recordingId;
      
      // Load active companies for the dropdown
      try {
        const response = await fetch('/api/companies?include_archived=false');
        if (!response.ok) {
          throw new Error('Failed to load companies');
        }
        
        const companies = await response.json();
        const companySelect = document.getElementById('company-select');
        
        if (companies.length === 0) {
          companySelect.innerHTML = '<option value="">No companies available</option>';
        } else {
          companySelect.replaceChildren(
            new Option('Select a company...', ''),
            ...companies.map(company => new Option(company.name, company.id)),
          );
        }
        
        // Show the modal
        const modal = document.getElementById('create-ticket-modal');
        modal.hidden = false;
      } catch (error) {
        console.error('Error loading companies:', error);
        showGlobalToast('Failed to load companies', 'error');
      }
    }

    async function linkToTicket(recordingId) {
      currentRecordingId = recordingId;
      
      // Verify the recording exists before showing the modal
      try {
        const response = await fetch(`/api/call-recordings/${recordingId}`);
        if (!response.ok) {
          showGlobalToast('Recording not found', 'error');
          return;
        }
        
        // Load open tickets for the staff member
        // For now, just show the manual entry option
        document.getElementById('open-tickets-list').innerHTML = '<p class="text-muted">Enter a ticket number above to link this recording.</p>';
        
        // Only show the modal after data is ready
        const modal = document.getElementById('link-ticket-modal');
        modal.hidden = false;
      } catch (error) {
        console.error('Error loading recording:', error);
        showGlobalToast('Failed to load recording details', 'error');
      }
    }

    async function identifyParticipants(recordingId) {
      showGlobalToast(`Looking for names in the ${NAME_DETECTION_WINDOW} of the call…`, 'info');
      try {
        const response = await fetch(`/api/call-recordings/${recordingId}/identify-participants`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
          },
          body: JSON.stringify({ force: true }),
        });
        if (!response.ok) {
          const error = await response.json().catch(() => ({}));
          throw new Error(error.detail || 'Names could not be read');
        }
        const recording = await response.json();
        const names = (recording.ai_participant_names || []).map((person) => person.name);
        let message = names.length ? `Names found: ${names.join(', ')}.` : `Nobody gave a name in the ${NAME_DETECTION_WINDOW}.`;
        if (recording.ai_participant_names_status === 'skipped') {
          message = 'A party to this call opted out of AI processing.';
        }
        showGlobalToast(message, 'success');
        loadRecordings();
      } catch (error) {
        console.error('Error finding names:', error);
        showGlobalToast(`Could not find names: ${error.message}`, 'error');
      }
    }

    async function assessTicketNeed(recordingId) {
      showGlobalToast('Checking whether this call needs a ticket…', 'info');
      try {
        const response = await fetch(`/api/call-recordings/${recordingId}/assess-ticket-need`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
          },
          body: JSON.stringify({ force: true }),
        });
        if (!response.ok) {
          const error = await response.json().catch(() => ({}));
          throw new Error(error.detail || 'The check could not be completed');
        }
        const recording = await response.json();
        let message = 'This call is already linked to a ticket.';
        if (!recording.linked_ticket_id) {
          if (recording.ai_should_create_ticket === true) {
            message = 'A ticket should be created for this call.';
          } else if (recording.ai_should_create_ticket === false) {
            message = 'This call does not need a ticket.';
          } else {
            message = 'This call could not be assessed.';
          }
          if (recording.ai_should_create_ticket_reason) {
            message += ` ${recording.ai_should_create_ticket_reason}`;
          }
        }
        showGlobalToast(message, recording.ai_should_create_ticket === true ? 'warning' : 'success');
        loadRecordings();
      } catch (error) {
        console.error('Error checking ticket need:', error);
        showGlobalToast(`Could not check this call: ${error.message}`, 'error');
      }
    }

    async function transcribe(recordingId, force = false) {
      const confirmMsg = force
        ? 'Re-transcribe this recording? Any existing transcription will be replaced.'
        : 'Start transcription for this recording?';
      if (!confirm(confirmMsg)) return;
      
      try {
        const response = await fetch(`/api/call-recordings/${recordingId}/transcribe`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
          },
          body: JSON.stringify({ recordingId, force }),
        });
        
        if (!response.ok) throw new Error('Failed to start transcription');
        
        showGlobalToast(force ? 'Re-transcription started.' : 'Transcription started.', 'success');
        loadRecordings();
      } catch (error) {
        console.error('Error starting transcription:', error);
        showGlobalToast('Failed to start transcription.', 'error');
      }
    }

    async function syncRecordings(force = false) {
      const actionText = force ? 'Force syncing' : 'Syncing';
      const endpoint = force ? '/api/call-recordings/force-sync' : '/api/call-recordings/sync';

      // Show a "started" notification immediately so the user knows the action was triggered
      showGlobalToast(`${actionText} recordings… this may take a moment.`, 'info', 8000);

      try {
        const response = await fetch(endpoint, {
          method: 'POST',
          headers: {
            'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
          },
        });
        
        if (!response.ok) {
          const error = await response.json();
          throw new Error(error.detail || `Failed to ${force ? 'force sync' : 'sync'} recordings`);
        }
        
        const result = await response.json();
        
        // Show results
        let message = `${force ? 'Force sync' : 'Sync'} completed!\n\n`;
        message += `Created: ${result.created || 0}\n`;
        message += `Updated: ${result.updated || 0}\n`;
        message += `Skipped: ${result.skipped || 0}\n`;
        
        if (result.errors && result.errors.length > 0) {
          message += `\nErrors (${result.errors.length}):\n`;
          message += result.errors.slice(0, 5).join('\n');
          if (result.errors.length > 5) {
            message += `\n... and ${result.errors.length - 5} more`;
          }
        }
        
        showGlobalToast(message, 'success');
        
        // Reload the recordings list
        loadRecordings();
      } catch (error) {
        console.error(`Error ${force ? 'force syncing' : 'syncing'} recordings:`, error);
        showGlobalToast(`Failed to ${force ? 'force sync' : 'sync'} recordings: ${error.message}`, 'error');
      }
    }

    // Event listeners
    document.getElementById('sync-recordings-menu-btn').addEventListener('click', () => syncRecordings(false));
    document.getElementById('force-sync-recordings-btn').addEventListener('click', () => {
      if (confirm('Force sync will reload all recording details from the filesystem while preserving ticket linkages and transcriptions. Continue?')) {
        syncRecordings(true);
      }
    });
    document.getElementById('recording-search').addEventListener('input', (e) => {
      currentSearch = e.target.value;
      currentPage = 1;
      loadRecordings();
    });

    document.getElementById('status-filter').addEventListener('change', (e) => {
      currentStatusFilter = e.target.value;
      currentPage = 1;
      loadRecordings();
    });

    document.getElementById('linked-filter').addEventListener('change', (e) => {
      currentLinkedFilter = e.target.value;
      currentPage = 1;
      loadRecordings();
    });

    document.getElementById('prev-page').addEventListener('click', () => {
      if (currentPage > 1) {
        currentPage--;
        loadRecordings();
      }
    });

    document.getElementById('next-page').addEventListener('click', () => {
      currentPage++;
      loadRecordings();
    });

    document.getElementById('link-ticket-btn').addEventListener('click', async () => {
      const ticketNumber = document.getElementById('ticket-number-input').value;
      if (!ticketNumber) {
        showGlobalToast('Please enter a ticket number', 'error');
        return;
      }
      
      try {
        const response = await fetch(`/api/call-recordings/${currentRecordingId}/link`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
          },
          body: JSON.stringify({ ticketId: parseInt(ticketNumber) }),
        });
        
        if (!response.ok) throw new Error('Failed to link recording');
        
        showGlobalToast('Recording linked to ticket successfully!', 'success');
        document.getElementById('link-ticket-modal').hidden = true;
        loadRecordings();
      } catch (error) {
        console.error('Error linking recording:', error);
        showGlobalToast('Failed to link recording to ticket', 'error');
      }
    });

    document.getElementById('create-ticket-btn').addEventListener('click', async (event) => {
      const button = event.currentTarget;
      if (button.disabled) return;
      const companyId = document.getElementById('company-select').value;
      if (!companyId) {
        showGlobalToast('Please select a company', 'error');
        return;
      }

      const originalLabel = button.textContent;
      button.disabled = true;
      button.setAttribute('aria-busy', 'true');
      button.textContent = 'Creating…';
      try {
        const response = await fetch(`/api/call-recordings/${currentRecordingId}/create-ticket?companyId=${companyId}`, {
          method: 'POST',
          headers: {
            'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
          },
        });
        
        if (!response.ok) throw new Error('Failed to create ticket');
        
        const result = await response.json();
        const ticketLabel = result.ticket_number || result.ticket_id || '';
        const note = result.ai_summary_pending ? ' The AI summary will be added shortly.' : '';
        showGlobalToast(`Ticket #${ticketLabel} created.${note}`, 'success');
        document.getElementById('create-ticket-modal').hidden = true;
        loadRecordings();
      } catch (error) {
        console.error('Error creating ticket:', error);
        showGlobalToast('Failed to create ticket', 'error');
      } finally {
        button.disabled = false;
        button.removeAttribute('aria-busy');
        button.textContent = originalLabel;
      }
    });

    // Close modal handlers
    document.querySelectorAll('[data-close-modal]').forEach(btn => {
      btn.addEventListener('click', (e) => {
        const modal = e.currentTarget.closest('.modal');
        if (modal) modal.hidden = true;
      });
    });

    // Initial load
    loadRecordings();

    // Row menu items are drawn with the rows, so listen on the table body.
    const rowActions = { viewTranscript, createTicket, linkToTicket, assessTicketNeed, identifyParticipants, draftArticle, transcribe };
    document.getElementById('recordings-tbody').addEventListener('click', (event) => {
      const button = event.target.closest('[data-rec-action]');
      const action = button && rowActions[button.dataset.recAction];
      if (action) {
        action(Number(button.dataset.recId), button.dataset.recForce === 'true');
      }
    });
}());
