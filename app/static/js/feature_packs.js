const pageData = JSON.parse(document.getElementById('feature-packs-data').textContent);

(function () {
  var table = document.getElementById('feature-packs-table');
  var pluginTable = document.getElementById('plugins-table');
  if (!table && !pluginTable) {
    return;
  }
  var csrfToken = pageData.csrfToken;
  var handleReload = function (slug) {
    var headers = { 'Accept': 'application/json' };
    if (csrfToken) {
      headers['X-CSRF-Token'] = csrfToken;
    }
    return fetch('/api/features/' + encodeURIComponent(slug) + '/reload', {
      method: 'POST',
      credentials: 'same-origin',
      headers: headers,
    }).then(function (response) {
      return response.json().then(function (body) {
        return { ok: response.ok, body: body };
      });
    });
  };

  var onClick = function (event) {
    var btn = event.target.closest('[data-feature-pack-reload]');
    var enableBtn = event.target.closest('[data-plugin-enable]');
    var disableBtn = event.target.closest('[data-plugin-disable]');
    if (!btn && !enableBtn && !disableBtn) {
      return;
    }
    event.preventDefault();
    var headers = { 'Accept': 'application/json' };
    if (csrfToken) {
      headers['X-CSRF-Token'] = csrfToken;
    }

    if (btn) {
      var slug = btn.getAttribute('data-feature-pack-reload');
      if (!slug || btn.dataset.busy === '1') {
        return;
      }
      btn.dataset.busy = '1';
      var originalLabel = btn.textContent;
      btn.textContent = 'Reloading…';
      btn.disabled = true;
      handleReload(slug)
        .then(function (result) {
         var query = result.ok ? 'success=Reloaded+' + encodeURIComponent(slug) : 'error=Reload+failed+for+' + encodeURIComponent(slug);
         window.location.href = '/admin/feature-packs?' + query;
        })
        .catch(function () {
         btn.textContent = originalLabel;
         btn.disabled = false;
         delete btn.dataset.busy;
         window.location.href = '/admin/feature-packs?error=Reload+request+failed';
        });
      return;
    }

    var actionBtn = enableBtn || disableBtn;
    var actionSlug = actionBtn.getAttribute(enableBtn ? 'data-plugin-enable' : 'data-plugin-disable');
    if (!actionSlug || actionBtn.dataset.busy === '1') {
      return;
    }
    actionBtn.dataset.busy = '1';
    actionBtn.disabled = true;
    var action = enableBtn ? 'enable' : 'disable';
    fetch('/api/plugins/' + encodeURIComponent(actionSlug) + '/' + action, {
      method: 'POST',
      credentials: 'same-origin',
      headers: headers,
    })
      .then(function (response) {
        return response.json().then(function (body) {
         return { ok: response.ok, body: body };
        });
      })
      .then(function (result) {
        var query = result.ok
         ? 'success=Plugin+' + encodeURIComponent(action) + 'd+' + encodeURIComponent(actionSlug)
         : 'error=Plugin+' + encodeURIComponent(action) + '+failed+' + encodeURIComponent(actionSlug);
        window.location.href = '/admin/feature-packs?' + query;
      })
      .catch(function () {
        window.location.href = '/admin/feature-packs?error=Plugin+request+failed';
      });
  };
  if (table) {
    table.addEventListener('click', onClick);
  }
  if (pluginTable) {
    pluginTable.addEventListener('click', onClick);
  }

  var installForm = document.getElementById('plugin-install-form');
  if (installForm) {
    installForm.addEventListener('submit', function (event) {
      event.preventDefault();
      var formData = new FormData(installForm);
      var path = (formData.get('plugin_path') || '').toString().trim();
      var zipFile = formData.get('plugin_zip');
      var hasZip = zipFile && typeof zipFile === 'object' && 'name' in zipFile && zipFile.name;
      if (!path && !hasZip) {
        window.location.href = '/admin/feature-packs?error=Provide+a+plugin+path+or+ZIP';
        return;
      }
      var headers = { 'Accept': 'application/json' };
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }
      fetch('/api/plugins/install', {
        method: 'POST',
        credentials: 'same-origin',
        headers: headers,
        body: formData,
      })
        .then(function (response) {
         return response.json().then(function (body) {
           return { ok: response.ok, body: body };
         });
        })
        .then(function (result) {
         var reason = typeof result.body.detail === 'string' ? result.body.detail : 'Plugin install failed';
         var query = result.ok ? 'success=Plugin+installed' : 'error=' + encodeURIComponent(reason);
         window.location.href = '/admin/feature-packs?' + query;
        })
        .catch(function () {
         window.location.href = '/admin/feature-packs?error=Plugin+install+failed';
        });
    });
  }
})();
