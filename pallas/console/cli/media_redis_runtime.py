"""Private native Redis lifecycle for a locally managed AI Runtime.

This foundation is deliberately not an implicit installation/startup hook. The
installer must bind its verified package and confirmed Redis choice, wire only
AI's effective environment, and quiesce AI before calling stop.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pallas.console.cli.ai_supervisor import MANAGED_MARKER_NAME, is_loopback_host

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import redis

_STATE_VERSION = 1
_STATE_DIR = ".pallas-media-redis"
_LEDGER_TERMINAL = {"succeeded", "failed", "cancelled", "timeout"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REDIS_EXEC_ENV = {"PATH": os.defpath, "LANG": "C"}


class MediaRedisError(RuntimeError):
    """Stable, non-secret error code; never surface Redis URL or exception details."""


@dataclass(frozen=True)
class MediaRedisConnection:
    source: Literal["external", "managed"]
    url: str = field(repr=False)


@dataclass(frozen=True)
class RedisBinary:
    """Local artifact pinned by a separately authenticated distribution manifest.

    Digest validation does not authenticate a package by itself; the caller must
    verify source, signature, license and upgrade responsibility before use.
    """

    path: Path
    sha256: str
    # Redis 7 remains the generic foundation. A separately pinned release may
    # supply its exact tested version and private dependency (Debian 13 Redis 8).
    version: str | None = None
    liblzf: Path | None = None
    liblzf_sha256: str | None = None


@dataclass(frozen=True)
class MediaRedisInspection:
    connection: MediaRedisConnection | None
    running: bool
    revision: tuple[str, ...]
    phase: str | None = None
    binary_version: str | None = None
    dependency_sha256: str | None = None


def native_supported() -> bool:
    return (
        sys.platform.startswith("linux")
        and hasattr(os, "geteuid")
        and Path("/proc/sys/kernel/random/boot_id").is_file()
    )


def explicit_redis_choice(configured_url: str = "", inherited_url: str = "") -> MediaRedisConnection | None:
    """Preserve explicit AI configuration, including on remote/unsupported hosts."""
    configured, inherited = configured_url.strip(), inherited_url.strip()
    if configured and inherited and configured != inherited:
        raise MediaRedisError("redis_configuration_conflict")
    url = inherited or configured
    return MediaRedisConnection("external", url) if url else None


def _private_path(path: Path, *, directory: bool) -> None:
    try:
        info = path.lstat()
    except OSError:
        raise MediaRedisError("unsafe_private_storage") from None
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise MediaRedisError("unsafe_private_storage")
    if not directory and info.st_nlink != 1:
        raise MediaRedisError("unsafe_private_storage")


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    _private_path(path, directory=True)


def _private_read(path: Path) -> str:
    _private_path(path, directory=False)
    return path.read_text(encoding="utf-8")


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_text(path: Path, payload: str) -> None:
    if path.exists() or path.is_symlink():
        _private_path(path, directory=False)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temp).replace(path)
        _fsync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _process_identity(pid: int) -> dict[str, Any] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = raw.rsplit(")", maxsplit=1)[1].split()
        if fields[0] == "Z":
            return None
        return {
            "pid": pid,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip(),
            "start": fields[19],
            "exe": str(Path(f"/proc/{pid}/exe").resolve(strict=True)),
        }
    except FileNotFoundError:
        return None
    except (OSError, ValueError, IndexError):
        raise MediaRedisError("process_ownership_unknown") from None


def _port_reachable(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _allocate_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _quote(path: Path) -> str:
    raw = str(path)
    if any(char in raw for char in ("\n", "\r", "\x00")):
        raise MediaRedisError("invalid_runtime_path")
    return '"' + raw.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _managed_root(ai_root: Path, *, host: str, docker: bool) -> Path:
    if docker or not is_loopback_host(host) or not native_supported():
        raise MediaRedisError("external_redis_required")
    root = ai_root.absolute()
    # A reachable port or a directory with the expected name is not ownership.
    if root.resolve() != root or not root.is_dir():
        raise MediaRedisError("unmanaged_ai_runtime")
    info = root.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise MediaRedisError("unmanaged_ai_runtime")
    from pallas.console.cli.ai_ops import management_settings

    settings = management_settings()
    if settings.get("selected") == str(root):
        if not settings.get("managed"):
            raise MediaRedisError("unmanaged_ai_runtime")
        return root / _STATE_DIR
    marker = root / MANAGED_MARKER_NAME
    if (
        marker.is_symlink()
        or not marker.is_file()
        or marker.read_text(encoding="utf-8").strip() != "managed-by=pallas-bot"
    ):
        raise MediaRedisError("unmanaged_ai_runtime")
    return root / _STATE_DIR


def verify_media_redis_drained(
    client: redis.Redis, *, check_clients: bool = True, client_db: int | None = None
) -> None:
    """Conservatively check current AI's Celery, ledger and GPU key contract."""
    try:

        def clients_active() -> bool:
            own_id = client.client_id()
            for item in client.client_list():
                if str(item.get("id")) == str(own_id):
                    continue
                if client_db is None or int(item["db"]) == client_db:
                    return True
            return False

        if check_clients and clients_active():
            raise MediaRedisError("redis_clients_active")
        if client.hlen("unacked") or client.zcard("unacked_index"):
            raise MediaRedisError("redis_tasks_pending")
        deadline = time.monotonic() + 4
        cursor, seen = 0, 0
        while True:
            cursor, keys = client.scan(cursor=cursor, count=100)
            seen += len(keys)
            if seen > 10000 or time.monotonic() > deadline:
                raise MediaRedisError("redis_drain_unknown")
            for key in keys:
                if time.monotonic() > deadline:
                    raise MediaRedisError("redis_drain_unknown")
                if client.type(key) == "list":
                    # Include future/priority queue names, not just known names.
                    if client.llen(key):
                        raise MediaRedisError("redis_tasks_pending")
                elif key.startswith("media:task:"):
                    raw = client.get(key)
                    if raw is not None and json.loads(raw).get("state") not in _LEDGER_TERMINAL:
                        raise MediaRedisError("redis_tasks_pending")
                elif key.startswith(("gpu_lock:", "gpu_lock_meta:", "gpu_reader:")):
                    raise MediaRedisError("redis_gpu_lock_active")
                elif key.startswith("celery-task-meta-"):
                    raw = client.get(key)
                    if raw is not None and json.loads(raw).get("status") not in {"SUCCESS", "FAILURE", "REVOKED"}:
                        raise MediaRedisError("redis_tasks_pending")
            if cursor == 0:
                break
        if check_clients and clients_active():
            raise MediaRedisError("redis_clients_active")
    except MediaRedisError:
        raise
    except Exception:
        raise MediaRedisError("redis_drain_unknown") from None


