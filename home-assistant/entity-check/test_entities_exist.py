"""Live check: every entity, device and notify target the packages, UI automations and
dashboard name still exists (and is enabled) in Home Assistant. On 9 Nov the bathroom door
sensor's entity had been renamed (to binary_sensor.bathroom_bathroom_door_opening) while
vacuum.yaml still named the old one, so every calendar clean said "The bathroom door sensor
isn't reporting" and skipped the bathroom, and shower detection stopped. The runtime tests
make their own fake entities, so they cannot see a rename; this compares the config with the
live system.

From the Mac it checks the local files and live dashboard over SSH. With --server it runs
inside the Home Assistant container on the installed files (/config/packages, /config/automations.yaml
and live Lovelace), using HA_TOKEN: the server runs it that way every night at 21:07 through
nightly-entity-check.sh, which alerts the ntfy topic when it fails. --packages DIR checks
only the package files in another folder (used by tests)."""
import argparse
import json
import re
from pathlib import Path

PACKAGES = ['bedroom_simple.yaml', 'house.yaml', 'vacuum.yaml']
DOMAINS = ('binary_sensor|sensor|switch|light|input_boolean|input_select|input_number|input_text|'
           'input_datetime|input_button|media_player|vacuum|calendar|person|zone|select|number|'
           'button|weather|remote|counter|timer|device_tracker|image|update|script|automation|'
           'event|tts')
NAME = re.compile(rf'(?<!\.)\b(?:{DOMAINS})\.[a-z0-9_]+\b')
NOTIFY = re.compile(r'(?<!\.)\bnotify\.mobile_app_[a-z0-9_]+\b')
DEVICE_ID = re.compile(r'^\s*-?\s*device_id:\s*([0-9a-f]{32})\s*$')
# Lines naming a built-in service action rather than a custom script entity.
ACTION = re.compile(r'^\s*-?\s*(action|service):\s*(?!script\.(?!turn_on\b|turn_off\b|reload\b|toggle\b)[a-z0-9_]+\b)')
IGNORED_NAMES = {
    'script.turn_on', 'script.turn_off', 'script.reload', 'script.toggle',
    # Jinja calendar/event loop variables (e.g. `event.start`, `event.summary`).
    'event.start', 'event.end', 'event.summary', 'event.description', 'event.location',
    'event.data', 'event.time_fired', 'event.event_type',
}


def known_from_mac(include_dashboard):
    from ha_client import request
    known = {s['entity_id'] for s in request('rest', path='states')}
    registry = request('ws', message={'type': 'config/entity_registry/list'})['result']
    known |= {r['entity_id'] for r in registry if not r.get('disabled_by')}
    devices = {d['id'] for d in request('ws', message={'type': 'config/device_registry/list'})['result']
               if not d.get('disabled_by')}
    services = {f"{d['domain']}.{srv}" for d in request('rest', path='services') for srv in d.get('services', {})}
    lovelace = (request('ws', message={'type': 'lovelace/config', 'url_path': 'bedroom-lights'})['result']
                if include_dashboard else None)
    return known, devices, services, lovelace


def known_from_container(include_dashboard):
    import asyncio
    import os
    import urllib.request
    import aiohttp
    token = os.environ['HA_TOKEN']
    headers = {'Authorization': 'Bearer ' + token}
    with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8123/api/states', headers=headers), timeout=60) as resp:
        known = {s['entity_id'] for s in json.load(resp)}
    with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8123/api/services', headers=headers), timeout=60) as resp:
        services = {f"{d['domain']}.{srv}" for d in json.load(resp) for srv in d.get('services', {})}

    async def ws_fetch():
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect('http://127.0.0.1:8123/api/websocket', max_msg_size=0) as ws:
                await ws.receive_json()
                await ws.send_json({'type': 'auth', 'access_token': token})
                assert (await ws.receive_json())['type'] == 'auth_ok', 'HA_TOKEN was rejected'
                await ws.send_json({'id': 1, 'type': 'config/entity_registry/list'})
                ent_res = await ws.receive_json()
                assert ent_res.get('success'), ent_res
                await ws.send_json({'id': 2, 'type': 'config/device_registry/list'})
                dev_res = await ws.receive_json()
                assert dev_res.get('success'), dev_res
                lovelace = None
                if include_dashboard:
                    await ws.send_json({'id': 3, 'type': 'lovelace/config', 'url_path': 'bedroom-lights'})
                    ll_res = await ws.receive_json()
                    assert ll_res.get('success'), ll_res
                    lovelace = ll_res['result']
                return (
                    {r['entity_id'] for r in ent_res['result'] if not r.get('disabled_by')},
                    {d['id'] for d in dev_res['result'] if not d.get('disabled_by')},
                    lovelace,
                )

    reg_entities, devices, lovelace = asyncio.run(asyncio.wait_for(ws_fetch(), 60))
    return known | reg_entities, devices, services, lovelace


