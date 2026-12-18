"""Isolated native Redis tests; never contact an existing configured service."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import redis

from pallas.console.cli import media_redis_runtime as runtime


@pytest.fixture
def managed(tmp_path):
    root = tmp_path / "AI root"
    root.mkdir(mode=0o700)
    (root / ".pallas-managed").write_text("managed-by=pallas-bot\n", encoding="utf-8")
    return root


@pytest.mark.skipif(not runtime.native_supported() or not shutil.which("uv"), reason="requires Linux and uv")
def test_uv_launcher_only_allowed_for_registered_service(managed, monkeypatch):
    (managed / "logs").mkdir()
    (managed / "app").mkdir()
    (managed / "app/__init__.py").touch()
    for role in ("api", "media"):
        with monkeypatch.context() as patch:
            check_uv_launcher(managed, role, patch)


def check_uv_launcher(managed, role, patch):
    from pallas.console.cli import media_redis_supervisor as supervisor

    script = managed / ("app/run_api_with_pid.py" if role == "api" else "celery")
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "pathlib.Path(sys.argv[-1].removeprefix('--pidfile=')).write_text(str(os.getpid()))\n"
        "print('ready', flush=True)\ninput()\n"
    )
    script.chmod(0o700)
    cmd = ["python", "-m", "app.run_api_with_pid", "logs/api.pid"]
    if role == "media":
        cmd = ["celery", "-A", "app.core.celery", "worker", "-Q", role, "--pidfile=logs/media.pid"]
    env = {**os.environ, "PATH": f"{managed}:{os.environ['PATH']}"}
    with subprocess.Popen(
        ["uv", "run", "--no-sync", *cmd], cwd=managed, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as launcher:
        try:
            assert launcher.stdout.readline() == b"ready\n"
            known = supervisor._owned_services(managed)
            # Keep the real process tree but exclude unrelated, inaccessible CI processes.
            process_iter = supervisor.psutil.process_iter
            pids = {launcher.pid, known[role].pid}
            patch.setattr(supervisor.psutil, "process_iter", lambda attrs: (p for p in process_iter(attrs) if p.pid in pids))
            assert supervisor._untracked_ai_processes(managed, {})
            assert not supervisor._untracked_ai_processes(managed, known)
            supervisor._graceful_exit(managed, role, known[role])
            assert launcher.poll() is not None
        finally:
            launcher.communicate(b"\n", timeout=5)


def test_explicit_external_is_read_only(managed):
    assert runtime.explicit_redis_choice("redis://:test-secret@127.0.0.1:6379/0").source == "external"
    if not runtime.native_supported():
        return
    fake = runtime.RedisBinary(Path("/no-binary"), "0" * 64)
    service = runtime.MediaRedisRuntime(managed, host="127.0.0.1", docker=False)
    configured = "redis://:test-secret@127.0.0.1:6379/0"
    result = service.start(fake, configured_url=configured)
    assert result.source == "external"
    assert result.url == configured
    assert "test-secret" not in repr(result)
    assert not service.root.exists()
    with pytest.raises(runtime.MediaRedisError, match="redis_configuration_conflict"):
        service.start(fake, configured_url=configured, inherited_url="redis://127.0.0.1:9999/0")
    assert not service.root.exists()


@pytest.mark.parametrize(
    "host,docker,supported", [("127.0.0.1", True, True), ("example.invalid", False, True), ("127.0.0.1", False, False)]
)
def test_remote_or_unsupported_has_no_side_effects(managed, monkeypatch, host, docker, supported):
    monkeypatch.setattr(runtime, "native_supported", lambda: supported)
    with pytest.raises(runtime.MediaRedisError, match="external_redis_required"):
        runtime.MediaRedisRuntime(managed, host=host, docker=docker)
    assert list(managed.iterdir()) == [managed / ".pallas-managed"]


def test_unverified_binary_and_unmanaged_directory_rejected(managed):
    if not runtime.native_supported():
        pytest.skip("native Redis lifecycle requires Linux")
    marker = managed / ".pallas-managed"
    marker.unlink()
    with pytest.raises(runtime.MediaRedisError, match="unmanaged_ai_runtime"):
        runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    marker.write_text("managed-by=pallas-bot\n", encoding="utf-8")
    artifact = managed / "fake"
    artifact.write_bytes(b"not an executable")
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    with pytest.raises(runtime.MediaRedisError, match="unverified_redis_binary"):
        service.start(runtime.RedisBinary(artifact, "0" * 64))
    assert not service.state.exists()
    assert not service.config.exists()


def native_test_pin():
    binary_path = os.environ.get("PALLAS_TEST_REDIS_SERVER") or shutil.which("redis-server")
    if not runtime.native_supported() or not binary_path:
        pytest.skip("isolated native Redis executable unavailable")
    binary = Path(binary_path).resolve()
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    library_path = os.environ.get("PALLAS_TEST_REDIS_LIBRARY")
    if library_path:
        library = Path(library_path).resolve()
        pin = runtime.RedisBinary(binary, digest, "8.0.2", library, hashlib.sha256(library.read_bytes()).hexdigest())
    else:
        info = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=5, check=False)
        if "v=7." not in info.stdout:
            pytest.skip("native lifecycle requires Redis 7 or explicit validated Redis 8 package")
        pin = runtime.RedisBinary(binary, digest)
    return pin


@pytest.fixture
def isolated_native(managed):
    pin = native_test_pin()
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    result = service.start(pin)
    assert result.source == "managed"
    try:
        yield service, pin, result
    finally:
        # A failed assertion must not leave a process. Only the authenticated,
        # disposable test instance, verified by the recorded owner, is stopped.
        state = service._read_state()
        if state and state["phase"] == "running":
            with service._client(state) as client:
                service._verify(state, client)
                client.shutdown(save=True)


def test_native_auth_ownership_drain_and_persistence(isolated_native):
    service, pin, result = isolated_native
    state = service._read_state()
    before = service.state.stat().st_mtime_ns
    observed = service.inspect()
    assert observed.running and observed.connection == result
    assert service.state.stat().st_mtime_ns == before
    assert result.url == service.start(pin, configured_url=result.url).url
    assert service._read_state()["identity"] == state["identity"]
    other = service.start(pin, configured_url="redis://127.0.0.1:6379/0")
    assert other.source == "external"
    assert service._read_state()["identity"] == state["identity"]
    assert not service.config.stat().st_mode & 0o077
    assert not service.state.stat().st_mode & 0o077
    with redis.Redis(host="127.0.0.1", port=state["port"], socket_timeout=1) as unauthenticated:
        with pytest.raises(redis.AuthenticationError):
            unauthenticated.ping()
    with pytest.raises(runtime.MediaRedisError, match="ai_not_quiesced"):
        service.stop(quiesced=lambda: False)
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        client.rpush("media", "job")
    with pytest.raises(runtime.MediaRedisError, match="redis_tasks_pending"):
        service.stop(quiesced=lambda: True)
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        assert client.lpop("media") == "job"
        client.set("gpu_lock:0", "owned", ex=300)
    with pytest.raises(runtime.MediaRedisError, match="redis_gpu_lock_active"):
        service.stop(quiesced=lambda: True)
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        client.delete("gpu_lock:0")
        client.hset("unacked", "delivery-tag", "inflight")
    with pytest.raises(runtime.MediaRedisError, match="redis_tasks_pending"):
        service.stop(quiesced=lambda: True)
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        client.hdel("unacked", "delivery-tag")
        client.set("celery-task-meta-example", json.dumps({"status": "STARTED"}))
    with pytest.raises(runtime.MediaRedisError, match="redis_tasks_pending"):
        service.stop(quiesced=lambda: True)
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        client.set("celery-task-meta-example", json.dumps({"status": "SUCCESS", "result": 42}))
        client.set("media:task:example", json.dumps({"state": "running"}))
    with pytest.raises(runtime.MediaRedisError, match="redis_tasks_pending"):
        service.stop(quiesced=lambda: True)
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        client.set("media:task:example", json.dumps({"state": "succeeded"}))
        client.set("celery-task-meta-example", json.dumps({"status": "SUCCESS", "result": 42}))
        with pytest.raises(runtime.MediaRedisError, match="redis_clients_active"):
            service.stop(quiesced=lambda: True)
    service.stop(quiesced=lambda: True)
    assert service._read_state()["phase"] == "stopped"
    assert not service.inspect().running
    assert service.inspect().connection == result
    assert service.data.exists()
    assert service.start(replace(pin, path=Path("/missing-original-artifact"), liblzf=None)).url == result.url
    with redis.Redis.from_url(result.url, decode_responses=True) as client:
        assert json.loads(client.get("celery-task-meta-example"))["result"] == 42
        assert json.loads(client.get("media:task:example"))["state"] == "succeeded"


def test_wrong_run_id_never_stops_native_instance(isolated_native):
    service, _, result = isolated_native
    state = service._read_state()
    corrupted = {**state, "run_id": "0" * 40}
    service._save_state(corrupted)
    try:
        with pytest.raises(runtime.MediaRedisError, match="process_ownership_unknown"):
            service.stop(quiesced=lambda: True)
        with redis.Redis.from_url(result.url) as client:
            assert client.ping()
    finally:
        service._save_state(state)


def test_private_lifecycle_lock_cross_process(managed):
    if not runtime.native_supported():
        pytest.skip("native Redis lifecycle requires Linux")
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    code = """
import sys
from dataclasses import replace
from pathlib import Path
from pallas.console.cli.media_redis_runtime import MediaRedisError, MediaRedisRuntime
service = MediaRedisRuntime(Path(sys.argv[1]), host='localhost', docker=False)
try:
    with service._lock():
        raise SystemExit(3)
