"""Verify the WebUI release and add the directory expected by Bot installers."""

import json
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def repack(tag: str, commit: str) -> None:
    with ZipFile("upstream.zip") as source:
        names = source.namelist()
        if len(names) != len(set(names)) or not source.read("index.html"):
            raise ValueError("Invalid WebUI archive")
        meta = json.loads(source.read("console-version.json"))
        if meta.get("version") != tag or meta.get("commit") != commit:
            raise ValueError("WebUI version or commit mismatch")
        if source.read("release-manifest.json") != Path("pallas-webui/release-manifest.json").read_bytes():
            raise ValueError("WebUI manifest differs from release tag")
        with ZipFile("dist.zip", "w", ZIP_DEFLATED) as target:
            for name in names:
                if (
                    name.startswith("/")
                    or "\\" in name
                    or ".." in name.split("/")
                    or str(Path(name)) != name.rstrip("/")
                ):
                    raise ValueError(f"Invalid archive path: {name}")
                if not name.endswith("/"):
                    target.writestr(f"public-react/{name}", source.read(name))


if __name__ == "__main__":
    repack(*sys.argv[1:])
