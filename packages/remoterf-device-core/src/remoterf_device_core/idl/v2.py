# Copyright (C) 2026 RemoteRF
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Declarative Dynamic IDL v2 helpers.

V2 is additive to :mod:`schema`; v1 schemas and their wire representation are
not translated or modified.  The small builders here intentionally return
plain JSON-safe dictionaries so device manifests can be generated, hashed,
cached, and consumed by clients in other languages.
"""
from __future__ import annotations

import json
import keyword
import threading
from typing import Any, Iterable, Mapping

from ..digest import schema_digest
from .tags import GRANT_ALL_TAG, INVERTED_TAG_PREFIX, is_inverted_tag, normalize_tags


def _validate_declared_method_tags(tags: tuple[str, ...]) -> tuple[str, ...]:
    for item in tags:
        if is_inverted_tag(item) and item[len(INVERTED_TAG_PREFIX):].strip() == GRANT_ALL_TAG:
            raise ValueError(f"reserved policy tag is not allowed on methods: {item!r}")
    return tags

_SCHEMA_TAGS_LOCK = threading.RLock()
_SCHEMA_TAGS_BY_HASH: dict[str, dict[tuple[str, str], tuple[str, ...]]] = {}


class _TaggedMethod(dict):
    """Method descriptor dict carrying server/host-only policy tags out-of-band."""

    __slots__ = ("_policy_tags",)

    def __init__(self, data: Mapping[str, Any], policy_tags: tuple[str, ...]):
        super().__init__(data)
        self._policy_tags = tuple(policy_tags)


class _TaggedSchema(dict):
    """Built v2 schema dict carrying server/host-only method tags out-of-band."""

    __slots__ = ("_method_policy_tags",)

    def __init__(
        self,
        data: Mapping[str, Any],
        method_policy_tags: Mapping[tuple[str, str], tuple[str, ...]],
    ):
        super().__init__(data)
        self._method_policy_tags = dict(method_policy_tags)


def get_schema_tags(schema_or_hash: Any) -> dict[tuple[str, str], tuple[str, ...]]:
    """Return server/host-only {(owner, name): policy_tags} for a v2 schema."""
    if isinstance(schema_or_hash, _TaggedSchema):
        return dict(schema_or_hash._method_policy_tags)
    schema_hash = (
        str(schema_or_hash.get("schema_hash") or "")
        if isinstance(schema_or_hash, Mapping)
        else str(schema_or_hash or "")
    )
    if not schema_hash:
        return {}
    with _SCHEMA_TAGS_LOCK:
        return dict(_SCHEMA_TAGS_BY_HASH.get(schema_hash, {}))


def get_method_tags(schema_or_hash: Any, owner: str, name: str) -> tuple[str, ...]:
    """Return server/host-only policy tags for one v2 (owner, method_name)."""
    if isinstance(schema_or_hash, _TaggedSchema):
        return schema_or_hash._method_policy_tags.get((str(owner), str(name)), ())
    return get_schema_tags(schema_or_hash).get((str(owner), str(name)), ())

SCHEMA_VERSION = "2.0"
CONTROL_PROTOCOL_VERSION = "2.0"
STREAMING_PROTOCOL_VERSION = "1.0"

OBJECT_KINDS = {"namespace", "value_class", "enum", "remote_handle"}
EXECUTION_KINDS = {
    "client_local",
    "server_control",
    "server_handle",
    "sample_stream",
    "hybrid",
    "server_optimized",
}
MUTABILITY_KINDS = {"immutable", "value", "inout", "remote_handle"}
PARAMETER_DIRECTIONS = {"in", "out", "inout"}
PARAMETER_KINDS = {
    "positional_only",
    "positional_or_keyword",
    "var_positional",
    "keyword_only",
    "var_keyword",
}


def _json_safe(value: Any, label: str) -> Any:
    try:
        json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{label} must be JSON serializable") from exc
    return value


def parameter(
    name: str,
    wire_type: str = "any",
    *,
    kind: str = "positional_or_keyword",
    direction: str = "in",
    required: bool = True,
    default: Any = None,
    ndarray: Mapping[str, Any] | None = None,
) -> dict:
    if kind not in PARAMETER_KINDS:
        raise ValueError(f"unsupported parameter kind: {kind!r}")
    if direction not in PARAMETER_DIRECTIONS:
        raise ValueError(f"unsupported parameter direction: {direction!r}")
    out = {
        "name": str(name),
        "type": str(wire_type),
        "kind": kind,
        "direction": direction,
        "required": bool(required),
    }
    if not required:
        out["default"] = _json_safe(default, f"default for {name}")
    if ndarray is not None:
        out["ndarray"] = _json_safe(dict(ndarray), f"ndarray descriptor for {name}")
    return out


def overload(
    overload_id: str,
    parameters: Iterable[Mapping[str, Any]] = (),
    *,
    returns: str = "None",
    doc: str = "",
) -> dict:
    return {
        "id": str(overload_id),
        "parameters": [dict(item) for item in parameters],
        "returns": str(returns),
        "doc": str(doc),
    }


def method(
    name: str,
    owner: str,
    overloads: Iterable[Mapping[str, Any]],
    *,
    execution: str = "server_control",
    mutations: Iterable[str] = (),
    availability: Mapping[str, Any] | None = None,
    policy: str | None = None,
    doc: str = "",
    tag: Any = None,
) -> dict:
    if execution not in EXECUTION_KINDS:
        raise ValueError(f"unsupported execution kind: {execution!r}")
    tags = _validate_declared_method_tags(normalize_tags(tag))
    out = {
        "name": str(name),
        "owner": str(owner),
        "execution": execution,
        "overloads": [dict(item) for item in overloads],
        "mutations": [str(item) for item in mutations],
        "doc": str(doc),
    }
    if availability:
        out["availability"] = _json_safe(dict(availability), f"availability for {name}")
    if policy:
        out["policy"] = str(policy)
    if tags:
        return _TaggedMethod(out, tags)
    return out


def object_type(
    python_path: str,
    *,
    kind: str,
    aliases: Iterable[str] = (),
    codec: str | None = None,
    mutability: str = "value",
    constructors: Iterable[Mapping[str, Any]] = (),
    fields: Iterable[Mapping[str, Any]] = (),
    methods: Iterable[str] = (),
    ownership: Mapping[str, Any] | None = None,
    values: Iterable[Mapping[str, Any] | str] = (),
) -> dict:
    if kind not in OBJECT_KINDS:
        raise ValueError(f"unsupported object kind: {kind!r}")
    if mutability not in MUTABILITY_KINDS:
        raise ValueError(f"unsupported mutability: {mutability!r}")
    out = {
        "python_path": str(python_path),
        "kind": kind,
        "aliases": [str(item) for item in aliases],
        "mutability": mutability,
        "constructors": [dict(item) for item in constructors],
        "fields": [dict(item) for item in fields],
        "methods": [str(item) for item in methods],
    }
    if codec:
        out["codec"] = str(codec)
    if ownership:
        out["ownership"] = _json_safe(dict(ownership), f"ownership for {python_path}")
    if values:
        out["values"] = [
            dict(item) if isinstance(item, Mapping) else {"name": str(item), "value": str(item)}
            for item in values
        ]
    return out


def build_schema(
    *,
    device_type: str,
    client_class: str,
    driver_version: str,
    native_api: Mapping[str, Any],
    hardware_profiles: Iterable[str],
    objects: Iterable[Mapping[str, Any]],
    methods: Iterable[Mapping[str, Any]],
    errors: Iterable[Mapping[str, Any]],
    capability_fields: Iterable[str],
    coverage: Mapping[str, str],
    deprecations: Iterable[Mapping[str, Any]] = (),
    hardware_profile_definitions: Iterable[Mapping[str, Any]] = (),
    inherited_tags: Mapping[tuple[str, str], Iterable[str]] | None = None,
) -> dict:
    method_list = list(methods)
    body = {
        "schema_version": SCHEMA_VERSION,
        "device_type": str(device_type),
        "client_class": str(client_class),
        "driver_version": str(driver_version),
        "native_api": dict(native_api),
        "hardware_profiles": [str(item) for item in hardware_profiles],
        "hardware_profile_definitions": [
            dict(item) for item in hardware_profile_definitions
        ],
        "protocols": {
            "control": [CONTROL_PROTOCOL_VERSION],
            "streaming": [STREAMING_PROTOCOL_VERSION],
        },
        "objects": [dict(item) for item in objects],
        "methods": [dict(item) for item in method_list],
        "errors": [dict(item) for item in errors],
        "capability_fields": [str(item) for item in capability_fields],
        "deprecations": [dict(item) for item in deprecations],
        "coverage": {str(key): str(value) for key, value in coverage.items()},
    }
    validate_schema(body)
    schema_hash = schema_digest(body)
    body["schema_hash"] = schema_hash
    tags_by_method: dict[tuple[str, str], tuple[str, ...]] = {}
    if inherited_tags:
        for key, raw_tags in inherited_tags.items():
            normalized = _validate_declared_method_tags(
                normalize_tags(
                    raw_tags if isinstance(raw_tags, (str, list, tuple)) else list(raw_tags)
                )
            )
            if normalized:
                tags_by_method[(str(key[0]), str(key[1]))] = normalized
    for item in method_list:
        item_tags = getattr(item, "_policy_tags", ())
        if item_tags:
            tags_by_method[(str(item["owner"]), str(item["name"]))] = tuple(item_tags)
    if tags_by_method:
        with _SCHEMA_TAGS_LOCK:
            _SCHEMA_TAGS_BY_HASH[schema_hash] = dict(tags_by_method)
    return _TaggedSchema(body, tags_by_method)


def validate_schema(schema: Mapping[str, Any]) -> None:
    if schema.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION!r}")
    device_type = str(schema.get("device_type") or "")
    client_class = str(schema.get("client_class") or "")
    if (
        not device_type.isidentifier()
        or keyword.iskeyword(device_type)
        or not client_class.isidentifier()
        or keyword.iskeyword(client_class)
    ):
        raise ValueError("device_type and client_class must be identifiers")

    advertised_profiles = {
        str(item) for item in schema.get("hardware_profiles", ())
    }
    profile_ids: set[str] = set()
    for entry in schema.get("hardware_profile_definitions", ()):
        profile_id = str(entry.get("profile_id") or "")
        if not profile_id or profile_id in profile_ids:
            raise ValueError(
                f"duplicate or missing hardware profile definition: {profile_id!r}"
            )
        if profile_id not in advertised_profiles:
            raise ValueError(
                f"hardware profile definition {profile_id!r} is not advertised"
            )
        profile_ids.add(profile_id)

    object_paths: set[str] = set()
    for entry in schema.get("objects", ()):
        if entry.get("kind") not in OBJECT_KINDS:
            raise ValueError(f"invalid object kind for {entry.get('python_path')!r}")
        path = str(entry.get("python_path") or "")
        if not path or path in object_paths:
            raise ValueError(f"duplicate or missing object python_path: {path!r}")
        if any(
            not part.isidentifier() or keyword.iskeyword(part)
            for part in path.split(".")
        ):
            raise ValueError(f"invalid object python_path: {path!r}")
        for alias in entry.get("aliases", ()):
            if any(
                not part.isidentifier() or keyword.iskeyword(part)
                for part in str(alias).split(".")
            ):
                raise ValueError(f"invalid object alias: {alias!r}")
        object_paths.add(path)

    method_keys: set[tuple[str, str]] = set()
    for entry in schema.get("methods", ()):
        if entry.get("execution") not in EXECUTION_KINDS:
            raise ValueError(f"invalid execution kind for {entry.get('name')!r}")
        key = (str(entry.get("owner") or ""), str(entry.get("name") or ""))
        if not all(key) or key in method_keys:
            raise ValueError(f"duplicate or missing method: {key!r}")
        if (
            any(
                not part.isidentifier() or keyword.iskeyword(part)
                for part in key[0].split(".")
            )
            or not key[1].isidentifier()
            or keyword.iskeyword(key[1])
        ):
            raise ValueError(f"invalid method identifier: {key!r}")
        method_keys.add(key)
        overload_ids: set[str] = set()
        for candidate in entry.get("overloads", ()):
            overload_id = str(candidate.get("id") or "")
            if not overload_id or overload_id in overload_ids:
                raise ValueError(f"duplicate or missing overload id for {key!r}")
            overload_ids.add(overload_id)
            parameter_names: set[str] = set()
            for arg in candidate.get("parameters", ()):
                parameter_name = str(arg.get("name") or "")
                if (
                    not parameter_name.isidentifier()
                    or keyword.iskeyword(parameter_name)
                    or parameter_name in parameter_names
                ):
                    raise ValueError(f"invalid parameter name in {key!r}")
                parameter_names.add(parameter_name)
                if arg.get("kind") not in PARAMETER_KINDS:
                    raise ValueError(f"invalid parameter kind in {key!r}")
                if arg.get("direction") not in PARAMETER_DIRECTIONS:
                    raise ValueError(f"invalid parameter direction in {key!r}")

    coverage = dict(schema.get("coverage") or {})
    valid_coverage = {
        "implemented",
        "implemented_with_documented_remote_difference",
        "unsupported_by_hardware_native_equivalent",
        "policy_disabled",
        "deferred",
    }
    bad = {key: value for key, value in coverage.items() if value not in valid_coverage}
    if bad:
        raise ValueError(f"invalid coverage classifications: {bad!r}")
    _json_safe(dict(schema), "schema")
