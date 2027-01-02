// RMM checks form: shows only the settings each choice uses, names the check,
// says in words when it fails, and drives the advanced device targeting. The
// ordered actions are edited by rmm_action_steps.js; settings shared by them
// show while the list holds an action that uses them.
(function () {
  'use strict';

  const form = document.querySelector('[data-rmm-check-form]');
  if (!form) return;
  const nameInput = form.querySelector('[data-rmm-check-name]');
  const durationLabel = form.querySelector('[data-rmm-check-duration-label]');
  const durationHelp = form.querySelector('[data-rmm-check-duration-help]');
  const duration = form.querySelector('[name="duration_minutes"]');
  const summary = form.querySelector('[data-rmm-check-summary]');
  const asset = form.querySelector('[name="asset_id"]');
  const deviceField = form.querySelector('[data-rmm-check-device]');
  const rulesInput = form.querySelector('[data-rmm-check-target-rules]');
  const rulesField = form.querySelector('[data-rmm-rules-field]');
  const submit = form.querySelector('[data-rmm-check-submit]');
  let fields = [];
  try {
    fields = JSON.parse(document.getElementById('rmm-check-targeting-config').textContent || '{}').fields || [];
  } catch (error) {
    // The editor retries loading the field catalogue through the API.
  }

  const checked = (name) => {
    const input = form.querySelector('[name="' + name + '"]:checked');
    return input ? input.value : '';
  };
  const value = (name) => {
    const input = form.querySelector('[name="' + name + '"]');
    return input ? String(input.value || '').trim() : '';
  };
  const selectedText = (name) => {
    const input = form.querySelector('select[name="' + name + '"]');
    const option = input && input.selectedOptions[0];
    return option && option.value ? option.textContent.replace(/\s*\(.*\)\s*$/, '').trim() : '';
  };
  const minutes = (count) => count + ' minute' + (Number(count) === 1 ? '' : 's');

  async function api(url, options) {
    const token = document.querySelector('meta[name="csrf-token"]');
    const init = Object.assign({ credentials: 'same-origin' }, options || {});
    init.headers = { Accept: 'application/json' };
    if (init.body) {
      init.body = JSON.stringify(init.body);
      init.headers['Content-Type'] = 'application/json';
    }
    if (init.method && init.method !== 'GET') {
      init.headers['X-CSRF-Token'] = token ? token.getAttribute('content') : (form.querySelector('[name="_csrf"]') || {}).value || '';
    }
    const response = await fetch(url, init);
    let data = {};
    try { data = await response.json(); } catch (error) { data = {}; }
    if (!response.ok) {
      const failure = new Error(typeof data.detail === 'string' ? data.detail : 'Request failed (' + response.status + ').');
      failure.data = data;
      throw failure;
    }
    return data;
  }

  const targeting = window.MyPortalRmmTargeting ? window.MyPortalRmmTargeting.create({
    host: rulesField,
    fields: fields,
    api: api,
    previewUrl: '/api/rmm/checks/targeting/preview',
    fieldsUrl: '/api/rmm/checks/targeting/fields',
    getContext: () => ({ scope: checked('scope'), asset_id: checked('scope') === 'asset' && asset.value ? Number(asset.value) : null }),
  }) : null;
  try {
    if (targeting) targeting.setRules(JSON.parse(rulesInput.value || 'null'));
  } catch (error) {
    if (targeting) targeting.setRules(null);
  }

  // The address being polled: the one typed, or the one in "Copy from NAS space (nas01)".
  const snmpHost = (fallback) => {
    const source = form.querySelector('[data-rmm-snmp-same-as]');
    if (!source || !source.value) return value('snmp_host') || fallback;
    const copied = /\(([^()]*)\)\s*$/.exec(source.selectedOptions[0].textContent);
    return copied ? copied[1] : fallback;
  };
  const volumeName = () => (/^\d+$/.test(value('synology_volume')) ? 'Volume ' + Number(value('synology_volume')) : value('synology_volume'));

  // What each type watches, for the name filled in until the technician types one.
  function suggestedName(type) {
    switch (type) {
      case 'disk': {
        const drive = value('disk_drive');
        if (value('disk_metric') === 'days_left') return 'Disk filling up' + (drive && drive !== '*' ? ' on ' + drive : '');
        return 'Low disk space' + (drive && drive !== '*' ? ' on ' + drive : '');
      }
      case 'ping': return value('ping_target') ? 'Ping ' + value('ping_target') : 'Ping';
      case 'cpu': return 'High CPU';
      case 'memory': return 'Low memory';
      case 'service': return value('service_name') ? value('service_name') + ' service' : 'Service';
      case 'file': return value('file_path') ? (value('file_expected') === 'missing' ? 'No ' : '') + value('file_path') : 'File check';
      case 'program': return value('program_name') ? value('program_name') + ' installation' : 'Program check';
      case 'process': return value('process_name') ? value('process_name') + (value('process_expected') === 'not_running' ? ' not running' : ' process') : 'Process';
      case 'proxmox': {
        const target = value('proxmox_target') && value('proxmox_target') !== '*' ? ' ' + value('proxmox_target') : '';
        const names = { guest: 'Proxmox guest', storage: 'Proxmox storage', zfs: 'ZFS pool', backup: 'Proxmox backups', quorum: 'Proxmox quorum', node_offline: 'Proxmox node' };
        return (names[value('proxmox_condition')] || 'Proxmox VE') + (value('proxmox_condition') === 'guest' || value('proxmox_condition') === 'storage' || value('proxmox_condition') === 'zfs' || value('proxmox_condition') === 'node_offline' ? target : '');
      }
      case 'network': return 'Network throughput' + (value('network_interface') ? ' on ' + value('network_interface') : '');
      case 'snmp': return snmpHost('') ? 'SNMP ' + snmpHost('') : 'SNMP';
      case 'synology': {
        const names = { space: 'Low space', health: 'Hardware health', temperature: 'Temperature', update: 'DSM update' };
        const volume = value('synology_condition') === 'space' && value('synology_volume') && value('synology_volume') !== '*' ? volumeName() + ' of ' : '';
        return (names[value('synology_condition')] || 'Synology NAS') + ' on ' + volume + snmpHost('the NAS');
      }
      case 'disk_health': return 'Disk health' + (value('disk_health_disk') ? ' of ' + value('disk_health_disk') : '');
      case 'certificate': return value('certificate_target') && value('certificate_target') !== '*' ? 'Certificate ' + value('certificate_target') : 'Certificate expiry';
      case 'script': return selectedText('check_script_id') || 'Script check';
      case 'offline': return 'Agent offline';
      default: return '';
    }
  }

  // Mirrors app.services.rmm_checks.describe so the summary matches the list.
  function describe(type) {
    const lasting = Number(value('duration_minutes')) > 0 ? ' for ' + minutes(value('duration_minutes')) : '';
    const unit = (metric) => (value(metric) === 'free_gb' ? ' GB' : '%');
    switch (type) {
      case 'disk': {
        const drive = !value('disk_drive') || value('disk_drive') === '*' ? 'any drive' : value('disk_drive');
        if (value('disk_metric') === 'days_left') {
          const days = value('disk_threshold') || '0';
          return drive.charAt(0).toUpperCase() + drive.slice(1) + ' fills up within ' + days + ' day' + (days === '1' ? '' : 's') + lasting + '.';
        }
        return 'Free space on ' + drive + ' is ' + (value('disk_operator') || 'below') + ' ' + (value('disk_threshold') || '0') + unit('disk_metric') + lasting + '.';
      }
      case 'ping': {
        let text = 'Pinging ' + (value('ping_target') || 'the host') + ' loses ' + (value('ping_loss') || '100') + '% or more of its replies';
        if (Number(value('ping_latency')) > 0) text += ', or replies take over ' + value('ping_latency') + ' ms';
        return text + lasting + '.';
      }
      case 'cpu': return 'CPU is over ' + (value('cpu_threshold') || '0') + '%' + lasting + '.';
      case 'memory': return 'Free memory is below ' + (value('memory_threshold') || '0') + unit('memory_metric') + lasting + '.';
      case 'service': {
        const fix = value('service_fix');
        const problems = { running: ' is not running', stopped: ' is not stopped', exists: ' does not exist', missing: ' exists' };
        let text = (value('service_name') || 'The service') + (problems[value('service_expected')] || problems.running) + lasting + '.';
        if (fix && fix !== 'none') text += ' The agent will ' + fix + ' it straight away.';
        return text;
      }
      case 'file': {
        const state = value('file_expected') === 'missing' ? ' exists' : ' does not exist';
        return (value('file_path') || 'The path') + state + lasting + '.';
      }
      case 'process': {
        const state = value('process_expected') === 'not_running' ? ' is running' : ' is not running';
        return (value('process_name') || 'The process') + state + lasting + '.';
      }
      case 'program': {
        const name = value('program_name') || 'The program';
        if (value('program_expected') === 'missing') return name + ' is installed' + lasting + '.';
        const operator = value('program_version_operator');
        const requirement = operator && operator !== 'none'
          ? ' or its version fails the requirement: ' + selectedText('program_version_operator').toLowerCase() + ' ' + (value('program_version') || 'the required version') : '';
        return name + ' is not installed' + requirement + lasting + '.';
      }
      case 'proxmox': {
        const target = value('proxmox_target');
        const every = !target || target === '*';
        switch (value('proxmox_condition')) {
          case 'guest': return 'Guest ' + (target || '?') + ' is not running' + lasting + '.';
          case 'storage': return (every ? 'Any storage' : 'Storage ' + target) + ' is over ' + (value('proxmox_threshold') || '85') + '% full' + lasting + '.';
          case 'zfs': return (every ? 'A ZFS pool' : 'ZFS pool ' + target) + ' is not ONLINE' + lasting + '.';
          case 'backup': return 'The latest backup job on the node failed' + lasting + '.';
          case 'quorum': return 'The Proxmox VE cluster has lost quorum' + lasting + '.';
          case 'node_offline': return (every ? 'A cluster node' : 'Node ' + target) + ' is offline' + lasting + '.';
          default: return '';
        }
      }
      case 'network': {
        const where = value('network_interface') || 'All interfaces together';
        const directions = { in: 'received', out: 'sent', total: 'received and sent' };
        return where + ': data ' + (directions[value('network_direction')] || 'received and sent') + ' is ' + (value('network_operator') || 'above') + ' ' + (value('network_threshold') || '0') + ' Mbps' + lasting + '.';
      }
      case 'snmp': {
        const host = snmpHost('the network device');
        const oid = value('snmp_oid') || 'the OID';
        const condition = value('snmp_condition');
        if (condition === 'responds') return host + ' does not answer SNMP for ' + oid + lasting + '.';
        const fails = { above: 'is above', below: 'is below', equals: 'does not equal', not_equals: 'equals', contains: 'does not contain', not_contains: 'contains' };
        return 'SNMP ' + oid + ' on ' + host + ' ' + (fails[condition] || '') + ' ' + (value('snmp_value') || '?') + lasting + ', or the device does not answer.';
      }
      case 'synology': {
        const host = snmpHost('the NAS');
        const silent = ', or the NAS does not answer.';
        switch (value('synology_condition')) {
          case 'space': {
            const volume = !value('synology_volume') || value('synology_volume') === '*' ? 'any volume' : volumeName();
            return 'Free space on ' + volume + ' of ' + host + ' is below ' + (value('synology_threshold') || '0') + unit('synology_metric') + lasting + silent;
          }
          case 'temperature': return host + ' or one of its drives is above ' + (value('synology_temperature') || '60') + ' °C' + lasting + silent;
          case 'update': return host + ' has a DSM update available' + lasting + silent;
          default: return host + ' has a RAID, drive, fan, power or system fault' + lasting + silent;
        }
      }
      case 'disk_health': {
        const parts = ['reports a SMART failure', 'is ' + (value('disk_health_wear') || '80') + '% worn'];
        if (Number(value('disk_health_temperature')) > 0) parts.push('runs above ' + value('disk_health_temperature') + ' °C');
        const sectors = form.querySelector('input[type="checkbox"][name="disk_health_bad_sectors"]');
        if (sectors && sectors.checked) parts.push('has reallocated or pending sectors');
        const last = parts.pop();
        return (value('disk_health_disk') ? 'Disk ' + value('disk_health_disk') : 'Any disk') + ' ' + parts.join(', ') + ' or ' + last + lasting + '.';
      }
      case 'certificate': {
        const days = value('certificate_days') || '30';
        const target = value('certificate_target');
        const where = {
          endpoint: 'The certificate on ' + (target || 'the endpoint'),
          file: 'The certificate in ' + (target || 'the file'),
          store: !target || target === '*' ? 'A certificate in the Windows store' : 'A Windows store certificate matching “' + target + '”',
        }[value('certificate_source')] || 'The certificate';
        return where + ' expires within ' + days + ' day' + (days === '1' ? '' : 's') + lasting + '.';
      }
      case 'script': {
        const expect = form.querySelector('[name="script_expect"]');
        const how = expect && expect.selectedOptions[0] ? expect.selectedOptions[0].textContent.toLowerCase() : 'exit code is';
        return (selectedText('check_script_id') || 'The script') + ', run every ' + (value('script_interval') || '15') + ' min, does not pass: its ' + how + ' “' + (value('script_value') || '0') + '”' + lasting + '.';
      }
      case 'offline': return 'The agent has not checked in for ' + minutes(value('duration_minutes') || '0') + '.';
      default: return '';
    }
  }

  let autoName = nameInput && nameInput.hasAttribute('data-rmm-auto-name');
  if (nameInput) {
    nameInput.addEventListener('input', () => { autoName = nameInput.value.trim() === ''; });
  }

  function refreshText() {
    const type = checked('check_type');
    if (summary) summary.textContent = describe(type);
    if (autoName && nameInput) {
      nameInput.value = suggestedName(type);
      if (nameInput.value) nameInput.removeAttribute('aria-invalid');
    }
  }

  // [data-rmm-show="action:a,b|type:c"] shows when any clause matches: the
  // check's type, or any of the listed actions.
  function matches(rule, state) {
    return rule.split('|').some((clause) => {
      const parts = clause.split(':');
      const wanted = (parts[1] || '').split(',');
      const values = [].concat(state[parts[0]] || []);
      return values.some((item) => wanted.indexOf(item) !== -1);
    });
  }

  const actionTypes = () => Array.from(form.querySelectorAll('[data-rmm-steps] > [data-rmm-step]'))
    .map((card) => card.getAttribute('data-rmm-step-type'));

  function update() {
    const type = checked('check_type');
    const state = { type: type, action: actionTypes() };
    form.querySelectorAll('[data-rmm-check-fields]').forEach((fieldset) => {
      const active = fieldset.getAttribute('data-rmm-check-fields').split(' ').indexOf(type) !== -1;
      fieldset.hidden = !active;
      fieldset.disabled = !active;
    });
    // Hidden, not disabled: the saved values of unused action settings stay as they were.
    form.querySelectorAll('[data-rmm-show]').forEach((element) => {
      element.hidden = !matches(element.getAttribute('data-rmm-show'), state);
    });
    // Details copied from another check aren't entered here as well.
    const sameAs = form.querySelector('[data-rmm-snmp-same-as]');
    const snmpDetails = form.querySelector('[data-rmm-snmp-details]');
    if (snmpDetails) snmpDetails.hidden = Boolean(sameAs && sameAs.value);
    // SNMP v1 can't carry a NAS's volume sizes.
    const versionOne = form.querySelector('[data-rmm-snmp-v1]');
    if (versionOne) {
      versionOne.hidden = versionOne.disabled = type === 'synology';
      if (versionOne.disabled && versionOne.selected) form.querySelector('[data-rmm-snmp-version]').value = 'v2c';
    }
    form.querySelectorAll('[data-rmm-synology-show]').forEach((element) => {
      element.hidden = element.getAttribute('data-rmm-synology-show').split(',').indexOf(value('synology_condition')) === -1;
    });
    // SNMP: v1/v2c use a community string, v3 a user and the passwords its security level needs.
    const snmpVersion = value('snmp_version');
    form.querySelectorAll('[data-rmm-snmp-show]').forEach((element) => {
      element.hidden = element.getAttribute('data-rmm-snmp-show').split(',').indexOf(snmpVersion) === -1;
    });
    const snmpLevel = value('snmp_security_level');
    form.querySelectorAll('[data-rmm-snmp-level-show]').forEach((element) => {
      element.hidden = element.getAttribute('data-rmm-snmp-level-show').split(',').indexOf(snmpLevel) === -1;
    });
    // "Above 14 days until full" means nothing, so that unit has no comparison.
    const diskOperator = form.querySelector('[data-rmm-disk-operator]');
    if (diskOperator) diskOperator.hidden = value('disk_metric') === 'days_left';
    const snmpValue = form.querySelector('[data-rmm-snmp-value-field]');
    if (snmpValue) snmpValue.hidden = value('snmp_condition') === 'responds';
    // The agent can only start, restart or stop a service, not install or remove one.
    const serviceFix = form.querySelector('[data-rmm-service-fix-field]');
    if (serviceFix) {
      const presence = ['exists', 'missing'].indexOf(value('service_expected')) !== -1;
      serviceFix.hidden = presence;
      const fixSelect = serviceFix.querySelector('select');
      if (presence && fixSelect) fixSelect.value = 'none';
    }
    const programVersion = form.querySelector('[data-rmm-program-version]');
    if (programVersion) programVersion.hidden = value('program_expected') === 'missing';
    const programValue = form.querySelector('[data-rmm-program-version-value]');
    if (programValue) programValue.hidden = value('program_version_operator') === 'none';
    form.querySelectorAll('[data-rmm-proxmox-show]').forEach((element) => {
      element.hidden = element.getAttribute('data-rmm-proxmox-show').split(',').indexOf(value('proxmox_condition')) === -1;
    });
    const offline = type === 'offline';
    if (durationLabel) durationLabel.textContent = offline ? 'Fails after no check-in for' : 'Problem must last at least';
    if (durationHelp) durationHelp.textContent = offline ? 'At least 5 minutes.' : '0 fails as soon as the problem is seen.';
    if (duration) duration.min = offline ? '5' : '0';
    refreshText();
  }

  function writeRules() {
    rulesInput.value = checked('target_mode') === 'rules' && targeting ? JSON.stringify(targeting.getRules()) : '';
  }

  function updateSelection() {
    const oneDevice = checked('scope') === 'asset';
    deviceField.hidden = !oneDevice;
    asset.disabled = !oneDevice;
    asset.required = oneDevice;
    rulesField.hidden = checked('target_mode') !== 'rules';
    writeRules();
  }

  // A script chosen since the page loaded has its values filled in after saving.
  function updateScriptValues(select) {
    const kind = select.getAttribute('data-rmm-script-select');
    const values = form.querySelector('[data-rmm-script-values="' + kind + '"]');
    const pending = form.querySelector('[data-rmm-script-pending="' + kind + '"]');
    const saved = select.getAttribute('data-rmm-saved-script') || '';
    const same = select.value !== '' && select.value === saved && values && values.children.length > 0;
    if (values) values.hidden = !same;
    if (pending) {
      pending.hidden = same;
      pending.textContent = select.value
        ? 'Once you save, ' + selectedText(select.name) + "'s parameters appear here to fill in."
        : 'Choose a script. Once you save, its parameters appear here to fill in.';
    }
  }

  form.addEventListener('change', (event) => {
    const target = event.target;
    // One lost SNMP answer shouldn't raise a ticket, so a new NAS check waits a few minutes.
    if (target.matches('[data-rmm-check-type]') && target.value === 'synology' && autoName && value('duration_minutes') === '0') duration.value = '5';
    if (target.matches('[data-rmm-check-type], [data-rmm-service-expected], [data-rmm-program-expected], [data-rmm-program-operator], [data-rmm-proxmox-condition], [data-rmm-snmp-version], [data-rmm-snmp-level], [data-rmm-snmp-condition], [data-rmm-snmp-same-as], [data-rmm-synology-condition], [name="disk_metric"]')) update();
    if (target.matches('[data-rmm-nas-found]') && target.value) {
      const sameAs = form.querySelector('[data-rmm-snmp-same-as]');
      if (sameAs) sameAs.value = '';
      form.querySelector('[name="snmp_host"]').value = target.value;
      const scanner = target.selectedOptions[0].getAttribute('data-asset-id');
      const oneDevice = form.querySelector('[name="scope"][value="asset"]');
      if (oneDevice) oneDevice.checked = true;
      // The device that found the NAS can reach it; otherwise the technician chooses one.
      if (scanner) asset.value = scanner;
      update();
      updateSelection();
      if (targeting) targeting.invalidate();
    }
    if (target.matches('[data-rmm-snmp-preset]')) {
      // A preset fills in its OID, condition and limit; "Another OID" keeps what was typed.
      const option = target.selectedOptions[0];
      if (option && option.getAttribute('data-oid')) {
        form.querySelector('[name="snmp_oid"]').value = option.getAttribute('data-oid');
        form.querySelector('[name="snmp_condition"]').value = option.getAttribute('data-condition');
        form.querySelector('[name="snmp_value"]').value = option.getAttribute('data-value') || '';
        update();
      }
    }
    if (target.matches('[data-rmm-check-target-mode]')) updateSelection();
    if (target.matches('[data-rmm-check-scope]')) {
      updateSelection();
      if (targeting) targeting.invalidate();
    }
    if (target === asset && targeting) targeting.invalidate();
    if (target.matches('[data-rmm-script-select]')) updateScriptValues(target);
    if (target.getAttribute('aria-invalid') === 'true') target.removeAttribute('aria-invalid');
    refreshText();
  });
  form.addEventListener('input', refreshText);

  // Quick picks add a result the action is limited to, once.
  const actionResults = form.querySelector('[data-rmm-action-results]');
  form.addEventListener('click', (event) => {
    const pick = event.target.closest('[data-rmm-result-example]');
    if (!pick || !actionResults) return;
    const text = pick.getAttribute('data-rmm-result-example');
    const lines = actionResults.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    if (!lines.some((line) => line.toLowerCase() === text.toLowerCase())) lines.push(text);
    actionResults.value = lines.join('\n');
    actionResults.focus();
  });
  rulesField.addEventListener('rmm:rules-change', writeRules);
  form.addEventListener('rmm:steps-change', update);

  // Jump to the first control the browser's own validation stops on, wherever it is.
  form.addEventListener('invalid', (event) => {
    const control = event.target;
    if (control.closest('[hidden]')) return;
    control.setAttribute('aria-invalid', 'true');
  }, true);

  form.addEventListener('submit', (event) => {
    if (checked('target_mode') === 'rules' && (!targeting || !targeting.validate(true))) {
      event.preventDefault();
      if (!targeting) {
        const error = rulesField.querySelector('[data-rmm-error="target_rules"]');
        error.textContent = 'The rule editor is unavailable. Reload the page and try again.';
        error.hidden = false;
      }
      const invalid = rulesField.querySelector('[aria-invalid="true"]');
      if (invalid) invalid.focus();
      return;
    }
    writeRules();
    if (submit) {
      submit.disabled = true;
      submit.classList.add('button--processing');
      submit.textContent = 'Saving…';
    }
  });

  // Links in the error summary move focus to the control, not just scroll to it.
  const errorSummary = form.querySelector('[data-rmm-error-summary]');
  if (errorSummary) {
    errorSummary.addEventListener('click', (event) => {
      const link = event.target.closest('a[href^="#"]');
      const control = link && document.getElementById(link.getAttribute('href').slice(1));
      if (!control) return;
      event.preventDefault();
      control.scrollIntoView({ block: 'center' });
      control.focus({ preventScroll: true });
    });
  }

  update();
  updateSelection();
  form.querySelectorAll('[data-rmm-script-select]').forEach(updateScriptValues);
  if (errorSummary) errorSummary.focus();
})();
