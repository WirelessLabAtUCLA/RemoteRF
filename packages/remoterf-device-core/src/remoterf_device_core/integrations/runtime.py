"""Bounded application lifecycle and actions for the generic integration API.

Bindings are trusted runtime callbacks, not adapter-supplied functions. They
must fence every physical alias/access route and verify native release. Hooks
may hang: daemon worker capacity and hardware ownership then remain occupied.
No Python timeout is treated as termination of native work.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from queue import Queue
from threading import Event, RLock, Thread
import time
from uuid import uuid4

from . import artifacts
from .contract import Context, freeze_device_limits
from .ownership import Gate
from .payload import IntegrationError, MAX_FETCH_REPLY_BYTES, MAX_REQUEST_BYTES, object_data


class _Pool:
    def __init__(self, workers, capacity, name):
        self.queue = Queue(maxsize=capacity)
        self.threads = []
        for index in range(workers):
            thread = Thread(target=self._run, name=f"{name}-{index}", daemon=True)
            thread.start()
            self.threads.append(thread)

    def _run(self):
        while True:
            task = self.queue.get()
            try:
                if task is None:
                    return
                task()
            finally:
                self.queue.task_done()


@dataclass(frozen=True)
class Binding:
    """Trusted session binding. All hooks run outside runtime/manager locks.

    release_native must reject active/closing children, drop the native root,
    and return only after release; native_released must independently verify it.
    restore_native returns after eager reacquisition/metadata refresh. The lease
    stays held across that call. resources_released verifies adapter resources
    after stop (e.g. a supervised process group exited); stop returning is not
    sufficient evidence. authority checks the exact reservation generation.
    resource_failure is an optional trusted, cache-only nonblocking probe. It
    must not call adapter/native code, wait for cleanup locks or perform IO.
    """
    gate: Gate
    device_id: str
    device_type: str
    session_id: str
    generation: int
    work_dir: Path
    authority: object
    release_native: object
    native_released: object
    restore_native: object
    resources_released: object
    claim: object = None
    selector: dict | None = None
    processes: object = None
    prepare: object = None
    resource_owner: str | None = None
    finalize: object = None
    resource_failure: object = None
    device_limits: Mapping | None = None
    park_native: object = None


class Runtime:
    def __init__(self, registry, *, capacity=16, workers=4, action_capacity=64,
                 timeout=30.0, timeouts=None, user_code=(), adapter_options=None,
                 clock=time.monotonic, park_timeout=10.0):
        # timeouts: operator {integration_id: {start|action|stop_timeout_s: seconds}}.
        timeouts = {key: dict(value) for key, value in (timeouts or {}).items()}
        frozen_adapter_options = {}
        if adapter_options is not None:
            if not isinstance(adapter_options, Mapping):
                raise ValueError("invalid runtime bounds")
            for key, value in adapter_options.items():
                if type(key) is not str or not isinstance(value, Mapping):
                    raise ValueError("invalid runtime bounds")
                frozen_adapter_options[key] = freeze_device_limits(value)
        if (not 1 <= workers <= capacity <= 64 or not 1 <= action_capacity <= 256
                or not 0 < timeout < 3600 or not 0 < park_timeout < 3600
                or any(not 0 < value < 3600 for row in timeouts.values() for value in row.values())):
            raise ValueError("invalid runtime bounds")
        self.registry = registry
        self.capacity = capacity
        self.action_capacity = action_capacity
        self.timeout = timeout
        self.park_timeout = park_timeout
        self.timeouts = timeouts
        self.user_code = frozenset(user_code)
        self.adapter_options = frozen_adapter_options
        self.clock = clock
        self._lock = RLock()
        self._operations = {}
        self._keys = {}
        self._actions = {}
        self._draining = False
        self._closed = False
        self._work = _Pool(workers, capacity, "remoterf-integration")
        # Cleanup has reserved execution capacity independent of starts/actions.
        self._cleanup = _Pool(workers, capacity, "remoterf-cleanup")
        # Emergency/fail-safe safe-park (PoE off) has dedicated bounded capacity
        # so hung adapter or supervisor hooks can never block cutting RF power.
        self._park = _Pool(workers, capacity * 2, "remoterf-park")
        self._exit = Event()
        self._watcher = Thread(target=self._watch, name="remoterf-integration-deadlines", daemon=True)
        self._watcher.start()

    def _watch(self):
        while not self._exit.wait(0.05):
            self.poll()

    def _timeout(self, integration_id, kind):
        return self.timeouts.get(integration_id, {}).get(kind, self.timeout)

    @staticmethod
    def _scope(binding):
        return (binding.session_id, binding.generation, binding.gate.physical_id)

    def start(self, binding: Binding, integration_id: str, profile: str, configuration: dict, *, request_key: str):
        self._validate_request_key(request_key)
        configuration = self.registry.validate_start(integration_id, device_id=binding.device_id,
            device_type=binding.device_type, profile=profile, configuration=configuration)
        selector = object_data(binding.selector) if binding.selector is not None else None
        fingerprint = sha256(json.dumps([integration_id, profile, configuration], sort_keys=True).encode()).hexdigest()
        key = (*self._scope(binding), request_key)
        # Authority is never evaluated while holding the runtime lock.
        if not binding.authority():
            raise IntegrationError("expired", "reservation authority ended")
        with self._lock:
            previous = self._keys.get(key)
            if previous:
                op = self._operations[previous]
                if op["fingerprint"] != fingerprint:
                    raise IntegrationError("request_conflict", "request key was reused with different inputs")
                return self._snapshot(op)
            if self._draining or len(self._operations) >= self.capacity:
                raise IntegrationError("overloaded", "integration runtime is draining or full")
            # A maximum of capacity operations means queue submission cannot
            # overflow: each operation has at most one work and one cleanup task.
            claim = lambda: binding.gate.reserve(session=binding.session_id, generation=binding.generation,
                                                 integration=integration_id, resources=binding.resource_owner)
            # A binding may add a short, nonblocking native-resource admission
            # check around claim. It must not call native/adapter code here.
            lease = binding.claim(claim) if binding.claim is not None else claim()
            cancelled = Event()
            op = dict(id=uuid4().hex, state="STARTING", phase="queued", error=None, binding=binding, lease=lease,
                      integration=integration_id, profile=profile, configuration=configuration,
                      fingerprint=fingerprint, key=key, cancelled=cancelled, adapter=None,
                      active=True, cleanup=False, cleanup_attempted=False, released=False,
                      active_action=None, actions={}, action_keys={},
                      release_attempted=False, native_released=False,
                      emergency_park_submitted=False, failsafe_park_submitted=False,
                      park_succeeded=False, park_event=None,
                      deadline=self.clock() + self._timeout(integration_id, "start_timeout_s"),
                      context=Context(binding.device_id, binding.device_type, binding.generation,
                                      binding.work_dir, cancelled, selector=selector,
                                      processes=binding.processes,
                                      user_code=integration_id in self.user_code,
                                      start_timeout_s=self._timeout(integration_id, "start_timeout_s"),
                                      action_timeout_s=self._timeout(integration_id, "action_timeout_s"),
                                      stop_timeout_s=self._timeout(integration_id, "stop_timeout_s"),
                                      device_limits=freeze_device_limits(binding.device_limits),
                                      adapter_options=self.adapter_options.get(integration_id)),
                      details={})
            self._operations[op["id"]] = op
            self._keys[key] = op["id"]
            self._work.queue.put_nowait(lambda: self._start(op))
            return self._snapshot(op)

    @staticmethod
    def _validate_request_key(request_key):
        if type(request_key) is not str or not 1 <= len(request_key) <= 128:
            raise IntegrationError("invalid_request_key", "a bounded request key is required")

    def call(self, binding, operation_id, action, parameters, *, request_key):
        """Admit one asynchronous action; retries return the same bounded record.

        Adapter calls are serialized per owner. There is no unbounded per-owner
        queue: another action must wait for the active one to finish. Completed
        results remain until retire(), so capacity exhaustion cannot erase the
        retry history of an operation which might have changed hardware.
        """
        self._validate_request_key(request_key)
        if not binding.authority():
            raise IntegrationError("expired", "reservation authority ended")
        with self._lock:
            op = self._owned(binding, operation_id)
            integration = op["integration"]
        parameters = self.registry.validate_call(integration, device_id=binding.device_id,
            device_type=binding.device_type, action=action, parameters=parameters)
        fingerprint = sha256(json.dumps([action, parameters], sort_keys=True).encode()).hexdigest()
        with self._lock:
            # Recheck after validation: retire/shutdown can run concurrently.
            op = self._owned(binding, operation_id)
            previous = op["action_keys"].get(request_key)
            if previous:
                record = op["actions"][previous]
                if record["fingerprint"] != fingerprint:
                    raise IntegrationError("request_conflict", "request key was reused with different inputs")
                return self._action_snapshot(op, record)
            if self._draining or len(self._actions) >= self.action_capacity:
                raise IntegrationError("overloaded", "integration action capacity is full or draining")
            if op["released"] or op["state"] != "RUNNING" or op["cancelled"].is_set():
                raise IntegrationError("invalid_state", "application is not running")
            if op["active"] or op["cleanup"]:
                raise IntegrationError("operation_busy", "application already has work in progress")
            record = dict(id=uuid4().hex, action=action, fingerprint=fingerprint, state="QUEUED",
                          error=None, result={}, parameters=parameters)
            op["actions"][record["id"]] = record
            op["action_keys"][request_key] = record["id"]
            self._actions[record["id"]] = record
            op.update(active=True, active_action=record["id"],
                      deadline=self.clock() + self._timeout(integration, "action_timeout_s"))
            # At most one start/action per retained operation uses this queue.
            self._work.queue.put_nowait(lambda: self._call(op, record))
            return self._action_snapshot(op, record)

    def _call(self, op, record):
        try:
            self._check(op)
            with self._lock:
                if op["cancelled"].is_set():
                    raise IntegrationError("cancelled", "application operation was cancelled")
                record["state"] = "RUNNING"
            result = object_data(op["adapter"].call(record["action"], record["parameters"]),
                                 max_bytes=48 * 1024)
            self._check(op)
            artifacts.usage(op["binding"].work_dir)
            # Refresh cached status while still serializing adapter hooks. A
            # stuck status hook is an active action and cannot race stop().
            details = object_data(op["adapter"].status(), max_bytes=48 * 1024)
            self._check(op)
            with self._lock:
                if op["cancelled"].is_set():
                    raise IntegrationError("cancelled", "application operation was cancelled")
                record.update(state="SUCCEEDED", result=result)
                op["details"] = details
        except BaseException as exc:
            code = exc.code if isinstance(exc, IntegrationError) else "action_failed"
            with self._lock:
                # A late return cannot erase a timeout or publish success after
                # cancellation. Results stay empty when completion is uncertain.
                if record["state"] not in {"ERROR", "CANCELLED"}:
                    record.update(state="CANCELLED" if code == "cancelled" else "ERROR", error=code)
            self._fail(op, IntegrationError(code, "application action failed"))
        finally:
            with self._lock:
                record.pop("parameters", None)
                op.update(active=False, active_action=None)
                if op["cancelled"].is_set():
                    self._schedule_cleanup(op)

    @staticmethod
    def _action_snapshot(op, record):
        return {"operation_id": op["id"], "action_id": record["id"], "state": record["state"],
                "error": record["error"], "generation": op["binding"].generation,
                "result": object_data(record["result"])}

    def action_status(self, binding, operation_id, action_id):
        with self._lock:
            op = self._owned(binding, operation_id)
            record = op["actions"].get(action_id)
            if record is None:
                raise IntegrationError("unknown_action", "action does not belong to this operation")
            return self._action_snapshot(op, record)

    @staticmethod
    def _cancel_action(op, *, timed_out=False):
        if op["active_action"] is not None:
            record = op["actions"][op["active_action"]]
            if record["state"] in {"QUEUED", "RUNNING"} or (timed_out and record["state"] == "CANCELLED"):
                record.update(state="ERROR" if timed_out else "CANCELLED",
                              error="timeout" if timed_out else "cancelled")

    def _check(self, op):
        if op["cancelled"].is_set() or not op["binding"].authority():
            raise IntegrationError("cancelled", "application operation was cancelled")
        failure = self._resource_failure(op)
        if failure is not None:
            raise IntegrationError(failure, "a required application resource failed")

    @staticmethod
    def _resource_failure(op):
        # Binding supplies a trusted cached/nonblocking probe, never an adapter
        # hook. Do not call Scope.snapshot, read logs or inspect cgroup files on
        # the shared watcher. A broken monitor is itself a cancellation reason.
        probe = op['binding'].resource_failure
        if probe is None:
            return None
        try:
            failure = probe()
        except BaseException:
            return 'resource_monitor_failed'
        if failure is None:
            return None
        return 'process_exited' if type(failure) is str and failure == 'process_exited' else 'resource_monitor_failed'

    def _start(self, op):
        try:
            # Durability may block on storage; it must not hold the runtime
            # lock or the caller/RPC thread. No native side effect precedes it.
            self._phase(op, "persisting_owner")
            op["binding"].gate.persist(op["lease"])
            self._check(op)
            binding = op["binding"]
            if binding.prepare is not None:
                self._phase(op, "preparing_resources")
                binding.prepare()
                self._check(op)
            self._phase(op, "loading_adapter")
            adapter = self.registry.create(op["integration"], op["context"])
            with self._lock:
                op["adapter"] = adapter
            self._check(op)
            self._phase(op, "validating")
            normalized = object_data(adapter.validate(op["profile"], op["configuration"]), max_bytes=MAX_REQUEST_BYTES)
            self._check(op)
            self._phase(op, "releasing_native")
            with self._lock:
                op["release_attempted"] = True
            binding.release_native()
            if binding.native_released() is not True:
                raise IntegrationError("recovery_required", "native release could not be verified")
            with self._lock:
                op["native_released"] = True
            self._check(op)
            self._phase(op, "starting")
            adapter.start(op["profile"], normalized)
            self._check(op)
            self._phase(op, "checking_readiness")
            details = object_data(adapter.status(), max_bytes=48 * 1024)
            self._check(op)
            artifacts.usage(binding.work_dir)
            with self._lock:
                if op["cancelled"].is_set():
                    raise IntegrationError("cancelled", "application operation was cancelled")
                op.update(state="RUNNING", phase="running", details=details)
        except BaseException as exc:
            self._fail(op, exc)
        finally:
            with self._lock:
                # Retry identity is the fingerprint; never retain a large body.
                op.pop("configuration", None)
                op["active"] = False
                if op["cancelled"].is_set():
                    self._schedule_cleanup(op)

    def _fail(self, op, exc):
        with self._lock:
            code = exc.code if isinstance(exc, IntegrationError) else f"{op['phase']}_failed"
            # An adapter raising because it was cancelled keeps the cause (e.g. timeout).
            if op["error"] is not None and (code == "cancelled" or not isinstance(exc, IntegrationError)
                                            and op["cancelled"].is_set()):
                code = op["error"]
            op.update(state="ERROR", error=code)
            op["cancelled"].set()

    def _phase(self, op, phase):
        with self._lock:
            op["phase"] = phase

    def _schedule_cleanup(self, op):
        if not op["active"] and not op["cleanup_attempted"] and not op["released"]:
            # Adapter stop and the supervisor's scope stop each get one stop budget.
            op.update(cleanup=True, cleanup_attempted=True,
                      deadline=self.clock() + 2 * self._timeout(op["integration"], "stop_timeout_s"))
            self._cleanup.queue.put_nowait(lambda: self._stop(op))

    def _run_park_task(self, op, done):
        try:
            op["binding"].park_native()
        except BaseException:
            pass
        else:
            with self._lock:
                op["park_succeeded"] = True
        finally:
            done.set()

    def _submit_emergency_park(self, op):
        """Schedule at most one nonblocking fail-safe park_native() from poll()."""
        with self._lock:
            if (op["released"] or op["park_succeeded"] or op["emergency_park_submitted"]
                    or not (op["release_attempted"] or op["native_released"])
                    or op["binding"].park_native is None):
                return
            op["emergency_park_submitted"] = True
            done = Event()
            op["park_event"] = done
            self._park.queue.put_nowait(lambda: self._run_park_task(op, done))

    def _run_bounded_park(self, op):
        """Run or await a bounded fail-safe park_native(); never raises or releases the gate."""
        with self._lock:
            if (op["park_succeeded"]
                    or not (op["release_attempted"] or op["native_released"])
                    or op["binding"].park_native is None):
                return
            existing = op["park_event"]
            if existing is not None and not existing.is_set():
                done = existing
            elif not op["failsafe_park_submitted"]:
                op["failsafe_park_submitted"] = True
                done = Event()
                op["park_event"] = done
                self._park.queue.put_nowait(lambda: self._run_park_task(op, done))
            else:
                done = existing
        if done is not None:
            done.wait(timeout=self.park_timeout)

    def _wait_or_park_for_stop(self, op):
        with self._lock:
            done = op["park_event"]
            succeeded = op["park_succeeded"]
        if succeeded:
            return
        if done is not None:
            if not done.wait(timeout=self.park_timeout):
                raise IntegrationError("recovery_required", "native safe-park timed out")
            with self._lock:
                if op["park_succeeded"]:
                    return
        op["binding"].park_native()
        with self._lock:
            op["park_succeeded"] = True

    def _stop(self, op):
        park_called = False
        try:
            binding = op["binding"]
            self._phase(op, "stopping")
            try:
                if op["release_attempted"] and not op["native_released"]:
                    raise IntegrationError("recovery_required", "native release failed; explicit recovery is required")
                if op["adapter"] is not None:
                    op["adapter"].stop()
            finally:
                # A raised adapter error must not skip the trusted supervisor's
                # cleanup attempt. A still-running adapter hook is never raced.
                if binding.finalize is not None:
                    binding.finalize()
            self._phase(op, "verifying_release")
            if binding.resources_released() is not True:
                raise IntegrationError("recovery_required", "application resources remain owned")
            # Artifacts never outlive the lease; a failed discard keeps it held.
            artifacts.discard(binding.work_dir)
            # Reacquisition is runtime work, never hidden in a normal UHD call.
            # Expired sessions must not reacquire; the next holder opens normally.
            if op["native_released"] and binding.authority():
                with self._lock:
                    in_flight_park = op["park_event"]
                if in_flight_park is not None and not in_flight_park.wait(timeout=self.park_timeout):
                    park_called = True
                    raise IntegrationError("recovery_required", "native safe-park timed out")
                self._phase(op, "restoring_native")
                try:
                    binding.restore_native()
                except IntegrationError as exc:
                    if exc.code != "expired":
                        raise
                    if binding.native_released() is not True:
                        raise IntegrationError(
                            "recovery_required",
                            "expired native reacquisition still owns resources",
                        ) from None
                else:
                    # Authority can end during a cold native reacquisition.
                    if not binding.authority():
                        with self._lock:
                            op["park_succeeded"] = False
                        binding.release_native()
                        if binding.park_native is not None:
                            park_called = True
                            binding.park_native()
                            with self._lock:
                                op["park_succeeded"] = True
                        if binding.native_released() is not True:
                            raise IntegrationError("recovery_required", "expired native reacquisition still owns resources")
            elif op["native_released"]:
                if binding.park_native is not None:
                    self._phase(op, "restoring_native")
                    park_called = True
                    self._wait_or_park_for_stop(op)
                if binding.native_released() is not True:
                    raise IntegrationError("recovery_required", "native resources remain owned")
            self._phase(op, "releasing_lease")
            binding.gate.release(op["lease"], verify=binding.resources_released)
            with self._lock:
                op.update(released=True, phase="complete", state="IDLE" if op["error"] is None else "ERROR")
        except BaseException as exc:
            self._fail(op, exc)
        finally:
            try:
                with self._lock:
                    needs_failsafe_park = (
                        not op["released"]
                        and not park_called
                        and (op["release_attempted"] or op["native_released"])
                        and op["binding"].park_native is not None
                    )
                if needs_failsafe_park:
                    self._run_bounded_park(op)
            finally:
                with self._lock:
                    op["cleanup"] = False

    def _owned(self, binding, operation_id):
        op = self._operations.get(operation_id)
        if op is None or self._scope(op["binding"]) != self._scope(binding):
            raise IntegrationError("unknown_operation", "operation does not belong to this session generation")
        return op

    @staticmethod
    def _snapshot(op):
        return {"operation_id": op["id"], "state": op["state"], "phase": op["phase"], "error": op["error"],
                "generation": op["binding"].generation, "released": op["released"],
                "active_action_id": op["active_action"],
                "details": object_data(op["details"])}

    def status(self, binding, operation_id):
        # Cached snapshot: status never calls potentially hung adapter code.
        with self._lock:
            return self._snapshot(self._owned(binding, operation_id))

    def fetch(self, binding, operation_id, artifact, offset, limit=artifacts.MAX_FETCH_BYTES):
        """Read one artifact chunk of a running operation; no adapter/native code."""
        artifacts.validate(artifact, offset, limit)
        op = self._fetchable(binding, operation_id)
        data, size = artifacts.read_chunk(op["binding"].work_dir, artifact, offset, limit)
        # Authority or cancellation may change during the read: return no bytes then.
        self._fetchable(binding, operation_id)
        return object_data({"operation_id": operation_id, "artifact": artifact, "offset": offset, "size": size,
                            "eof": offset + len(data) >= size, "data": base64.b64encode(data).decode("ascii")},
                           max_bytes=MAX_FETCH_REPLY_BYTES)

    def _fetchable(self, binding, operation_id):
        if not binding.authority():
            raise IntegrationError("expired", "reservation authority ended")
        with self._lock:
            op = self._owned(binding, operation_id)
            if op["released"] or op["state"] != "RUNNING" or op["cancelled"].is_set():
                raise IntegrationError("invalid_state", "application is not running")
            return op

    def stop(self, binding, operation_id):
        with self._lock:
            op = self._owned(binding, operation_id)
            if op["released"]:
                return self._snapshot(op)
            op["cancelled"].set()
            self._cancel_action(op)
            if op["state"] != "ERROR":
                op["state"] = "STOPPING"
            self._schedule_cleanup(op)
            return self._snapshot(op)

    def poll(self):
        with self._lock:
            operations = list(self._operations.values())
        for op in operations:
            try:
                valid = op["binding"].authority()
            except BaseException:
                valid = False
            failure = self._resource_failure(op)
            with self._lock:
                if op["released"]:
                    continue
                if failure is not None and not op['cancelled'].is_set():
                    op.update(state='ERROR', error=failure)
                    op['cancelled'].set()
                    self._cancel_action(op)
                    self._schedule_cleanup(op)
                timed_out = (op["active"] or op["cleanup"]) and self.clock() >= op["deadline"]
                if not valid or timed_out or self._draining:
                    op["cancelled"].set()
                    self._cancel_action(op, timed_out=timed_out)
                    op.update(state="ERROR" if timed_out or op["error"] else "STOPPING",
                              error="timeout" if timed_out else op["error"])
                    self._schedule_cleanup(op)
                    if op["active"] or (op["cleanup"] and timed_out):
                        self._submit_emergency_park(op)

    def retire(self, binding):
        """Forget retry outcomes only when the entire session generation ends.

        Unreleased operations are never evicted to make room for new starts.
        """
        with self._lock:
            owned = [op for op in self._operations.values() if self._scope(op["binding"]) == self._scope(binding)]
            if any(not op["released"] or op["active"] or op["cleanup"] for op in owned):
                raise IntegrationError("recovery_required", "session still owns resources")
            for op in owned:
                for action_id in op["actions"]:
                    self._actions.pop(action_id)
                self._keys.pop(op["key"])
                self._operations.pop(op["id"])

    def operations(self, binding=None):
        """Trusted controller inspection; snapshots never invoke adapter code.

        Without a binding this can span owners and must not be exposed directly
        to a remote caller. Controllers retain the original Binding for the
        retry horizon even if native reacquisition advances its root generation.
        """
        with self._lock:
            return [self._snapshot(op) for op in self._operations.values()
                    if binding is None or self._scope(op["binding"]) == self._scope(binding)]

    def drained(self, binding=None):
        """Whether a scope may be retired without losing work or ownership."""
        with self._lock:
            return all(op["released"] and not op["active"] and not op["cleanup"]
                       for op in self._operations.values()
                       if binding is None or self._scope(op["binding"]) == self._scope(binding))

    def recover(self, binding, operation_id, *, verify):
        """Trusted operator reconciliation after failure; never a caller flag.

        verify must establish that *all* native/application owners are gone,
        including surviving processes. A running Python hook cannot be waived.
        """
        with self._lock:
            op = self._owned(binding, operation_id)
            if op["active"] or op["cleanup"] or not op["cleanup_attempted"]:
                raise IntegrationError("device_busy", "cleanup or native work is still active")
            if op["released"]:
                return self._snapshot(op)
            op["cleanup"] = True
        try:
            op_binding = op["binding"]
            artifacts.discard(op_binding.work_dir)
            if op["release_attempted"] or op["native_released"]:
                if op_binding.park_native is not None:
                    try:
                        op_binding.park_native()
                    except IntegrationError as exc:
                        with self._lock:
                            op.update(state="ERROR", error="recovery_required")
                        if exc.code == "recovery_required":
                            raise
                        raise IntegrationError("recovery_required", "native safe-park failed") from exc
                    except BaseException as exc:
                        with self._lock:
                            op.update(state="ERROR", error="recovery_required")
                        raise IntegrationError("recovery_required", "native safe-park failed") from exc
                if op_binding.native_released() is not True:
                    with self._lock:
                        op.update(state="ERROR", error="recovery_required")
                    raise IntegrationError("recovery_required", "native resources remain owned")
            binding.gate.release(op["lease"], verify=verify)
            with self._lock:
                op.update(released=True, state="ERROR")
                return self._snapshot(op)
        finally:
            with self._lock:
                op["cleanup"] = False

    def shutdown(self):
        """Stop admission/cancel immediately; no unbounded worker join."""
        with self._lock:
            self._draining = True
        self.poll()
        # The watcher remains alive until cleanup drains, or process exit. It
        # is a daemon, as are workers: hung trusted code cannot block exit.

    def close(self):
        """Dispose an already drained runtime (mainly tests/explicit shutdown)."""
        with self._lock:
            if self._closed:
                return
            if any(not op["released"] or op["active"] or op["cleanup"] for op in self._operations.values()):
                raise IntegrationError("recovery_required", "runtime has unresolved work")
            self._draining = True
            self._closed = True
            self._exit.set()
            for pool in (self._work, self._cleanup, self._park):
                for _ in pool.threads:
                    pool.queue.put_nowait(None)
