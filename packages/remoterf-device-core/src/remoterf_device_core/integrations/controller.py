"""Generic application control for an authenticated local device session.

No method in this module is a reservation/authorization bypass. Dynamic v2
validates the live session and root first. Configuration is operator-owned,
operator enablement is the activation gate, and recovery is local-only.
"""
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
from threading import RLock
import time

from remoterf_device_core.integrations import CONTRACT_VERSION, IntegrationError, object_data
from remoterf_device_core.integrations.payload import MAX_REQUEST_BYTES
from remoterf_device_core.integrations.artifacts import ARTIFACTS, MAX_FETCH_BYTES
from remoterf_device_core.integrations.deployment import (
    Configuration,
    _entry_device_type,
    _record_ipv4s,
    _valid_ipv4,
    inventory_pluto,
    inventory_serial,
    lenient_pluto_poe,
    read_object,
    scope_id,
)
from remoterf_device_core.integrations.ownership import Journal
from remoterf_device_core.integrations.runtime import Runtime
from remoterf_device_core.integrations.supervision import _open_dir
from remoterf_device_core.native_lifetime import submit_cleanup

_log = logging.getLogger(__name__)

_PLUTO_FASTSLOT_FACTORY = 'remoterf_device_core.adapters.pluto_fastslot:create_adapter'
_KNOWN_WORK_TOP_FILES = frozenset({'worker.json', 'ready.json', 'stop'})
_KNOWN_WORK_TOP_TMP = re.compile(r'\.(?:worker\.json|ready\.json|stop)\.[0-9]+\.[0-9]+\.tmp')
_KNOWN_WORK_SUBDIRS = ('jobs', 'results')
_KNOWN_WORK_SUB_FILE = re.compile(r'(?:run-[0-9]{4,}\.json|\.run-[0-9]{4,}\.json\.[0-9]+\.[0-9]+\.tmp)')
_IPV4_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')
_PATH_RE = re.compile(r'(?:(?<=^)|(?<=[\s\'"(=:]))/(?:[\w.\-]+/)*[\w.\-]+')


def _sanitize_validation_message(text):
    cleaned = ' '.join(str(text or 'invalid integration configuration').split())
    cleaned = _IPV4_RE.sub('<redacted>', cleaned)
    cleaned = _PATH_RE.sub('<path>', cleaned)
    cleaned = ''.join(ch for ch in cleaned if 32 <= ord(ch) <= 126).strip()
    return (cleaned or 'invalid integration configuration')[:200]


def _unlink_matching_regular_files(dir_fd, predicate):
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return
    for name in names:
        if not predicate(name):
            continue
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass


def _remove_known_adapter_work_files(work_dir):
    """Remove known bundled-adapter work files without traversing symlinks."""
    try:
        root_fd = _open_dir(work_dir)
    except OSError:
        return
    try:
        _unlink_matching_regular_files(
            root_fd,
            lambda name: name in _KNOWN_WORK_TOP_FILES or _KNOWN_WORK_TOP_TMP.fullmatch(name) is not None,
        )
        for subdir in _KNOWN_WORK_SUBDIRS:
            try:
                sub_fd = _open_dir(subdir, dir_fd=root_fd)
            except OSError:
                continue
            try:
                _unlink_matching_regular_files(
                    sub_fd,
                    lambda name: _KNOWN_WORK_SUB_FILE.fullmatch(name) is not None,
                )
            finally:
                os.close(sub_fd)
            try:
                os.rmdir(subdir, dir_fd=root_fd)
            except OSError:
                pass
        try:
            os.rmdir(ARTIFACTS, dir_fd=root_fd)
        except OSError:
            pass
    finally:
        os.close(root_fd)


