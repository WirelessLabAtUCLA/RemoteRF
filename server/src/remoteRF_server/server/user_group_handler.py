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

import logging
import sqlite3
from datetime import datetime
import time
import sys
import json
import threading
from pathlib import Path
from functools import wraps
from typing import Optional, Tuple, List

from remoterf_device_core.idl.tags import (
    BLOCK_ALL_TAG,
    normalize_tags,
    normalize_whitelisted_tags,
)

from ..common.utils import *
from .federation.migrations import ADMIN_GROUP, migrate_gate_f_usergroups_schema
from .global_onboarding import RELAYED

logger = logging.getLogger(__name__)
DEFAULT_HORIZON_SEC = 7 * 86400  # how far ahead a reservation may start; 0 = no limit

import os
import sys

def whitelist_allows(whitelist, device_id) -> bool:
    """An empty whitelist is unrestricted: the group may use every device."""
    if whitelist is None:
        return False
    return not whitelist or device_id in whitelist


def _parse_devices_whitelist(raw) -> Optional[list[int]]:
    """Parse a stored devices_whitelist value, returning None if malformed."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            if "," not in text:
                return None
            parts = [p.strip() for p in text.split(",")]
            if not parts or any(not p for p in parts):
                return None
            try:
                return [int(p) for p in parts]
            except ValueError:
                return None
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        return None

    if not isinstance(parsed, list):
        return None

    out: list[int] = []
    for item in parsed:
        if isinstance(item, bool):
            return None
        if isinstance(item, int):
            out.append(item)
        elif isinstance(item, str):
            stripped = item.strip()
            if not stripped:
                return None
            try:
                out.append(int(stripped))
            except ValueError:
                return None
        else:
            return None
    return out


def _parse_blacklisted_tags(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return [BLOCK_ALL_TAG]
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        return [BLOCK_ALL_TAG]
    if not isinstance(parsed, list):
        return [BLOCK_ALL_TAG]
    try:
        return list(normalize_tags(parsed))
    except (TypeError, ValueError):
        return [BLOCK_ALL_TAG]


def _parse_whitelisted_tags(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return []
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        return []
    if not isinstance(parsed, list):
        return []
    try:
        return list(normalize_whitelisted_tags(parsed))
    except (TypeError, ValueError):
        return []


class UserGroupHandler:
    '''
    Handles user groups and enrollment codes.
        create_user_group -> Optional[int]
        delete_user_group -> bool
        edit_user_group -> bool
        get_all_user_groups -> list[dict]
        create_enrollment_codes -> str
        generate_random_enrollment_code_names -> list[str]
        delete_enrollment_code (by code_name) -> bool
        delete_enrollment_code (by group_id) -> bool
        get_all_enrollment_codes -> list[dict]
        enroll_user_with_code -> bool
        get_users_devices -> list[int]
        get_users_max_reservation_time -> tuple[bool, int]
        get_users_max_reservations -> tuple[bool, int]
    '''
    
    def __init__(self):
        self.filepath = get_db_dir() / 'usergroups.db'
        
        # print("DB path:", self.filepath)
        # print("Parent exists:", self.filepath.parent.exists(), "is_dir:", self.filepath.parent.is_dir())
        # print("Writable:", os.access(self.filepath.parent, os.W_OK))
        
        self.db = sqlite3.connect(self.filepath)
        self.cursor = self.db.cursor()
        
        self.cursor.execute('''
        CREATE TABLE IF NOT EXISTS UserGroups (
            group_id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_name TEXT NOT NULL UNIQUE,
            devices_whitelist TEXT NOT NULL DEFAULT '[]',  -- JSON array, e.g. "[0,1,2]"
            max_reservation_time_sec INTEGER NOT NULL,
            max_reservations INTEGER NOT NULL,
            lifetime_sec INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ''')
        
        self.cursor.execute('''
        CREATE TABLE IF NOT EXISTS UsersLookup (
            user_id INTEGER NOT NULL,
            group_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, group_id)
        );
        ''')
        
        self.cursor.execute('''
        CREATE TABLE IF NOT EXISTS EnrollmentCodes (
            code_id INTEGER PRIMARY KEY AUTOINCREMENT,
            code_name TEXT NOT NULL UNIQUE,
            group_id INTEGER NOT NULL,
            uses INTEGER NOT NULL,
            duration_sec INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ''')

        migrate_gate_f_usergroups_schema(self.db)  # also adds UserGroups.lan_only

        # A lab's own narrower or expiring 'admin' group keeps its members, limits and
        # shares under a new name, so nobody silently gains every device.
        self.cursor.execute(
            "UPDATE UserGroups SET group_name = ? || '-old-' || group_id WHERE group_name = ?"
            " AND (devices_whitelist != '[]' OR lifetime_sec != 0)",
            (ADMIN_GROUP, ADMIN_GROUP),
        )
        self.cursor.execute(
            "INSERT OR IGNORE INTO UserGroups (group_name, devices_whitelist, max_reservation_time_sec,"
            " max_reservations, lifetime_sec, created_at) VALUES (?, '[]', 3600, 999, 0, ?)",
            (ADMIN_GROUP, datetime.now()),
        )
        
        self.cursor.close()
        self.db.commit()
        self.db.close()
        self.lock = threading.RLock()
        self._policy_version = 0

    def _bump_policy_version(self) -> None:
        self._policy_version = int(getattr(self, "_policy_version", 0)) + 1

    def _notify_policy_change(self) -> None:
        try:
            from . import reservation as _res

            if getattr(_res, "user_group_handler", None) is not self:
                return
            handler = getattr(_res, "reservation_handler", None)
            reeval = getattr(handler, "reevaluate_active_holders", None)
            if callable(reeval):
                reeval()
        except Exception:
            logger.warning("Failed re-evaluating active holders after group edit", exc_info=True)

    @db_connection
    def create_user_group(
        self,
        *,
        group_name: str,
        devices_whitelist: list[int],
        max_reservation_time_sec: int,
        max_reservations: int,
        lifetime_sec: int,
        lan_only: bool = False,
        max_horizon_sec: int = DEFAULT_HORIZON_SEC,
        blacklisted_tags: list[str] | None = None,
        whitelisted_tags: list[str] | None = None,
    ) -> Optional[int]:
        try:
            if not isinstance(group_name, str) or not group_name.strip():
                return None

            if devices_whitelist is None:
                devices_whitelist = []
            if not isinstance(devices_whitelist, (list, tuple)):
                return None

            try:
                devices_whitelist = sorted({int(d) for d in devices_whitelist})
            except Exception:
                return None

            if blacklisted_tags is None:
                tags_list: list[str] = []
            else:
                if isinstance(blacklisted_tags, str) or not isinstance(blacklisted_tags, (list, tuple)):
                    return None
                try:
                    tags_list = list(normalize_tags(blacklisted_tags))
                except (TypeError, ValueError):
                    return None

            if whitelisted_tags is None:
                wl_tags_list: list[str] = []
            else:
                if isinstance(whitelisted_tags, str) or not isinstance(whitelisted_tags, (list, tuple)):
                    return None
                try:
                    wl_tags_list = list(normalize_whitelisted_tags(whitelisted_tags))
                except (TypeError, ValueError):
                    return None

            try:
                max_reservation_time_sec = int(max_reservation_time_sec)
                max_reservations = int(max_reservations)
                lifetime_sec = int(lifetime_sec)
                max_horizon_sec = int(max_horizon_sec)
            except Exception:
                return None

            if max_reservation_time_sec <= 0:
                return None
            if max_reservations < 0:
                return None
            if lifetime_sec < 0 or max_horizon_sec < 0:
                return None

            devices_json = json.dumps(devices_whitelist)
            tags_json = json.dumps(tags_list)
            wl_tags_json = json.dumps(wl_tags_list)

            # ---- insert ----
            self.cursor.execute(
                """
                INSERT INTO UserGroups
                (group_name, devices_whitelist, max_reservation_time_sec, max_reservations, lifetime_sec, created_at, lan_only, max_horizon_sec, blacklisted_tags, whitelisted_tags)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_name.strip(),
                    devices_json,
                    max_reservation_time_sec,
                    max_reservations,
                    lifetime_sec,
                    datetime.now(),
                    int(bool(lan_only)),
                    max_horizon_sec,
                    tags_json,
                    wl_tags_json,
                ),
            )
            group_id = self.cursor.lastrowid
            return int(group_id) if group_id is not None else None

        except Exception:
            return None

    def _user_group_ids(self, uid: int) -> list[int]:
        """Groups that apply to the current call.

        Not a @db_connection method: it runs on the caller's open cursor.
        """
        self.cursor.execute(
            "SELECT ul.group_id FROM UsersLookup ul "
            "JOIN UserGroups g ON g.group_id = ul.group_id "
            "WHERE ul.user_id = ? AND (g.lan_only = 0 OR ? = 0)",
            (uid, int(RELAYED.get())),
        )
        return [int(r[0]) for r in self.cursor.fetchall() or [] if r and r[0] is not None]

    @db_connection
    def user_is_lan_only(self, *, uid: int) -> bool:
        """Every group this user belongs to is LAN-only (and there is at least one)."""
        self.cursor.execute(
            "SELECT COUNT(*), SUM(g.lan_only = 0) FROM UsersLookup ul "
            "JOIN UserGroups g ON g.group_id = ul.group_id WHERE ul.user_id = ?",
            (int(uid),),
        )
        total, open_groups = self.cursor.fetchone() or (0, 0)
        return int(total or 0) > 0 and int(open_groups or 0) == 0

    @db_connection
    def code_is_account_only(self, *, code_name: str) -> bool:
        self.cursor.execute(
            "SELECT 1 FROM EnrollmentCodes WHERE code_name = ? AND group_id = -1 AND cluster_name IS NULL LIMIT 1",
            (str(code_name).strip(),),
        )
        return self.cursor.fetchone() is not None

    @db_connection
    def code_is_lan_only(self, *, code_name: str) -> bool:
        self.cursor.execute(
            "SELECT g.lan_only FROM EnrollmentCodes c "
            "JOIN UserGroups g ON g.group_id = c.group_id WHERE c.code_name = ? LIMIT 1",
            (str(code_name).strip(),),
        )
        row = self.cursor.fetchone()
        return bool(row and row[0])

    @db_connection
    def get_groups_user_in(self, *, uid: int) -> list[str]:
        try:
            uid = int(uid)
            if uid < 0:
                return []

            # 1) Fetch group_ids the user is in
            gid_rows = [(g,) for g in self._user_group_ids(uid)]
            group_ids = []
            for r in gid_rows:
                if not r or r[0] is None:
                    continue
                try:
                    gid = int(r[0])
                except Exception:
                    continue
                if gid > 0:
                    group_ids.append(gid)

            if not group_ids:
                return []

            # de-dupe, stable order
            seen_gid = set()
            group_ids_unique = []
            for gid in group_ids:
                if gid in seen_gid:
                    continue
                seen_gid.add(gid)
                group_ids_unique.append(gid)

            # 2) Fetch group names from UserGroups using those ids
            placeholders = ",".join(["?"] * len(group_ids_unique))
            self.cursor.execute(
                f"""
                SELECT group_name
                FROM UserGroups
                WHERE group_id IN ({placeholders})
                ORDER BY group_name ASC
                """,
                tuple(group_ids_unique),
            )
            rows = self.cursor.fetchall() or []

            # de-dupe defensively, preserve order
            out: list[str] = []
            seen_name: set[str] = set()
            for r in rows:
                if not r or r[0] is None:
                    continue
                name = str(r[0]).strip()
                if not name or name in seen_name:
                    continue
                seen_name.add(name)
                out.append(name)

            return out
        except Exception:
            return []



    def delete_user_group(self, *, group_id: int) -> bool:
        """Delete a group; then (outside this handler's lock: logins take the
        reservation lock first, then this one) a RemoteRF Global account's
        login here that no other group holds goes with it."""
        members = self._group_members(group_id)
        deleted = self._delete_user_group(group_id=group_id)
        if deleted:
            if members:
                try:
                    from .reservation import reservation_handler

                    reservation_handler.drop_orphans(members)
                except Exception:  # noqa: BLE001 - the group is gone either way
                    pass
            self._notify_policy_change()
        return deleted

    @db_connection
    def _group_members(self, group_id) -> list[int]:
        try:
            return [row[0] for row in self.cursor.execute(
                "SELECT user_id FROM UsersLookup WHERE group_id = ?", (int(group_id),)).fetchall()]
        except (TypeError, ValueError):
            return []

    @db_connection
    def _delete_user_group(
        self, 
        *, 
        group_id: int
    ) -> bool:
        try:
            try:
                group_id = int(group_id)
            except Exception:
                return False
            if group_id <= 0:
                return False

            self.cursor.execute(
                "SELECT 1 FROM UserGroups WHERE group_id = ? AND group_name != ? LIMIT 1",
                (group_id, ADMIN_GROUP),
            )
            if self.cursor.fetchone() is None:
                return False

            # cleanup
            self.cursor.execute("DELETE FROM EnrollmentCodes WHERE group_id = ?", (group_id,))
            self.cursor.execute("DELETE FROM UsersLookup WHERE group_id = ?", (group_id,))
            self.cursor.execute("DELETE FROM UserGroups WHERE group_id = ?", (group_id,))
            self._bump_policy_version()

            return True
        except Exception:
            return False

    def edit_user_group(
        self,
        *,
        group_id: int,
        group_name: str = None,
        devices_whitelist: list[int] = None,
        max_reservation_time_sec: int = None,
        max_reservations: int = None,
        lifetime_sec: int = None,
        lan_only: bool = None,
        max_horizon_sec: int = None,
        blacklisted_tags: list[str] = None,
        whitelisted_tags: list[str] = None,
    ) -> bool:
        updated = self._edit_user_group(
            group_id=group_id,
            group_name=group_name,
            devices_whitelist=devices_whitelist,
            max_reservation_time_sec=max_reservation_time_sec,
            max_reservations=max_reservations,
            lifetime_sec=lifetime_sec,
            lan_only=lan_only,
            max_horizon_sec=max_horizon_sec,
            blacklisted_tags=blacklisted_tags,
            whitelisted_tags=whitelisted_tags,
        )
        if updated and any(
            field is not None
            for field in (whitelisted_tags, blacklisted_tags, lan_only, devices_whitelist)
        ):
            self._notify_policy_change()
        return updated

    @db_connection
    def _edit_user_group(
        self,
        *,
        group_id: int,
        group_name: str = None,
        devices_whitelist: list[int] = None,
        max_reservation_time_sec: int = None,
        max_reservations: int = None,
        lifetime_sec: int = None,
        lan_only: bool = None,
        max_horizon_sec: int = None,
        blacklisted_tags: list[str] = None,
        whitelisted_tags: list[str] = None,
    ) -> bool:
        try:
            try:
                group_id = int(group_id)
            except Exception:
                return False
            if group_id <= 0:
                return False

            self.cursor.execute("SELECT group_name FROM UserGroups WHERE group_id = ? LIMIT 1", (group_id,))
            row = self.cursor.fetchone()
            if row is None:
                return False
            if row[0] == ADMIN_GROUP and (
                (group_name is not None and str(group_name).strip() != ADMIN_GROUP)
                or devices_whitelist
                or (lifetime_sec is not None and int(lifetime_sec) != 0)
                or bool(blacklisted_tags)
                or bool(lan_only)
            ):
                return False

            # dynamic update
            sets = []
            params = []

            if group_name is not None:
                group_name = str(group_name).strip()
                if group_name == "":
                    return False
                sets.append("group_name = ?")
                params.append(group_name)

            if devices_whitelist is not None:
                try:
                    wl = [int(x) for x in list(devices_whitelist)]
                except Exception:
                    return False
                wl = sorted(set(wl))
                sets.append("devices_whitelist = ?")
                params.append(json.dumps(wl))

            if max_reservation_time_sec is not None:
                try:
                    v = int(max_reservation_time_sec)
                except Exception:
                    return False
                if v <= 0:
                    return False
                sets.append("max_reservation_time_sec = ?")
                params.append(v)

            if max_reservations is not None:
                try:
                    v = int(max_reservations)
                except Exception:
                    return False
                if v <= 0:
                    return False
                sets.append("max_reservations = ?")
                params.append(v)

            if lifetime_sec is not None:
                try:
                    v = int(lifetime_sec)
                except Exception:
                    return False
                if v < 0:
                    return False
                sets.append("lifetime_sec = ?")
                params.append(v)

            if lan_only is not None:
                sets.append("lan_only = ?")
                params.append(int(bool(lan_only)))

            if max_horizon_sec is not None:
                try:
                    v = int(max_horizon_sec)
                except Exception:
                    return False
                if v < 0:
                    return False
                sets.append("max_horizon_sec = ?")
                params.append(v)

            if blacklisted_tags is not None:
                if isinstance(blacklisted_tags, str) or not isinstance(blacklisted_tags, (list, tuple)):
                    return False
                try:
                    tags_list = list(normalize_tags(blacklisted_tags))
                except (TypeError, ValueError):
                    return False
                sets.append("blacklisted_tags = ?")
                params.append(json.dumps(tags_list))

            if whitelisted_tags is not None:
                if isinstance(whitelisted_tags, str) or not isinstance(whitelisted_tags, (list, tuple)):
                    return False
                try:
                    wl_tags_list = list(normalize_whitelisted_tags(whitelisted_tags))
                except (TypeError, ValueError):
                    return False
                sets.append("whitelisted_tags = ?")
                params.append(json.dumps(wl_tags_list))

            if not sets:
                return False

            params.append(group_id)
            sql = f"UPDATE UserGroups SET {', '.join(sets)} WHERE group_id = ?"
            self.cursor.execute(sql, tuple(params))
            self._bump_policy_version()
            return True
        except Exception:
            return False

    @db_connection
    def get_all_user_groups(self, include_users: bool) -> list[dict]:
        try:
            include_users = bool(include_users)

            cols = {
                str(r[1])
                for r in self.cursor.execute("PRAGMA table_info(UserGroups)").fetchall() or []
            }
            wl_col = "whitelisted_tags" if "whitelisted_tags" in cols else "'[]'"
            self.cursor.execute(f"""
                SELECT
                    group_id,
                    group_name,
                    devices_whitelist,
                    max_reservation_time_sec,
                    max_reservations,
                    lifetime_sec,
                    created_at,
                    lan_only,
                    max_horizon_sec,
                    blacklisted_tags,
                    {wl_col}
                FROM UserGroups
                ORDER BY group_id ASC
            """)
            rows = self.cursor.fetchall() or []

            groups: list[dict] = []
            gid_to_users: dict[int, list[int]] = {}

            if include_users:
                self.cursor.execute("""
                    SELECT user_id, group_id
                    FROM UsersLookup
                """)
                urows = self.cursor.fetchall() or []
                for user_id, group_id in urows:
                    try:
                        gid = int(group_id)
                        uid = int(user_id)
                    except Exception:
                        continue
                    gid_to_users.setdefault(gid, []).append(uid)

                # sort
                for gid in gid_to_users:
                    gid_to_users[gid] = sorted(set(gid_to_users[gid]))

            for r in rows:
                try:
                    gid = int(r[0])
                    name = str(r[1])
                    wl_raw = r[2] if r[2] is not None else "[]"
                    try:
                        wl = json.loads(wl_raw) if isinstance(wl_raw, str) else wl_raw
                        wl = [int(x) for x in (wl or [])]
                        wl = sorted(set(wl))
                    except Exception:
                        wl = []
                    max_t = int(r[3])
                    max_r = int(r[4])
                    life = int(r[5])
                    created_at = r[6]
                except Exception:
                    continue

                entry = {
                    "group_id": gid,
                    "group_name": name,
                    "devices_whitelist": wl,
                    "max_reservation_time_sec": max_t,
                    "max_reservations": max_r,
                    "lifetime_sec": life,
                    "lan_only": bool(r[7]),
                    "max_horizon_sec": int(r[8]),
                    "blacklisted_tags": _parse_blacklisted_tags(r[9]),
                    "whitelisted_tags": _parse_whitelisted_tags(r[10]),
                    "created_at": str(created_at) if created_at is not None else None,
                }
                if include_users:
                    entry["users"] = gid_to_users.get(gid, [])
                groups.append(entry)

            return groups
        except Exception:
            return []

    @db_connection
    def create_enrollment_codes(
        self,
        *,
        code_names: list[str],
        group_id: int,
        uses: int,
        duration_sec: int
    ) -> str:
        try:
            # Basic sanitize / type normalization
            if not isinstance(code_names, list) or len(code_names) == 0:
                return ""

            group_id = int(group_id)
            uses = int(uses)
            duration_sec = int(duration_sec)

            if group_id < -1 or uses <= 0 or duration_sec < 0:
                return ""

            # -1 is an account-only code: the account joins no group, for a
            # lab whose devices come from clusters.
            if group_id >= 0:
                self.cursor.execute("SELECT 1 FROM UserGroups WHERE group_id = ? LIMIT 1", (group_id,))
                if self.cursor.fetchone() is None:
                    return ""

            # Clean + de-dupe (preserve order)
            cleaned: list[str] = []
            seen: set[str] = set()
            for c in code_names:
                if not isinstance(c, str):
                    continue
                c = c.strip()
                if not c:
                    continue
                if c in seen:
                    continue
                seen.add(c)
                cleaned.append(c)

            if not cleaned:
                return ""

            # Insert many, silently skip conflicts/invalid rows
            created = 0
            for code in cleaned:
                try:
                    self.cursor.execute(
                        """
                        INSERT OR IGNORE INTO EnrollmentCodes
                            (code_name, group_id, uses, duration_sec, created_at)
                        VALUES
                            (?, ?, ?, ?, ?)
                        """,
                        (code, group_id, uses, duration_sec, datetime.now()),
                    )
                    if getattr(self.cursor, "rowcount", 0) == 1:
                        created += 1
                except Exception:
                    continue

            return f"Created {created}/{len(cleaned)} enrollment codes."
        except Exception:
            return ""


    @db_connection
    def generate_random_enrollment_code_names(
        self, *, count: int, char_count: int
    ) -> list[str]:
        try:
            count = int(count)
            char_count = int(char_count)

            if count <= 0 or char_count <= 0:
                return []

            import secrets
            import string

            alphabet = string.ascii_uppercase + string.digits

            # Pull existing codes once so we can reroll locally without hammering the DB.
            try:
                self.cursor.execute("SELECT code_name FROM EnrollmentCodes")
                existing_rows = self.cursor.fetchall() or []
                existing: set[str] = {
                    str(r[0]).strip() for r in existing_rows if r and r[0] is not None and str(r[0]).strip()
                }
            except Exception:
                existing = set()

            created: list[str] = []
            used: set[str] = set(existing)  # prevents collisions with DB + within this batch

            max_attempts = max(1000, count * 200)
            attempts = 0

            while len(created) < count and attempts < max_attempts:
                attempts += 1
                code = "".join(secrets.choice(alphabet) for _ in range(char_count))
                if code in used:
                    continue
                used.add(code)
                created.append(code)

            return created
        except Exception:
            return []
    
    @db_connection
    def delete_enrollment_code_name(self, *, code_name: str) -> bool:
        try:
            if not isinstance(code_name, str):
                return False

            code_name = code_name.strip()
            if not code_name:
                return False

            self.cursor.execute(
                "SELECT 1 FROM EnrollmentCodes WHERE code_name = ? LIMIT 1",
                (code_name,),
            )
            if self.cursor.fetchone() is None:
                return False

            self.cursor.execute(
                "DELETE FROM EnrollmentCodes WHERE code_name = ?",
                (code_name,),
            )
            return self.cursor.rowcount > 0
        except Exception:
            return False

    @db_connection
    def delete_enrollment_code_id(self, *, group_id: int) -> bool:
        try:
            group_id = int(group_id)
            if group_id < 0:
                return False

            self.cursor.execute(
                "DELETE FROM EnrollmentCodes WHERE group_id = ?",
                (group_id,),
            )
            return self.cursor.rowcount > 0
        except Exception:
            return False
    
    @db_connection
    def get_all_enrollment_codes(self) -> list[dict]:
        try:
            self.cursor.execute(
                "SELECT code_id, code_name, group_id, uses, duration_sec, "
                "federation_contract_id, federation_contract_version, "
                "allowed_issuer_deployment_id, federation_expires_at, cluster_name "
                "FROM EnrollmentCodes"
            )
            rows = self.cursor.fetchall() or []

            out: list[dict] = []
            for r in rows:
                try:
                    out.append(
                        {
                            "code_id": int(r[0]),
                            "code_name": (
                                "[federated-redacted]" if r[5] is not None else str(r[1])
                            ),
                            "group_id": int(r[2]),
                            "uses": int(r[3]),
                            "duration_sec": int(r[4]),
                            "federation_contract_id": r[5],
                            "federation_contract_version": r[6],
                            "allowed_issuer_deployment_id": r[7],
                            "federation_expires_at": r[8],
                            "cluster_name": r[9],
                        }
                    )
                except Exception:
                    continue

            return out
        except Exception:
            return []
        
    @db_connection
    def validate_enrollment_code(self, *, code_name: str) -> bool:
        # Check if enrollment code exists and has remaining uses
        try:
            if not isinstance(code_name, str):
                return False
            code_name = code_name.strip()
            if not code_name:
                return False

            self.cursor.execute(
                "SELECT uses, federation_contract_id, federation_contract_version, "
                "allowed_issuer_deployment_id FROM EnrollmentCodes "
                "WHERE code_name = ? LIMIT 1",
                (code_name,),
            )
            row = self.cursor.fetchone()
            if row is None:
                return False

            try:
                uses_left = int(row[0])
            except Exception:
                return False
            if RELAYED.get() and self.code_is_lan_only(code_name=code_name):
                return False
            return uses_left > 0 and all(value is None for value in row[1:])
        except Exception:
            return False
    
    @db_connection
    def enroll_user_with_code(self, *, uid: int, code_name: str) -> bool:
        # Add into users table, and decrement uses in enrollment codes table
        try:
            uid = int(uid)
            code_name = str(code_name).strip()
            if uid < 0 or not code_name:
                return False

            # look up code + ensure it exists and has remaining uses
            # Federated and cluster codes are redeemed elsewhere: any of the
            # trailing columns set means this is not a plain code.
            self.cursor.execute(
                "SELECT group_id, uses, federation_contract_id, "
                "federation_contract_version, allowed_issuer_deployment_id, cluster_name "
                "FROM EnrollmentCodes WHERE code_name = ? LIMIT 1",
                (code_name,),
            )
            row = self.cursor.fetchone()
            if row is None:
                return False

            group_id = int(row[0])
            uses_left = int(row[1])
            if (
                group_id < -1
                or uses_left <= 0
                or any(value is not None for value in row[2:])
            ):
                return False

            if group_id >= 0:
                # ensure group exists, and is reachable from where this call came from
                self.cursor.execute("SELECT lan_only FROM UserGroups WHERE group_id = ? LIMIT 1", (group_id,))
                group = self.cursor.fetchone()
                if group is None or (RELAYED.get() and group[0]):
                    return False

                # insert enrollment
                self.cursor.execute(
                    "SELECT 1 FROM UsersLookup WHERE user_id = ? AND group_id = ? LIMIT 1",
                    (uid, group_id),
                )
                if self.cursor.fetchone() is None:
                    self.cursor.execute(
                        "INSERT INTO UsersLookup (user_id, group_id) VALUES (?, ?)",
                        (uid, group_id),
                    )
            # an account-only code (-1) joins nothing; it is just consumed

            # decrement uses (guard again in SQL)
            self.cursor.execute(
                "UPDATE EnrollmentCodes SET uses = uses - 1 WHERE code_name = ? AND uses > 0",
                (code_name,),
            )
            if self.cursor.rowcount <= 0:
                return False

            # delete code if exhausted
            self.cursor.execute(
                "DELETE FROM EnrollmentCodes WHERE code_name = ? AND uses <= 0",
                (code_name,),
            )
            if group_id >= 0:
                self._bump_policy_version()

            return True
        except Exception:
            return False

    def forget_user(self, *, uid: int | None = None) -> None:
        """Drop an account's group memberships, and the principal a proxy
        hangs off; None drops everyone's (a purge)."""
        self._forget_user(uid=uid)
        self._notify_policy_change()

    @db_connection
    def _forget_user(self, *, uid: int | None = None) -> None:
        where, args = ("", ()) if uid is None else (" WHERE {} = ?", (int(uid),))
        self.cursor.execute("DELETE FROM UsersLookup" + where.format("user_id"), args)
        self._bump_policy_version()
        for table in ("FederatedPrincipals", "GlobalAccountLinks"):
            try:
                self.cursor.execute(f"DELETE FROM {table}" + where.format("local_account_id"), args)
            except sqlite3.OperationalError:
                pass  # no federation tables on this deployment

    @db_connection
    def group_exists(self, *, group_name: str) -> bool:
        self.cursor.execute(
            "SELECT 1 FROM UserGroups WHERE group_name = ? LIMIT 1",
            (str(group_name).strip(),),
        )
        return self.cursor.fetchone() is not None

    @db_connection
    def get_users_devices(self, *, uid: int) -> list[int]:
        # union of all devices whitelists from all groups the user is in
        try:
            uid = int(uid)
            if uid < 0:
                return []

            # get all group_ids the user is enrolled in
            group_rows = [(g,) for g in self._user_group_ids(uid)]
            if not group_rows:
                return []

            group_ids = [int(r[0]) for r in group_rows if r and r[0] is not None]
            if not group_ids:
                return []

            # fetch whitelists for those groups
            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"SELECT devices_whitelist FROM UserGroups WHERE group_id IN ({placeholders})",
                tuple(group_ids),
            )
            rows = self.cursor.fetchall()
            if not rows:
                return []

            out_set: set[int] = set()
            for (wl_str,) in rows:
                whitelist = _parse_devices_whitelist(wl_str)
                if whitelist is None:
                    continue
                if not whitelist:
                    # Resolved now, not at group creation, so devices
                    # added later are covered too.
                    from .device_manager import get_all_devices_str

                    return sorted(int(k) for k in get_all_devices_str())
                out_set.update(whitelist)

            return sorted(out_set)
        except Exception:
            return []

    
    @db_connection
    def get_users_max_reservation_time(self, *, uid: int, device_id: int) -> tuple[bool, int]:
        # if the same device shows up in multiple groups, return the highest max_reservation_time_sec
        try:
            import json

            uid = int(uid)
            device_id = int(device_id)
            if uid < 0 or device_id < 0:
                return (False, 0)

            # find all groups the user is in
            group_rows = [(g,) for g in self._user_group_ids(uid)]
            if not group_rows:
                return (False, 0)

            group_ids = [int(r[0]) for r in group_rows if r and r[0] is not None]
            if not group_ids:
                return (False, 0)

            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"SELECT devices_whitelist, max_reservation_time_sec FROM UserGroups WHERE group_id IN ({placeholders})",
                tuple(group_ids),
            )
            rows = self.cursor.fetchall()
            if not rows:
                return (False, 0)

            allowed = False
            best = 0

            for wl_str, max_time in rows:
                whitelist = _parse_devices_whitelist(wl_str)
                if whitelist_allows(whitelist, device_id):
                    allowed = True
                    try:
                        t = int(max_time)
                    except Exception:
                        t = 0
                    if t > best:
                        best = t

            return (allowed, best if allowed else 0)
        except Exception:
            return (False, 0)

    @db_connection
    def get_users_max_horizon(self, *, uid: int, device_id: int) -> tuple[bool, int]:
        """(allowed, seconds ahead a reservation may start). Like the other
        limits the most generous group wins, so one with no limit (0) lifts it."""
        try:
            group_ids = self._user_group_ids(int(uid))
            if int(uid) < 0 or int(device_id) < 0 or not group_ids:
                return (False, 0)
            self.cursor.execute(
                f"SELECT devices_whitelist, max_horizon_sec FROM UserGroups WHERE group_id IN ({','.join('?' * len(group_ids))})",
                tuple(group_ids),
            )
            best = None
            for wl_str, horizon in self.cursor.fetchall():
                whitelist = _parse_devices_whitelist(wl_str)
                if whitelist_allows(whitelist, int(device_id)):
                    horizon = int(horizon or 0)
                    best = horizon if best is None or horizon == 0 or (best and horizon > best) else best
            return (best is not None, best or 0)
        except Exception:
            return (False, 0)

    @db_connection
    def get_users_blocked_tags(self, *, uid: int, device_id: int) -> tuple[bool, list[str]]:
        """(allowed, blocked_tags) for ``uid`` on ``device_id``.

        Only groups that grant access to ``device_id`` participate, and a tag
        is blocked only when EVERY such group blacklists it (case-insensitive;
        non-blacklist wins). Members of ``admin`` are never blocked.
        """
        try:
            uid = int(uid)
            device_id = int(device_id)
            if uid < 0 or device_id < 0:
                return (False, [])

            group_ids = self._user_group_ids(uid)
            if not group_ids:
                return (False, [])

            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"SELECT group_name, devices_whitelist, blacklisted_tags FROM UserGroups WHERE group_id IN ({placeholders})",
                tuple(group_ids),
            )
            rows = self.cursor.fetchall()
            if not rows:
                return (False, [])

            allowed = False
            effective: dict[str, str] | None = None

            for group_name, wl_str, tags_raw in rows:
                if group_name == ADMIN_GROUP:
                    return (True, [])
                whitelist = _parse_devices_whitelist(wl_str)
                if not whitelist_allows(whitelist, device_id):
                    continue
                allowed = True
                tags = _parse_blacklisted_tags(tags_raw)
                if not tags:
                    effective = {}
                elif effective is None:
                    effective = {tag.casefold(): tag for tag in tags}
                elif effective:
                    current = {tag.casefold(): tag for tag in tags}
                    if BLOCK_ALL_TAG in effective:
                        effective = current
                    elif BLOCK_ALL_TAG not in current:
                        effective = {k: v for k, v in effective.items() if k in current}

            if not allowed:
                return (False, [])
            return (True, list(effective.values()) if effective else [])
        except Exception:
            logger.exception(
                "Failed querying blocked function tags for uid=%r device_id=%r",
                uid,
                device_id,
            )
            return (False, [])

    @db_connection
    def get_users_whitelisted_tags(
        self, *, uid: int, device_id: int
    ) -> tuple[bool, bool, list[str]]:
        """(allowed, is_admin_group, whitelisted_tags) for ``uid`` on ``device_id``.

        Only groups that grant access to ``device_id`` participate, and an
        inverted tag is granted when ANY such group whitelists it (union,
        case-insensitive). Members of ``admin`` have ``is_admin_group=True``
        and bypass all tag restrictions.
        """
        try:
            uid = int(uid)
            device_id = int(device_id)
            if uid < 0 or device_id < 0:
                return (False, False, [])

            group_ids = self._user_group_ids(uid)
            if not group_ids:
                return (False, False, [])

            cols = {
                str(r[1])
                for r in self.cursor.execute("PRAGMA table_info(UserGroups)").fetchall() or []
            }
            wl_col = "whitelisted_tags" if "whitelisted_tags" in cols else "'[]'"
            lan_col = "lan_only" if "lan_only" in cols else "0"
            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"SELECT group_name, devices_whitelist, {wl_col}, {lan_col} FROM UserGroups WHERE group_id IN ({placeholders})",
                tuple(group_ids),
            )
            rows = self.cursor.fetchall()
            if not rows:
                return (False, False, [])

            allowed = False
            seen: set[str] = set()
            whitelisted: list[str] = []

            for group_name, wl_str, tags_raw, is_lan_only in rows:
                if group_name == ADMIN_GROUP:
                    return (True, True, [])
                whitelist = _parse_devices_whitelist(wl_str)
                if not whitelist_allows(whitelist, device_id):
                    continue
                allowed = True
                if is_lan_only:
                    continue
                for tag in _parse_whitelisted_tags(tags_raw):
                    folded = tag.casefold()
                    if folded not in seen:
                        seen.add(folded)
                        whitelisted.append(tag)

            if not allowed:
                return (False, False, [])
            return (True, False, whitelisted)
        except Exception:
            logger.exception(
                "Failed querying whitelisted function tags for uid=%r device_id=%r",
                uid,
                device_id,
            )
            raise

    @db_connection
    def get_users_max_reservations(self, *, uid: int, device_id: int) -> tuple[bool, int]:
        # if the same device shows up in multiple groups, return the highest max_reservations
        try:
            import json

            uid = int(uid)
            device_id = int(device_id)
            if uid < 0 or device_id < 0:
                return (False, 0)

            # find all groups the user is in
            group_rows = [(g,) for g in self._user_group_ids(uid)]
            if not group_rows:
                return (False, 0)

            group_ids = [int(r[0]) for r in group_rows if r and r[0] is not None]
            if not group_ids:
                return (False, 0)

            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"SELECT devices_whitelist, max_reservations FROM UserGroups WHERE group_id IN ({placeholders})",
                tuple(group_ids),
            )
            rows = self.cursor.fetchall()
            if not rows:
                return (False, 0)

            allowed = False
            best = 0

            for wl_str, max_res in rows:
                whitelist = _parse_devices_whitelist(wl_str)
                if whitelist_allows(whitelist, device_id):
                    allowed = True
                    try:
                        n = int(max_res)
                    except Exception:
                        n = 0
                    if n > best:
                        best = n

            return (allowed, best if allowed else 0)
        except Exception:
            return (False, 0)
        
    def _parse_whitelist(self, wl_str) -> Optional[set[int]]:
        parsed = _parse_devices_whitelist(wl_str)
        return None if parsed is None else set(parsed)

    @db_connection
    def get_user_group_reservation_quota_rows(
        self,
        *,
        uid: int,
        reserved_device_ids: list[int],
    ) -> list[list[int]]:
        """
        Returns rows: [group_id, used_reservations_in_group, max_reservations_in_group]
        for every group the user is in.
        """
        try:
            uid = int(uid)
            if uid < 0:
                return []

            # sanitize reserved_device_ids
            try:
                rdevs = [int(d) for d in (reserved_device_ids or [])]
            except Exception:
                rdevs = []

            # groups for user
            group_rows = [(g,) for g in self._user_group_ids(uid)] or []
            group_ids = [int(r[0]) for r in group_rows if r and r[0] is not None]
            if not group_ids:
                return []

            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"""
                SELECT group_id, devices_whitelist, max_reservations
                FROM UserGroups
                WHERE group_id IN ({placeholders})
                """,
                tuple(group_ids),
            )
            rows = self.cursor.fetchall() or []

            out: list[list[int]] = []
            for gid, wl_str, max_res in rows:
                try:
                    gid = int(gid)
                    max_res = int(max_res)
                except Exception:
                    continue

                wl = self._parse_whitelist(wl_str)
                used = 0
                for d in rdevs:
                    if whitelist_allows(wl, d):
                        used += 1

                out.append([gid, used, max_res])

            # stable order
            out.sort(key=lambda x: x[0])
            return out
        except Exception:
            return []

    @db_connection
    def get_group_quota_for_device(
        self,
        *,
        uid: int,
        device_id: int,
        reserved_device_ids: list[int],
    ) -> tuple[bool, int, int, int]:
        try:
            uid = int(uid)
            device_id = int(device_id)
            if uid < 0 or device_id < 0:
                return (False, 0, 0, -1)

            try:
                rdevs = [int(d) for d in (reserved_device_ids or [])]
            except Exception:
                rdevs = []

            group_rows = [(g,) for g in self._user_group_ids(uid)] or []
            group_ids = [int(r[0]) for r in group_rows if r and r[0] is not None]
            if not group_ids:
                return (False, 0, 0, -1)

            placeholders = ",".join(["?"] * len(group_ids))
            self.cursor.execute(
                f"""
                SELECT group_id, devices_whitelist, max_reservations
                FROM UserGroups
                WHERE group_id IN ({placeholders})
                """,
                tuple(group_ids),
            )
            rows = self.cursor.fetchall() or []
            if not rows:
                return (False, 0, 0, -1)

            candidates = []
            for gid, wl_str, max_res in rows:
                try:
                    gid = int(gid)
                    max_res = int(max_res)
                except Exception:
                    continue

                wl = self._parse_whitelist(wl_str)
                if not whitelist_allows(wl, device_id):
                    continue

                used = 0
                for d in rdevs:
                    if whitelist_allows(wl, d):
                        used += 1

                remaining = max_res - used  # can be <= 0 (meaning full/exceeded)

                # Sort key: prefer more remaining, then higher max, then fewer used, then lower gid
                candidates.append((remaining, max_res, -used, -gid, used, gid))

            if not candidates:
                return (False, 0, 0, -1)

            candidates.sort(reverse=True)
            _remaining, max_res, _neg_used, _neg_gid, used, gid = candidates[0]
            return (True, used, max_res, gid)

        except Exception:
            return (False, 0, 0, -1)
        
    def check_expiration_and_cleanup(self) -> dict:
        result = self._check_expiration_and_cleanup()
        if result.get("expired_groups_deleted", 0) > 0:
            self._notify_policy_change()
        return result

    @db_connection
    def _check_expiration_and_cleanup(self) -> dict:
        def _parse_dt(v):
            if v is None:
                return None
            if isinstance(v, datetime):
                return v
            s = str(v).strip()
            if not s:
                return None
            try:
                return datetime.fromisoformat(s)
            except Exception:
                pass
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
                try:
                    return datetime.strptime(s, fmt)
                except Exception:
                    continue
            return None

        try:
            now = datetime.now()
            
            print("Flushing User Groups")

            expired_group_ids: list[int] = []
            expired_code_names: list[str] = []

            # ---- find expired groups ----
            self.cursor.execute("""
                SELECT group_id, lifetime_sec, created_at
                FROM UserGroups
                WHERE lifetime_sec > 0
            """)
            for group_id, lifetime_sec, created_at in (self.cursor.fetchall() or []):
                try:
                    gid = int(group_id)
                    life = int(lifetime_sec)
                except Exception:
                    continue
                if gid <= 0 or life <= 0:
                    continue

                dt = _parse_dt(created_at)
                if dt is None:
                    continue

                if (now - dt).total_seconds() >= life:
                    expired_group_ids.append(gid)

            # ---- find expired codes ----
            self.cursor.execute("""
                SELECT code_name, duration_sec, created_at
                FROM EnrollmentCodes
                WHERE duration_sec > 0 AND federation_contract_id IS NULL
            """)
            for code_name, duration_sec, created_at in (self.cursor.fetchall() or []):
                code = str(code_name).strip() if code_name is not None else ""
                try:
                    dur = int(duration_sec)
                except Exception:
                    continue
                if not code or dur <= 0:
                    continue

                dt = _parse_dt(created_at)
                if dt is None:
                    continue

                if (now - dt).total_seconds() >= dur:
                    expired_code_names.append(code)

            # De-dupe
            expired_group_ids = sorted(set(expired_group_ids))
            expired_code_names = sorted(set(expired_code_names))

            codes_deleted = 0
            groups_deleted = 0

            # ---- delete expired codes by name ----
            for code in expired_code_names:
                try:
                    # reuse your existing deletion logic, but inline is cheaper
                    self.cursor.execute("DELETE FROM EnrollmentCodes WHERE code_name = ?", (code,))
                    if self.cursor.rowcount > 0:
                        codes_deleted += 1
                except Exception:
                    continue

            # ---- delete expired groups using your existing logic (cleanup cascade) ----
            for gid in expired_group_ids:
                try:
                    # Call the existing method; it will be serialized anyway, but avoid re-entering wrapper.
                    # So do the same SQL your delete_user_group() does:
                    self.cursor.execute("DELETE FROM EnrollmentCodes WHERE group_id = ?", (gid,))
                    self.cursor.execute("DELETE FROM UsersLookup WHERE group_id = ?", (gid,))
                    self.cursor.execute("DELETE FROM UserGroups WHERE group_id = ?", (gid,))
                    if self.cursor.rowcount > 0:
                        groups_deleted += 1
                except Exception:
                    continue
            if groups_deleted > 0:
                self._bump_policy_version()

            return {
                "expired_groups_deleted": groups_deleted,
                "expired_codes_deleted": codes_deleted,
                "expired_group_ids": expired_group_ids,
                "expired_code_names": expired_code_names,
            }

        except Exception:
            return {
                "expired_groups_deleted": 0,
                "expired_codes_deleted": 0,
                "expired_group_ids": [],
                "expired_code_names": [],
            }

user_group_handler = UserGroupHandler()

def start_usergroup_cleanup_loop(
    *,
    interval_sec: int,
) -> Tuple[threading.Event, threading.Thread]:
    interval_sec = int(interval_sec)
    if interval_sec <= 0:
        interval_sec = 60

    stop_event = threading.Event()

    def _worker():
        while not stop_event.is_set():
            try:
                user_group_handler.check_expiration_and_cleanup()
            except Exception:
                # optional: log/printf traceback here if you want
                pass

            # interruptible sleep (wakes immediately when stop_event.set() is called)
            stop_event.wait(interval_sec)

    threading.Thread(target=_worker, daemon=True)
