(() => {
  const root = document.querySelector('[data-orgc-root]');
  if (!root) return;

  const STORAGE_KEY = 'myportal.orgChart.collapsed';
  const toggles = Array.from(root.querySelectorAll('[data-orgc-toggle]'));
  const searchInput = root.querySelector('[data-orgc-search-input]');
  const searchStatus = root.querySelector('[data-orgc-search-status]');
  const expandAll = root.querySelector('[data-orgc-expand-all]');
  const collapseAll = root.querySelector('[data-orgc-collapse-all]');

  const readCollapsed = () => {
    try {
      const value = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '[]');
      return new Set(Array.isArray(value) ? value.map(String) : []);
    } catch (error) {
      return new Set();
    }
  };

  const collapsed = readCollapsed();

  const saveCollapsed = () => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(Array.from(collapsed)));
    } catch (error) {
      /* Preferences are optional. */
    }
  };

  const reportsFor = (toggle) => document.getElementById(toggle.getAttribute('aria-controls'));

  const setExpanded = (toggle, expanded, remember = true) => {
    const reports = reportsFor(toggle);
    if (!reports) return;
    toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    reports.hidden = !expanded;
    if (remember) {
      const key = reports.dataset.orgcKey;
      if (expanded) collapsed.delete(key);
      else collapsed.add(key);
    }
  };

  toggles.forEach((toggle) => {
    toggle.hidden = false;
    const reports = reportsFor(toggle);
    if (reports && collapsed.has(reports.dataset.orgcKey)) setExpanded(toggle, false, false);
    toggle.addEventListener('click', () => {
      setExpanded(toggle, toggle.getAttribute('aria-expanded') !== 'true');
      saveCollapsed();
    });
  });

  const setAll = (expanded) => {
    toggles.forEach((toggle) => setExpanded(toggle, expanded));
    saveCollapsed();
  };

  if (toggles.length) {
    if (expandAll) {
      expandAll.hidden = false;
      expandAll.addEventListener('click', () => setAll(true));
    }
    if (collapseAll) {
      collapseAll.hidden = false;
      collapseAll.addEventListener('click', () => setAll(false));
    }
  }

  if (!searchInput) return;
  const cards = Array.from(root.querySelectorAll('[data-orgc-card]'));
  searchInput.hidden = false;

  const runSearch = () => {
    const term = searchInput.value.trim().toLowerCase();
    let matches = 0;
    cards.forEach((card) => {
      const isMatch = term !== '' && (card.dataset.orgcSearch || '').includes(term);
      if (isMatch) matches += 1;
      card.classList.toggle('is-match', isMatch);
      // Cards outside the chart are filtered out; chart cards stay in place.
      if (!card.closest('.orgc-tree')) card.hidden = term !== '' && !isMatch;
    });
    root.querySelectorAll('[data-orgc-branch]').forEach((branch) => {
      const hasMatch = term === '' || branch.querySelector('.orgc-card.is-match') !== null;
      branch.classList.toggle('is-dimmed', !hasMatch);
      if (term !== '' && hasMatch) {
        // Open collapsed branches that hold a match, without remembering it.
        const toggle = branch.querySelector(':scope > .orgc-node [data-orgc-toggle]');
        const reports = branch.querySelector(':scope > [data-orgc-reports]');
        if (toggle && reports && reports.hidden && reports.querySelector('.orgc-card.is-match')) {
          setExpanded(toggle, true, false);
        }
      }
    });
    const first = root.querySelector('.orgc-tree .orgc-card.is-match');
    if (first) first.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    if (searchStatus) {
      searchStatus.textContent = term === ''
        ? ''
        : matches === 0
          ? 'No results'
          : `${matches} match${matches === 1 ? '' : 'es'}`;
    }
  };

  let timer = null;
  searchInput.addEventListener('input', () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(runSearch, 150);
  });
})();