def _sweep_stale_work_dirs(work_root, unresolved, *, supervisor_owners=()):
    """Remove stale state/work/<owner>/ directories with no journal or scope owner."""
    if any('resources' not in row for row in unresolved.values()):
        return
    active_owners = {
        row['resources']
        for row in unresolved.values()
        if isinstance(row.get('resources'), str)
    } | set(supervisor_owners)
    try:
        st = os.lstat(work_root)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode):
        return
    try:
        with os.scandir(work_root) as entries:
            stale = [
                Path(entry.path)
                for entry in entries
                if entry.name not in active_owners
                and not entry.is_symlink()
                and entry.is_dir(follow_symlinks=False)
            ]
    except OSError as exc:
        _log.warning('failed to scan stale work directories in %s: %s', work_root, exc)
        return
    for path in stale:
        try:
            shutil.rmtree(path)
        except OSError as exc:
            _log.warning('failed to sweep stale work directory %s: %s', path, exc)


class DeferredScope:
    """No filesystem/process work on RPC; prepare runs after durable ownership."""
    def __init__(self, supervisor, owner_id, work_dir, limits=None, stop_timeout=30.0):
        self.supervisor, self.owner_id, self.work_dir = supervisor, owner_id, work_dir
        self.limits = limits or {}
        self.stop_timeout = stop_timeout
        self.scope = None
        self.attempted = False

    def prepare(self):
        self.attempted = True
        self.work_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        (self.work_dir / ARTIFACTS).mkdir(mode=0o700)
        self.scope = self.supervisor.create(self.owner_id, **self.limits)

    def resources_released(self):
        if not self.attempted:
            return True
        return self.scope is not None and self.scope.resources_released()

    def resource_failure(self):
        # A cache-only trusted watcher hook; preparation and cleanup may be
        # blocked on IO, so this must never acquire their locks or inspect files.
        return self.scope.resource_failure() if self.scope is not None else None

    def close(self):
        if self.scope is not None:
            self.scope.close()
        # Runtime discarded artifacts/ before lease release. Remove only the
        # adapter's own known work files before rmdir; leave any unknown paths
        # for operator review.
        if self.work_dir.exists():
            _remove_known_adapter_work_files(self.work_dir)
            try:
                self.work_dir.rmdir()
            except OSError:
                pass

    def stop_if_prepared(self):
        if self.scope is not None and not self.scope.stop(timeout=self.stop_timeout):
            raise IntegrationError('recovery_required', 'supervised processes did not finish cleanup')

    def __getattr__(self, name):
        if name not in {'launch', 'snapshot', 'stop', 'log_tail'} or self.scope is None:
            raise IntegrationError('resources_unavailable', 'owned process supervision is not ready')
        return getattr(self.scope, name)


def _fields(request, required=(), optional=()):
    request = object_data(request, max_bytes=MAX_REQUEST_BYTES)
    if not set(required) <= set(request) or set(request) - set(required) - set(optional):
        raise IntegrationError('invalid_request', 'integration request fields do not match the method')
    return request


def _text(request, key, limit=128):
    value = request.get(key)
    if type(value) is not str or not 1 <= len(value) <= limit:
        raise IntegrationError('invalid_request', f'{key} must be a bounded nonempty string')
    return value


