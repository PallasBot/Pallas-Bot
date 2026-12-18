"""Pinned Debian distribution packages for the native media Redis runtime.

The release pins were checked against signed Debian trixie AND trixie-security
archive metadata. Never accept packages, executable paths, digests or mirrors
from an HTTP body, environment variable, or the AI checkout.
"""

from __future__ import annotations

import hashlib
import os
import platform
import stat
import struct
import subprocess
import tempfile
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pallas.console.cli.media_redis_runtime import MediaRedisError, RedisBinary, native_supported

if TYPE_CHECKING:
    from collections.abc import Generator

_DPKG_DEB = Path("/usr/bin/dpkg-deb")
_DEBIAN_LIB = Path("/usr/lib/x86_64-linux-gnu")
_REQUIRED_LIBS = (
    "libatomic.so.1",
    "libjemalloc.so.2",
    "libssl.so.3",
    "libcrypto.so.3",
    "libstdc++.so.6",
    "libsystemd.so.0",
    "libc.so.6",
)


@dataclass(frozen=True)
class Archive:
    url: str
    size: int
    sha256: str
    member: str
    member_size: int
    member_sha256: str


@dataclass(frozen=True)
class PlatformPackage:
    version: str
    server_version: str
    redis: Archive
    dependency: Archive

    @property
    def revision(self) -> tuple[str, ...]:
        return (
            self.version,
            self.redis.sha256,
            self.redis.member_sha256,
            self.dependency.sha256,
            self.dependency.member_sha256,
        )

    def staged_binary(self) -> RedisBinary:
        # A restart must use the original staged and verified bytes; no download
        # is permitted to silently replace corrupt or missing recorded binaries.
        return RedisBinary(
            Path("/nonexistent-redis-distribution-artifact"),
            self.redis.member_sha256,
            self.server_version,
            liblzf_sha256=self.dependency.member_sha256,
        )


# Debian archive current 2026-12-18. Signed metadata evidence, license and
# upgrade responsibility are recorded in docs/developer/architecture/config-storage.md.
# redis-server.deb links /usr/bin/redis-server -> redis-check-rdb from redis-tools.
# Use that exact executable under a private redis-server name; no package scripts.
_DEBIAN_13_AMD64 = PlatformPackage(
    version="8.0.2-3+deb13u3",
    server_version="8.0.2",
    redis=Archive(
        "https://deb.debian.org/debian/pool/main/r/redis/redis-tools_8.0.2-3+deb13u3_amd64.deb",
        1247524,
        "ca91969383b5e9ea7f278dde513e2bc444914961e19e7d94cda7745a95f6686a",
        "usr/bin/redis-check-rdb",
        3092168,
        "b747f74364ce61350ce4d2cd0e38ca2eacbfa7fe6f3a2560483ab6403a2e8573",
    ),
    dependency=Archive(
        "https://deb.debian.org/debian/pool/main/libl/liblzf/liblzf1_3.6-4+b3_amd64.deb",
        10112,
        "1f7677f1098f9f643806d64a2ed54d14bcd5954e71b63c2aa1e9bb7bcd84d783",
        "usr/lib/x86_64-linux-gnu/liblzf.so.1.5",
        14176,
        "d8289e285ff229271f7b402d71b4cf8021711775d98112abfdce25ae1e3a57a2",
    ),
)


def verified_platform_package() -> PlatformPackage | None:
    if not native_supported() or os.geteuid() == 0 or struct.calcsize("P") != 8:
        return None
    try:
        release = platform.freedesktop_os_release()
        if (
            release.get("ID") != "debian"
            or release.get("VERSION_ID") != "13"
            or platform.machine().lower() not in {"x86_64", "amd64"}
            or not _DPKG_DEB.is_file()
            or not os.access(_DPKG_DEB, os.X_OK)
            or not all((_DEBIAN_LIB / name).is_file() for name in _REQUIRED_LIBS)
        ):
            return None
    except (OSError, ValueError):
        return None
    return _DEBIAN_13_AMD64


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def download_archive(archive: Archive, path: Path) -> None:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
            return None

    try:
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(archive.url, timeout=15) as response, path.open("xb") as target:
            data = response.read(archive.size + 1)
            if len(data) != archive.size or hashlib.sha256(data).hexdigest() != archive.sha256:
                raise MediaRedisError("redis_package_verification_failed")
            target.write(data)
    except OSError:
        raise MediaRedisError("redis_package_unavailable") from None


def extract_archive(archive: Archive, package: Path, folder: Path) -> Path:
    if package.stat().st_size != archive.size or _digest(package) != archive.sha256:
        raise MediaRedisError("redis_package_verification_failed")
    folder.mkdir(mode=0o700)
    try:
        completed = subprocess.run(  # noqa: S603
            [str(_DPKG_DEB), "--extract", str(package), str(folder)],
            env={"PATH": os.defpath, "LANG": "C"},
            capture_output=True,
            timeout=15,
            check=False,
        )
        member = folder / archive.member
        info = member.lstat()
        if (
            completed.returncode != 0
            or member.resolve() != member
            or not stat.S_ISREG(info.st_mode)
            or info.st_size != archive.member_size
            or _digest(member) != archive.member_sha256
        ):
            raise MediaRedisError("redis_package_verification_failed")
        return member
    except (OSError, subprocess.TimeoutExpired):
        raise MediaRedisError("redis_package_verification_failed") from None


@contextmanager
def materialize_redis_binary(package: PlatformPackage, *, target: Path) -> Generator[RedisBinary]:
    """Download only after confirmed, durable installation intent; no host installation."""
    if verified_platform_package() != package:
        raise MediaRedisError("redis_package_unavailable")
    with tempfile.TemporaryDirectory(dir=target, prefix=".pallas-redis-package-") as name:
        folder = Path(name)
        paths = []
        for index, archive in enumerate((package.redis, package.dependency)):
            deb = folder / f"archive-{index}.deb"
            download_archive(archive, deb)
            paths.append(extract_archive(archive, deb, folder / f"unpacked-{index}"))
        yield RedisBinary(
            paths[0],
            package.redis.member_sha256,
            package.server_version,
            paths[1],
            package.dependency.member_sha256,
        )
