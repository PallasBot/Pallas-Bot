"""Compatibility entry point for the packaged Embedding auxiliary process."""

import sys
from importlib import import_module

_implementation = import_module("pallas.product.llm.knowledge.embed_aux")
if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