class Controller:
    def __init__(self, configuration=None, *, state_dir=None, journal=None, supervisor=None,
                 unavailable=None, installed_mapping=None, device_contexts=None,
                 inventory_records=None, config_root=None):
        self.config = configuration or Configuration()
        self.registry = self.config.registry
        self.state_dir = Path(state_dir) if state_dir else None
        self.journal, self.supervisor = journal, supervisor
        self.installed_mapping = dict(installed_mapping or {})
        self.device_contexts = dict(device_contexts or {})
        self.inventory_records = dict(inventory_records) if isinstance(inventory_records, Mapping) else None
        self.config_root = Path(config_root) if config_root else None
        self.unavailable = unavailable
        self._lock = RLock()
        self._runtime = None
        self._bindings = {}  # (session, original generation) -> (binding, scope)
        self._operations = {}  # opaque operation -> binding
        self._starts = {}  # (session, original generation, request key) -> binding
        self._pending_closes = {}  # binding key -> bounded deferred cleanup job
        self._stopping = False

    @staticmethod
    def _session_device_type(session):
        schema = getattr(session, 'schema_v2', None)
        if isinstance(schema, dict) and schema.get('device_type'):
            return str(schema['device_type'])
        return 'usrp'

    def capabilities(self):
        reason = (self.unavailable or (None if self.config.enabled else 'integration_disabled')
                  or (None if self.supervisor and self.journal else 'supervision_unavailable')
                  or ('overloaded' if self._stopping else None))
        return {'contract_version': CONTRACT_VERSION, 'enabled': reason is None, 'reason': reason}

    def validate_inventory(self, records):
        mapping = self.config.physical_mapping(records, unresolved=self.journal.records() if self.journal else ())
        if mapping != self.installed_mapping:
            raise IntegrationError('inventory_changed', 'physical alias mapping changed; drain and restart before reloading')
        if self.device_contexts and self.config.device_contexts(records) != self.device_contexts:
            raise IntegrationError('inventory_changed', 'configured device selector or limits changed; drain and restart before reloading')
        if isinstance(records, Mapping):
            with self._lock:
                self.inventory_records = dict(records)
        return mapping

    def _prevalidate_start(self, integration_id, profile, configuration, *, selector, device_limits):
        """Validate bundled adapter configuration before claiming or releasing the radio."""
        definition = self.registry._definition(integration_id)
        if definition.factory != _PLUTO_FASTSLOT_FACTORY:
            return
        from remoterf_device_core.adapters.pluto_fastslot.validator import (
            validate_configuration,
            validate_selector,
        )

        action_timeout_s = self.config.timeouts.get(integration_id, {}).get('action_timeout_s', 30.0)
        adapter_options = self.config.adapter_options.get(integration_id)
        try:
            validate_selector(selector)
            validate_configuration(
                profile,
                configuration,
                device_limits=device_limits,
                action_timeout_s=action_timeout_s,
                adapter_options=adapter_options,
                check_start_at_clock=False,
            )
        except IntegrationError as exc:
            raise IntegrationError(exc.code, _sanitize_validation_message(str(exc))) from None
        except ValueError as exc:
            raise IntegrationError('invalid_configuration', _sanitize_validation_message(str(exc))) from None

    def _reap(self):
        with self._lock:
            if self._runtime is None:
                return
            for key, (binding, scope) in list(self._bindings.items()):
                job = self._pending_closes.get(key)
                if job is None:
                    if binding.authority() or not self._runtime.drained(binding):
                        continue
                    if any(not op['released'] for op in self._runtime.operations(binding)):
                        continue
                    try:
                        job = submit_cleanup(lambda: True, scope.close)
                    except Exception:
                        # No cleanup was admitted. Retain ownership/bookkeeping
                        # for a later bounded retry; discovery remains usable.
                        continue
                    self._pending_closes[key] = job
                if not job.done.is_set() or job.error is not None:
                    # Failed cleanup stays inspectable. Never repeat destructive
                    # resource cleanup merely because a caller polls status.
                    continue
                self._runtime.retire(binding)
                self._pending_closes.pop(key, None)
                self._bindings.pop(key, None)
                self._operations = {k: v for k, v in self._operations.items() if v is not binding}
                self._starts = {k: v for k, v in self._starts.items() if v is not binding}

    def dispatch(self, manager, session, method, request):
        # Only bookkeeping under this lock: prepare/import/native/adapter work
        # goes through Runtime's bounded pools. Status never reads process logs.
        with self._lock:
            self._reap()
            manager.get(session.session_id)
            with session.lifecycle_lock:
                root = session.handles.get(session.root_handle)
                if session.closed or root is None:
                    raise IntegrationError('expired', 'the owning session ended')
                generation = root.generation
            device_type = self._session_device_type(session)
            if method == 'integration_list':
                _fields(request, optional=('cursor', 'limit'))
                limit = request.get('limit', 8)
                cursor = request.get('cursor', '')
                if type(limit) is not int or not 1 <= limit <= 8 or type(cursor) is not str or len(cursor) > 128:
                    raise IntegrationError('invalid_request', 'invalid discovery page')
                rows = self.registry.discover(device_id=str(session.gid), device_type=device_type)
                result = {**self.capabilities(), 'generation': generation, 'integrations': [], 'next_cursor': None}
                for row in rows:
                    row['configured'] = row['enabled']
                    row['enabled'] = (row['configured'] and row['compatible'] and result['enabled']
                                      and session.gid in self.config.devices)
                remaining = [row for row in rows if row['id'] > cursor]
                for row in remaining[:limit]:
                    candidate = {**result, 'integrations': result['integrations'] + [row]}
                    try:
                        object_data(candidate, max_bytes=48 * 1024)
                    except IntegrationError:
                        break
                    result = candidate
                if len(remaining) > len(result['integrations']) and result['integrations']:
                    result['next_cursor'] = result['integrations'][-1]['id']
                return result
            if method == 'integration_describe':
                _fields(request, ('integration_id',))
                return {'integration': self.registry.describe(_text(request, 'integration_id')),
                        'availability': self.capabilities()}
            if method == 'integration_start':
                _fields(request, ('integration_id', 'profile', 'configuration', 'request_key', 'generation'))
                integration_id, profile = _text(request, 'integration_id'), _text(request, 'profile')
                request_key = _text(request, 'request_key')
                requested_generation = request['generation']
                if type(requested_generation) is not int or requested_generation < 1:
                    raise IntegrationError('invalid_request', 'generation must be a positive integer')
                # The deployment gate precedes native release, import and any
                # process/workdir creation, even for broken installed adapters.
                self.config.require_enabled(session.gid)
                if self._stopping:
                    raise IntegrationError('overloaded', 'application starts are draining')
                if self.unavailable or self.supervisor is None or self.journal is None:
                    raise IntegrationError('supervision_unavailable', 'application process supervision is unavailable')
                validated_config = self.registry.validate_start(
                    integration_id, device_id=str(session.gid), device_type=device_type,
                    profile=profile, configuration=request['configuration'],
                )
                retry_key = (session.session_id, requested_generation, request_key)
                binding = self._starts.get(retry_key)
                binding_key = retry_key
                created_binding = False
                if binding is None:
                    if requested_generation != generation:
                        raise IntegrationError('stale_owner', 'native generation changed; refresh discovery')
                    existing = self._bindings.get(binding_key)
                    if existing:
                        binding = existing[0]
                    else:
                        if len(self._bindings) >= 16:
                            raise IntegrationError('overloaded', 'application owner capacity is full')
                        gate = manager.integration_gate(session.gid)
                        owner = scope_id(gate.physical_id, session.session_id, generation, request_key)
                        directory = self.state_dir / 'work' / owner
                        scope = DeferredScope(self.supervisor, owner, directory,
                                              self.config.limits.get(integration_id),
                                              self.config.timeouts.get(integration_id, {}).get('stop_timeout_s', 30.0))
                        binding = manager.integration_binding(session.session_id, work_dir=directory,
                                                              resources_released=scope.resources_released)
                        device_ctx = self.device_contexts.get(session.gid)
                        if device_ctx is not None:
                            selector = dict(device_ctx['selector'])
                            device_limits = device_ctx['device_limits']
                        elif device_type == 'adalm_pluto':
                            selector = (dict(binding.selector) if binding.selector is not None
                                        else {'serial': self.config.devices[session.gid]['serial']})
                            device_limits = binding.device_limits
                        else:
                            selector = {'serial': self.config.devices[session.gid]['serial']}
                            device_limits = None
                        self._prevalidate_start(
                            integration_id,
                            profile,
                            validated_config,
                            selector=selector,
                            device_limits=device_limits,
                        )
                        binding = replace(binding, selector=selector, device_limits=device_limits,
                                          processes=scope, prepare=scope.prepare, resource_owner=owner,
                                          finalize=scope.stop_if_prepared, resource_failure=scope.resource_failure)
                        self._bindings[binding_key] = (binding, scope)
                        created_binding = True
                if self._runtime is None:
                    self._runtime = Runtime(self.registry, timeouts=self.config.timeouts,
                                            user_code=self.config.user_code,
                                            adapter_options=self.config.adapter_options)
                try:
                    result = self._runtime.start(binding, integration_id, profile, request['configuration'], request_key=request_key)
                except Exception:
                    # Rejected admission never consumes retained-operation
                    # capacity. Keep records if a fence was actually acquired.
                    owner = binding.gate.snapshot()['owner']
                    if created_binding and not scope.attempted and (owner is None or owner.get('resources') != binding.resource_owner):
                        self._bindings.pop(binding_key, None)
                    raise
                self._starts[retry_key] = binding
                self._operations[result['operation_id']] = binding
                return result
            if method not in {'integration_status', 'integration_stop', 'integration_call', 'integration_fetch'}:
                raise IntegrationError('unsupported_action', 'unknown integration method')
            if method == 'integration_call':
                _fields(request, ('operation_id', 'action', 'parameters', 'request_key'))
            elif method == 'integration_fetch':
                _fields(request, ('operation_id', 'artifact', 'offset'), ('limit',))
            else:
                _fields(request, ('operation_id',), ('action_id',) if method == 'integration_status' else ())
            operation_id = _text(request, 'operation_id')
            binding = self._operations.get(operation_id)
            if binding is None or binding.session_id != session.session_id:
                raise IntegrationError('unknown_operation', 'operation does not belong to this session')
            if method == 'integration_stop':
                return self._runtime.stop(binding, operation_id)
            if method == 'integration_call':
                return self._runtime.call(binding, operation_id, _text(request, 'action'), request['parameters'],
                                          request_key=_text(request, 'request_key'))
            if method == 'integration_status':
                if 'action_id' in request:
                    return self._runtime.action_status(binding, operation_id, _text(request, 'action_id'))
                result = self._runtime.status(binding, operation_id)
                # A successful handoff refreshes native metadata through a plain
                # object on this explicit path; no native probing occurs here.
                result['native_generation'] = generation
                if result['released']:
                    try:
                        result['native_capabilities'] = object_data(session.capabilities, max_bytes=12 * 1024)
                    except IntegrationError:
                        result['native_capabilities_truncated'] = True
                return result
            # File IO runs after this lock is released.
            fetch = partial(self._runtime.fetch, binding, operation_id, request['artifact'], request['offset'],
                            request.get('limit', MAX_FETCH_BYTES))
        return fetch()

    def session_closed(self, session_id):
        with self._lock:
            if self._runtime is not None:
                for operation_id, binding in list(self._operations.items()):
                    if binding.session_id == session_id:
                        self._runtime.stop(binding, operation_id)

    def shutdown(self):
        with self._lock:
            self._stopping = True
            if self._runtime is not None:
                self._runtime.shutdown()

    def _resolve_config_root(self):
        if self.config_root is not None:
            return self.config_root
        if self.state_dir is not None:
            return self.state_dir.parents[1] if self.state_dir.parent.name == 'db' else self.state_dir
        return None

    def _power_off_owned_plutos_on_close(self, *, timeout):
        if self.journal is None:
            return
        root = self._resolve_config_root()
        records = self.inventory_records
        try:
            unresolved = self.journal.records()
        except Exception:
            _power_off_all_poe_plutos(records, root, timeout=timeout)
            raise IntegrationError('recovery_required', 'ownership journal could not be read during shutdown') from None
        pluto_ids = [pid for pid in sorted(unresolved) if isinstance(pid, str) and pid.startswith('adalm_pluto:')]
        if not pluto_ids:
            return
        _power_off_unresolved_plutos(unresolved, records, root, timeout=timeout)

    def close(self, *, power_off_timeout=10.0):
        # Service/operator shutdown only. RPC discovery never waits for these
        # jobs, and an uncertain or failed cleanup retains its resource owner.
        if (type(power_off_timeout) not in (int, float)
                or not math.isfinite(power_off_timeout)
                or power_off_timeout < 0):
            raise ValueError('power_off_timeout must be a non-negative finite number')
        with self._lock:
            self._stopping = True
        deadline = time.monotonic() + 0.5
        while True:
            self._reap()
            with self._lock:
                if not self._bindings and not self._pending_closes:
                    break
                pending = tuple(self._pending_closes.values())
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # The same shutdown-only grace covers ordinary runtime stop work
            # followed by scope cleanup. RPC discovery still never waits here.
            # A hung hook cannot extend this total deadline or release a fence.
            incomplete = next((job for job in pending if not job.done.is_set()), None)
            if incomplete is None:
                time.sleep(min(0.01, remaining))
            else:
                incomplete.done.wait(min(0.01, remaining))
        self._power_off_owned_plutos_on_close(timeout=power_off_timeout)
        with self._lock:
            if self._bindings or self._pending_closes:
                raise IntegrationError('recovery_required', 'application resource cleanup has not completed')
            if self._runtime is not None:
                self._runtime.close()
        if self.journal is not None and self.journal.records():
            raise IntegrationError('recovery_required', 'unresolved hardware ownership prevents shutdown completion')
        if self.supervisor is not None:
            self.supervisor.close()
        if self.journal is not None:
            self.journal.close()