arguments = argparse.ArgumentParser()
arguments.add_argument('--server', action='store_true')
arguments.add_argument('--packages', type=Path)
options = arguments.parse_args()
full_check = options.packages is None
folder = options.packages or (Path('/config/packages') if options.server else Path(__file__).parent)
known, devices, services, lovelace = (
    known_from_container(full_check) if options.server else known_from_mac(full_check)
)

files_to_scan = [(package, folder / package) for package in PACKAGES]
if full_check:
    auto_path = Path('/config/automations.yaml') if options.server else Path(__file__).parent / 'automations.yaml'
    if auto_path.exists():
        files_to_scan.append(('automations.yaml', auto_path))

missing = {}
for label, path in files_to_scan:
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if line.lstrip().startswith('#'):
            continue
        dev_match = DEVICE_ID.match(line)
        if dev_match and dev_match.group(1) not in devices:
            missing.setdefault(f'device_id:{dev_match.group(1)}', []).append(f'{label}:{number}')
        for notify_target in NOTIFY.findall(line):
            if notify_target not in services:
                missing.setdefault(notify_target, []).append(f'{label}:{number}')
        if ACTION.match(line):
            continue
        for name in NAME.findall(line):
            if name in IGNORED_NAMES:
                continue
            if name not in known:
                missing.setdefault(name, []).append(f'{label}:{number}')

if lovelace is not None:
    def scan_dashboard(node):
        if isinstance(node, dict):
            for key in ('entity', 'camera'):
                val = node.get(key)
                if isinstance(val, str) and NAME.fullmatch(val) and val not in known:
                    missing.setdefault(val, []).append('dashboard:bedroom-lights')
            if isinstance(node.get('entities'), list):
                for item in node['entities']:
                    if isinstance(item, str) and NAME.fullmatch(item) and item not in known:
                        missing.setdefault(item, []).append('dashboard:bedroom-lights')
            for act_key in ('perform_action', 'service'):
                act = node.get(act_key)
                if isinstance(act, str) and '.' in act:
                    if act.startswith('script.') and act not in IGNORED_NAMES and act not in known:
                        missing.setdefault(act, []).append('dashboard:bedroom-lights')
                    elif act not in services:
                        missing.setdefault(f'service:{act}', []).append('dashboard:bedroom-lights')
            target = node.get('target')
            if isinstance(target, dict) and 'entity_id' in target:
                ent_ids = target['entity_id']
                for ent in (ent_ids if isinstance(ent_ids, list) else [ent_ids]):
                    if isinstance(ent, str) and NAME.fullmatch(ent) and ent not in known:
                        missing.setdefault(ent, []).append('dashboard:bedroom-lights')
            if isinstance(node.get('content'), str):
                for name in NAME.findall(node['content']):
                    if name not in IGNORED_NAMES and name not in known:
                        missing.setdefault(name, []).append('dashboard:bedroom-lights')
            for child in node.values():
                scan_dashboard(child)
        elif isinstance(node, list):
            for item in node:
                scan_dashboard(item)
    scan_dashboard(lovelace)

for name, where in sorted(missing.items()):
    print(f'MISSING {name}  ({", ".join(where[:4])}{" ..." if len(where) > 4 else ""})')
assert not missing, f'{len(missing)} entities/devices named in config do not exist'
print('PASS every entity, device and notify target in config exists in Home Assistant')
