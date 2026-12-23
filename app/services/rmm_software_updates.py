"""One-off Chocolatey application jobs through patch run history.

* inventory-verified upgrades of one installed application (:func:`queue`)
* package actions pushed from the asset page or
  Script automation (:func:`queue_apps`), without writing a script
"""

from __future__ import annotations

import hashlib
import json
from app.repositories import chocolatey_catalog as catalog_repo, rmm as rmm_repo, rmm_inventory as inventory_repo
from app.security.encryption import encrypt_secret
from app.services import chocolatey_catalog as catalog, chocolatey_sources as sources, rmm_patching as patch, rmm_scripts
from app.services.rmm_scripts import RunRequestError


MAX_PUSH_PACKAGES = 20
MODES = {'install', 'upgrade', 'uninstall'}


def _windows(agent: dict) -> bool:
    return agent.get('status') == 'active' and str(agent.get('os') or '').lower() == 'windows'


async def upgrade_for(agent: dict, name: str) -> dict | None:
    if not _windows(agent):
        return None
    installed = [item for item in await inventory_repo.list_software(int(agent['id']))
                 if item['name'] == name and item.get('source') not in {'user', 'store'}]
    if len(installed) != 1:
        return None
    package = await catalog.match(name)
    if package is None:
        return None
    current, latest = catalog.version_key(installed[0].get('version') or ''), catalog.version_key(package['version'])
    return {**package, 'display_name': name, 'installed_version': installed[0].get('version'),
            'can_upgrade': current is not None and latest is not None and current < latest}


async def queue(agent: dict, name: str, user_id: int) -> int:
    app = await upgrade_for(agent, name)
    if not app or not app['can_upgrade']:
        raise RunRequestError({'software': 'This application has no verified newer Chocolatey version.'})
    config = {'manual_upgrade': {'name': name, 'package_id': app['package_id']},
              'apps': [{'package_id': app['package_id'], 'display_name': name, 'install_missing': False}],
              'windows': None, 'reboot': {'reboot_mode': 'never'},
              'sources': await sources.for_company(int(agent['company_id']), secrets=True)}
    if not any(s['enabled'] for s in config['sources']):
        raise RunRequestError({'sources': 'Enable a Chocolatey source for this company first.'})
    content = patch.script_content()
    script = {'id': None, 'name': f'Upgrade {name}', 'path': 'builtin/patch.ps1', 'language': 'powershell',
              'content_sha256': hashlib.sha256(content.encode()).hexdigest()}
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise RunRequestError({'device': problem})
    run_id = await rmm_repo.create_run(script=script, content=content, agent_id=int(agent['id']),
        company_id=int(agent['company_id']), asset_id=agent.get('asset_id'), requested_by_user_id=user_id,
        inputs=[{'key': 'application', 'label': 'Application', 'value': name}],
        payload_encrypted=encrypt_secret(json.dumps({'env': {'MYPORTAL_PATCH_PLAN': json.dumps(config)}})),
        timeout_seconds=7200, expires_at=patch.utcnow() + rmm_scripts.QUEUE_LIFETIME, run_source='patch')
    rmm_scripts.notify_agent(int(agent['id']))
    return run_id


async def is_current(agent: dict, config: dict) -> bool:
    manual = config['manual_upgrade']
    app = await upgrade_for(agent, manual['name'])
    return bool(app and app['can_upgrade'] and app['package_id'] == manual['package_id']
                and config.get('apps') == [{'package_id': app['package_id'], 'display_name': manual['name'], 'install_missing': False}]
                and config.get('windows') is None and config.get('reboot') == {'reboot_mode': 'never'})


def package_ids(values) -> list[str]:
    """Validated, de-duplicated Chocolatey package IDs, in the order given."""
    ids = list(dict.fromkeys(str(value or '').strip().lower() for value in values or []))
    if not ids or any(not patch.PACKAGE.fullmatch(value) for value in ids):
        raise RunRequestError({'package_id': 'Enter exact Chocolatey package IDs, such as googlechrome.'})
    if len(ids) > MAX_PUSH_PACKAGES:
        raise RunRequestError({'package_id': f'Choose up to {MAX_PUSH_PACKAGES} applications at a time.'})
    return ids