def _load_devices_yaml_lenient(root):
    """Best-effort lenient parse of devices.yml/devices.yaml for emergency PoE power-off."""
    if root is None:
        return []
    root = Path(root)
    path = root / 'devices.yml'
    if not path.is_file():
        path = root / 'devices.yaml'
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding='utf-8')
        try:
            data = json.loads(text) or {}
        except json.JSONDecodeError:
            import yaml
            data = yaml.safe_load(text) or {}
    except Exception as exc:
        _log.warning('failed to read %s during recovery safe-park: %s', path, exc)
        return []
    if not isinstance(data, Mapping):
        return []
    devices = data.get('devices')
    if isinstance(devices, Mapping):
        items = list(devices.values())
    elif isinstance(devices, list):
        items = devices
    else:
        return []
    raw_records = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        dtype = str(item.get('device_type') or item.get('TYPE') or '').strip().lower()
        init = item.get('init') if 'init' in item else item.get('INIT')
        if dtype and isinstance(init, Mapping):
            raw_records.append({'TYPE': dtype, 'INIT': dict(init)})
    return raw_records


def _collect_lenient_pluto_records(records, root):
    """Collect raw records and deduplicated lenient PoE Pluto entries from records and devices.yml."""
    raw_records = []
    if isinstance(records, Mapping):
        for rec in records.values():
            if isinstance(rec, Mapping):
                raw_records.append(dict(rec))
    raw_records.extend(_load_devices_yaml_lenient(root))

    poe_by_port = {}
    poe_entries = []
    for rec in raw_records:
        entry = lenient_pluto_poe(rec)
        if entry is None:
            continue
        entry['serials'] = {entry['serial']} if entry['serial'] is not None else set()
        port_key = (entry['poe_switch'], entry['poe_port'])
        existing = poe_by_port.get(port_key)
        if existing is None:
            poe_by_port[port_key] = entry
            poe_entries.append(entry)
        else:
            existing['serials'].update(entry['serials'])
            existing['ips'] = set(existing['ips']) | set(entry['ips'])
    return raw_records, poe_entries


