(function () {
  const openBtn = document.querySelector('[data-create-chat-modal-open]');
  const modal = document.getElementById('create-chat-modal');
  const closeBtns = modal ? modal.querySelectorAll('[data-modal-close]') : [];

  function openModal() { if (modal) { modal.hidden = false; modal.querySelector('input')?.focus(); } }
  function closeModal() { if (modal) modal.hidden = true; }

  openBtn?.addEventListener('click', openModal);
  closeBtns.forEach(b => b.addEventListener('click', closeModal));

  const form = document.getElementById('create-chat-form');
  form?.addEventListener('submit', async function(e) {
    e.preventDefault();
    const submit = document.getElementById('create-chat-submit');
    submit.disabled = true;
    const subject = document.getElementById('chat-subject').value.trim();
    const csrf = form.querySelector('[name="_csrf"]')?.value;
    try {
      const resp = await fetch('/api/chat/rooms', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf || ''},
        body: JSON.stringify({subject}),
      });
      if (resp.ok) {
        const data = await resp.json();
        window.location.href = '/chat/' + data.id;
      } else {
        const err = await resp.json();
        window.MyPortalUI.notify(err.detail || 'Failed to create chat');
        submit.disabled = false;
      }
    } catch(err) {
      window.MyPortalUI.notify('Network error: ' + err.message);
      submit.disabled = false;
    }
  });

  // Auto-submit filter form on select change
  document.querySelectorAll('[data-auto-filter]').forEach(el => {
    el.addEventListener('change', () => document.getElementById('chat-filter-form').submit());
  });

  // Bulk delete controls for super admins
  const csrf = document.getElementById('chat-csrf-token')?.value || document.querySelector('[name="_csrf"]')?.value || '';
  const bulkDeleteButton = document.getElementById('bulk-delete-chats');
  const selectAllChats = document.getElementById('select-all-chats');
  const chatSelectBoxes = Array.from(document.querySelectorAll('.chat-bulk-select'));

  function selectedChatIds() {
    return chatSelectBoxes.filter(box => box.checked).map(box => Number(box.value));
  }

  function refreshBulkDeleteState() {
    const selectedCount = selectedChatIds().length;
    if (bulkDeleteButton) {
      bulkDeleteButton.disabled = selectedCount === 0;
      bulkDeleteButton.textContent = selectedCount ? `Delete selected (${selectedCount})` : 'Delete selected';
    }
    if (selectAllChats) {
      selectAllChats.checked = selectedCount > 0 && selectedCount === chatSelectBoxes.length;
      selectAllChats.indeterminate = selectedCount > 0 && selectedCount < chatSelectBoxes.length;
    }
  }

  selectAllChats?.addEventListener('change', function() {
    chatSelectBoxes.forEach(box => { box.checked = this.checked; });
    refreshBulkDeleteState();
  });

  chatSelectBoxes.forEach(box => box.addEventListener('change', refreshBulkDeleteState));

  bulkDeleteButton?.addEventListener('click', async function() {
    const roomIds = selectedChatIds();
    if (!roomIds.length) return;
    const plural = roomIds.length === 1 ? 'chat' : 'chats';
    if (!confirm(`Permanently delete ${roomIds.length} selected ${plural}? This removes messages, participants, invites, and sync links.`)) return;
    this.disabled = true;
    try {
      const resp = await fetch('/api/chat/rooms', {
        method: 'DELETE',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        body: JSON.stringify({room_ids: roomIds}),
      });
      if (resp.ok) {
        window.location.reload();
      } else {
        const err = await resp.json();
        window.MyPortalUI.notify(err.detail || 'Failed to delete selected chats');
        refreshBulkDeleteState();
      }
    } catch(err) {
      window.MyPortalUI.notify('Network error: ' + err.message);
      refreshBulkDeleteState();
    }
  });

  refreshBulkDeleteState();

  // Assign & Join buttons
  document.querySelectorAll('.btn-assign-join').forEach(btn => {
    btn.addEventListener('click', async function() {
      const roomId = this.dataset.roomId;
      const alreadyAssigned = this.dataset.assigned;
      if (alreadyAssigned && !confirm('This room is already assigned. Reassign to yourself?')) return;
      this.disabled = true;
      try {
        const assignResp = await fetch(`/api/chat/rooms/${roomId}/assign`, {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
          body: '{}',
        });
        if (!assignResp.ok) {
          const err = await assignResp.json();
          window.MyPortalUI.notify(err.detail || 'Failed to assign');
          this.disabled = false;
          return;
        }
        window.location.href = '/chat/' + roomId;
      } catch(err) {
        window.MyPortalUI.notify('Network error: ' + err.message);
        this.disabled = false;
      }
    });
  });

  // Close chat buttons
  document.querySelectorAll('.btn-close-chat').forEach(btn => {
    btn.addEventListener('click', async function() {
      const roomId = this.dataset.roomId;
      const subject = this.dataset.roomSubject || `chat #${roomId}`;
      if (!confirm(`Close “${subject}”?`)) return;
      this.disabled = true;
      try {
        const resp = await fetch(`/api/chat/rooms/${roomId}/close`, {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
          body: '{}',
        });
        if (resp.ok) {
          window.location.reload();
        } else {
          const err = await resp.json();
          window.MyPortalUI.notify(err.detail || 'Failed to close chat');
          this.disabled = false;
        }
      } catch(err) {
        window.MyPortalUI.notify('Network error: ' + err.message);
        this.disabled = false;
      }
    });
  });
})();
