# Services module - Service layer
from importlib import import_module

_EXPORTS = {
    "LyricsManager": ".lyrics",
}

__all__ = list(_EXPORTS)


def __getattr__(name):
    if name in _EXPORTS:
        return getattr(import_module(_EXPORTS[name], __name__), name)
    raise AttributeError(name)
