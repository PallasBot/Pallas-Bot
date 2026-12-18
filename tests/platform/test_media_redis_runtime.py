"""Isolated native Redis tests; never contact an existing configured service."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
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


@pytest.mark.parametrize("host,docker,supported", [("127.0.0.1", True, True), ("example.invalid", False, True), ("127.0.0.1", False, False)])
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


@pytest.fixture
def isolated_native(managed):
    binary_path = os.environ.get("PALLAS_TEST_REDIS_SERVER") or shutil.which("redis-server")
    if not runtime.native_supported() or not binary_path:
        pytest.skip("isolated native Redis executable unavailable")
    binary = Path(binary_path)
    info = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=5, check=False)
    if "v=7." not in info.stdout:
        pytest.skip("native lifecycle requires Redis 7")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    pin = runtime.RedisBinary(binary, digest)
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
    assert service.start(runtime.RedisBinary(Path("/missing-original-artifact"), pin.sha256)).url == result.url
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
        service.start(runtime.RedisBinary(pin.path, "0" * 64))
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
    binary_path = os.environ.get("PALLAS_TEST_REDIS_SERVER") or shutil.which("redis-server")
    if not runtime.native_supported() or not binary_path:
        pytest.skip("isolated native Redis executable unavailable")
    binary = Path(binary_path).resolve()
    info = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=5, check=False)
    if "v=7." not in info.stdout:
        pytest.skip("native lifecycle requires Redis 7")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    service = runtime.MediaRedisRuntime(managed, host="localhost", docker=False)
    code = """
import os, sys
from pathlib import Path
from pallas.console.cli.media_redis_runtime import MediaRedisRuntime, RedisBinary
service = MediaRedisRuntime(Path(sys.argv[1]), host='localhost', docker=False)
service.start(RedisBinary(Path(sys.argv[2]), sys.argv[3]))
os._exit(7)
"""
    result = subprocess.run([sys.executable, "-c", code, str(managed), str(binary), digest], timeout=15, check=False)
    try:
        assert result.returncode == 7
        before = service._read_state()
        service.start(runtime.RedisBinary(binary, digest))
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