except MediaRedisError as error:
    raise SystemExit(0 if str(error) == 'lifecycle_busy' else 4)
"""
    with service._lock():
        result = subprocess.run([sys.executable, "-c", code, str(managed)], timeout=10, check=False)
    assert result.returncode == 0


def test_native_does_not_take_over_occupied_port_or_upgrade(isolated_native):
    service, pin, result = isolated_native
    service.stop(quiesced=lambda: True)
    state = service._read_state()
    before = service.state.read_bytes()
    with socket.socket() as foreign:
        foreign.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        foreign.bind(("127.0.0.1", state["port"]))
        foreign.listen(1)
        with pytest.raises(runtime.MediaRedisError, match="redis_port_in_use"):
            service.start(pin)
        assert service.state.read_bytes() == before
        with socket.create_connection(("127.0.0.1", state["port"]), timeout=1):
            pass
        foreign.accept()[0].close()
    with pytest.raises(runtime.MediaRedisError, match="redis_upgrade_requires_offline_backup"):
        service.start(replace(pin, sha256="0" * 64))
    assert service.state.read_bytes() == before
    manifest = service.data / "appendonlydir" / "appendonly.aof.manifest"
    saved = manifest.with_suffix(".saved")
    manifest.rename(saved)
    try:
        with pytest.raises(runtime.MediaRedisError, match="missing_redis_data"):
            service.start(pin)
        assert service.state.read_bytes() == before
    finally:
        saved.rename(manifest)
    assert service.start(pin).url == result.url


def test_native_manual_config_changes_do_not_get_overwritten(isolated_native):
    service, pin, result = isolated_native
    before = service.config.read_bytes()
    service.config.write_bytes(before + b"# manual edit\n")
    try:
        with pytest.raises(runtime.MediaRedisError, match="redis_configuration_changed"):
            service.start(pin)
        with pytest.raises(runtime.MediaRedisError, match="redis_configuration_changed"):
            service.stop(quiesced=lambda: True)
        assert service.config.read_bytes().endswith(b"# manual edit\n")
        with redis.Redis.from_url(result.url) as client:
            assert client.ping()
    finally:
        service.config.write_bytes(before)


def test_native_reuses_instance_after_coordinator_process_exits(managed):
    pin = native_test_pin()
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    code = """
import os, sys
from pathlib import Path
from pallas.console.cli.media_redis_runtime import MediaRedisRuntime, RedisBinary
service = MediaRedisRuntime(Path(sys.argv[1]), host='localhost', docker=False)
service.start(RedisBinary(
    Path(sys.argv[2]), sys.argv[3], sys.argv[4] or None,
    Path(sys.argv[5]) if sys.argv[5] else None, sys.argv[6] or None,
))
os._exit(7)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(managed),
            str(pin.path),
            pin.sha256,
            pin.version or "",
            str(pin.liblzf) if pin.liblzf else "",
            pin.liblzf_sha256 or "",
        ],
        timeout=15,
        check=False,
    )
    try:
        assert result.returncode == 7
        before = service._read_state()
        service.start(pin)
        assert service._read_state()["identity"] == before["identity"]
        assert service._read_state()["run_id"] == before["run_id"]
        service.stop(quiesced=lambda: True)
        assert service._read_state()["phase"] == "stopped"
    finally:
        state = service._read_state()
        if state and state["phase"] == "running":
            with service._client(state) as client:
                service._verify(state, client)
                client.shutdown(save=True)


