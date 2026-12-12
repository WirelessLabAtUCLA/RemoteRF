"""Lives in remoterf-device-core (remoterf_device_core.integrations.controller); this name stays importable."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module("remoterf_device_core.integrations.controller")
