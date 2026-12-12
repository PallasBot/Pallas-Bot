"""Compatibility entry point for the packaged shard worker process."""

import sys
from importlib import import_module

_implementation = import_module("pallas.core.platform.worker_process")
if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
