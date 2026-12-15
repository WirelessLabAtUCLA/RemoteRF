"""Operator integration configuration, separate from RPC data.

A missing config is disabled. Malformed optional adapter metadata cannot break
raw UHD/Pluto; ownership/recovery ambiguity must still prevent native acquisition.
Only explicit, serial-addressed single USRPs and lab-local PoE ADALM-Plutos are
eligible in this release.
"""
from dataclasses import dataclass, field
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import re

from ..drivers.adalm_pluto.lockout_keys import ALL_LOCKOUT_KEYS, parse_lockouts
from .contract import freeze_device_limits
from .ownership import _unique_object
from .payload import IntegrationError, RESERVED_KEYS, object_data
from .registry import Manifest, Registry

_MAX_CONFIG_FILE_BYTES = 384 * 1024

_PLUTO_HEX_SERIAL = re.compile(r'[0-9A-Fa-f]{1,64}')
_PLUTO_BASE_INIT_KEYS = frozenset({'serial', 'poe', 'ip', 'poe_port', 'poe_switch', 'poe_user', 'multi_tap'})
_PLUTO_ALLOWED_INIT_KEYS = _PLUTO_BASE_INIT_KEYS | ALL_LOCKOUT_KEYS
_PLUTO_STR_OPTIONS = ('poe_switch', 'poe_user')


def _valid_ipv4(value):
    if type(value) is not str:
        return None
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        return None
    return str(addr) if str(addr) == value else None


def _extract_uri_ipv4(value):
    if type(value) is not str:
        return None
    text = value.strip()
    if text.startswith('ip:'):
        text = text[3:]
    host = text.partition(':')[0]
    return _valid_ipv4(host)


def _record_serial_lower(record):
    init = record.get('INIT') if isinstance(record, dict) else None
    if not isinstance(init, dict):
        return None
    serial = init.get('serial')
    if type(serial) is str and serial.strip():
        return serial.strip().lower()
    return None


def _record_ipv4s(record):
    init = record.get('INIT') if isinstance(record, dict) else None
    if not isinstance(init, dict):
        return set()
    found = set()
    for key in ('ip', 'addr'):
        addr = _valid_ipv4(init.get(key))
        if addr is not None:
            found.add(addr)
    for key in ('sdr_uri', 'phaser_uri', 'uri'):
        addr = _extract_uri_ipv4(init.get(key))
        if addr is not None:
            found.add(addr)
    return found


def _entry_device_type(row):
    dtype = row.get('device_type')
    if dtype:
        return dtype
    physical = str(row.get('physical_id') or '')
    return 'adalm_pluto' if physical.startswith('adalm_pluto:') else 'usrp'


