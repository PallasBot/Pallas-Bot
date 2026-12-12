"""Compatibility entry point for the packaged shard hub process."""

import sys
from importlib import import_module

_implementation = import_module("pallas.core.platform.hub_process")
if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
