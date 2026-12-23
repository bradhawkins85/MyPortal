const pageData = JSON.parse(document.getElementById('chat-room-data').textContent);

(function () {
  const roomId = pageData.roomId;
  const currentUserId = pageData.currentUserId;
  const messagesEl = document.getElementById('chat-messages');
  const form = document.getElementById('chat-compose-form');
  const input = document.getElementById('chat-message-input');
  const sendBtn = document.getElementById('chat-send-btn');
  const csrfToken = document.getElementById('csrf-token-val')?.value || '';

  function showPortalToast(message, variant = 'info') {
    if (window.__portalToast && typeof window.__portalToast.show === 'function') {
      window.__portalToast.show(message, { variant });
      return;
    }
    window.MyPortalUI.notify(message, variant);
  }

  if (messagesEl) messagesEl.scrollTop = messagesEl.scrollHeight;

  // ── Audio notification ────────────────────────────────────────────────────
  function playNotificationSound() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.type = 'sine';
      osc.frequency.setValueAtTime(880, ctx.currentTime);
      osc.frequency.setValueAtTime(660, ctx.currentTime + 0.1);
      gain.gain.setValueAtTime(0.3, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
      osc.start(ctx.currentTime);
      osc.stop(ctx.currentTime + 0.35);
    } catch (_) {}
  }

  // ── Tab title notification ────────────────────────────────────────────────
  const originalTitle = document.title;
  let unreadCount = 0;
  let titleFlashTimer = null;

  function showUnreadBadge(count) {
    unreadCount = count;
    document.title = `(${count}) ${originalTitle}`;
    if (titleFlashTimer) return;
    titleFlashTimer = setInterval(() => {
      document.title = document.title.startsWith('(') ? originalTitle : `(${unreadCount}) ${originalTitle}`;
    }, 1200);
  }

  function clearUnreadBadge() {
    unreadCount = 0;
    clearInterval(titleFlashTimer);
    titleFlashTimer = null;
    document.title = originalTitle;
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') clearUnreadBadge();
  });
  messagesEl?.addEventListener('scroll', () => {
    const atBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 40;
    if (atBottom) clearUnreadBadge();
  });

  // ── In-page toast notification ────────────────────────────────────────────
  let chatToast = document.getElementById('chat-new-msg-toast');
  if (!chatToast) {
    chatToast = document.createElement('div');
    chatToast.id = 'chat-new-msg-toast';
    chatToast.className = 'chat-new-msg-toast';
    chatToast.setAttribute('aria-live', 'polite');
    chatToast.setAttribute('role', 'status');
    chatToast.hidden = true;
    document.body.appendChild(chatToast);
  }
  let toastTimer = null;
  function showChatToast(sender) {
    chatToast.textContent = `New message from ${sender}`;
    chatToast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { chatToast.hidden = true; }, 4000);
  }
  chatToast.addEventListener('click', () => {
    chatToast.hidden = true;
    clearUnreadBadge();
    messagesEl?.scrollTo({ top: messagesEl.scrollHeight, behavior: 'smooth' });
  });

  // ── Message renderer ──────────────────────────────────────────────────────
  function appendMessage(msg, isSelf, isNew) {
    const div = document.createElement('div');
    div.className = 'chat-message' + (isSelf ? ' chat-message--self' : '') + (isNew && !isSelf ? ' chat-message--new' : '');
    div.dataset.eventId = msg.matrix_event_id || '';
    div.dataset.msgId = msg.id || '';

    const meta = document.createElement('div');
    meta.className = 'chat-message__meta';
    const sender = msg.sender_display_name || msg.sender_matrix_id || 'Unknown';
    const time = msg.sent_at ? window.MyPortalTime.toDate(msg.sent_at).toLocaleTimeString() : '';
    meta.textContent = sender + ' \u2022 ' + time;

    const body = document.createElement('div');
    body.className = 'chat-message__body';
    body.textContent = msg.body || '';

    div.appendChild(meta);
    div.appendChild(body);
    messagesEl?.appendChild(div);
    messagesEl.scrollTop = messagesEl.scrollHeight;

    if (isNew && !isSelf) {
      setTimeout(() => div.classList.remove('chat-message--new'), 2500);
    }
  }

  // ── Notify user of a new incoming message ────────────────────────────────
  function notifyNewMessage(msg) {
    const isSelf = msg.sender_user_id === currentUserId;
    if (isSelf) return;
    playNotificationSound();
    const sender = msg.sender_display_name || msg.sender_matrix_id || 'Someone';
    showUnreadBadge(unreadCount + 1);
    showChatToast(sender);
  }

  form?.addEventListener('submit', async function(e) {
    e.preventDefault();
    const body = input.value.trim();
    if (!body) return;
    sendBtn.disabled = true;
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}/messages`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken},
        body: JSON.stringify({body}),
      });
      if (resp.ok) {
        const msg = await resp.json();
        // Guard against race: the WebSocket broadcast may have already rendered
        // this message before the fetch promise resolved.
        const key = msg.matrix_event_id || String(msg.id || '');
        const alreadyInDom =
          (key && messagesEl?.querySelector(`[data-event-id="${CSS.escape(key)}"]`)) ||
          (msg.id && messagesEl?.querySelector(`[data-msg-id="${msg.id}"]`));
        if (!alreadyInDom) {
          appendMessage(msg, true, false);
        }
        if (key) lastKnownIds.add(key);
        input.value = '';
        document.getElementById('chat-empty')?.remove();
      } else {
        const err = await resp.json();
        showPortalToast(err.detail || 'Failed to send', 'error');
      }
    } catch(err) {
      showPortalToast('Network error: ' + err.message, 'error');
    } finally {
      sendBtn.disabled = false;
      input.focus();
    }
  });

  // ── Real-time updates via existing WebSocket refresh notifier ────────────
  const chatRoomTopic = `chat:room:${roomId}`;
  document.addEventListener('realtime:refresh', function(e) {
    const topics = e.detail && Array.isArray(e.detail.topics) ? e.detail.topics : [];
    if (!topics.includes(chatRoomTopic)) return;

    // Prevent the default full-page reload — we handle this ourselves.
    e.preventDefault();

    const msg = e.detail && e.detail.data && e.detail.data.message;
    if (!msg) return;

    // Deduplicate: skip if the message is already rendered.
    const key = msg.matrix_event_id || String(msg.id || '');
    if (key && messagesEl?.querySelector(`[data-event-id="${CSS.escape(key)}"]`)) return;
    if (msg.id && messagesEl?.querySelector(`[data-msg-id="${msg.id}"]`)) return;

    const isSelf = msg.sender_user_id === currentUserId;
    appendMessage(msg, isSelf, true);
    document.getElementById('chat-empty')?.remove();
    if (key) lastKnownIds.add(key);
    notifyNewMessage(msg);
  });

  // ── Fallback polling (reduced to 5 s to catch messages from non-WS paths) ─
  let lastKnownIds = new Set([...( messagesEl?.querySelectorAll('[data-event-id]') || [])].map(el => el.dataset.eventId).filter(Boolean));

  setInterval(async function() {
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}`);
      if (!resp.ok) return;
      const data = await resp.json();
      for (const msg of (data.messages || [])) {
        const key = msg.matrix_event_id || '';
        if (key && lastKnownIds.has(key)) continue;
        const msgIdKey = String(msg.id || '');
        if (msgIdKey && messagesEl?.querySelector(`[data-msg-id="${msgIdKey}"]`)) continue;

        const isSelf = msg.sender_user_id === currentUserId;
        appendMessage(msg, isSelf, true);
        document.getElementById('chat-empty')?.remove();
        notifyNewMessage(msg);
        if (key) lastKnownIds.add(key);
      }
    } catch {}
  }, 5000);


  const renameBtn = document.getElementById('btn-rename-room');
  const renameModal = document.getElementById('rename-modal');
  const renameForm = document.getElementById('rename-form');
  const renameInput = document.getElementById('rename-subject');
  const renameCloseBtns = renameModal?.querySelectorAll('[data-rename-modal-close]') || [];
  renameBtn?.addEventListener('click', () => {
    if (!renameModal) return;
    renameModal.hidden = false;
    renameInput?.focus();
    renameInput?.select();
  });
  renameCloseBtns.forEach((button) => button.addEventListener('click', () => { if (renameModal) renameModal.hidden = true; }));
  renameForm?.addEventListener('submit', async function(e) {
    e.preventDefault();
    const subject = (renameInput?.value || '').trim();
    if (!subject) { showPortalToast('Chat name is required.', 'error'); return; }
    const btn = document.getElementById('rename-submit-btn');
    btn.disabled = true;
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}`, {
        method: 'PATCH',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken},
        body: JSON.stringify({subject}),
      });
      if (resp.ok) {
        const data = await resp.json();
        const updatedSubject = data.subject || subject;
        document.getElementById('chat-room-title').textContent = updatedSubject;
        document.getElementById('chat-room-subject').textContent = updatedSubject;
        document.title = document.title.replace(originalTitle, `Chat: ${updatedSubject}`);
        if (renameModal) renameModal.hidden = true;
        showPortalToast('Chat renamed.', 'success');
      } else {
        const err = await resp.json();
        showPortalToast(err.detail || 'Failed to rename chat', 'error');
      }
    } catch(err) {
      showPortalToast('Network error: ' + err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById('btn-create-ticket')?.addEventListener('click', async function() {
    if (!confirm('Create a ticket from this chat transcript? Public replies will sync while the chat remains open.')) return;
    this.disabled = true;
    const originalText = this.textContent;
    this.textContent = 'Creating…';
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}/ticket`, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken}, body: '{}',
      });
      if (resp.ok) {
        const data = await resp.json();
        const ticketId = data.linked_ticket_id || data.ticket?.id;
        showPortalToast(`Ticket #${ticketId} created from chat.`, 'success');
        if (ticketId) window.location.href = `/admin/tickets/${ticketId}`;
        else location.reload();
      } else {
        const err = await resp.json();
        showPortalToast(err.detail || 'Failed to create ticket', 'error');
        this.disabled = false;
        this.textContent = originalText;
      }
    } catch(err) {
      showPortalToast('Network error: ' + err.message, 'error');
      this.disabled = false;
      this.textContent = originalText;
    }
  });

  document.getElementById('btn-join-room')?.addEventListener('click', async function() {
    this.disabled = true;
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}/join`, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken}, body: '{}',
      });
      if (resp.ok) { this.textContent = 'Joined'; } else { this.disabled = false; showPortalToast('Failed to join', 'error'); }
    } catch { this.disabled = false; }
  });

  const assignBtn = document.getElementById('btn-assign-room');
  assignBtn?.addEventListener('click', async function() {
    const alreadyAssigned = this.dataset.assigned;
    if (alreadyAssigned && !confirm('This room is already assigned. Reassign to yourself?')) return;
    this.disabled = true;
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}/assign`, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken}, body: '{}',
      });
      if (resp.ok) { location.reload(); } else {
        const err = await resp.json();
        showPortalToast(err.detail || 'Failed to assign', 'error');
        this.disabled = false;
      }
    } catch { this.disabled = false; }
  });

  document.getElementById('btn-close-room')?.addEventListener('click', async function() {
    if (!confirm('Close this chat?')) return;
    this.disabled = true;
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}/close`, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken}, body: '{}',
      });
      if (resp.ok) { location.reload(); } else { this.disabled = false; showPortalToast('Failed to close chat', 'error'); }
    } catch { this.disabled = false; }
  });

  const inviteBtn = document.getElementById('btn-invite-external');
  const inviteModal = document.getElementById('invite-modal');
  const closeBtns = inviteModal?.querySelectorAll('[data-modal-close]') || [];
  inviteBtn?.addEventListener('click', () => { if(inviteModal) { inviteModal.hidden = false; document.getElementById('invite-display-name')?.focus(); } });
  closeBtns.forEach(b => b.addEventListener('click', () => { if(inviteModal) inviteModal.hidden = true; }));

  const inviteForm = document.getElementById('invite-form');
  inviteForm?.addEventListener('submit', async function(e) {
    e.preventDefault();
    const btn = document.getElementById('invite-submit-btn');
    btn.disabled = true;
    const payload = {
      target_display_name: document.getElementById('invite-display-name').value.trim(),
      target_email: document.getElementById('invite-email').value.trim() || null,
      target_phone: document.getElementById('invite-phone').value.trim() || null,
      delivery_method: document.getElementById('invite-delivery').value,
    };
    try {
      const resp = await fetch(`/api/chat/rooms/${roomId}/invite-external`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken},
        body: JSON.stringify(payload),
      });
      if (resp.ok) {
        const data = await resp.json();
        showPortalToast('Invite sent successfully!', 'success');
        inviteForm.hidden = true;
        const result = document.getElementById('invite-result');
        result.hidden = false;
        document.getElementById('invite-mxid').textContent = data.matrix_user_id || '—';
        document.getElementById('invite-homeserver').textContent = data.homeserver_url || '—';
        document.getElementById('invite-password').textContent = data.temporary_password || '(existing account)';
        const dl = document.getElementById('invite-deeplink');
        if (dl && data.deep_link) { dl.href = data.deep_link; }
      } else {
        const err = await resp.json();
        showPortalToast(err.detail || 'Failed to send invite', 'error');
        btn.disabled = false;
      }
    } catch(err) {
      showPortalToast('Network error: ' + err.message, 'error');
      btn.disabled = false;
    }
  });
})();