def _power_off_poe_entries(entries, root, *, timeout=None):
    """Synchronously power off each deduplicated PoE Pluto entry within an optional total budget."""
    unique = []
    seen = set()
    for entry in entries:
        port_key = (entry['poe_switch'], entry['poe_port'])
        if port_key not in seen:
            seen.add(port_key)
            unique.append(entry)
    if not unique:
        return None
    from remoterf_device_core.drivers.adalm_pluto.poe import power_down_pluto_init

    deadline = (time.monotonic() + timeout) if timeout is not None else None
    first_error = None
    for idx, entry in enumerate(unique):
        per_timeout = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if first_error is None:
                    first_error = 'timed out powering off PoE Pluto with unresolved owner'
                break
            remaining_count = len(unique) - idx
            per_timeout = remaining / remaining_count if remaining_count > 1 else remaining
        try:
            power_down_pluto_init(entry['init'], config_root=root, timeout=per_timeout)
        except Exception:
            if first_error is None:
                first_error = 'failed to power off PoE Pluto with unresolved owner'
    return first_error


def _power_off_all_poe_plutos(records, root, *, timeout=None):
    """Best-effort cut PoE power to every PoE Pluto listed in inventory/devices.yml."""
    _, poe_entries = _collect_lenient_pluto_records(records, root)
    return _power_off_poe_entries(poe_entries, root, timeout=timeout)


