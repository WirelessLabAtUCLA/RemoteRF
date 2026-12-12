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

from .schema import (
    DeviceSchema,
    get_driver_class,
    idl_client,
    idl_client_ctor,
    idl_client_enum,
    idl_client_function,
    idl_client_method,
    idl_client_module,
    idl_client_namespace,
    idl_client_payload_class,
    idl_client_proxy_class,
    idl_client_strict_class,
    idl_expose,
    idl_register,
    list_registered_drivers,
    load_drivers,
    register_driver,
    set_drivers_dir_provider,
)
from .tags import (
    BLOCK_ALL_TAG,
    HOST_FUNCTION_TAGS_CAPABILITY,
    INVERTED_TAG_PREFIX,
    OLD_HOST_TAGS_ERROR,
    blocked_tag_message,
    clean_blocked_tags,
    find_blocked_tag,
    inverted_tags_of,
    clean_granted_tags,
    GRANT_ALL_TAG,
    is_inverted_tag,
    normalize_tags,
    normalize_whitelisted_tags,
    v1_function_label,
    v1_method_name,
)
from .v2 import (
    CONTROL_PROTOCOL_VERSION,
    SCHEMA_VERSION as SCHEMA_V2_VERSION,
    STREAMING_PROTOCOL_VERSION,
    build_schema as build_schema_v2,
    get_method_tags as get_v2_method_tags,
    get_schema_tags as get_v2_schema_tags,
    method as idl_v2_method,
    object_type as idl_v2_object,
    overload as idl_v2_overload,
    parameter as idl_v2_parameter,
    validate_schema as validate_schema_v2,
)
