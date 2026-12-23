(function () {
  // ── Backup job add/edit modal ──────────────────────────────────────────────
  const jobModal = document.getElementById('backup-job-modal');
  const jobForm = document.getElementById('backup-job-form');
  const jobTitle = document.getElementById('backup-job-modal-title');
  const jobSubmitBtn = document.getElementById('backup-job-submit-btn');
  const webhookSection = document.getElementById('backup-job-webhook');
  const webhookUrlEl = document.getElementById('backup-job-webhook-url');
  const webhookBodyEl = document.getElementById('backup-job-webhook-body');
  const webhookPsEl = document.getElementById('backup-job-webhook-ps');
  const webhookCurlEl = document.getElementById('backup-job-webhook-curl');
  const backupStatusUrl = jobModal ? jobModal.dataset.backupStatusUrl : '';

  function openJobModal(mode, jobData) {
    if (!jobModal) return;

    if (mode === 'edit' && jobData) {
      jobForm.reset();
      jobTitle.textContent = 'Edit backup job';
      jobSubmitBtn.textContent = 'Save changes';
      jobForm.action = `/admin/backup-jobs/${jobData.id}`;

      // Populate fields
      const companySelect = document.getElementById('modal-backup-company');
      if (companySelect) companySelect.value = jobData.company_id || '';
      const nameInput = document.getElementById('modal-backup-name');
      if (nameInput) nameInput.value = jobData.name || '';
      const descInput = document.getElementById('modal-backup-description');
      if (descInput) descInput.value = jobData.description || '';
      const isActiveChk = document.getElementById('modal-backup-is-active');
      if (isActiveChk) isActiveChk.checked = !!jobData.is_active;
      const passProtChk = document.getElementById('modal-backup-pass-protection');
      if (passProtChk) passProtChk.checked = !!jobData.pass_protection;
      const noSuccessInput = document.getElementById('modal-backup-alert-no-success');
      if (noSuccessInput) noSuccessInput.value = jobData.alert_no_success_days || '';
      const failInput = document.getElementById('modal-backup-alert-fail');
      if (failInput) failInput.value = jobData.alert_fail_days || '';
      const unknownInput = document.getElementById('modal-backup-alert-unknown');
      if (unknownInput) unknownInput.value = jobData.alert_unknown_days || '';

      // Show webhook instructions
      if (jobData.token) {
        const token = jobData.token;
        if (webhookUrlEl) webhookUrlEl.textContent = backupStatusUrl;
        if (webhookBodyEl) webhookBodyEl.textContent = `{\n  "job_id": "${token}",\n  "status": "pass",\n  "message": "Optional human readable message"\n}`;
        if (webhookPsEl) webhookPsEl.textContent = `$body = @{ job_id = "${token}"; status = "pass"; message = "Backup OK" } | ConvertTo-Json\nInvoke-RestMethod -Uri "${backupStatusUrl}" -Method Post -Body $body -ContentType "application/json"`;
        if (webhookCurlEl) webhookCurlEl.textContent = `curl -X POST "${backupStatusUrl}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"job_id": "${token}", "status": "pass", "message": "Backup OK"}'`;
        if (webhookSection) webhookSection.hidden = false;
      } else {
        if (webhookSection) webhookSection.hidden = true;
      }
    } else {
      jobForm.reset();
      jobTitle.textContent = 'Add backup job';
      jobSubmitBtn.textContent = 'Create job';
      jobForm.action = '/admin/backup-jobs';
      const isActiveChk = document.getElementById('modal-backup-is-active');
      if (isActiveChk) isActiveChk.checked = true;
      if (webhookSection) webhookSection.hidden = true;
    }

    jobModal.hidden = false;
    // Focus first focusable field
    const firstField = jobModal.querySelector('select, input:not([type=hidden]), textarea');
    if (firstField) firstField.focus();
  }

  function closeJobModal() {
    if (jobModal) jobModal.hidden = true;
  }

  // ── Token display modal ────────────────────────────────────────────────────
  const tokenModal = document.getElementById('backup-token-modal');
  const tokenSubtitle = document.getElementById('backup-token-modal-subtitle');
  const tokenValueEl = document.getElementById('backup-token-value');
  const copyBtn = document.getElementById('backup-token-copy-btn');

  function openTokenModal(token, jobName) {
    if (!tokenModal) return;
    tokenSubtitle.textContent = jobName ? `Token for: ${jobName}` : 'Current job token';
    tokenValueEl.textContent = token;
    tokenModal.hidden = false;
    copyBtn.textContent = 'Copy token';
  }

  function closeTokenModal() {
    if (tokenModal) tokenModal.hidden = true;
  }

  // ── Event delegation ───────────────────────────────────────────────────────
  document.addEventListener('click', function (e) {
    // Open add/edit modal
    const modalOpenBtn = e.target.closest('[data-backup-job-modal-open]');
    if (modalOpenBtn) {
      e.preventDefault();
      const details = modalOpenBtn.closest('details');
      if (details) details.open = false;
      const mode = modalOpenBtn.dataset.backupJobMode || 'create';
      const jobDataRaw = modalOpenBtn.dataset.backupJob;
      let jobData = null;
      if (jobDataRaw) {
        try { jobData = JSON.parse(jobDataRaw); } catch (err) { jobData = null; }
      }
      openJobModal(mode, jobData);
      return;
    }

    // Open token modal
    const tokenBtn = e.target.closest('[data-backup-token]');
    if (tokenBtn) {
      e.preventDefault();
      const details = tokenBtn.closest('details');
      if (details) details.open = false;
      openTokenModal(tokenBtn.dataset.backupToken, tokenBtn.dataset.backupJobName || '');
      return;
    }

    // Close any modal
    if (e.target.closest('[data-modal-close]')) {
      closeJobModal();
      closeTokenModal();
      return;
    }
    if (e.target === jobModal) { closeJobModal(); return; }
    if (e.target === tokenModal) { closeTokenModal(); return; }
  });

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      if (jobModal && !jobModal.hidden) { closeJobModal(); return; }
      if (tokenModal && !tokenModal.hidden) closeTokenModal();
    }
  });

  if (copyBtn) {
    copyBtn.addEventListener('click', function () {
      const token = tokenValueEl.textContent;
      if (navigator.clipboard) {
        navigator.clipboard.writeText(token).then(function () {
          copyBtn.textContent = 'Copied!';
          setTimeout(function () { copyBtn.textContent = 'Copy token'; }, 2000);
        });
      } else {
        const ta = document.createElement('textarea');
        ta.value = token;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        copyBtn.textContent = 'Copied!';
        setTimeout(function () { copyBtn.textContent = 'Copy token'; }, 2000);
      }
    });
  }

  // Allow row-level action dropdowns to overflow the table wrapper.
  document.querySelectorAll('[data-header-menu]').forEach(function (details) {
    const wrapper = details.closest('.table-wrapper');
    if (!wrapper) return;
    details.addEventListener('toggle', function () {
      wrapper.style.overflow = details.open ? 'visible' : '';
    });
  });

  // Auto-open edit modal when ?jobId= is present in the URL (e.g. after token regen).
  // Find the matching row's data attribute to avoid duplicating the data structure.
  const editId = jobModal ? Number.parseInt(jobModal.dataset.backupEditingJobId, 10) : NaN;
  if (Number.isInteger(editId)) {
    const buttons = document.querySelectorAll('[data-backup-job-modal-open][data-backup-job-mode="edit"]');
    for (const btn of buttons) {
      try {
        const data = JSON.parse(btn.dataset.backupJob || '{}');
        if (data.id === editId) { openJobModal('edit', data); break; }
      } catch (err) { /* ignore */ }
    }
  }
})();
