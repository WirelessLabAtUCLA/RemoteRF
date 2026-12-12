"""Experimental adapter contract; no reservation or hardware ownership policy.

Only the authenticated runtime supplies Context and invokes hooks after
acquiring a device lease. Hooks are synchronous: the runtime, not the adapter,
provides bounded asynchronous execution, operation IDs and cancellation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import Protocol


CONTRACT_VERSION = "0.1"


def freeze_device_limits(value):
    """Return a deeply read-only copy of operator device limits (or None)."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze_device_limits(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_device_limits(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_device_limits(v) for v in value)
    return value


@dataclass(frozen=True)
class Context:
    """Session-scoped data supplied by the runtime, never by an RPC caller.

    No bearer/session token or native UHD object is passed to an adapter. The
    work directory is provisioned by the runtime before adapter construction.
    selector comes from operator inventory, never caller configuration.
    device_limits is an optional frozen/read-only mapping of operator-configured
    device limits (e.g. parsed Pluto lockouts from devices.yml, None for USRPs
    or devices without configured limits), never taken from a remote request.
    processes is an owner-bound supervision service; it grants no access to
    other owners, reservation credentials or the server's environment.
    Its launch(..., required_while_running=True) declares a long-lived worker
    whose exit must cancel the application. The default False permits finite
    jobs. Monitoring is cached and never calls an adapter hook from status RPCs.
    user_code is True only for integrations the operator lists in
    integrations.json "user_code"; adapters must refuse code-bearing actions
    otherwise. The *_timeout_s fields are the operator's per-integration bounds
    for start, each action and stop/cleanup.
    """

    device_id: str
    device_type: str
    generation: int
    work_dir: Path
    cancelled: Event
    selector: dict | None = None
    processes: object = None
    user_code: bool = False
    start_timeout_s: float = 30
    action_timeout_s: float = 30
    stop_timeout_s: float = 30
    device_limits: Mapping | None = None
    adapter_options: Mapping = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self):
        if self.device_limits is not None:
            object.__setattr__(self, "device_limits", freeze_device_limits(self.device_limits))
        if self.adapter_options is None:
            object.__setattr__(self, "adapter_options", MappingProxyType({}))
        elif not isinstance(self.adapter_options, Mapping):
            raise TypeError("adapter_options must be a mapping or None")
        else:
            object.__setattr__(self, "adapter_options", freeze_device_limits(self.adapter_options))


class Adapter(Protocol):
    """Trusted operator-installed code. Construction must be side-effect free.

    validate returns normalized plain-data configuration without acquiring a
    resource. start returns after readiness or raises; the future runtime calls
    it off the RPC thread with cancellation set on stop/expiry. stop must cancel
    and release resources idempotently, including a partially failed start.
    A status or action result is a bounded plain-data object. No guarantee of
    process/crash isolation is implied by this Python interface.
    """

    def validate(self, profile: str, configuration: dict) -> dict: ...
    def start(self, profile: str, configuration: dict) -> None: ...
    def status(self) -> dict: ...
    def call(self, action: str, parameters: dict) -> dict: ...
    def stop(self) -> None: ...
