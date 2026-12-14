(() => {
  const app = document.querySelector('[data-dashboard-app]');
  const modal = document.querySelector('[data-dashboard-screens]');
  const grid = app?.querySelector('[data-dashboard-grid]');
  if (!app || !modal || !grid) return;

  const SCREENS = [
    {id: '1280x720', w: 1280, h: 720, name: 'HD'},
    {id: '1366x768', w: 1366, h: 768, name: 'Small laptop'},
    {id: '1440x900', w: 1440, h: 900, name: 'Laptop'},
    {id: '1536x864', w: 1536, h: 864, name: 'Full HD laptop at 125%'},
    {id: '1920x1080', w: 1920, h: 1080, name: 'Full HD'},
    {id: '2560x1440', w: 2560, h: 1440, name: 'QHD'},
    {id: '3840x2160', w: 3840, h: 2160, name: '4K'}
  ];
  // Taskbar plus browser tabs and address bar take roughly this much height.
  const BROWSER_CHROME_HEIGHT = 125;
  const STORAGE_KEY = 'myportal.dashboard.screenGuides';
  const DEFAULTS = {show: true, sizes: ['1366x768', '1920x1080', '2560x1440'], mode: 'browser', preview: ''};

  const openButton = document.querySelector('[data-dashboard-screens-open]');
  const showInput = modal.querySelector('[data-dashboard-screens-show]');
  const sizesGroup = modal.querySelector('[data-dashboard-screens-sizes]');
  const previewSelect = modal.querySelector('[data-dashboard-screens-preview]');
  const modeInputs = Array.from(modal.querySelectorAll('[data-dashboard-screens-mode]'));
  const summary = modal.querySelector('[data-dashboard-screens-summary]');
  const label = screen => `${screen.w} × ${screen.h}`;

  let prefs = {...DEFAULTS};
  try {
    const stored = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null');
    if (stored && Array.isArray(stored.sizes)) prefs = {...DEFAULTS, ...stored};
  } catch (error) { /* preferences are optional */ }
  const savePrefs = () => {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs)); } catch (error) { /* ignore */ }
  };

  let active = false;
  let overlay = null;

  sizesGroup.innerHTML = SCREENS.map(screen => `<button type="button" class="dash-screens__size" data-screen="${screen.id}" aria-pressed="false"><strong>${label(screen)}</strong><span>${screen.name}</span></button>`).join('');
  modeInputs.forEach(input => { input.checked = input.value === prefs.mode; });
  showInput.checked = prefs.show !== false;

  // Width the page adds around the grid (sidebar, padding, scrollbar).
  const horizontalChrome = () => Math.max(0, document.documentElement.clientWidth - app.clientWidth);
  const gridWidthFor = screen => screen.w - horizontalChrome();

  function scroller() {
    for (let node = grid.parentElement; node && node !== document.body; node = node.parentElement) {
      if (/(auto|scroll)/.test(getComputedStyle(node).overflowY)) return node;
    }
    return null;
  }

  // Distance from the top of the grid up to the top of the page (or of the
  // scrolling content area under the fixed page header).
  function gridDepthInPage() {
    const area = scroller();
    const top = grid.getBoundingClientRect().top;
    return area ? top - area.getBoundingClientRect().top + area.scrollTop : top + window.scrollY;
  }

  // Distance from the top of the window to the grid when scrolled to the top.
  function gridTopOffset() {
    let offset = grid.getBoundingClientRect().top + window.scrollY;
    for (let node = grid.parentElement; node && node !== document.body; node = node.parentElement) offset += node.scrollTop;
    return offset;
  }

  function fillPreviewOptions() {
    const available = app.clientWidth;
    const options = [`<option value="">Your window (${Math.round(document.documentElement.clientWidth)} px wide)</option>`];
    SCREENS.forEach(screen => {
      const fits = gridWidthFor(screen) < available;
      options.push(`<option value="${screen.id}"${fits ? '' : ' disabled'}>${label(screen)}${fits ? '' : ' (wider than your window)'}</option>`);
    });
    previewSelect.innerHTML = options.join('');
    const chosen = SCREENS.find(screen => screen.id === prefs.preview);
    previewSelect.value = chosen && gridWidthFor(chosen) < available ? chosen.id : '';
  }

  function applyPreviewWidth() {
    const screen = SCREENS.find(item => item.id === previewSelect.value);
    const width = active && screen ? `${Math.max(320, gridWidthFor(screen))}px` : '';
    grid.classList.toggle('dash-screens__grid--preview', Boolean(active && screen));
    if (grid.style.maxWidth === width) return false;
    grid.style.maxWidth = width;
    return true;
  }

  function contentBottom() {
    const top = grid.getBoundingClientRect().top;
    return Array.from(grid.querySelectorAll('.dashboard-panel')).reduce((bottom, panel) => Math.max(bottom, panel.getBoundingClientRect().bottom - top), 0);
  }

  function describe(screens, bottom) {
    if (!screens.length) return 'Choose one or more screens to outline.';
    const fitting = screens.filter(screen => bottom <= screen.fold).map(label);
    const scrolling = screens.filter(screen => bottom > screen.fold).map(label);
    const parts = [];
    if (fitting.length) parts.push(`Fits without scrolling on ${fitting.join(', ')}`);
    if (scrolling.length) parts.push(`needs scrolling on ${scrolling.join(', ')}`);
    const sentence = parts.join('; ');
    const preview = SCREENS.find(screen => screen.id === previewSelect.value);
    return `${sentence.charAt(0).toUpperCase()}${sentence.slice(1)}.${preview ? ` Panels are shown at the width of a ${label(preview)} screen.` : ''}${prefs.show === false ? ' Guides are hidden on the dashboard.' : ''}`;
  }

  function draw() {
    overlay?.remove();
    overlay = null;
    sizesGroup.querySelectorAll('[data-screen]').forEach(button => button.setAttribute('aria-pressed', String(prefs.sizes.includes(button.dataset.screen))));
    if (openButton) openButton.hidden = !active;
    if (!active) {
      grid.style.minHeight = '';
      return;
    }
    const chrome = prefs.mode === 'fullscreen' ? 0 : BROWSER_CHROME_HEIGHT;
    const top = gridTopOffset();
    const bottom = contentBottom();
    const screens = SCREENS.filter(screen => prefs.sizes.includes(screen.id)).map(screen => ({...screen, fold: Math.round(screen.h - chrome - top)}));
    summary.textContent = describe(screens, bottom);

    if (prefs.show === false || !screens.length) {
      grid.style.minHeight = '';
      return;
    }
    const pageTop = -gridDepthInPage();
    const available = app.clientWidth;
    overlay = document.createElement('div');
    overlay.className = 'dash-screens__overlay';
    overlay.setAttribute('aria-hidden', 'true');
    screens.forEach(screen => {
      const width = gridWidthFor(screen);
      const wide = width >= available;
      const box = document.createElement('div');
      box.className = ['dash-screens__box', bottom > screen.fold ? 'dash-screens__box--cut' : '', wide ? 'dash-screens__box--wide' : ''].filter(Boolean).join(' ');
      box.style.top = `${pageTop}px`;
      box.style.height = `${Math.max(0, screen.fold - pageTop)}px`;
      box.style.width = wide ? `${available}px` : `${width}px`;
      box.innerHTML = `<span class="dash-screens__label">${label(screen)}${wide ? ' · wider than your window' : ''}</span>`;
      overlay.append(box);
    });
    grid.append(overlay);
    const deepest = Math.max(0, ...screens.map(screen => screen.fold));
    grid.style.minHeight = deepest ? `${deepest + 48}px` : '';
  }

  function relayout() {
    // Panel widths changed, so automatic-height panels must be measured again.
    if (applyPreviewWidth()) app.dispatchEvent(new CustomEvent('dashboard:relayout'));
    else draw();
  }

  app.addEventListener('dashboard:rendered', event => {
    const wasActive = active;
    active = Boolean(event.detail?.editable);
    if (!active) modal.hidden = true;
    if (active && !wasActive) fillPreviewOptions();
    if (applyPreviewWidth()) {
      app.dispatchEvent(new CustomEvent('dashboard:relayout'));
      return;
    }
    draw();
  });

  openButton?.addEventListener('click', () => {
    fillPreviewOptions();
    draw();
    modal.hidden = false;
    showInput.focus();
  });

  modal.addEventListener('click', event => {
    if (!event.target.closest('[data-modal-close]')) return;
    event.preventDefault();
    modal.hidden = true;
    openButton?.focus();
  });

  showInput.addEventListener('change', () => {
    prefs.show = showInput.checked;
    savePrefs();
    draw();
  });

  sizesGroup.addEventListener('click', event => {
    const button = event.target.closest('[data-screen]');
    if (!button) return;
    const id = button.dataset.screen;
    prefs.sizes = prefs.sizes.includes(id) ? prefs.sizes.filter(item => item !== id) : [...prefs.sizes, id];
    savePrefs();
    draw();
  });

  modeInputs.forEach(input => input.addEventListener('change', () => {
    if (!input.checked) return;
    prefs.mode = input.value;
    savePrefs();
    draw();
  }));

  previewSelect.addEventListener('change', () => {
    prefs.preview = previewSelect.value;
    savePrefs();
    relayout();
  });

  let resizeTimer;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (!active) return;
      fillPreviewOptions();
      relayout();
    }, 150);
  });
})();