class MediaRedisRuntime:
    def __init__(self, ai_root: Path, *, host: str, docker: bool):
        self.root = _managed_root(ai_root, host=host, docker=docker)
        self.config = self.root / "redis.conf"
        self.state = self.root / "instance.json"
        self.data = self.root / "data"
        self.binaries = self.root / "bin"

    @contextmanager
    def _lock(self, name: str = "lifecycle.lock") -> Generator[None]:
        import fcntl

        _private_dir(self.root)
        path = self.root / name
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            _private_path(path, directory=False)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise MediaRedisError("lifecycle_busy") from exc
            yield
        finally:
            os.close(fd)

    def install_lock(self):
        """Serialize confirmed install/start/stop coordination across processes."""
        return self._lock("install.lock")

    def _read_state(self) -> dict[str, Any] | None:
        if not (self.state.exists() or self.state.is_symlink()):
            return None
        try:
            state = json.loads(_private_read(self.state))
            if (
                not isinstance(state, dict)
                or state.get("version") != _STATE_VERSION
                or type(state.get("port")) is not int
                or not 1024 <= state["port"] <= 65535
                or not _SHA256.fullmatch(state.get("password", ""))
                or not _SHA256.fullmatch(state.get("binary_sha256", ""))
                or state.get("phase") not in {"stopped", "starting", "running"}
            ):
                raise ValueError
            version = state.get("binary_version")
            dependency = state.get("liblzf_sha256")
            if version is not None and version != "8.0.2":
                raise ValueError
            if (version is None) != (dependency is None) or (
                dependency is not None and not _SHA256.fullmatch(dependency)
            ):
                raise ValueError
            identity = state.get("identity")
            if identity is not None and (
                not isinstance(identity, dict)
                or type(identity.get("pid")) is not int
                or identity["pid"] <= 0
                or any(
                    not isinstance(identity.get(key), str) or not identity[key] for key in ("boot_id", "start", "exe")
                )
            ):
                raise ValueError
            if state["phase"] == "running" and (
                identity is None
                or not isinstance(state.get("run_id"), str)
                or not state["run_id"]
                or not _SHA256.fullmatch(state.get("config_sha256", ""))
            ):
                raise ValueError
            return state
        except (OSError, ValueError, TypeError):
            raise MediaRedisError("invalid_instance_state") from None

    def _save_state(self, state: dict[str, Any]) -> None:
        _atomic_text(self.state, json.dumps(state, sort_keys=True) + "\n")

    @staticmethod
    def _url(state: dict[str, Any]) -> str:
        return f"redis://:{state['password']}@127.0.0.1:{state['port']}/0"

    def _binary_path(self, sha256: str) -> Path:
        return self.binaries / f"redis-server-{sha256}"

    def _stage_binary(self, binary: RedisBinary) -> Path:
        if not _SHA256.fullmatch(binary.sha256):
            raise MediaRedisError("unverified_redis_binary")
        _private_dir(self.binaries)
        target = self._binary_path(binary.sha256)
        if target.exists() or target.is_symlink():
            _private_path(target, directory=False)
            if _digest(target) != binary.sha256 or not os.access(target, os.X_OK):
                raise MediaRedisError("unverified_redis_binary")
            return target
        if not binary.path.is_file():
            raise MediaRedisError("unverified_redis_binary")
        fd, name = tempfile.mkstemp(dir=self.binaries, prefix=".redis-server-")
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream, binary.path.open("rb") as source:
                shutil.copyfileobj(source, stream)
                stream.flush()
                os.fsync(stream.fileno())
            if _digest(temp) != binary.sha256:
                raise MediaRedisError("unverified_redis_binary")
            temp.chmod(0o700)
            Path(temp).replace(target)
            _fsync_directory(target.parent)
            return target
        finally:
            temp.unlink(missing_ok=True)

    def _dependency_path(self, digest: str) -> Path:
        if not _SHA256.fullmatch(digest):
            raise MediaRedisError("unverified_redis_binary")
        return self.binaries / f"liblzf-{digest}" / "liblzf.so.1"

    def _verify_dependency(self, digest: str) -> Path:
        path = self._dependency_path(digest)
        _private_path(path.parent, directory=True)
        _private_path(path, directory=False)
        if list(path.parent.iterdir()) != [path] or _digest(path) != digest:
            raise MediaRedisError("unverified_redis_binary")
        return path

    def _stage_dependency(self, binary: RedisBinary) -> None:
        digest = binary.liblzf_sha256
        if binary.version is None:
            if digest is not None or binary.liblzf is not None:
                raise MediaRedisError("unverified_redis_binary")
            return
        if binary.version != "8.0.2" or digest is None:
            raise MediaRedisError("unsupported_redis_binary")
        target = self._dependency_path(digest)
        _private_dir(target.parent)
        if not target.exists():
            if binary.liblzf is None or not binary.liblzf.is_file():
                raise MediaRedisError("unverified_redis_binary")
            fd, name = tempfile.mkstemp(dir=self.binaries, prefix=".liblzf-")
            temp = Path(name)
            try:
                with os.fdopen(fd, "wb") as stream, binary.liblzf.open("rb") as source:
                    shutil.copyfileobj(source, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                if _digest(temp) != digest:
                    raise MediaRedisError("unverified_redis_binary")
                temp.replace(target)
                _fsync_directory(target.parent)
            finally:
                temp.unlink(missing_ok=True)
        self._verify_dependency(digest)

    def _exec_env(self, digest: str | None) -> dict[str, str]:
        env = dict(_REDIS_EXEC_ENV)
        if digest is not None:
            path = str(self._verify_dependency(digest).parent)
            if ":" in path or ";" in path or "$" in path:
                raise MediaRedisError("invalid_runtime_path")
            env["LD_LIBRARY_PATH"] = path
        return env

    def _verify_version(self, target: Path, binary: RedisBinary) -> None:
        try:
            result = subprocess.run(  # noqa: S603
                [str(target), "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env=self._exec_env(binary.liblzf_sha256),
            )
        except (OSError, subprocess.TimeoutExpired):
            raise MediaRedisError("unsupported_redis_binary") from None
        # Redis 8 support is restricted to the exact release exercised by the
        # installer manifest; arbitrary Redis 8 versions are not accepted.
        version = re.escape(binary.version) if binary.version is not None else r"7\.\d+\.\d+"
        if result.returncode != 0 or re.search(r"\bv=" + version + r"\b", result.stdout) is None:
            raise MediaRedisError("unsupported_redis_binary")

    @contextmanager
    def _client(self, state: dict[str, Any]) -> Generator[redis.Redis]:
        import redis

        try:
            with redis.Redis(
                host="127.0.0.1",
                port=state["port"],
                password=state["password"],
                db=0,
                socket_timeout=2,
                socket_connect_timeout=1,
                decode_responses=True,
                single_connection_client=True,
            ) as client:
                yield client
        except redis.RedisError:
            raise MediaRedisError("redis_connection_failed") from None

    def _verify(self, state: dict[str, Any], client: redis.Redis, *, first_start: bool = False) -> str:
        try:
            identity = state.get("identity")
            if not isinstance(identity, dict) or _process_identity(identity["pid"]) != identity:
                raise MediaRedisError("process_ownership_unknown")
            if identity["exe"] != str(self._binary_path(state["binary_sha256"])):
                raise MediaRedisError("process_ownership_unknown")
            info = client.info("server")
            if (
                info.get("process_id") != identity["pid"]
                or info.get("tcp_port") != state["port"]
                or info.get("config_file") != str(self.config)
                or not info.get("run_id")
                or (not first_start and info["run_id"] != state.get("run_id"))
            ):
                raise MediaRedisError("process_ownership_unknown")
            settings = client.config_get("bind", "protected-mode", "dir", "appendonly")
            if settings != {"bind": "127.0.0.1", "protected-mode": "yes", "dir": str(self.data), "appendonly": "yes"}:
                raise MediaRedisError("unsafe_redis_configuration")
            if client.config_get("requirepass").get("requirepass") != state["password"]:
                raise MediaRedisError("unsafe_redis_configuration")
            persistence = client.info("persistence")
            if persistence.get("aof_enabled") != 1 or persistence.get("aof_last_write_status") != "ok":
                raise MediaRedisError("redis_persistence_unavailable")
            return str(info["run_id"])
        except MediaRedisError:
            raise
        except Exception:
            raise MediaRedisError("process_ownership_unknown") from None

    def inspect(self) -> MediaRedisInspection:
        """Verify a recorded instance without acquiring a write lock or creating directories."""
        if not (self.root.exists() or self.root.is_symlink()):
            return MediaRedisInspection(None, False, ())
        _private_path(self.root, directory=True)
        if not (self.state.exists() or self.state.is_symlink()):
            if all(path.name in {"install.lock", "lifecycle.lock"} for path in self.root.iterdir()):
                return MediaRedisInspection(None, False, ())
            raise MediaRedisError("redis_start_recovery_required")
        _private_path(self.state, directory=False)
        before = _digest(self.state)
        state = self._read_state()
        if state is None:
            raise MediaRedisError("redis_start_recovery_required")
        if state.get("config_sha256"):
            _private_path(self.config, directory=False)
            if _digest(self.config) != state["config_sha256"]:
                raise MediaRedisError("redis_configuration_changed")
        connection = MediaRedisConnection("managed", self._url(state))
        running = state["phase"] == "running" and _process_identity(state["identity"]["pid"]) == state["identity"]
        binary = self._binary_path(state["binary_sha256"])
        _private_path(binary, directory=False)
        if _digest(binary) != state["binary_sha256"]:
            raise MediaRedisError("unverified_redis_binary")
        if state.get("liblzf_sha256"):
            self._verify_dependency(state["liblzf_sha256"])
        if running:
            with self._client(state) as client:
                self._verify(state, client)
        if self._read_state() != state or before != _digest(self.state):
            raise MediaRedisError("redis_configuration_changed")
        return MediaRedisInspection(
            connection,
            running,
            (before, state["binary_sha256"]),
            state["phase"],
            state.get("binary_version"),
            state.get("liblzf_sha256"),
        )

    def start(self, binary: RedisBinary, *, configured_url: str = "", inherited_url: str = "") -> MediaRedisConnection:
        """Start only a dedicated instance, or retain an explicit external choice.

        Existing Redis URLs are never tested as evidence of ownership. No Bot
        settings or AI dotenv are written; return the private effective URL to the
        confirmed installation coordinator, not a console response.
        """
        choice = explicit_redis_choice(configured_url, inherited_url)
        explicit = choice.url if choice else ""
        # Merely consulting explicit external configuration must remain read-only.
        if choice is not None:
            if not (self.state.exists() or self.state.is_symlink()):
                return choice
            _private_path(self.root, directory=True)
            existing = self._read_state()
            if existing is None or explicit != self._url(existing):
                return choice
        with self._lock():
            state = self._read_state()
            if explicit and (state is None or explicit != self._url(state)):
                return MediaRedisConnection("external", explicit)
            if state and (
                state["binary_sha256"] != binary.sha256
                or state.get("binary_version") != binary.version
                or state.get("liblzf_sha256") != binary.liblzf_sha256
            ):
                raise MediaRedisError("redis_upgrade_requires_offline_backup")
            if state and state.get("config_sha256"):
                _private_path(self.config, directory=False)
                if _digest(self.config) != state["config_sha256"]:
                    raise MediaRedisError("redis_configuration_changed")
            target = self._stage_binary(binary)
            self._stage_dependency(binary)
            self._verify_version(target, binary)
            if state and state["phase"] != "stopped":
                identity = state.get("identity")
                if not identity or _process_identity(identity["pid"]) == identity:
                    if state["phase"] != "running":
                        raise MediaRedisError("redis_start_recovery_required")
                    with self._client(state) as client:
                        self._verify(state, client)
                    return MediaRedisConnection("managed", self._url(state))
                # Known old process no longer exists; preserve data and credentials.
            if state is not None and (
                not self.data.is_dir()
                or (
                    state.get("ever_started")
                    and not (self.data / "appendonlydir" / "appendonly.aof.manifest").is_file()
                )
            ):
                raise MediaRedisError("missing_redis_data")
            _private_dir(self.data)
            for directory, dirs, files in os.walk(self.data):
                for name in dirs:
                    _private_path(Path(directory) / name, directory=True)
                for name in files:
                    _private_path(Path(directory) / name, directory=False)
            if state is None:
                if any(self.data.iterdir()) or self.config.exists() or self.config.is_symlink():
                    raise MediaRedisError("unrecognized_redis_data")
                state = {
                    "version": _STATE_VERSION,
                    "port": _allocate_port(),
                    "password": secrets.token_hex(32),
                    "binary_sha256": binary.sha256,
                    "binary_version": binary.version,
                    "liblzf_sha256": binary.liblzf_sha256,
                }
            if _port_reachable(state["port"]):
                raise MediaRedisError("redis_port_in_use")
            state.update(phase="starting", identity=None, run_id=None)
            # Intent is durable before spawning. Unknown interrupted spawn is not
            # reclaimed based on the TCP port, a pidfile, or password alone.
            self._save_state(state)
            config = "\n".join([
                "bind 127.0.0.1",
                "protected-mode yes",
                f"port {state['port']}",
                f"requirepass {state['password']}",
                f"dir {_quote(self.data)}",
                "databases 1",
                "appendonly yes",
                "appendfsync everysec",
                "daemonize no",
                "save 900 1",
                "loglevel warning",
                f"logfile {_quote(self.root / 'redis.log')}",
                "",
            ])
            _atomic_text(self.config, config)
            state["config_sha256"] = _digest(self.config)
            self._save_state(state)
            log = self.root / "redis.log"
            fd = os.open(log, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            process: subprocess.Popen | None = None
            try:
                _private_path(log, directory=False)
                process = subprocess.Popen(  # noqa: S603
                    [str(target), str(self.config)],
                    cwd=self.data,
                    stdin=subprocess.DEVNULL,
                    stdout=fd,
                    stderr=fd,
                    start_new_session=True,
                    umask=0o077,
                    env=self._exec_env(binary.liblzf_sha256),
                )
                identity = _process_identity(process.pid)
                if identity is None:
                    raise MediaRedisError("redis_start_failed")
                state["identity"] = identity
                self._save_state(state)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise MediaRedisError("redis_start_failed")
                    try:
                        with self._client(state) as client:
                            state["run_id"] = self._verify(state, client, first_start=True)
                        break
                    except MediaRedisError:
                        time.sleep(0.1)
                else:
                    raise MediaRedisError("redis_start_failed")
                state.update(phase="running", ever_started=True)
                self._save_state(state)
            except Exception:
                # Only this Popen child may be stopped on unsuccessful spawn;
                # never send signals to an integer PID found on disk.
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        # Leave durable intent for operator recheck, not a force kill.
                        raise MediaRedisError("redis_start_recovery_required") from None
                state.update(phase="stopped", identity=None, run_id=None)
                self._save_state(state)
                raise MediaRedisError("redis_start_failed") from None
            finally:
                os.close(fd)
            return MediaRedisConnection("managed", self._url(state))

    def _verify_drained(self, client: redis.Redis, *, check_clients: bool = True) -> None:
        verify_media_redis_drained(client, check_clients=check_clients)

    def stop(self, *, quiesced: Callable[[], bool]) -> None:
        """Stop only the recorded instance after coordinator and storage evidence.

        The coordinator must independently stop accepting jobs and drain/stop AI
        API/workers. This method never stops those services or clears Redis keys.
        """
        with self._lock():
            state = self._read_state()
            if state is None or state["phase"] == "stopped":
                return
            if state["phase"] != "running":
                raise MediaRedisError("redis_start_recovery_required")
            try:
                drained = quiesced()
            except Exception:
                drained = False
            if drained is not True:
                raise MediaRedisError("ai_not_quiesced")
            _private_path(self.config, directory=False)
            if _digest(self.config) != state.get("config_sha256"):
                raise MediaRedisError("redis_configuration_changed")
            binary_path = self._binary_path(state["binary_sha256"])
            _private_path(binary_path, directory=False)
            if _digest(binary_path) != state["binary_sha256"]:
                raise MediaRedisError("unverified_redis_binary")
            if state.get("liblzf_sha256"):
                self._verify_dependency(state["liblzf_sha256"])
            with self._client(state) as client:
                self._verify(state, client)
                self._verify_drained(client)
                try:
                    client.shutdown(save=True)
                except Exception:
                    raise MediaRedisError("redis_shutdown_failed") from None
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if _process_identity(state["identity"]["pid"]) != state["identity"]:
                    state.update(phase="stopped", identity=None, run_id=None)
                    self._save_state(state)
                    return
                time.sleep(0.1)
            raise MediaRedisError("redis_shutdown_unknown")