def package_version(value, ids: list[str], mode: str) -> str | None:
    """A validated version to pin, or ``None`` to use the newest stable version.

    Like ``choco install <id> --version=<version>``, one version applies to one
    package, and only to install and upgrade.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise RunRequestError({'version': 'Enter the version as text, such as 13.1.4413.46.'})
    version = value.strip()
    if not version:
        return None
    if not patch.VERSION.fullmatch(version):
        raise RunRequestError({'version': 'Enter a Chocolatey version, such as 13.1.4413.46.'})
    if mode == 'uninstall':
        raise RunRequestError({'version': 'Leave the version empty to uninstall.'})
    if len(ids) != 1:
        raise RunRequestError({'version': 'Choose one application to install a specific version.'})
    return version


async def plan_apps(agent: dict, ids: list[str], mode: str) -> list[dict]:
    """The patch plan's apps for one device.

    Inventory names are kept for run history, but a stale portal inventory must
    not prevent an explicit action. Chocolatey's local state decides whether
    an upgrade or uninstall applies.
    """
    installed = [item['name'] for item in await inventory_repo.list_software(int(agent['id']))
                 if item.get('source') not in {'user', 'store'}]
    apps = []
    for package_id in ids:
        stored = await catalog_repo.get_package(package_id)
        known = {name.casefold() for name in (stored or {}).get('names', [])}
        on_device = sorted({name for name in installed if name.casefold() in known})
        if on_device:
            apps.append({'package_id': package_id, 'display_name': on_device[0], 'install_missing': mode == 'install'})
        else:
            # A name no registry entry uses, so only Chocolatey's own records decide.
            apps.append({'package_id': package_id, 'display_name': (stored or {}).get('title') or package_id,
                         'install_missing': mode == 'install'})
    return apps


async def queue_apps(agent: dict, ids: list[str], mode: str, user_id: int | None, *,
                     onboarding_run_id: int | None = None, force: bool = False,
                     ignore_pending_reboots: bool = True,
                     ignore_checksums: bool = False, version: str | None = None) -> int | None:
    """Queue one package action; ``None`` when nothing applies.

    ``version`` pins one package to that Chocolatey version instead of the
    newest stable one, allowing a downgrade.

    Jobs wait and execute in the ordinary script queue, including when another
    patch job is queued or running on the device.
    An onboarding step's job waits as long as a script step would and lets the
    onboarding sequence notify the device once it has moved on.
    """
    if mode not in MODES:
        raise RunRequestError({'mode': 'Choose install, upgrade or uninstall.'})
    if not all(isinstance(value, bool) for value in (force, ignore_pending_reboots, ignore_checksums)):
        raise RunRequestError({'options': 'Force, ignore pending reboots and ignore checksums must be true or false.'})
    ids = package_ids(ids)
    version = package_version(version, ids, mode)
    if not _windows(agent):
        raise RunRequestError({'device': 'Chocolatey apps need an active Windows device.'})
    apps = await plan_apps(agent, ids, mode)
    if not apps:
        return None
    config = {'manual_apps': {'mode': mode, 'package_ids': ids, 'force': force,
                              'ignore_pending_reboots': ignore_pending_reboots,
                              'ignore_checksums': ignore_checksums}, 'apps': apps,
              'windows': None, 'reboot': {'reboot_mode': 'never'},
              'sources': await sources.for_company(int(agent['company_id']), secrets=True)}
    if version:
        # Stored only when set, so jobs queued before versions existed stay valid.
        config['manual_apps']['version'] = version
    if mode != 'uninstall' and not any(s['enabled'] for s in config['sources']):
        raise RunRequestError({'sources': 'Enable a Chocolatey source for this company first.'})
    content = patch.script_content()
    label = ', '.join(app['package_id'] for app in apps)
    name = f'{mode.title()} {label}{f" {version}" if version else ""}'[:255]
    script = {'id': None, 'name': name, 'path': 'builtin/patch.ps1', 'language': 'powershell',
              'content_sha256': hashlib.sha256(content.encode()).hexdigest()}
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise RunRequestError({'device': problem})
    run_id = await rmm_repo.create_run(script=script, content=content, agent_id=int(agent['id']),
        company_id=int(agent['company_id']), asset_id=agent.get('asset_id'), requested_by_user_id=user_id,
        inputs=[{'key': 'applications', 'label': 'Applications', 'value': label},
                {'key': 'mode', 'label': 'Action', 'value': mode.title()},
                {'key': 'version', 'label': 'Version', 'value': version or 'Latest'},
                {'key': 'force', 'label': 'Force', 'value': 'Yes' if force else 'No'},
                {'key': 'ignore_pending_reboots', 'label': 'Ignore pending reboots',
                 'value': 'Yes' if ignore_pending_reboots else 'No'},
                {'key': 'ignore_checksums', 'label': 'Ignore checksums',
                 'value': 'Yes' if ignore_checksums else 'No'}],
        payload_encrypted=encrypt_secret(json.dumps({'env': {'MYPORTAL_PATCH_PLAN': json.dumps(config)}})),
        timeout_seconds=7200, run_source='patch', onboarding_run_id=onboarding_run_id,
        expires_at=patch.utcnow() + rmm_scripts.QUEUE_LIFETIME)
    if onboarding_run_id is None:
        rmm_scripts.notify_agent(int(agent['id']))
    return run_id
