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

"""Server- and host-side function policy tag helpers."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

BLOCK_ALL_TAG = "*"
GRANT_ALL_TAG = "*"  # wire value only (admin group / master token); never accepted from user input
INVERTED_TAG_PREFIX = "+"
HOST_FUNCTION_TAGS_CAPABILITY = "function_tags"
OLD_HOST_TAGS_ERROR = (
    "this device's host is too old to enforce your group's restrictions; "
    "ask an admin to update it"
)


def normalize_tags(tag: Any) -> tuple[str, ...]:
    """Normalize a single tag string or a tuple/list of tag strings.

    Tags are compared case-insensitively (casefold), while preserving the
    original spelling of the first occurrence for display.
    """
    if tag is None:
        return ()
    if isinstance(tag, str):
        items: Iterable[Any] = (tag,)
    elif isinstance(tag, (list, tuple)):
        items = tag
    else:
        raise TypeError("tag must be a string or a tuple/list of strings")

    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"tag must be a string, got {type(item).__name__}")
        cleaned = item.strip()
        if not cleaned:
            raise ValueError("tag must not be empty")
        folded = cleaned.casefold()
        if folded not in seen:
            seen.add(folded)
            out.append(cleaned)
    return tuple(out)


def is_inverted_tag(tag: Any) -> bool:
    """Return True when ``tag`` is an inverted (opt-in) tag starting with '+'."""
    if not isinstance(tag, str):
        return False
    cleaned = tag.strip()
    return len(cleaned) > len(INVERTED_TAG_PREFIX) and cleaned.startswith(INVERTED_TAG_PREFIX)


def normalize_whitelisted_tags(tag: Any) -> tuple[str, ...]:
    """Normalize whitelisted tag input, storing entries without a leading '+'.

    Accepts either ``SIDECAR`` or ``+SIDECAR`` and deduplicates case-insensitively
    while preserving the first occurrence's display spelling (without '+').
    """
    if tag is None:
        return ()
    if isinstance(tag, str):
        items: Iterable[Any] = (tag,)
    elif isinstance(tag, (list, tuple)):
        items = tag
    else:
        raise TypeError("tag must be a string or a tuple/list of strings")

    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"tag must be a string, got {type(item).__name__}")
        cleaned = item.strip()
        if cleaned.startswith(INVERTED_TAG_PREFIX):
            cleaned = cleaned[len(INVERTED_TAG_PREFIX):]
        if (
            not cleaned
            or cleaned != cleaned.strip()
            or cleaned.startswith(INVERTED_TAG_PREFIX)
            or cleaned == GRANT_ALL_TAG
        ):
            raise ValueError(f"invalid whitelisted tag: {item!r}")
        folded = cleaned.casefold()
        if folded not in seen:
            seen.add(folded)
            out.append(cleaned)
    return tuple(out)


def _is_v2_schema_mapping(schema: Any) -> bool:
    from .v2 import _TaggedSchema

    if isinstance(schema, _TaggedSchema):
        return True
    if not isinstance(schema, Mapping):
        return False
    return schema.get("schema_version") == "2.0" and "methods" in schema


def inverted_tags_of(schema: Any) -> tuple[str, ...]:
    """Return all inverted tags (with leading '+') declared on a v1 or v2 schema.

    Accepts a v2 schema dict (``_TaggedSchema`` or a v2 schema mapping), a v1
    ``DeviceSchema`` instance (which may also expose ``get_idl_v2()``), or a v2
    inventory wrapper exposing ``get_idl_v2()``. Raises ``TypeError`` if
    ``schema`` is not a readable schema object.
    """
    from .v2 import get_schema_tags

    collected: list[str] = []
    recognized = False

    if _is_v2_schema_mapping(schema):
        recognized = True
        for tags in get_schema_tags(schema).values():
            collected.extend(tags)
    else:
        exposed = getattr(schema, "_exposed", None)
        if isinstance(exposed, Mapping):
            recognized = True
            for entry in exposed.values():
                entry_tags = getattr(entry, "policy_tags", None)
                if entry_tags is None:
                    entry_tags = getattr(entry, "tags", ())
                collected.extend(entry_tags)
        get_v2 = getattr(schema, "get_idl_v2", None)
        if callable(get_v2):
            v2_schema = get_v2()
            if not _is_v2_schema_mapping(v2_schema):
                raise TypeError("get_idl_v2() did not return a readable v2 schema")
            recognized = True
            for tags in get_schema_tags(v2_schema).values():
                collected.extend(tags)

    if not recognized:
        raise TypeError(f"unreadable device schema: {type(schema).__name__}")

    seen: set[str] = set()
    out: list[str] = []
    for item in collected:
        if not is_inverted_tag(item):
            continue
        cleaned = item.strip()
        folded = cleaned.casefold()
        if folded not in seen:
            seen.add(folded)
            out.append(cleaned)
    return tuple(out)


def clean_blocked_tags(blocked_tags: Any) -> tuple[str, ...]:
    """Normalize a blocked-tag collection, failing closed to (BLOCK_ALL_TAG,) if malformed."""
    if blocked_tags is None:
        return ()
    if isinstance(blocked_tags, (str, bytes, Mapping)) or not isinstance(blocked_tags, Iterable):
        return (BLOCK_ALL_TAG,)
    items = tuple(blocked_tags)
    if not items:
        return ()
    try:
        return normalize_tags(items)
    except (TypeError, ValueError):
        return (BLOCK_ALL_TAG,)


def clean_granted_tags(granted_tags: Any) -> tuple[str, ...]:
    """Normalize granted inverted-tag names (no leading '+'), failing closed to () if malformed.

    ``("*",)`` (GRANT_ALL_TAG) grants every inverted tag; only the lab sends it, for
    admin-group holders and master tokens.
    """
    if granted_tags is None:
        return ()
    if isinstance(granted_tags, (str, bytes, Mapping)) or not isinstance(granted_tags, Iterable):
        return ()
    try:
        items = tuple(granted_tags)
        return normalize_tags(
            tuple(item.strip()[len(INVERTED_TAG_PREFIX):] if is_inverted_tag(item) else item for item in items)
        )
    except (TypeError, ValueError):
        return ()


def find_blocked_tag(
    method_tags: Iterable[str],
    blocked_tags: Iterable[str],
    granted_tags: Iterable[str] = (),
) -> str | None:
    """Return the first method tag (display text) that policy refuses, or None.

    Plain tags are refused when listed in ``blocked_tags`` (or ``*`` is). Inverted
    ``+X`` tags are default-deny: refused unless ``X`` (or ``*``) is in ``granted_tags``.
    """
    if not method_tags:
        return None
    blocked = {item.casefold() for item in clean_blocked_tags(blocked_tags)}
    block_all = BLOCK_ALL_TAG in blocked
    granted = {item.casefold() for item in clean_granted_tags(granted_tags)}
    grant_all = GRANT_ALL_TAG in granted
    for item in method_tags:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        if is_inverted_tag(cleaned):
            if not grant_all and cleaned[len(INVERTED_TAG_PREFIX):].casefold() not in granted:
                return cleaned
        elif block_all or cleaned.casefold() in blocked:
            return cleaned
    return None


def blocked_tag_message(function_name: str, tag: str) -> str:
    """Format the standard refusal message for a tag-blocked RPC."""
    return f"{function_name} is blocked for your user groups on this device (tag {tag})"


def v1_method_name(prop: str, verb: str) -> str | None:
    """Map a v1 RPC (prop, verb) pair to its DeviceSchema method name."""
    if verb == "GET":
        return f"get_{prop}"
    if verb == "SET":
        return f"set_{prop}"
    if verb in ("CALL0", "CALL1", "CALLN"):
        return f"call_{prop}"
    return None


def v1_function_label(prop: str, verb: str) -> str:
    """Human-readable function label for a v1 RPC error message."""
    if verb == "GET":
        return f"get_{prop}"
    if verb == "SET":
        return f"set_{prop}"
    return prop
