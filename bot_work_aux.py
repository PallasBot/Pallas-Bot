"""Compatibility entry point for the packaged work auxiliary process."""

import sys
from importlib import import_module

_implementation = import_module("pallas.core.platform.work_jobs.entrypoint")
if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
