(function () {
  const modal = document.getElementById('accessory-image-modal');
  const modalTitle = document.getElementById('accessory-image-modal-title');
  const modalImg = document.getElementById('accessory-image-modal-img');

  function openImageModal(src, label) {
    modalImg.src = src;
    modalImg.alt = label;
    modalTitle.textContent = label;
    modal.hidden = false;
  }

  function closeImageModal() {
    modal.hidden = true;
    modalImg.src = '';
  }

  modal.addEventListener('click', function (event) {
    if (event.target === modal || event.target.hasAttribute('data-modal-close')) {
      closeImageModal();
    }
  });

  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && !modal.hidden) {
      closeImageModal();
    }
  });

  document.getElementById('optional-accessories-table').addEventListener('click', function (event) {
    const btn = event.target.closest('[data-image-preview]');
    if (btn) {
      openImageModal(btn.dataset.imagePreview, btn.dataset.imageLabel || '');
    }
  });

  // Bulk dismiss: enable/disable button based on checkbox selection
  const selectAll = document.getElementById('select-all-accessories');
  const bulkBtn = document.getElementById('bulk-dismiss-btn');

  function updateBulkBtn() {
    if (!bulkBtn) return;
    const checked = document.querySelectorAll('.accessory-checkbox:checked');
    bulkBtn.disabled = checked.length === 0;
  }

  if (selectAll) {
    selectAll.addEventListener('change', function () {
      document.querySelectorAll('.accessory-checkbox').forEach(function (cb) {
        cb.checked = selectAll.checked;
      });
      updateBulkBtn();
    });
  }

  document.querySelectorAll('.accessory-checkbox').forEach(function (cb) {
    cb.addEventListener('change', function () {
      const all = document.querySelectorAll('.accessory-checkbox');
      const checked = document.querySelectorAll('.accessory-checkbox:checked');
      if (selectAll) {
        selectAll.checked = all.length === checked.length;
        selectAll.indeterminate = checked.length > 0 && checked.length < all.length;
      }
      updateBulkBtn();
    });
  });
})();
