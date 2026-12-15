"""Bundled ADALM-Pluto ms-level slotted TX/RX integration adapter.

Runs one long-lived supervised worker process per sidecar over the lab LAN,
enforcing configured per-Pluto TX/RX lockouts (no admin bypass) or ADALM-Pluto
hardware bounds when no TX lockouts are configured.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sys
from threading import Lock, get_ident
import time

from remoterf_device_core.integrations.payload import IntegrationError, object_data

from .validator import (
    ACTION_MARGIN_S,
    CLOSED_LOOP_PROFILE,
    PROFILE,
    parse_adapter_options,
    serialize_adapter_options,
    serialize_device_limits,
    validate_configuration,
    validate_selector,
)
from .worker import (
    MARKER,
    read_json_file,
    sanitize_error,
    write_json_atomic,
)


MARGIN = ACTION_MARGIN_S
RUN_WAIT_MARGIN_S = 2.0
STOP_GRACE_S = 2.0
POLL_INTERVAL_S = 0.005
MAX_RESULT_BYTES = 48 * 1024
_WORKER_MODULE = "remoterf_device_core.adapters.pluto_fastslot.worker"


def _worker_env(work_dir: Path) -> dict[str, str]:
    return {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(work_dir),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }


def _write_stop_file(work_dir: Path) -> None:
    if not work_dir.is_absolute() or not work_dir.is_dir():
        return
    stop_path = work_dir / "stop"
    if stop_path.exists():
        return
    tmp = work_dir / f".stop.{os.getpid()}.{get_ident()}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(b"stop\n")
            fh.flush()
        os.replace(tmp, stop_path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_marker(stdout_bytes: bytes) -> dict | None:
    text = stdout_bytes[-65536:].decode("utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        if not line.startswith(MARKER) or len(line) > 16384:
            continue
        try:
            parsed = json.loads(line[len(MARKER) :])
        except ValueError:
            continue
        if type(parsed) is dict:
            return parsed
    return None


_CLOSED_LOOP_END_REASONS = frozenset({
    "completed",
    "controller_unreachable",
    "controller_lost",
    "wasm_stopped",
    "wasm_trap",
    "wasm_fuel_exhausted",
    "wasm_timeout",
})


def _extract_run_summary(result: dict, artifact_name: str, *, profile: str = PROFILE) -> dict:
    float_fields = (
        "duration_s",
        "slot_period_us_p50",
        "slot_period_us_p99",
        "slot_period_us_max",
        "retune_us_p50",
        "retune_us_p99",
    )
    summary: dict = {"ok": True}
    if profile == CLOSED_LOOP_PROFILE:
        int_fields = (
            "slots",
            "tx",
            "listen",
            "idle",
            "decision_missed",
            "late_decisions",
            "duty_blocked",
            "invalid_decisions",
            "rx_ok",
            "bad_datagrams",
            "overruns",
            "late_skipped",
        )
        end_reason = result.get("end_reason")
        if type(end_reason) is not str or end_reason not in _CLOSED_LOOP_END_REASONS:
            raise ValueError("invalid worker summary field end_reason")
        summary["end_reason"] = end_reason
    else:
        int_fields = ("slots", "overruns", "tx_slots", "rx_slots", "lbt_deferrals")
        for opt_int_key in ("duty_blocked", "late_skipped"):
            if opt_int_key in result:
                opt_val = result[opt_int_key]
                if type(opt_val) is not int or opt_val < 0:
                    raise ValueError(f"invalid worker summary field {opt_int_key}")
                summary[opt_int_key] = opt_val

    for key in int_fields:
        val = result.get(key)
        if type(val) is not int or val < 0:
            raise ValueError(f"invalid worker summary field {key}")
        summary[key] = val
    for key in float_fields:
        val = result.get(key)
        if type(val) not in (int, float) or not math.isfinite(val) or val < 0:
            raise ValueError(f"invalid worker summary field {key}")
        summary[key] = float(val)
    if profile == CLOSED_LOOP_PROFILE:
        # Optional per-slot timing percentiles (absent or None when no slot of that kind ran).
        for key in (
            "rx_us_p50",
            "rx_us_p99",
            "demod_us_p50",
            "demod_us_p99",
            "obs_sent_us_p50",
            "obs_sent_us_p99",
            "wasm_us_p50",
            "wasm_us_p99",
        ):
            val = result.get(key)
            if val is None:
                continue
            if type(val) not in (int, float) or not math.isfinite(val) or val < 0:
                raise ValueError(f"invalid worker summary field {key}")
            summary[key] = float(val)
    if "start_error_us" in result:
        se_val = result["start_error_us"]
        if se_val is not None and (type(se_val) not in (int, float) or not math.isfinite(se_val)):
            raise ValueError("invalid worker summary field start_error_us")
        summary["start_error_us"] = None if se_val is None else float(se_val)
    elif profile == CLOSED_LOOP_PROFILE:
        summary["start_error_us"] = None
    fastlock = result.get("fastlock")
    if type(fastlock) is not bool:
        raise ValueError("invalid worker summary field fastlock")
    summary["fastlock"] = fastlock
    summary["artifacts"] = [artifact_name]
    return object_data(summary, max_bytes=MAX_RESULT_BYTES)


class PlutoFastslot:
    def __init__(self, context):
        self._context = context
        self._profile: str | None = None
        self._config: dict | None = None
        self._pending_start_at_unix_ms: int | None = None
        self._limits: dict | None = None
        self._adapter_options: dict | None = None
        self._selector: dict[str, str] | None = None
        self._fastlock: bool | None = None
        self._worker_id: str | None = None
        self._ready = False
        self._stopped = False
        self._run_count = 0
        self._run_lock = Lock()
        self._in_flight = False

    def _bound(self, name: str, margin: float = MARGIN) -> float:
        raw = float(getattr(self._context, name, 30.0))
        return max(1.0, raw - margin)

    def _run_wait_s(self, action_timeout_s: float) -> float:
        return max(1.0, action_timeout_s - RUN_WAIT_MARGIN_S)

    def _worker_row(self) -> dict | None:
        processes = getattr(self._context, "processes", None)
        if processes is None or self._worker_id is None:
            return None
        try:
            rows = processes.snapshot()["processes"]
        except Exception:
            return None
        return next((r for r in rows if r["id"] == self._worker_id), None)

    def _worker_exit_reason(self, row: dict | None) -> str:
        if row is None:
            return "worker process is not running"
        rc = row.get("returncode")
        processes = getattr(self._context, "processes", None)
        if processes is not None and self._worker_id is not None:
            try:
                tail = processes.log_tail(self._worker_id, "stdout")
            except Exception:
                tail = b""
            marker = _parse_marker(tail)
            if marker is not None and type(marker.get("error")) is str:
                return sanitize_error(marker["error"])
        return sanitize_error(f"worker exited with code {rc}")

    def _abort_timed_out_worker(self, work_dir: Path) -> None:
        _write_stop_file(work_dir)
        stop_budget = self._bound("stop_timeout_s")
        grace_deadline = time.monotonic() + min(0.25, stop_budget * 0.25)
        while time.monotonic() < grace_deadline:
            row = self._worker_row()
            if row is None or row["returncode"] is not None:
                break
            time.sleep(min(POLL_INTERVAL_S, max(0.0, grace_deadline - time.monotonic())))
        if not self._context.processes.stop(timeout=min(1.5, stop_budget)):
            raise RuntimeError("timed-out run worker cleanup could not be verified")

    def validate(self, profile: str, configuration: dict) -> dict:
        device_type = getattr(self._context, "device_type", None)
        if device_type is not None and device_type != "adalm_pluto":
            raise ValueError(f"unsupported device_type: {device_type!r}")
        validate_selector(getattr(self._context, "selector", None))
        return validate_configuration(
            profile,
            configuration,
            device_limits=getattr(self._context, "device_limits", None),
            action_timeout_s=getattr(self._context, "action_timeout_s", 30.0),
            adapter_options=getattr(self._context, "adapter_options", None),
            check_start_at_clock=False,
        )

    def start(self, profile: str, configuration: dict) -> None:
        normalized = self.validate(profile, configuration)
        pending_start_at = normalized.pop("start_at_unix_ms", None)
        selector = validate_selector(self._context.selector)
        serialized_limits = serialize_device_limits(getattr(self._context, "device_limits", None))
        serialized_options = serialize_adapter_options(getattr(self._context, "adapter_options", None))
        processes = self._context.processes
        work_dir = Path(self._context.work_dir)
        if processes is None or not work_dir.is_absolute():
            raise RuntimeError("owned process supervision is required")
        if self._ready or self._stopped or self._worker_id is not None:
            raise RuntimeError("pluto_fastslot has already started or stopped")
        if self._context.cancelled.is_set():
            raise RuntimeError("pluto_fastslot start was cancelled")

        work_dir = work_dir.absolute()
        (work_dir / "artifacts").mkdir(exist_ok=True)
        (work_dir / "jobs").mkdir(exist_ok=True)
        (work_dir / "results").mkdir(exist_ok=True)
        worker_spec = {
            "mode": "worker",
            "selector": selector,
            "device_limits": serialized_limits,
            "adapter_options": serialized_options,
            "profile": profile,
            "configuration": normalized,
            "action_timeout_s": float(getattr(self._context, "action_timeout_s", 30.0)),
        }
        write_json_atomic(work_dir / "worker.json", worker_spec)

        argv = [
            str(Path(sys.executable).absolute()),
            "-I",
            "-u",
            "-m",
            _WORKER_MODULE,
            "--work-dir",
            str(work_dir),
        ]
        self._worker_id = processes.launch(
            argv,
            env=_worker_env(work_dir),
            cwd=work_dir,
            required_while_running=True,
        )

        ready_path = work_dir / "ready.json"
        deadline = time.monotonic() + self._bound("start_timeout_s")
        while True:
            if self._context.cancelled.is_set():
                _write_stop_file(work_dir)
                raise RuntimeError("pluto_fastslot start was cancelled")
            if ready_path.exists():
                try:
                    ready = read_json_file(ready_path, max_bytes=MAX_RESULT_BYTES)
                except (OSError, ValueError) as exc:
                    raise RuntimeError(sanitize_error(str(exc))) from None
                if (
                    ready.get("ok") is not True
                    or type(ready.get("fastlock")) is not bool
                    or str(ready.get("serial", "")).lower() != selector["serial"].lower()
                ):
                    reason = (
                        ready.get("error")
                        if type(ready.get("error")) is str
                        else "worker reported invalid readiness"
                    )
                    raise RuntimeError(sanitize_error(reason))
                row = self._worker_row()
                if row is None or row["returncode"] is not None:
                    raise RuntimeError(self._worker_exit_reason(row))
                break
            row = self._worker_row()
            if row is None or row["returncode"] is not None:
                now = time.monotonic()
                if row is not None and not row.get("logs_drained", True) and now < deadline:
                    self._context.cancelled.wait(min(POLL_INTERVAL_S, max(0.0, deadline - now)))
                    continue
                raise RuntimeError(self._worker_exit_reason(row))
            now = time.monotonic()
            if now >= deadline:
                _write_stop_file(work_dir)
                raise RuntimeError("pluto_fastslot worker did not reach readiness within start deadline")
            self._context.cancelled.wait(min(POLL_INTERVAL_S, max(0.0, deadline - now)))

        self._profile = profile
        self._config = normalized
        self._pending_start_at_unix_ms = pending_start_at
        self._limits = serialized_limits
        self._adapter_options = serialized_options
        self._selector = selector
        self._fastlock = ready["fastlock"]
        self._ready = True

    def status(self) -> dict:
        if self._stopped:
            return {"ready": False, "stopped": True}
        if not self._ready or self._config is None:
            return {"ready": False, "fastlock": self._fastlock}
        row = self._worker_row()
        if row is None or row["returncode"] is not None:
            return object_data(
                {
                    "ready": False,
                    "worker_alive": False,
                    "profile": self._profile,
                    "fastlock": self._fastlock,
                    "runs": self._run_count,
                    "error": self._worker_exit_reason(row),
                },
                max_bytes=MAX_RESULT_BYTES,
            )
        return {
            "ready": True,
            "worker_alive": True,
            "profile": self._profile,
            "fastlock": self._fastlock,
            "runs": self._run_count,
            "channels": len(self._config["channels"]),
            "slot_samples": self._config["slot_samples"],
            "slot_period_us": self._config["slot_period_us"],
        }

    def call(self, action: str, parameters: dict) -> dict:
        if type(parameters) is not dict:
            raise ValueError("parameters must be an object")
        if action == "health":
            if parameters:
                raise ValueError("health accepts no parameters")
            return self.status()
        if action == "run":
            if self._context.cancelled.is_set():
                raise RuntimeError("pluto_fastslot run was cancelled")
            return self._run_action(parameters)
        raise ValueError(f"unsupported action: {action!r}")

    def _run_action(self, parameters: dict) -> dict:
        action_timeout_s = float(getattr(self._context, "action_timeout_s", 30.0))
        with self._run_lock:
            if self._in_flight:
                return {"ok": False, "error": "another run is already in progress"}
            if self._stopped or not self._ready or self._config is None or self._limits is None:
                return {"ok": False, "error": "adapter is not running"}
            if self._profile == CLOSED_LOOP_PROFILE:
                allowed_params = (
                    {"max_slots", "start_at_unix_ms", "wasm"}
                    if "wasm" in self._config
                    else {"max_slots", "start_at_unix_ms"}
                )
            else:
                allowed_params = {"repeat", "start_at_unix_ms"}
            extra = set(parameters) - allowed_params
            if extra:
                allowed_desc = ", ".join(sorted(allowed_params))
                return {"ok": False, "error": f"run accepts optional {allowed_desc} only"}

            run_cfg = dict(self._config)
            used_pending_start = False
            if "start_at_unix_ms" in parameters:
                if parameters["start_at_unix_ms"] is not None:
                    run_cfg["start_at_unix_ms"] = parameters["start_at_unix_ms"]
            elif self._pending_start_at_unix_ms is not None:
                run_cfg["start_at_unix_ms"] = self._pending_start_at_unix_ms
                used_pending_start = True
            for key in allowed_params:
                if key != "start_at_unix_ms" and key in parameters:
                    run_cfg[key] = parameters[key]
            try:
                validated_cfg = validate_configuration(
                    self._profile,
                    run_cfg,
                    device_limits=self._limits,
                    action_timeout_s=action_timeout_s,
                    adapter_options=self._adapter_options,
                )
            except (ValueError, IntegrationError) as exc:
                if used_pending_start and "already passed" in str(exc):
                    self._pending_start_at_unix_ms = None
                return {"ok": False, "error": sanitize_error(str(exc))}

            processes = self._context.processes
            work_dir = Path(self._context.work_dir)
            if processes is None or not work_dir.is_absolute():
                return {"ok": False, "error": "owned process supervision is required"}

            row = self._worker_row()
            if row is None or row["returncode"] is not None:
                return {"ok": False, "error": self._worker_exit_reason(row)}

            self._pending_start_at_unix_ms = None
            self._in_flight = True
            self._run_count += 1
            run_id = self._run_count

        try:
            work_dir = work_dir.absolute()
            run_stem = f"run-{run_id:04d}"
            artifact_name = f"{run_stem}.csv"
            job_path = work_dir / "jobs" / f"{run_stem}.json"
            result_path = work_dir / "results" / f"{run_stem}.json"
            run_job = {
                "mode": "run",
                "job_id": run_stem,
                "selector": self._selector,
                "device_limits": self._limits,
                "adapter_options": self._adapter_options,
                "profile": self._profile,
                "configuration": validated_cfg,
                "action_timeout_s": action_timeout_s,
                "artifact_name": artifact_name,
            }
            try:
                (work_dir / "artifacts").mkdir(exist_ok=True)
                (work_dir / "jobs").mkdir(exist_ok=True)
                (work_dir / "results").mkdir(exist_ok=True)
                write_json_atomic(job_path, run_job)
            except OSError as exc:
                return {"ok": False, "error": sanitize_error(str(exc))}

            deadline = time.monotonic() + self._run_wait_s(action_timeout_s)
            result_payload = None
            while True:
                if self._context.cancelled.is_set():
                    _write_stop_file(work_dir)
                    raise RuntimeError("pluto_fastslot run was cancelled")
                if result_path.exists():
                    try:
                        result_payload = read_json_file(result_path, max_bytes=MAX_RESULT_BYTES)
                    except (OSError, ValueError) as exc:
                        return {"ok": False, "error": sanitize_error(str(exc))}
                    break
                row = self._worker_row()
                if row is None or row["returncode"] is not None:
                    if result_path.exists():
                        try:
                            result_payload = read_json_file(result_path, max_bytes=MAX_RESULT_BYTES)
                        except (OSError, ValueError) as exc:
                            return {"ok": False, "error": sanitize_error(str(exc))}
                        break
                    now = time.monotonic()
                    if row is not None and not row.get("logs_drained", True) and now < deadline:
                        self._context.cancelled.wait(min(POLL_INTERVAL_S, max(0.0, deadline - now)))
                        continue
                    try:
                        job_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return {"ok": False, "error": self._worker_exit_reason(row)}
                now = time.monotonic()
                if now >= deadline:
                    self._abort_timed_out_worker(work_dir)
                    raise RuntimeError("run worker timed out")
                self._context.cancelled.wait(min(POLL_INTERVAL_S, max(0.0, deadline - now)))

            if (
                result_payload is None
                or result_payload.get("event") != "run"
                or result_payload.get("ok") is not True
            ):
                reason = (
                    result_payload.get("error")
                    if result_payload is not None and type(result_payload.get("error")) is str
                    else "run failed"
                )
                return {"ok": False, "error": sanitize_error(reason)}

            artifact_path = work_dir / "artifacts" / artifact_name
            if not artifact_path.is_file() or artifact_path.is_symlink():
                return {"ok": False, "error": "run artifact was not published"}

            try:
                return _extract_run_summary(result_payload, artifact_name, profile=self._profile)
            except (ValueError, IntegrationError) as exc:
                return {"ok": False, "error": sanitize_error(str(exc))}
        finally:
            with self._run_lock:
                self._in_flight = False

    def stop(self) -> None:
        if self._stopped:
            return
        processes = self._context.processes
        if processes is None:
            self._stopped = True
            self._ready = False
            return
        total_budget = self._bound("stop_timeout_s")
        deadline = time.monotonic() + total_budget
        if self._worker_id is not None:
            work_dir = Path(self._context.work_dir)
            _write_stop_file(work_dir)
            grace_deadline = min(deadline, time.monotonic() + min(STOP_GRACE_S, total_budget / 2.0))
            while time.monotonic() < grace_deadline:
                row = self._worker_row()
                if row is None or row["returncode"] is not None:
                    break
                time.sleep(min(POLL_INTERVAL_S, max(0.0, grace_deadline - time.monotonic())))
        remaining = max(0.5, min(total_budget, deadline - time.monotonic()))
        if not processes.stop(timeout=remaining):
            raise RuntimeError("pluto_fastslot cleanup could not be verified")
        self._stopped = True
        self._ready = False


def create_adapter(context) -> PlutoFastslot:
    return PlutoFastslot(context)


__all__ = [
    "CLOSED_LOOP_PROFILE",
    "PlutoFastslot",
    "PROFILE",
    "create_adapter",
    "parse_adapter_options",
    "validate_configuration",
    "validate_selector",
]