def test_redis_install_package_and_target_confirmation_are_fail_closed(managed, monkeypatch, tmp_path):
    from pallas.console.cli import media_redis_install as install, media_redis_package as package

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("PALLAS_REDIS_URL", raising=False)
    monkeypatch.setattr(install, "verified_platform_package", lambda: None)
    decision = install.select_media_redis(managed, target=managed, allow_managed=True)
    assert decision.public.source == "external_required"
    assert not (managed / ".pallas-media-redis").exists()
    monkeypatch.setattr(package.platform, "machine", lambda: "aarch64")
    assert package.verified_platform_package() is None
    archive = package._DEBIAN_13_AMD64.redis
    tampered = tmp_path / "tampered.deb"
    tampered.write_bytes(b"not a trusted deb")
    with pytest.raises(runtime.MediaRedisError, match="redis_package_verification_failed"):
        package.extract_archive(archive, tampered, tmp_path / "extract")
    assert not (tmp_path / "extract").exists()
    # Same visible external choice does not excuse changes to target identity or
    # private dotenv contents. Never emit the actual connection in decision repr.
    monkeypatch.setattr(install, "ping_external", lambda _url: True)
    env = managed / ".env"
    env.write_text("REDIS_URL=redis://:private-test@127.0.0.1:6379/0\nNOTE=before\n")
    reviewed = install.select_media_redis(managed, target=managed, allow_managed=True)
    assert reviewed.public.source == "external" and "private-test" not in repr(reviewed)
    env.write_text(env.read_text().replace("before", "after"))
    changed = install.select_media_redis(managed, target=managed, allow_managed=True)
    assert reviewed.public == changed.public and not install.same_selection(reviewed, changed)


