"""Lives in remoterf-device-core (remoterf_device_core.integrations.controller); this name stays importable."""
import importlib
import sys
import types

_target = importlib.import_module("remoterf_device_core.integrations.controller")
_LOCAL_META = frozenset({
    "__name__",
    "__file__",
    "__package__",
    "__spec__",
    "__loader__",
    "__doc__",
    "__cached__",
})


class _ControllerModuleAlias(types.ModuleType):
    def __getattribute__(self, name: str):
        if name in _LOCAL_META or name == "__dict__":
            return object.__getattribute__(self, name)
        return getattr(_target, name)

    def __setattr__(self, name: str, value):
        if name in _LOCAL_META:
            object.__setattr__(self, name, value)
            return
        setattr(_target, name, value)
        object.__getattribute__(self, "__dict__")[name] = value

    def __delattr__(self, name: str):
        if name in _LOCAL_META:
            object.__delattr__(self, name)
            return
        delattr(_target, name)
        object.__getattribute__(self, "__dict__").pop(name, None)

    def __dir__(self):
        return sorted(set(dir(_target)) | _LOCAL_META)


_alias = _ControllerModuleAlias(__name__, __doc__)
_alias_dict = object.__getattribute__(_alias, "__dict__")
for _key, _val in vars(_target).items():
    if _key not in _LOCAL_META:
        _alias_dict[_key] = _val
for _meta in _LOCAL_META:
    if _meta in globals():
        object.__setattr__(_alias, _meta, globals()[_meta])

sys.modules[__name__] = _alias
