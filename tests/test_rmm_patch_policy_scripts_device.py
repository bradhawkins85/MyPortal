"""Run the real patch job with pre and post scripts; Chocolatey, restarts and Windows Update are mocked."""
import base64
import json
import os
import subprocess
from datetime import datetime

import pytest

from tests.test_rmm_patch_script import POWERSHELL, _patch_script_text

pytestmark = pytest.mark.skipif(not POWERSHELL, reason='Requires PowerShell; Windows calls are mocked')

LOG = "Add-Content -LiteralPath $env:TEST_ORDER_LOG -Value "


def _item(phase, content, *, package='testapp', kind='chocolatey', on_failure='skip', timeout=60, error=None, name=None):
    return {'phase': phase, 'name': name or f'{phase}.ps1', 'policy': f'Policy {package}', 'kind': kind,
            'package_id': package, 'timeout_seconds': timeout, 'on_failure': on_failure, 'content': content, 'error': error}


def _run(tmp_path, items, *, values=None, pending=False, choco_exit=0, broken_choco=False, reboot='never',
         packages=('testapp',), ignore_reboots=()):
    order = tmp_path / 'order.txt'
    fake = tmp_path / 'choco.ps1'
    fake.write_text('''
$global:LASTEXITCODE = 0
switch ($args[0]) {
    '--version' { if ($env:TEST_BROKEN_CHOCO) { $global:LASTEXITCODE = 9 } else { '2.3.0' } }
    'list' { foreach ($id in $env:TEST_PACKAGES.Split(',')) { "$id|1.0" } }
    'search' { "$($args[1])|2.0" }
    default { Add-Content -LiteralPath $env:TEST_ORDER_LOG -Value "patch $($args[1])"; $global:LASTEXITCODE = [int]$env:TEST_CHOCO_EXIT }
}
''', encoding='utf-8')
    harness = tmp_path / 'harness.ps1'
    sent = base64.b64encode(json.dumps(items).encode()).decode()
    # Test-Path and the registry are mocked; the script's own files are not looked up through them.
    harness.write_text(r'''
function Sync-ChocolateySources { param($sources); $script:choco = $env:TEST_CHOCO }
function Test-Path { param($Path); ($env:TEST_PENDING -eq '1') -and ($Path -like '*RebootPending') }
function Get-ItemProperty { param($Path, $Name, $ErrorAction) }
function Get-MyPortalUpdateBlocks { @() }
function shutdown.exe { Add-Content -LiteralPath $env:TEST_ORDER_LOG -Value 'restart'; $global:LASTEXITCODE = 0 }
function New-Object {
    param([Parameter(Position = 0)]$TypeName, [Parameter(Position = 1)]$ArgumentList, $ComObject)
    if ($ComObject) { return [pscustomobject]@{ IsBusy = $false } }
    Microsoft.PowerShell.Utility\New-Object -TypeName $TypeName -ArgumentList $ArgumentList
}
''' + f"$myPortalPatchScripts = '{sent}'\n" + _patch_script_text(), encoding='utf-8')
    hour = datetime.now().hour  # active hours well away from now
    plan = {'sources': [{'name': 'company', 'enabled': True, 'priority': 1}], 'windows': None,
            'apps': [{'package_id': package, 'display_name': '', 'install_missing': False,
                      'ignore_pending_reboots': package in ignore_reboots} for package in packages],
            'reboot': {'reboot_mode': reboot, 'active_start': (hour + 10) % 24, 'active_end': (hour + 11) % 24, 'reboot_delay_minutes': 5}}
    result = subprocess.run(
        [POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(harness)], cwd=tmp_path,
        env={**os.environ, 'TEST_CHOCO': str(fake), 'TEST_ORDER_LOG': str(order), 'TEST_PENDING': '1' if pending else '0',
             'TEST_PACKAGES': ','.join(packages), 'TEST_CHOCO_EXIT': str(choco_exit),
             'TEST_BROKEN_CHOCO': '1' if broken_choco else '', 'MYPORTAL_PATCH_PLAN': json.dumps(plan),
             'MYPORTAL_PATCH_SCRIPT_VALUES': json.dumps(values or [{'parameters': {}, 'env': {}} for _ in items])},
        capture_output=True, text=True, timeout=60)
    assert not list(tmp_path.glob('patch-script-*')), 'script files and their values are removed'
    return result, order.read_text(encoding='utf-8-sig').splitlines() if order.exists() else []


