/* Access reviews: refresh while lists are being read, and help the reviewer through long lists. */
(function () {
  'use strict';

  if (document.querySelector('[data-acr-preparing]')) {
    const refresh = () => {
      // Leave the page alone while someone is using a dialog or another tab.
      if (document.hidden || document.querySelector('.modal:not([hidden])')) window.setTimeout(refresh, 5000);
      else window.location.reload();
    };
    window.setTimeout(refresh, 8000);
  }

  const form = document.querySelector('[data-acr-list]');
  if (!form) return;

  const count = form.querySelector('[data-acr-count]');
  const showCount = () => {
    const ticked = form.querySelectorAll('input[name="remove"]:checked').length;
    count.textContent = ticked ? ticked + ' to remove' : 'Everyone stays';
  };
  form.addEventListener('change', showCount);
  showCount();

  const search = form.querySelector('[data-acr-search]');
  if (!search) return;
  const people = Array.from(form.querySelectorAll('[data-acr-person]'));
  const none = form.querySelector('[data-acr-no-results]');
  search.hidden = false;
  search.addEventListener('input', () => {
    const wanted = search.value.trim().toLowerCase();
    let shown = 0;
    people.forEach((person) => {
      person.hidden = !person.dataset.acrPerson.toLowerCase().includes(wanted);
      if (!person.hidden) shown += 1;
    });
    none.hidden = shown > 0;
  });
  search.addEventListener('keydown', (event) => {
    // Enter would submit the whole list.
    if (event.key === 'Enter') event.preventDefault();
  });
})();