def read_object(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise IntegrationError('payload_limit', 'operator configuration exceeds its budget')
    try:
        return object_data(json.loads(raw, object_pairs_hook=_unique_object))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise IntegrationError('invalid_configuration', 'invalid operator configuration') from exc


def _read_config_object(path):
    """Read integrations.json with room for 64 x 4096 B adapter_options plus 64 KiB base config."""
    with Path(path).open('rb') as stream:
        raw = stream.read(_MAX_CONFIG_FILE_BYTES + 1)
    if len(raw) > _MAX_CONFIG_FILE_BYTES:
        raise IntegrationError('payload_limit', 'operator configuration exceeds its budget')
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise IntegrationError('invalid_configuration', 'invalid operator configuration') from exc
    if type(parsed) is not dict:
        raise IntegrationError('invalid_payload', 'integration parameters must be an object')
    raw_adapter_options = parsed.pop('adapter_options', {})
    return object_data(parsed), raw_adapter_options


def inventory_serial(record):
    """Reject broad discovery, address/composite/custom selectors, even aliases."""
    init = record.get('INIT') or {}
    if (record.get('TYPE') != 'usrp' or type(init) is not dict or 'serial' not in init
            or set(init) - {'serial', 'type', 'profile'}
            or any(type(init[key]) is not str or not re.fullmatch(r'[A-Za-z0-9_]{1,64}', init[key])
                   for key in ('type', 'profile') if key in init)):
        return None
    serial = init['serial']
    return serial if type(serial) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', serial) else None


def inventory_pluto(record):
    """Return normalized identity/context for a qualifying lab-local PoE Pluto, else None."""
    if not isinstance(record, dict) or record.get('TYPE') != 'adalm_pluto':
        return None
    init = record.get('INIT')
    if type(init) is not dict or set(init) - _PLUTO_ALLOWED_INIT_KEYS:
        return None
    if type(init.get('poe')) is not bool or init['poe'] is not True:
        return None
    serial = init.get('serial')
    if type(serial) is not str or not _PLUTO_HEX_SERIAL.fullmatch(serial):
        return None
    ip = _valid_ipv4(init.get('ip'))
    if ip is None:
        return None
    poe_port = init.get('poe_port')
    if type(poe_port) is not str or not 1 <= len(poe_port) <= 128 or poe_port.strip() != poe_port:
        return None
    for key in _PLUTO_STR_OPTIONS:
        if key in init:
            val = init[key]
            if type(val) is not str or not 1 <= len(val) <= 128 or val.strip() != val:
                return None
    if 'multi_tap' in init and type(init['multi_tap']) is not bool:
        return None
    try:
        lockouts = parse_lockouts(init)
    except ValueError:
        return None
    serial_lower = serial.lower()
    return {
        'device_type': 'adalm_pluto',
        'serial': serial_lower,
        'ip': ip,
        'physical_id': f'adalm_pluto:serial:{serial_lower}',
        'selector': {'serial': serial_lower, 'uri': f'ip:{ip}'},
        'device_limits': freeze_device_limits(lockouts),
    }


def lenient_pluto_poe(record):
    """Extract lenient PoE power-off identity for an adalm_pluto record, else None.

    Ignores unrelated init keys and lockout parse errors so startup/shutdown
    safe-park can still cut PoE power when devices.yml was edited after a crash.
    """
    if not isinstance(record, dict):
        return None
    dtype = str(record.get('TYPE') or record.get('device_type') or '').strip().lower()
    if dtype != 'adalm_pluto':
        return None
    init = record.get('INIT') if 'INIT' in record else record.get('init')
    if not isinstance(init, dict):
        return None
    raw_port = init.get('poe_port')
    if type(raw_port) is not str or not raw_port.strip():
        return None
    port = raw_port.strip()
    raw_serial = init.get('serial')
    serial = raw_serial.strip().lower() if type(raw_serial) is str and raw_serial.strip() else None
    ips = _record_ipv4s({'INIT': init})
    switch = str(init.get('poe_switch') or '192.168.88.1').strip() or '192.168.88.1'
    return {
        'init': dict(init),
        'serial': serial,
        'ips': ips,
        'poe_port': port,
        'poe_switch': switch,
    }


def scope_id(physical_id, session_id, generation, request_key=''):
    return sha256(json.dumps([physical_id, session_id, generation, request_key]).encode()).hexdigest()


@dataclass
class Configuration:
    registry: Registry = field(default_factory=lambda: Registry([]))
    enabled: bool = False
    devices: dict = field(default_factory=dict)
    cgroup_root: Path | None = None
    errors: tuple = ()
    limits: dict = field(default_factory=dict)
    timeouts: dict = field(default_factory=dict)
    user_code: frozenset = frozenset()
    adapter_options: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path):
        path = Path(path)
        if not path.exists():
            return cls()
        raw, raw_adapter_options = _read_config_object(path)
        if (set(raw) - {'version', 'enabled', 'manifests', 'devices', 'cgroup_root', 'limits', 'user_code'}
                or type(raw.get('version')) is not int or raw['version'] != 1
                or type(raw.get('enabled', False)) is not bool):
            raise IntegrationError('invalid_configuration', 'invalid integration deployment configuration')
        manifests, errors = [], []
        paths = raw.get('manifests', [])
        if type(paths) is not list or len(paths) > 64:
            raise IntegrationError('invalid_configuration', 'invalid manifest paths')
        for entry in paths:
            if type(entry) is not str or not entry:
                raise IntegrationError('invalid_configuration', 'invalid manifest path')
            try:
                manifests.append(Manifest.from_file(path.parent / entry))
            except (OSError, IntegrationError):
                errors.append('adapter_metadata_unavailable')
        declared = {m.integration_id for m in manifests}
        devices, enabled = {}, {}
        rows = raw.get('devices', {})
        if type(rows) is not dict or len(rows) > 64:
            raise IntegrationError('invalid_configuration', 'invalid device configuration')
        for gid, row in rows.items():
            if (not re.fullmatch(r'(?:0|[1-9][0-9]{0,17})', gid) or type(row) is not dict
                    or not {'serial', 'integrations'} <= set(row) <= {'device_type', 'serial', 'integrations'}):
                raise IntegrationError('invalid_configuration', 'invalid device declaration')
            device_type = row.get('device_type', 'usrp')
            if type(device_type) is not str or device_type not in {'usrp', 'adalm_pluto'}:
                raise IntegrationError('invalid_configuration', 'invalid device type')
            if device_type == 'usrp':
                serial = inventory_serial({'TYPE': 'usrp', 'INIT': {'serial': row['serial']}})
                physical_id = f'usrp:serial:{serial}' if serial is not None else None
            else:
                raw_serial = row['serial']
                serial = raw_serial.lower() if type(raw_serial) is str and _PLUTO_HEX_SERIAL.fullmatch(raw_serial) else None
                physical_id = f'adalm_pluto:serial:{serial}' if serial is not None else None
            ids = row['integrations']
            if (serial is None or type(ids) is not list or len(ids) > 64
                    or any(type(i) is not str for i in ids)):
                raise IntegrationError('invalid_configuration', 'invalid device selector')
            devices[int(gid)] = {'device_type': device_type, 'serial': serial, 'physical_id': physical_id}
            enabled[gid] = [i for i in ids if i in declared]
            if any(i not in declared for i in ids):
                errors.append('adapter_metadata_unavailable')
        cgroup = raw.get('cgroup_root')
        if cgroup is not None and (type(cgroup) is not str or not Path(cgroup).is_absolute()):
            raise IntegrationError('invalid_configuration', 'cgroup_root must be an absolute operator path')
        rows = raw.get('limits', {})
        if type(rows) is not dict or len(rows) > 64:
            raise IntegrationError('invalid_configuration', 'invalid resource limits')
        limits, timeouts = {}, {}
        timeout_keys = ('start_timeout_s', 'action_timeout_s', 'stop_timeout_s')
        for integration_id, row in rows.items():
            if (type(row) is not dict or set(row) - {'memory_mib', 'max_pids', *timeout_keys}
                    or any(type(row[key]) is not int for key in row)
                    or not 16 <= row.get('memory_mib', 16) <= 65536
                    or not 1 <= row.get('max_pids', 1) <= 4096
                    or any(not 1 <= row.get(key, 30) <= 600 for key in timeout_keys)):
                raise IntegrationError('invalid_configuration', 'invalid resource limits')
            if integration_id in declared:
                timeouts[integration_id] = {key: row[key] for key in timeout_keys if key in row}
                # Stored as CgroupSupervisor.create keyword overrides.
                limits[integration_id] = entry = {}
                if 'max_pids' in row:
                    entry['max_pids'] = row['max_pids']
                if 'memory_mib' in row:
                    entry['memory_bytes'] = row['memory_mib'] << 20
        # Operator-only: integrations allowed to run caller-supplied code.
        user_code = raw.get('user_code', [])
        if type(user_code) is not list or len(user_code) > 64 or any(type(i) is not str for i in user_code):
            raise IntegrationError('invalid_configuration', 'invalid user_code integrations')
        if any(i not in declared for i in user_code):
            errors.append('adapter_metadata_unavailable')
        if type(raw_adapter_options) is not dict or len(raw_adapter_options) > 64:
            raise IntegrationError('invalid_configuration', 'invalid adapter_options')
        adapter_options = {}
        for integration_id, row in raw_adapter_options.items():
            if (type(integration_id) is not str or not integration_id
                    or len(integration_id) > 128 or integration_id in RESERVED_KEYS
                    or type(row) is not dict):
                raise IntegrationError('invalid_configuration', 'invalid adapter_options')
            try:
                validated_opts = object_data(row, max_bytes=4096)
            except IntegrationError:
                raise IntegrationError('invalid_configuration', 'invalid adapter_options') from None
            if integration_id in declared:
                adapter_options[integration_id] = validated_opts
        return cls(Registry(manifests, enabled=enabled), raw.get('enabled', False), devices,
                   Path(cgroup) if cgroup else None, tuple(errors), limits, timeouts,
                   frozenset(i for i in user_code if i in declared), adapter_options)

    def physical_mapping(self, records, *, unresolved=()):
        if not self.enabled and not unresolved:
            # A disabled optional package must not impose new radio selectors
            # on existing raw inventories. Durable owners still fail closed.
            return {}
        if not self.devices and not unresolved:
            return {}
        usrp_configured = {row['serial'] for row in self.devices.values() if _entry_device_type(row) == 'usrp'}
        pluto_rows = [row for row in self.devices.values() if _entry_device_type(row) == 'adalm_pluto']
        pluto_configured = {row['serial'].lower() for row in pluto_rows}
        if len(pluto_configured) != len(pluto_rows):
            raise IntegrationError('ambiguous_hardware', 'multiple configured entries reference the same Pluto serial')
        has_usrp = bool(usrp_configured) or any(isinstance(u, str) and u.startswith('usrp:') for u in unresolved)
        pluto_unresolved = {
            u[len('adalm_pluto:serial:'):].lower()
            for u in unresolved
            if isinstance(u, str) and u.startswith('adalm_pluto:serial:')
        }
        pluto_targets = pluto_configured | pluto_unresolved
        has_pluto = bool(pluto_targets) or any(isinstance(u, str) and u.startswith('adalm_pluto:') for u in unresolved)

        mapping = {}
        if has_usrp:
            for gid, row in records.items():
                serial = inventory_serial(row)
                if row.get('TYPE') in {'usrp', 'usrp_phaser'} and serial is None:
                    # A broad/composite selector may overlap any configured radio.
                    raise IntegrationError('ambiguous_hardware', 'integration inventory has an ambiguous radio selector')
                if serial in usrp_configured:
                    mapping[int(gid)] = f'usrp:serial:{serial}'

        if has_pluto:
            serial_gids = {}
            ip_gids = {}
            for gid, row in records.items():
                int_gid = int(gid)
                row_serial = _record_serial_lower(row)
                if row_serial is not None:
                    serial_gids.setdefault(row_serial, set()).add(int_gid)
                for addr in _record_ipv4s(row):
                    ip_gids.setdefault(addr, set()).add(int_gid)

            pluto_matches = {}
            for gid, row in records.items():
                int_gid = int(gid)
                info = inventory_pluto(row)
                if info is not None and info['serial'] in pluto_targets:
                    pluto_matches[int_gid] = info
                    mapping[int_gid] = info['physical_id']

            for target_serial in pluto_targets:
                if len(serial_gids.get(target_serial, ())) > 1:
                    raise IntegrationError('ambiguous_hardware', 'configured Pluto serial is shared across inventory rows')
            for info in pluto_matches.values():
                if len(ip_gids.get(info['ip'], ())) > 1:
                    raise IntegrationError('ambiguous_hardware', 'configured Pluto IP address is shared across inventory rows')

        for gid, row in self.devices.items():
            if mapping.get(gid) != row['physical_id']:
                raise IntegrationError('inventory_changed', 'configured integration radio does not match inventory')
        if set(unresolved) - set(mapping.values()):
            raise IntegrationError('recovery_required', 'unresolved owners are missing from physical inventory')
        return mapping

    def device_contexts(self, records):
        """Return trusted selector and frozen device_limits per configured gid."""
        contexts = {}
        for gid, row in self.devices.items():
            dtype = _entry_device_type(row)
            if dtype == 'usrp':
                contexts[gid] = {
                    'device_type': 'usrp',
                    'selector': {'serial': row['serial']},
                    'device_limits': None,
                }
            elif dtype == 'adalm_pluto':
                rec = records.get(gid)
                if rec is None:
                    rec = records.get(str(gid))
                info = inventory_pluto(rec) if rec is not None else None
                if info is not None and info['physical_id'] == row['physical_id']:
                    contexts[gid] = {
                        'device_type': 'adalm_pluto',
                        'selector': dict(info['selector']),
                        'device_limits': info['device_limits'],
                    }
        return contexts

    def require_enabled(self, gid):
        if not self.enabled:
            raise IntegrationError('integration_disabled', 'application integrations are disabled')
        if int(gid) not in self.devices:
            raise IntegrationError('unsupported_device', 'this physical radio is not configured for integrations')