def _power_off_unresolved_plutos(unresolved, records, root, *, timeout=None):
    """Power off every unresolved PoE Pluto owner before any check can abort startup/shutdown."""
    pluto_ids = [pid for pid in sorted(unresolved) if isinstance(pid, str) and pid.startswith('adalm_pluto:')]
    if not pluto_ids:
        return
    raw_records, poe_entries = _collect_lenient_pluto_records(records, root)

    serial_to_ips = {}
    for rec in raw_records:
        init = rec.get('INIT') if 'INIT' in rec else rec.get('init')
        if not isinstance(init, Mapping):
            continue
        raw_serial = init.get('serial')
        serial = raw_serial.strip().lower() if type(raw_serial) is str and raw_serial.strip() else None
        if serial is not None:
            serial_to_ips.setdefault(serial, set()).update(_record_ipv4s({'INIT': dict(init)}))

    targets = []
    need_all = False
    first_error = None
    for physical_id in pluto_ids:
        matches = []
        if physical_id.startswith('adalm_pluto:serial:'):
            target_serial = physical_id[len('adalm_pluto:serial:'):].strip().lower()
            target_ips = serial_to_ips.get(target_serial, set())
            for entry in poe_entries:
                if (target_serial and target_serial in entry['serials']) or (target_ips and (entry['ips'] & target_ips)):
                    matches.append(entry)
        elif physical_id.startswith('adalm_pluto:ip:'):
            target_ip = _valid_ipv4(physical_id[len('adalm_pluto:ip:'):].strip())
            if target_ip is not None:
                for entry in poe_entries:
                    if target_ip in entry['ips']:
                        matches.append(entry)
        if len(matches) == 1:
            targets.append(matches[0])
        elif len(matches) > 1:
            targets.extend(matches)
            if first_error is None:
                first_error = 'unresolved Pluto owner is ambiguous in inventory'
        else:
            need_all = True
            if first_error is None:
                first_error = 'unresolved Pluto owner is missing from inventory'

    poe_err = _power_off_poe_entries(poe_entries if need_all else targets, root, timeout=timeout)
    if first_error is None:
        first_error = poe_err
    if first_error is not None:
        raise IntegrationError('recovery_required', first_error)


