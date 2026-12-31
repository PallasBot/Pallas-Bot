from pathlib import Path

from pallas.core.foundation.paths import plugin_data_dir
from pallas.core.foundation.paths import resource_dir as bundled_resource_dir

__all__ = ["plugin_data_dir", "resource_dir"]


def resource_dir(*parts: str) -> Path:
    if parts == ("arknights",):
        from pallas.core.domain.arknights.packs import active_dir

        return active_dir()
    return bundled_resource_dir(*parts)
