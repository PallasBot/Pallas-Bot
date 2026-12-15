from __future__ import annotations

from typing import Any


def aggregate_ingress_dispatch() -> dict[str, Any]:
    from pallas.core.platform.ingress.dispatch_metrics import dispatch_metrics_snapshot

    return {**dispatch_metrics_snapshot(), "sharded": False, "workers": []}