POST = LOG + '"post $env:MYPORTAL_PATCH_RESULT reboot=$env:MYPORTAL_PATCH_REBOOT_REQUIRED"'


def test_scripts_run_around_patching_with_their_values_and_streamed_output(tmp_path):
    pre = ('param([string]$Service, [switch]$Force, [string[]]$Names, [int]$Count)\n'
           + LOG + '"pre $Service $Force $($Names -join \'+\') $($Count + 1) $env:API_KEY $env:MYPORTAL_PATCH_PHASE"\n'
           + LOG + '"plan=[$env:MYPORTAL_PATCH_PLAN] values=[$env:MYPORTAL_PATCH_SCRIPT_VALUES]"\n'
           "Write-Output '##myportal[asset.Backup]=done ✓'\n[Console]::Error.WriteLine('a warning')")
    result, order = _run(tmp_path, [_item('pre', pre), _item('post', POST)], values=[
        {'parameters': {'Service': "it's $fine", 'Force': True, 'Names': ['a'], 'Count': 2}, 'env': {'API_KEY': 'k"1'}},
        {'parameters': {}, 'env': {}}])
    assert result.returncode == 0, result.stdout + result.stderr
    assert order == ['pre it\'s $fine True a 3 k"1 pre', 'plan=[] values=[]', 'patch testapp', 'post success reboot=false']
    assert '##myportal[asset.Backup]=done ✓' in result.stdout and 'a warning' in result.stdout


@pytest.mark.parametrize('content,reason', [
    ('exit 3', 'It returned exit code 3.'), ("throw 'backup failed'", 'It returned exit code 1.')])
def test_failed_pre_script_skips_only_its_own_policy(tmp_path, content, reason):
    items = [_item('pre', content), _item('post', POST), _item('pre', LOG + "'pre other'", package='other')]
    result, order = _run(tmp_path, items, packages=('testapp', 'other'))
    assert result.returncode == 1
    assert order == ['pre other', 'patch other', 'post skipped reboot=false']
    assert reason in result.stdout and 'Skipped the updates of Policy testapp' in result.stdout


def test_failed_pre_script_can_patch_anyway(tmp_path):
    result, order = _run(tmp_path, [_item('pre', 'exit 3', on_failure='continue'), _item('post', POST)])
    assert result.returncode == 1 and order == ['patch testapp', 'post success reboot=false']


def test_unavailable_script_counts_as_failed(tmp_path):
    result, order = _run(tmp_path, [_item('pre', '', error='The script is no longer available.')])
    assert result.returncode == 1 and order == []
    assert 'Pre-patch script failed: pre.ps1. The script is no longer available.' in result.stdout


@pytest.mark.parametrize('failure', [{'choco_exit': 5}, {'broken_choco': True}])
def test_post_script_runs_once_even_when_patching_fails(tmp_path, failure):
    result, order = _run(tmp_path, [_item('post', POST)], **failure)
    assert result.returncode != 0
    assert [line for line in order if line.startswith('post')] == ['post failed reboot=false']


def test_script_is_stopped_at_its_time_limit(tmp_path):
    result, order = _run(tmp_path, [_item('pre', "Write-Output 'started'\nStart-Sleep -Seconds 40", timeout=4)])
    assert result.returncode == 1 and order == []
    assert 'started' in result.stdout and 'reached its time limit' in result.stdout


def test_scripts_wait_with_their_updates_for_a_pending_restart(tmp_path):
    items = [_item('pre', LOG + "'pre testapp'"), _item('pre', LOG + "'pre other'", package='other')]
    result, order = _run(tmp_path, items, pending=True)
    assert result.returncode == 0 and order == [] and 'Installation deferred' in result.stdout
    result, order = _run(tmp_path, items, pending=True, packages=('testapp', 'other'), ignore_reboots=('other',))
    assert result.returncode == 0 and order == ['pre other', 'patch other']


@pytest.mark.parametrize('content,expected', [
    (POST, ['patch testapp', 'post success reboot=true', 'restart']), ('exit 1', ['patch testapp'])])
def test_restart_waits_for_the_post_script(tmp_path, content, expected):
    result, order = _run(tmp_path, [_item('post', content)], choco_exit=3010, reboot='always')
    assert order == expected, result.stdout + result.stderr
    assert ('Reboot deferred: a policy script failed' in result.stdout) == (expected[-1] != 'restart')