def _mismatched_gids(configuration, records):
    by_gid = {}
    for raw_gid, rec in records.items():
        try:
            by_gid[int(raw_gid)] = rec
        except (TypeError, ValueError):
            continue
    mismatched = []
    for gid, row in sorted(configuration.devices.items()):
        rec = by_gid.get(gid)
        if _entry_device_type(row) == 'adalm_pluto':
            info = inventory_pluto(rec)
            actual = info['physical_id'] if info is not None else None
        else:
            serial = inventory_serial(rec) if isinstance(rec, Mapping) else None
            actual = f'usrp:serial:{serial}' if serial is not None else None
        if actual != row.get('physical_id'):
            mismatched.append(gid)
    return mismatched


def initialize(manager, access, records, root):
    """Run before startup inventory opens/preloads hardware; no auto recovery."""
    root = Path(root)
    manager.integrations.close()
    config_path, state = root / 'integrations.json', root / 'db' / 'integrations'
    if not config_path.exists() and not state.exists():
        manager.integrations = Controller()
        return manager.integrations
    config_error = None
    try:
        configuration = Configuration.load(config_path)
    except (OSError, IntegrationError) as exc:
        _log.warning('failed to load integration configuration %s: %s', config_path, exc)
        configuration = Configuration()
        config_error = 'invalid_configuration'
    try:
        journal = Journal(state / 'ownership')
    except BaseException as exc:
        if isinstance(exc, IntegrationError) and exc.code == 'journal_busy':
            raise
        _power_off_all_poe_plutos(records if isinstance(records, Mapping) else None, root)
        if isinstance(exc, IntegrationError) and exc.code == 'recovery_required':
            raise
        raise IntegrationError('recovery_required', 'ownership journal could not be read safely') from None
    supervisor = None
    try:
        if not isinstance(records, Mapping):
            _power_off_all_poe_plutos(None, root)
            raise IntegrationError('recovery_required', 'inventory could not be read safely')
        unresolved = journal.records()
        # Cut PoE power for every unresolved Pluto owner directly from devices.yml
        # BEFORE physical_mapping, scopes.json, or CgroupSupervisor can abort startup.
        _power_off_unresolved_plutos(unresolved, records, root)
        fallback_warning = None
        try:
            mapping = configuration.physical_mapping(records, unresolved=unresolved)
        except IntegrationError as exc:
            if exc.code not in {'inventory_changed', 'ambiguous_hardware'} or not configuration.devices:
                raise
            try:  # diagnostics only: never let the log line abort startup
                mismatched = _mismatched_gids(configuration, records) if exc.code == 'inventory_changed' else []
            except Exception:
                mismatched = []
            if mismatched:
                label = 'gid' if len(mismatched) == 1 else 'gids'
                detail = f'{exc.code}, mismatched {label} {", ".join(str(g) for g in mismatched)}'
            else:
                detail = exc.code
            fallback_warning = (config_path, detail, exc)  # logged only once startup goes ahead
            configuration = Configuration(cgroup_root=configuration.cgroup_root)
            config_error = config_error or 'invalid_configuration'
            mapping = configuration.physical_mapping(records, unresolved=unresolved)
        access.configure(mapping, journal)
        process_file = state / 'processes' / 'scopes.json'
        persisted_processes = read_object(process_file).get('scopes') if process_file.exists() else {}
        if type(persisted_processes) is not dict:
            raise IntegrationError('recovery_required', 'invalid process registry prevents native acquisition')
        if configuration.cgroup_root is not None:
            from remoterf_device_core.integrations.supervision import CgroupSupervisor
            try:
                supervisor = CgroupSupervisor(configuration.cgroup_root, state / 'processes')
            except (OSError, IntegrationError) as exc:
                if persisted_processes or getattr(exc, 'code', '') in {'recovery_required', 'journal_busy'}:
                    raise IntegrationError('recovery_required', 'owned process supervision requires reconciliation') from None
                config_error = config_error or 'supervision_unavailable'
        elif persisted_processes:
            # Removed supervisor configuration cannot erase orphan identity.
            raise IntegrationError('recovery_required', 'process supervision must be reconciled before startup')
        if supervisor is not None:
            linked = {row.get('resources') for row in unresolved.values()}
            for owner in supervisor.describe()['owners']:
                if owner not in linked:
                    orphan = supervisor.reopen(owner)
                    if not orphan.resources_released():
                        raise IntegrationError('recovery_required', 'unlinked application processes prevent native acquisition')
                    # A crash after hardware release can leave a verified-empty
                    # scope. It is safe to finish removing that resource record.
                    orphan.close()
        supervisor_owners = set(supervisor.describe()['owners']) if supervisor is not None else set()
        _sweep_stale_work_dirs(state / 'work', unresolved, supervisor_owners=supervisor_owners)
        if fallback_warning is not None:
            _log.warning(
                'integration configuration %s does not match device inventory (%s): %s; '
                'application integrations are disabled until integrations.json matches the device inventory; '
                'raw device access is unaffected',
                *fallback_warning,
            )
        manager.integrations = Controller(configuration, state_dir=state, journal=journal, supervisor=supervisor,
                                          unavailable=config_error, installed_mapping=mapping,
                                          device_contexts=configuration.device_contexts(records),
                                          inventory_records=dict(records), config_root=root)
        return manager.integrations
    except BaseException:
        try:
            if supervisor is not None:
                supervisor.disconnect()
        finally:
            journal.close()
        raise