def test_validated_native_install_reuse_and_failed_ownership_stop(managed, monkeypatch):
    from contextlib import contextmanager

    from pallas.console.cli import ai_ops, ai_supervisor
    from pallas.console.cli import media_redis_install as install, media_redis_package as package
    from pallas.console.cli import media_redis_supervisor as supervisor

    pin = native_test_pin()
    manifest = package.verified_platform_package()
    if manifest is None or pin.version != manifest.server_version or pin.sha256 != manifest.redis.member_sha256:
        pytest.skip("requires isolated authenticated Debian 13 Redis 8 executable and dependency")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("PALLAS_REDIS_URL", raising=False)
    monkeypatch.setattr(ai_ops, "managed_ai_root", lambda: managed)
    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: False)
    monkeypatch.setattr(supervisor, "running_in_docker", lambda: False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(ai_supervisor, "resolve_configured_ai_endpoint", lambda **_kwargs: ("127.0.0.1", port))
    monkeypatch.setattr(supervisor, "resolve_configured_ai_endpoint", lambda **_kwargs: ("127.0.0.1", port))
    monkeypatch.setattr(supervisor, "resolve_ai_listen_port", lambda _root: port)

    @contextmanager
    def extracted(verified, *, target):
        assert verified == manifest and target == managed
        yield pin

    monkeypatch.setattr(install, "materialize_redis_binary", extracted)
    decision = install.local_media_redis(managed)
    assert decision.public.source == "will_create"
    assert not (managed / ".pallas-media-redis").exists()
    with pytest.raises(runtime.MediaRedisError, match="redis_not_confirmed"):
        install.prepare_install_redis(managed, expected=decision, confirmed_creation=False, allow_start=True)
    assert not (managed / ".pallas-media-redis").exists()
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    try:
        with install.media_redis_coordination(managed, decision):
            result = install.prepare_install_redis(
                managed,
                expected=decision,
                confirmed_creation=True,
                allow_start=True,
                coordinator_locked=True,
            )
            assert result.created and result.connection.source == "managed"
            # Concurrent stop cannot acquire this same launch lock.
            with pytest.raises(runtime.MediaRedisError, match="lifecycle_busy"):
                supervisor.stop_managed_media_redis(managed, result.connection)
        (managed / ".env").write_text(f"REDIS_URL={result.connection.url}\n")
        observed = install.local_media_redis(managed)
        assert observed.public.source == "managed"
        previous = service._read_state()["identity"]
        repeat = install.prepare_install_redis(managed, expected=observed, confirmed_creation=False, allow_start=True)
        assert not repeat.created and service._read_state()["identity"] == previous
        (managed / "logs").mkdir()
        foreign = managed / "logs" / "api.pid"
        foreign.write_text(str(os.getpid()))
        assert not supervisor.rollback_created_redis(managed, result.connection)
        with pytest.raises(runtime.MediaRedisError, match="ai_process_ownership_unknown"):
            supervisor.stop_managed_media_redis(managed, result.connection)
        assert service.inspect().running
        foreign.unlink()
        supervisor.stop_managed_media_redis(managed, result.connection)
        assert not service.inspect().running
        stopped = install.local_media_redis(managed)
        assert stopped.public.reason_code == "redis_managed_restart"
        resumed = install.prepare_install_redis(managed, expected=stopped, confirmed_creation=False, allow_start=True)
        assert resumed.connection == result.connection and service.inspect().running
        supervisor.stop_managed_media_redis(managed, result.connection)
    finally:
        state = service._read_state()
        if state and state["phase"] == "running":
            with service._client(state) as client:
                service._verify(state, client)
                client.shutdown(save=True)
