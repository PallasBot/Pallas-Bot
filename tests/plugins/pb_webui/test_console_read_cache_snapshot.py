from __future__ import annotations

import asyncio

import pytest

from packages.pb_webui.console_read_cache import cached_read, clear_extended_read_cache, drop_read_cache


def test_matcher_snapshot_survives_updates_and_bucket_rotation(monkeypatch):
    from packages.pb_webui import console_metrics_runtime as metrics

    monkeypatch.setattr(metrics, "_PLUGIN_RUN_STATS", {})
    monkeypatch.setattr(metrics, "_CONSOLE_CAL_DAY", {})
    monkeypatch.setattr(metrics, "_API_HIST_MAX_BUCKETS", 2)
    sid = "42"
    at = metrics._hist_bucket_start_local(int(metrics.time.time()), metrics._API_HIST_BUCKET_SEC)
    monkeypatch.setattr(metrics.time, "time", lambda: at)
    metrics._matcher_hist_bump(sid, "help", False, duration_ms=3)
    snapshot = metrics._serialize_bot_stats(sid, include_hist=True)["matcher_hist"]
    metrics._matcher_hist_bump(sid, "help", True, duration_ms=5)
    assert snapshot[0]["plugins"] == {"help": 1}
    assert snapshot[0]["plugin_duration_ms"] == {"help": 3}
    assert not snapshot[0].get("plugin_errors")
    monkeypatch.setattr(metrics.time, "time", lambda: at + metrics._API_HIST_BUCKET_SEC)
    metrics._matcher_hist_bump(sid, "help", False)
    rotated = metrics._serialize_bot_stats(sid, include_hist=True)["matcher_hist"]
    monkeypatch.setattr(metrics.time, "time", lambda: at + 3 * metrics._API_HIST_BUCKET_SEC)
    metrics._matcher_hist_bump(sid, "help", False)
    assert [row["at"] for row in rotated] == [at, at + metrics._API_HIST_BUCKET_SEC]
    assert rotated[0]["plugin_errors"] == {"help": 1}


@pytest.mark.asyncio
async def test_swr_first_load_awaits_and_dedups_concurrent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    gate = asyncio.Event()
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        await gate.wait()
        return "done"

    try:
        t1 = asyncio.create_task(cached_read(key="cc-k", loader=loader, ttl_sec=60, stale_sec=300, swr=True))
        t2 = asyncio.create_task(cached_read(key="cc-k", loader=loader, ttl_sec=60, stale_sec=300, swr=True))
        await asyncio.sleep(0.05)
        assert calls == 1
        gate.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert r1 == r2 == "done"
    finally:
        gate.set()
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_cancelling_loader_owner_does_not_cancel_other_waiters(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    loader_started = asyncio.Event()
    second_waiter_entered = asyncio.Event()
    loader_cancelled = asyncio.Event()
    release_loader = asyncio.Event()

    async def loader() -> dict[str, int]:
        loader_started.set()
        try:
            await release_loader.wait()
        except asyncio.CancelledError:
            loader_cancelled.set()
            raise
        return {"value": 1}

    async def second_waiter() -> dict[str, int]:
        second_waiter_entered.set()
        return await cached_read(key="cancel-k", loader=loader, ttl_sec=60)

    owner = asyncio.create_task(cached_read(key="cancel-k", loader=loader, ttl_sec=60))
    waiter = None
    try:
        await loader_started.wait()
        waiter = asyncio.create_task(second_waiter())
        await second_waiter_entered.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert not loader_cancelled.is_set()
        release_loader.set()
        assert await waiter == {"value": 1}
    finally:
        release_loader.set()
        await asyncio.gather(owner, *([waiter] if waiter is not None else []), return_exceptions=True)
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_concurrent_cache_waiters_receive_isolated_copies(tmp_path, monkeypatch) -> None:
    from packages.pb_webui.system_home_api import compact_home_instances

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    loader_started = asyncio.Event()
    waiter_entered = asyncio.Event()
    release_loader = asyncio.Event()

    account = {"qq": "42", "protocol_backend": "external", "external_adapter": "test", "logs": ["large"]}
    full = {"napcat": {"accounts": [account]}, "db_bot_configs": [{"account": 42, "admins": [7], "config": {}}]}

    async def loader() -> dict:
        loader_started.set()
        await release_loader.wait()
        return full

    async def wait_for_value() -> dict:
        waiter_entered.set()
        return await cached_read(key="copy-k", loader=loader, ttl_sec=60)

    owner = asyncio.create_task(cached_read(key="copy-k", loader=loader, ttl_sec=60))
    waiter = None
    try:
        await loader_started.wait()
        waiter = asyncio.create_task(wait_for_value())
        await waiter_entered.wait()
        release_loader.set()
        first, second = await asyncio.gather(owner, waiter)
        summary = compact_home_instances(first)
        assert summary["db_bot_configs"] == [{"account": 42, "admins": [7]}]
        assert summary["pallas_protocol"]["accounts"] == [
            {"qq": "42", "protocol_backend": "external", "external_adapter": "test"}
        ]
        assert "napcat" not in summary
        assert "logs" in first["napcat"]["accounts"][0]
        first["db_bot_configs"][0]["admins"].append(8)
        assert second["db_bot_configs"][0]["admins"] == [7]
        assert await cached_read(key="copy-k", loader=loader, ttl_sec=60) == full
    finally:
        release_loader.set()
        await asyncio.gather(owner, *([waiter] if waiter is not None else []), return_exceptions=True)
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_swr_serves_stale_then_refreshes_in_background(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    gate = asyncio.Event()
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            await gate.wait()
        return f"value-{calls}"

    try:
        await cached_read(key="swr-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True)
        await asyncio.sleep(0.03)
        v2 = await cached_read(key="swr-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True)
        assert v2 == "value-1"
        assert calls == 2
        gate.set()
        await asyncio.sleep(0.05)
        v3 = await cached_read(key="swr-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True)
        assert v3 == "value-2"
    finally:
        gate.set()
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_swr_refresh_failure_keeps_stale(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "good"
        raise RuntimeError("boom")

    try:
        assert await cached_read(key="fail-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True) == "good"
        await asyncio.sleep(0.03)
        assert await cached_read(key="fail-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True) == "good"
        await asyncio.sleep(0.05)
        assert await cached_read(key="fail-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True) == "good"
    finally:
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_snapshot_persists_across_cache_clear(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    calls = 0

    async def loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"n": calls}

    try:
        assert await cached_read(
            key="snap-k", loader=loader, ttl_sec=60, stale_sec=300, swr=True, persist_snapshot=True
        ) == {"n": 1}
        clear_extended_read_cache()
        v2 = await cached_read(key="snap-k", loader=loader, ttl_sec=60, stale_sec=300, swr=True, persist_snapshot=True)
        assert v2 == {"n": 1}
    finally:
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_swr_inflight_refresh_returns_fresh_value(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    gate = asyncio.Event()
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "old"
        await gate.wait()
        return "fresh"

    try:
        assert await cached_read(key="infl-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True) == "old"
        await asyncio.sleep(0.03)
        v2 = await cached_read(key="infl-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True)
        assert v2 == "old"
        assert calls == 2
        t = asyncio.create_task(cached_read(key="infl-k", loader=loader, ttl_sec=0.01, stale_sec=5.0, swr=True))
        await asyncio.sleep(0.03)
        gate.set()
        assert await t == "fresh"
    finally:
        gate.set()
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_drop_read_cache_removes_memory_and_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_extended_read_cache()
    calls = 0

    async def loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"n": calls}

    try:
        await cached_read(key="drop-k", loader=loader, ttl_sec=60, stale_sec=300, swr=True, persist_snapshot=True)
        assert calls == 1
        drop_read_cache(("drop-k",))
        v = await cached_read(key="drop-k", loader=loader, ttl_sec=60, stale_sec=300, swr=True, persist_snapshot=True)
        assert v == {"n": 2}
        assert calls == 2
    finally:
        clear_extended_read_cache()


def test_container_metrics_are_scoped_and_unknown_is_not_unlimited(tmp_path, monkeypatch) -> None:
    from packages.pb_webui import container_metrics as cm

    group = tmp_path / "test"
    group.mkdir()
    mountinfo = "30 20 0:29 /docker /sys/fs/cgroup rw - cgroup2 cgroup rw"
    assert cm.cgroup_dir("0::/docker/test", mountinfo, tmp_path) == group
    assert cm.cgroup_dir("0::/other/test", mountinfo, tmp_path) is None
    assert cm.cgroup_dir("0::/docker/../test", mountinfo, tmp_path) is None
    (group / "cpu.max").write_text("200000 100000")
    (group / "cpu.stat").write_text("usage_usec 1000000")
    (group / "memory.current").write_text("1024")
    (group / "memory.max").write_text("4096")
    # A fixed sampling window produces a valid value on the very first read.
    clock = iter([1.0, 2.0, 10.0, 11.0, 20.0, 21.0])
    monkeypatch.setattr(cm.time, "monotonic", lambda: next(clock))
    increments = iter([1500000, 2000000, 1500000])
    monkeypatch.setattr(cm.time, "sleep", lambda _: (group / "cpu.stat").write_text(f"usage_usec {next(increments)}"))
    metrics = cm.read_cgroup_metrics(group)
    assert metrics["cpu_percent"] == 25
    assert metrics["memory_percent"] == 25
    (group / "cpu.max").write_text("max 100000")
    (group / "memory.max").unlink()
    metrics = cm.read_cgroup_metrics(group)
    assert metrics["cpu_unlimited"]
    assert metrics["cpu_percent"] is None
    assert metrics["cpu_used_cores"] == 0.5
    assert not metrics["memory_unlimited"]
    assert metrics["memory_limit"] is None
    # Counter resets are unavailable, never a negative or fabricated zero.
    assert cm.read_cgroup_metrics(group)["cpu_used_cores"] is None
    monkeypatch.setattr(cm, "running_in_docker", lambda: False)
    assert cm.docker_runtime_metrics() is None


@pytest.mark.asyncio
async def test_runtime_endpoint_samples_first_request_and_shares_system_snapshot(monkeypatch, tmp_path) -> None:
    from unittest.mock import AsyncMock, Mock

    import psutil
    from fastapi import APIRouter, FastAPI
    from httpx import ASGITransport, AsyncClient

    from packages.pb_webui import system_home_api as home
    from packages.pb_webui.config import Config

    clear_extended_read_cache()
    calls = []

    def sample(*, interval, percpu=False):
        calls.append((interval, percpu))
        return [20.0, 40.0] if percpu else 30.0

    monkeypatch.setattr(psutil, "cpu_percent", sample)
    monkeypatch.setattr(home, "docker_runtime_metrics", lambda: None)
    monkeypatch.setattr(home, "bot_process_metrics", lambda: {"started_at": 123, "memory_uss": 200})
    monkeypatch.setattr(home, "bot_disk_metrics", lambda: {"bytes": 400, "same_disk": True})
    gpu = Mock(return_value={"available": False, "devices": []})
    monkeypatch.setattr(home, "_gpu_metrics", gpu)
    plugins = AsyncMock(return_value=[])
    bots = AsyncMock(return_value=[])
    monkeypatch.setattr(home, "load_plugins", plugins)
    monkeypatch.setattr(home, "load_bots", bots)
    router = APIRouter()
    home.register_system_home_router(router, x="/pallas/api", plugin_config=Config())
    app = FastAPI()
    app.include_router(router)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            a, b = await asyncio.gather(
                client.get("/pallas/api/system/runtime"),
                client.get("/pallas/api/system/runtime"),
            )
            assert a.status_code == b.status_code == 200
            runtime = a.json()["data"]
            assert runtime == b.json()["data"]
            assert runtime["cpu_percent"] == 30.0
            assert runtime["cpu_per_core"] == [20.0, 40.0]
            assert runtime["sampled_at"] > 0
            assert runtime["bot"] == {"started_at": 123, "memory_uss": 200, "disk": {"bytes": 400, "same_disk": True}}
            assert calls == [(0.2, True)]
            plugins.assert_not_awaited()
            bots.assert_not_awaited()
            gpu.assert_not_called()
            full = await client.get("/pallas/api/system")
            assert full.status_code == 200
            assert full.json()["data"]["runtime"] == {**runtime, "gpu": gpu.return_value}
            gpu.assert_called_once()
            assert calls == [(0.2, True)]
            import threading

            readers = []

            def read_history(*, window_sec, bucket_sec):
                readers.append(threading.get_ident())
                return {"retention_sec": 604800, "bucket_sec": bucket_sec, "points": []}

            monkeypatch.setattr("packages.pb_webui.ingress_metrics_history.read_ingress_metrics_history", read_history)
            responses = await asyncio.gather(*(client.get("/pallas/api/ingress-dispatch/history") for _ in range(2)))
            assert all(response.json()["data"]["bucket_sec"] == 15 for response in responses)
            assert len(readers) == 1
            assert readers[0] != threading.get_ident()
            from pallas.core.platform.ingress.reply_coordination import trace_decision
            from pallas.core.platform.multi_bot import group_online_cache

            overview = await client.get("/pallas/api/repeater-metrics")
            assert overview.status_code == 200
            assert "learn_enqueued" in overview.json()["data"]["counters"]
            assert "stages" not in overview.json()["data"]
            trace_decision(103, -89, 101, "learn", "enqueued")
            trace_decision(103, -89, 102, "learn", "queue")
            monkeypatch.setattr(home, "get_bots", lambda: {"101": object(), "102": object()})
            monkeypatch.setattr(
                group_online_cache, "recent_local_group_bot_ids", lambda group: [101] if group == 103 else []
            )
            path = "/pallas/api/repeater-metrics/trace"
            params = {"group_id": 103, "bot_id": 101, "message_id": -89}
            from collections import OrderedDict, deque
            from types import SimpleNamespace

            from pallas.core.platform.ingress import repeater_timeline as timeline

            monkeypatch.setattr(timeline, "records", OrderedDict())
            monkeypatch.setattr(timeline, "samples", deque(maxlen=512))
            clock = [100.0]
            monkeypatch.setattr(timeline, "monotonic", lambda: clock[0])
            event = SimpleNamespace(self_id=101, group_id=103, user_id=105, message_id=-89, _repeat_received=99.0)
            monkeypatch.setattr(timeline, "_preview_enabled", False)
            monkeypatch.setattr(timeline, "_previews", {})
            timeline.begin(event)
            timeline.capture_source(event, "不能泄露的旧消息")
            disabled = await client.get(path, params=params | {"include_content": True})
            assert disabled.json()["data"]["preview_enabled"] is False
            assert disabled.json()["data"]["message_preview"] is None
            assert disabled.json()["data"]["timeline"]["user_id"] == 105
            timeline.branch((103, -89, 101), 102)
            assert timeline.snapshot((103, -89, 102))["user_id"] == 105
            timeline.configure_message_preview(True)
            monkeypatch.setattr("pallas.product.llm.secret_guard.collect_secret_values", lambda: ["synthetic-secret"])
            timeline.capture_source(event, "测试触发 synthetic-secret")
            timeline.mark(event, "gate", "accepted")
            clock[0] += 1
            timeline.step((103, -89, 101), "send")
            clock[0] += 1
            timeline.step((103, -89, 101), "repeater_delivery", "sent")
            timeline.capture_delivered((103, -89, 101), "确认投递 synthetic-secret")
            timeline.capture_delivered((103, -89, 101), "")
            clock[0] += 1
            timeline.mark(event, "learn", "enqueued")
            timeline.step((103, -89, 101), "repeater_delivery", "sent")
            metrics = (await client.get("/pallas/api/repeater-metrics")).json()["data"]
            assert metrics["latency"]["total"]["p99"] == 3000
            assert len(metrics["recent"]) == 1
            assert metrics["recent"][0]["learn"] == "enqueued"
            assert metrics["recent"][0]["user_id"] == 105
            assert metrics["recent"][0]["total_ms"] == 3000
            assert (
                not (await client.get("/pallas/api/repeater-metrics/trace", params=params | {"bot_id": 102}))
                .json()["data"]
                .get("timeline")
            )
            result = await client.get(path, params=params)
            assert result.json()["data"]["stages"] == {"learn": "enqueued"}
            assert result.headers["cache-control"] == "no-store"
            assert result.json()["data"]["message_preview"] is None
            assert "测试触发" not in str(metrics)
            assert "确认投递" not in str(metrics)
            detail = await client.get(path, params=params | {"include_content": True})
            assert detail.headers["cache-control"] == "no-store"
            assert detail.json()["data"]["message_preview"] == {
                "source": "测试触发 [已屏蔽]",
                "delivered": ["确认投递 [已屏蔽]", None],
                "more": False,
                "remaining_ms": 116000,
            }
            assert "message_preview" not in metrics["recent"][0]
            assert metrics["recent"][0]["trigger_preview"] is None
            preview_path = "/pallas/api/repeater-metrics"
            preview_params = {"include_content": True}
            overview_preview = await client.get(preview_path, params=preview_params)
            assert overview_preview.headers["cache-control"] == "no-store"
            assert overview_preview.json()["data"]["recent"][0]["trigger_preview"] == {
                "text": "测试触发 [已屏蔽]",
                "remaining_ms": 116000,
                "reply_text": "确认投递 [已屏蔽]",
            }
            assert "synthetic-secret" not in overview_preview.text
            monkeypatch.setattr(group_online_cache, "recent_local_group_bot_ids", lambda group: [])
            assert (await client.get(preview_path, params=preview_params)).json()["data"]["recent"] == []
            monkeypatch.setattr(
                group_online_cache, "recent_local_group_bot_ids", lambda group: [101] if group == 103 else []
            )
            timeline.configure_message_preview(False)
            assert (await client.get(preview_path, params=preview_params)).json()["data"]["recent"][0][
                "trigger_preview"
            ] is None
            timeline.configure_message_preview(True)
            assert (await client.get(preview_path, params=preview_params)).json()["data"]["recent"][0][
                "trigger_preview"
            ] is None
            timeline.capture_source(event, "新的触发")
            for scope in ({"group_id": 104}, {"bot_id": 102}):
                hidden = await client.get(path, params=params | scope | {"include_content": True})
                assert hidden.json()["data"]["message_preview"] is None
            clock[0] += 121
            assert (await client.get(preview_path, params=preview_params)).json()["data"]["recent"] == []
            expired = await client.get(path, params=params | {"include_content": True})
            assert expired.json()["data"]["message_preview"] is None
            timeline.configure_message_preview(False)
            assert not timeline._previews
            for other in ({"group_id": 104}, {"bot_id": 102}, {"message_id": 89}):
                assert (await client.get(path, params=params | other)).json()["data"]["stages"] == {}
            assert (await client.get(path, params=params | {"message_id": 0})).status_code == 422
            # Archived records are available after the recent process cache expires.
            from pallas.core.foundation import repeater_archive

            monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
            monkeypatch.setattr(
                "pallas.product.llm.secret_guard.collect_secret_values", lambda **_: ["synthetic-secret"]
            )
            repeater_archive.configure_archive(True)
            timeline.configure_message_preview(True)
            try:
                fresh = SimpleNamespace(self_id=101, group_id=103, user_id=106, message_id=-90)
                timeline.begin(fresh)
                timeline.capture_source(fresh, "归档关键词 synthetic-secret")
                trace_decision(103, -90, 101, "gate", "accepted")
                trace_decision(103, -90, 101, "candidate", "none")
                trace_decision(103, -90, 101, "agent", "skip:ambient_no_topic")
                await repeater_archive.flush_archive()
                clock[0] += 121
                monkeypatch.setattr(home, "get_bots", dict)
                search = await client.post(
                    "/pallas/api/repeater-metrics/search", json={"keyword": "归档关键词", "bot_id": 101}
                )
                assert search.status_code == 200
                assert search.headers["cache-control"] == "no-store"
                archived_rows = search.json()["data"]["recent"]
                assert [row["message_id"] for row in archived_rows] == [-90]
                assert archived_rows[0]["user_id"] == 106
                assert "synthetic-secret" not in search.text
                result = await client.get(path, params=params | {"message_id": -90, "include_content": True})
                assert result.json()["data"]["archived"]
                assert result.json()["data"]["timeline"]["user_id"] == 106
                assert result.json()["data"]["stages"]["agent"] == "skip:ambient_no_topic"
                assert result.json()["data"]["message_preview"]["source"] == "归档关键词 [已屏蔽]"
            finally:
                repeater_archive.configure_archive(False)
                timeline.configure_message_preview(False)
            monkeypatch.setenv("PALLAS_REPEATER_ARCHIVE_MAX_RECORDS", "200000")
            monkeypatch.setenv("PALLAS_REPEATER_ARCHIVE_MAX_BYTES", "536870912")
            search = await client.post("/pallas/api/repeater-metrics/search", json={"offset": 60_000})
            assert search.status_code == 200
            assert search.json()["data"] == {
                "archive_enabled": False,
                "recent": [],
                "has_more": False,
                "max_records": 200_000,
                "max_bytes": 536_870_912,
            }
    finally:
        clear_extended_read_cache()


@pytest.mark.asyncio
async def test_plugin_auto_update_policy_skips_notify_and_locked(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from packages.pb_webui import webui_auto_update as au
    from pallas.console.webui import plugin_update_snapshot as pus
    from pallas.console.webui import plugin_version_control as vc

    monkeypatch.setattr(vc, "preferences_path", lambda: tmp_path / "preferences.json")
    monkeypatch.setattr(au, "auto_update_state_path", lambda: tmp_path / "auto_update_state.json")
    monkeypatch.setattr("pallas.console.webui.update_manager.pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_install.local_plugin_installed",
        lambda plugin_id: plugin_id == "interact",
    )
    snap = {
        "official": {
            "pallas-plugin-duel": {
                "has_update": True,
                "installed_ref": "4.0.30",
                "latest_ref": "4.1.0",
                "installed_version": "4.0.30",
                "latest_version": "4.1.0",
            }
        },
        "community": {},
    }
    monkeypatch.setattr(pus, "refresh_plugin_update_snapshot", AsyncMock(return_value=snap))
    update_mock = AsyncMock()
    monkeypatch.setattr(
        "pallas.console.cli.extension_ops.update_official_extension_with_options",
        update_mock,
    )
    cfg = SimpleNamespace(
        pallas_plugins_auto_update_enabled=True,
        pallas_plugins_auto_update_policy="notify",
        pallas_plugins_auto_update_skip_locked=True,
        pallas_plugins_auto_update_backup=True,
    )
    assert (await au._run_plugins_target(config=cfg))["reason"] == "notify_only"
    cfg.pallas_plugins_auto_update_policy = "compatible"
    vc.set_version_lock("official", "pallas-plugin-duel", "4.0.30")
    assert (await au._run_plugins_target(config=cfg))["reason"] == "locked_or_policy"
    vc.set_version_lock("official", "pallas-plugin-duel", "", lock=False)
    cfg.pallas_plugins_auto_update_policy = "patch"
    monkeypatch.setattr(vc, "recommended_official_patch_version", AsyncMock(return_value=None))
    assert (await au._run_plugins_target(config=cfg))["reason"] == "locked_or_policy"
    update_mock.assert_not_awaited()

    monkeypatch.setattr(
        vc,
        "recommended_official_patch_version",
        AsyncMock(return_value={"version": "4.0.31", "compatibility": "compatible"}),
    )
    snap["community"]["interact"] = {
        "has_update": True,
        "installed_ref": "0.1.10",
        "latest_ref": "0.2.0",
        "installed_version": "0.1.10",
        "latest_version": "0.2.0",
    }
    monkeypatch.setattr(
        vc,
        "recommended_community_patch_version",
        AsyncMock(return_value={"version": "0.1.11", "compatibility": "compatible"}),
    )
    community_mock = AsyncMock()
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_install.update_community_plugin",
        community_mock,
    )
    versions = iter(["0.1.10", "0.1.11"])
    monkeypatch.setattr(au, "_community_plugin_version", lambda _pid: next(versions))
    events = []

    async def apply_bot(**kwargs):
        events.append("bot")
        return {"result": "applied", "tag": "v4.7.2"}

    monkeypatch.setattr(au, "_run_bot_target", apply_bot)
    monkeypatch.setattr(
        "pallas.console.cli.bot_process.schedule_bot_restart", lambda **kw: events.append("restart") or True
    )
    from pallas.console.webui import update_apply_progress as jobs

    job = await jobs.create_update_apply_job("auto")
    tick = await au.run_auto_update_tick(config=cfg, targets=["plugins", "bot"], progress_job_id=job.job_id)
    assert job.activation == "waiting"
    assert job.result["tag"] == "v4.7.2"
    assert events == ["bot", "restart"]
    result = tick["targets"]["plugins"]
    assert result["result"] == "applied"
    update_mock.assert_awaited_once_with("pallas-plugin-duel", restart=False, version="4.0.31")
    community_mock.assert_awaited_once_with("interact", backup=True, version="0.1.11")
    assert {item["id"]: item["to_ref"] for item in result["updated"]} == {
        "pallas-plugin-duel": "4.0.31",
        "interact": "0.1.11",
    }


@pytest.mark.asyncio
async def test_auto_update_skips_dirty_branch_and_blocks_restart_after_bot_failure(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from packages.pb_webui import manager
    from packages.pb_webui import webui_auto_update as au

    monkeypatch.setattr(au, "auto_update_state_path", lambda: tmp_path / "auto.json")
    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        manager,
        "inspect_bot_deployment",
        lambda: {
            "dirty": True,
            "deployment_mode": "dev_clone",
            "git_available": True,
        },
    )
    check = AsyncMock(return_value={"has_update": False})
    monkeypatch.setattr(au, "_load_bot_check", check)
    cfg = SimpleNamespace(pallas_bot_update_track="branch", pallas_bot_auto_update_enabled=True)
    result = await au._run_bot_target(config=cfg)
    assert result["result"] == "skipped"
    check.assert_not_awaited()
    restart = Mock()
    monkeypatch.setattr("pallas.console.cli.bot_process.schedule_bot_restart", restart)
    monkeypatch.setattr(au, "_run_plugins_target", AsyncMock(return_value={"result": "applied"}))
    monkeypatch.setattr(au, "_run_bot_target", AsyncMock(return_value={"result": "failed"}))
    tick = await au.run_auto_update_tick(config=cfg, targets=["plugins", "bot"])
    assert tick["result"] == "partial"
    restart.assert_not_called()


@pytest.mark.asyncio
async def test_update_history_recovers_terminal_and_interrupted_tasks(tmp_path, monkeypatch):
    from pallas.console.webui import update_apply_progress as jobs

    monkeypatch.setattr(jobs, "history_path", lambda: tmp_path / "jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    done = await jobs.create_update_apply_job("bot", restart=True)
    dependency_status = {
        "package": "nonebot2",
        "installed_version": "2.5.0",
        "recommended_version": "2.6.0",
        "status": "manual_sync_needed",
        "automatic_sync": False,
        "manual_sync": "uv sync --inexact --no-dev --upgrade-package nonebot2==2.6.0",
        "requires_stop": True,
    }
    done.push(
        "done",
        result={
            "tag": "v5",
            "restart_scheduled": True,
            "source_dependencies": {**dependency_status, "private": "secret"},
        },
        progress_percent=100,
    )
    auto = await jobs.create_update_apply_job("auto")
    auto.push("done", result={"tick": {"targets": {"webui": {"tag": "v3", "from_tag": "v2"}}}})
    pending = await jobs.create_update_apply_job("webui")
    pending.push("running", "解压", progress_percent=82)
    jobs.clear_update_apply_jobs_for_tests()
    webui = jobs.get_update_apply_job(auto.job_id).result["tick"]["targets"]["webui"]
    assert webui == {"tag": "v3", "from_tag": "v2"}
    assert jobs.get_update_apply_job(done.job_id).result["tag"] == "v5"
    assert jobs.get_update_apply_job(done.job_id).result["source_dependencies"] == dependency_status
    assert jobs.get_update_apply_job(pending.job_id).phase == "failed"
    assert not jobs.has_active_update_apply_job()
    assert jobs.update_history()[0]["job_id"] == pending.job_id
    monkeypatch.setattr(jobs, "_runtime_version", "v4")
    monkeypatch.setattr(jobs, "boot_id", lambda: "new-boot")
    assert jobs.get_update_apply_job(done.job_id).activation == "mismatch"
    matching = await jobs.create_update_apply_job("bot", restart=True)
    matching.push("done", result={"tag": "dev", "target_commit": "b" * 40, "restart_scheduled": True})
    monkeypatch.setattr(jobs, "_runtime_commit", "b" * 40)
    assert jobs.get_update_apply_job(matching.job_id).activation == "waiting"
    monkeypatch.setattr(jobs, "boot_id", lambda: "next-boot")
    assert jobs.get_update_apply_job(matching.job_id).activation == "online"


def test_auto_update_notification_distinguishes_code_and_source_dependency_upgrade():
    from packages.pb_webui.webui_auto_update import format_auto_update_notify_message
    from pallas.core.shared.utils.update_preflight import source_dependency_status

    text = '[project]\ndependencies=["nonebot2>=2.4.4"]\n[tool.pallas.update]\nrecommended-nonebot="2.6.0"'
    row = {"kind": "bot", "result": "applied", "tag": "v5", "restart_scheduled": True}
    stale = format_auto_update_notify_message([{**row, "source_dependencies": source_dependency_status(text, "2.5.0")}])
    assert "v5" in stale
    assert "未同步依赖" in stale
    assert "nonebot2==2.6.0" in stale
    ready = format_auto_update_notify_message([{**row, "source_dependencies": source_dependency_status(text, "2.6.0")}])
    assert "未同步依赖" not in ready
    assert "NoneBot" not in format_auto_update_notify_message([row])


def test_restart_spawn_failure_clears_health_flag(monkeypatch):
    from unittest.mock import Mock

    from packages.pb_webui import restart_state
    from pallas.console.cli import bot_process

    monkeypatch.setattr(bot_process.subprocess, "Popen", Mock(side_effect=OSError))
    try:
        assert not bot_process.schedule_bot_restart()
        assert not restart_state.restart_runtime_fields()["restarting"]
    finally:
        restart_state.clear_restart_requested()


def test_bot_resource_process_uses_uss_not_rss(monkeypatch) -> None:
    from types import SimpleNamespace

    import psutil

    from packages.pb_webui import bot_resource_metrics as metrics

    process = SimpleNamespace(create_time=lambda: 123.0, memory_full_info=lambda: SimpleNamespace(rss=900, uss=200))
    monkeypatch.setattr(psutil, "Process", lambda: process)
    assert metrics.bot_process_metrics() == {"started_at": 123.0, "memory_uss": 200}
    process.memory_full_info = lambda: SimpleNamespace(rss=900)
    assert metrics.bot_process_metrics() == {"started_at": 123.0, "memory_uss": None}


def test_bot_resource_disk_deduplicates_and_ignores_links(tmp_path) -> None:
    import os

    from packages.pb_webui.bot_resource_metrics import _scan_data_roots

    data = tmp_path / "data"
    data.mkdir()
    payload = data / "archive"
    payload.write_bytes(b"x" * 4096)
    os.link(payload, data / "hardlink")
    external = tmp_path / "external"
    external.write_bytes(b"x" * 8192)
    try:
        (data / "symlink").symlink_to(external)
    except OSError:
        pytest.skip("Symlinks unavailable")
    runtime = data / "runtimes" / "pallas-bot-ai"
    runtime.mkdir(parents=True)
    (runtime / "model.bin").write_bytes(b"x" * 8192)
    nested = data / "nested"
    nested.mkdir()
    (nested / "link-dir").symlink_to(tmp_path, target_is_directory=True)
    result = _scan_data_roots((data, nested), tmp_path)
    blocks = getattr(payload.stat(), "st_blocks", None)
    assert result["bytes"] == (blocks * 512 if blocks is not None else payload.stat().st_size)
    assert result["same_disk"]
    assert result["allocated"] == (blocks is not None)
    assert result["complete"]
    limited = _scan_data_roots((data,), tmp_path, entry_limit=1)
    assert not limited["complete"]


def test_bot_resource_disk_cache_includes_unavailable_results(monkeypatch, tmp_path) -> None:
    from packages.pb_webui import bot_resource_metrics as metrics

    calls = []

    def scan(roots, disk_root):
        calls.append((roots, disk_root))
        return {"bytes": None}

    monkeypatch.setattr(metrics, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(metrics, "_disk_cache", None)
    monkeypatch.setattr(metrics, "_disk_scan", None)
    monkeypatch.delenv("PALLAS_DATA_DIR", raising=False)
    monkeypatch.setattr(metrics, "_scan_data_roots", scan)
    assert metrics.bot_disk_metrics() == {"bytes": None, "pending": True}
    metrics._disk_scan.join(timeout=2)
    assert metrics.bot_disk_metrics() == {"bytes": None}
    assert len(calls) == 1
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path / "configured"))
    assert metrics.bot_disk_metrics() == {"bytes": None, "pending": True}
    metrics._disk_scan.join(timeout=2)
    assert calls[-1][0] == (tmp_path, tmp_path / "configured")
    assert len(calls) == 2


def test_bot_resource_disk_skips_remote_roots_and_mounts(monkeypatch, tmp_path) -> None:
    from packages.pb_webui import bot_resource_metrics as metrics

    root = tmp_path / "data"
    root.mkdir()
    remote = root / "remote"
    remote.mkdir()
    (remote / "other-service").write_bytes(b"x" * 4096)
    local = root / "local"
    local.write_bytes(b"y" * 4096)
    monkeypatch.setattr(metrics, "_mount_points", lambda: ({remote}, (remote,)))
    result = metrics._scan_data_roots((root, remote), tmp_path)
    blocks = getattr(local.stat(), "st_blocks", None)
    assert result["bytes"] == (blocks * 512 if blocks is not None else local.stat().st_size)
    assert not result["complete"]
    assert not result["same_disk"]
    assert metrics._scan_data_roots((remote,), tmp_path)["bytes"] is None
    # A bind mount can have the same device ID as its parent.
    monkeypatch.setattr(metrics, "_mount_points", lambda: ({remote}, ()))
    local_scan = metrics._scan_data_roots((root,), tmp_path)
    assert local_scan["bytes"] == result["bytes"]
    assert not local_scan["complete"]


def test_ingress_history_preserves_legacy_and_prunes_whole_segments(tmp_path, monkeypatch):
    from packages.pb_webui import ingress_metrics_history as h

    path = tmp_path / "history.jsonl"
    monkeypatch.setattr(h, "ingress_metrics_history_path", lambda: path)
    for key in ("_last_prune_at", "_ROUTE_HISTORY_CACHE", "_ROUTE_HISTORY_CACHE_PATH"):
        monkeypatch.setattr(h, key, getattr(h, key))
    legacy = '{"ts":1000,"route_candidates":[]}\n'
    path.write_text(legacy)
    for ts in (4000, 8000):
        assert h.append_ingress_metrics_history(snapshot={}, ts=ts)
    assert path.read_text() == legacy
    assert [row["ts"] for row in h._read_rows(path)] == [1000, 4000, 8000]
    now = h.INGRESS_HISTORY_RETENTION_SEC + 7200
    assert h.prune_ingress_metrics_history(now=now)
    assert [row["ts"] for row in h._read_rows(path, cutoff=7200)] == [8000]
    assert len(list(tmp_path.glob("history.*.jsonl"))) == 1
    assert h.read_route_candidate_history(now=now)["changes"] == []


def test_ingress_history_short_window_skips_unrelated_segments_and_finds_baseline(tmp_path, monkeypatch):
    from packages.pb_webui import ingress_metrics_history as h

    path = tmp_path / "history.jsonl"
    monkeypatch.setattr(h, "ingress_metrics_history_path", lambda: path)
    for key in ("_last_prune_at", "_ROUTE_HISTORY_CACHE", "_ROUTE_HISTORY_CACHE_PATH"):
        monkeypatch.setattr(h, key, getattr(h, key))
    base = 100 * 3600
    assert h.append_ingress_metrics_history(snapshot={"work_aux": {"completed_since_start": 10}}, ts=base - 10 * 3600)
    assert h.append_ingress_metrics_history(snapshot={"work_aux": {"completed_since_start": 25}}, ts=base - 3 * 3600)
    assert h.append_ingress_metrics_history(snapshot={"work_aux": {"completed_since_start": 40}}, ts=base + 120)

    from pathlib import Path

    opened: list[str] = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        opened.append(self.name)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)
    result = h.read_ingress_metrics_history(window_sec=900, bucket_sec=60, now=base + 300)
    assert result["points"][-1]["work_completed"] == 15
    path.write_text(f'{{"ts": {base - 7200}, "work_completed": 32}}\n')
    result = h.read_ingress_metrics_history(window_sec=900, bucket_sec=60, now=base + 300)
    assert result["points"][-1]["work_completed"] == 8
    opened_before = len(opened)
    h._read_rows(path, cutoff=base)
    assert path.name not in opened[opened_before:]
    path.write_text(f'{{"ts": {base + 30}}}\n{{"ts": {base - 7200}}}\n')
    assert [row["ts"] for row in h._read_rows(path, cutoff=base)] == [base + 30, base + 120]
    # 10 小时前的旧分段无需打开（在找到 3 小时前基线行后即停）。
    assert f"history.{(base - 10 * 3600) // 3600}.jsonl" not in opened


@pytest.mark.asyncio
async def test_console_stats_async_flush_collects_snapshot_on_event_loop_thread(monkeypatch):
    import threading

    from packages.pb_webui import console_metrics_runtime as rt

    loop_tid = threading.get_ident()
    collect_tids: list[int] = []
    write_tids: list[int] = []

    def fake_collect(*, include_hist: bool = False):
        collect_tids.append(threading.get_ident())
        return {"100": {"include_hist": include_hist}}

    def fake_write(snapshot, version, *, include_hist: bool = False):
        write_tids.append(threading.get_ident())
        assert snapshot == {"100": {"include_hist": include_hist}}

    monkeypatch.setattr(rt, "_collect_console_stats_snapshot", fake_collect)
    monkeypatch.setattr(rt, "_write_unified_console_live_stats_disk", fake_write)
    await rt.flush_unified_console_live_stats_async(include_hist=True)
    assert collect_tids == [loop_tid]
    assert write_tids
    assert write_tids[0] != loop_tid


def test_api_snapshot_isolated_from_active_bucket():
    from packages.pb_webui import console_metrics_runtime as rt

    row = {}
    rt._api_call_history_bump(row, "send")
    snapshot = rt._msg_stats_for_snapshot(row)
    rt._api_call_history_bump(row, "send")
    assert snapshot["api_call_buckets"][-1]["apis"] == {"send": 1}


@pytest.mark.asyncio
async def test_duration_append_during_flush_survives(tmp_path, monkeypatch):
    import threading

    from packages.pb_webui import console_live_stats
    from packages.pb_webui import console_metrics_runtime as rt

    monkeypatch.setattr(rt, "_PLUGIN_RUN_STATS", {})
    monkeypatch.setattr(rt, "_MSG_STATS", {})
    monkeypatch.setattr(rt, "_CONSOLE_CAL_DAY", {})
    monkeypatch.setattr(rt, "_MATCHER_DURATION_VERSION", 0)
    monkeypatch.setattr(rt, "_MATCHER_DURATION_WRITTEN", 0)
    monkeypatch.setattr(rt, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(console_live_stats, "write_bots_sync", lambda *a, **kw: None)
    started, resume = threading.Event(), threading.Event()
    rewrite = rt._rewrite_matcher_durations_jsonl

    def pause(*args):
        rewrite(*args)
        started.set()
        assert resume.wait(5)

    monkeypatch.setattr(rt, "_rewrite_matcher_durations_jsonl", pause)
    rt._append_matcher_duration_log("42", "first", 2, had_error=False)
    task = asyncio.create_task(rt.flush_unified_console_live_stats_async())
    assert await asyncio.to_thread(started.wait, 5)
    rt._append_matcher_duration_log("42", "second", 3, had_error=False)
    resume.set()
    await task
    await rt.flush_unified_console_live_stats_async()
    assert "second" in (tmp_path / "matcher_durations.jsonl").read_text()


@pytest.mark.asyncio
async def test_local_version_singleflight_and_invalidation(monkeypatch):
    from packages.pb_webui import manager
    from packages.pb_webui import update_api as api

    calls = []

    def commit():
        calls.append(1)
        return str(len(calls))

    monkeypatch.setattr(manager, "get_bot_current_commit", commit)
    monkeypatch.setattr(manager, "get_installed_webui_version", lambda: {"tag": "v1"})
    monkeypatch.setattr(api, "_LOCAL_VERSION_CACHE", None)
    pairs = await asyncio.gather(*(api._local_version_pair_async() for _ in range(8)))
    assert pairs == [("1", "v1")] * 8
    api.invalidate_local_version_cache()
    assert await api._local_version_pair_async() == ("2", "v1")


@pytest.mark.asyncio
async def test_rollover_defers_io_and_retries_frozen_groups(monkeypatch):
    import threading

    from packages.pb_webui import active_groups_store, console_live_stats, daily_stats_store
    from packages.pb_webui import console_metrics_runtime as rt

    loop_tid = threading.get_ident()
    row = {"day_received": 7, "day_active_groups": {"12"}}
    monkeypatch.setattr(rt, "_MSG_STATS", {"42": row})
    monkeypatch.setattr(rt, "_PLUGIN_RUN_STATS", {})
    monkeypatch.setattr(rt, "_CONSOLE_CAL_DAY", {"42": "2020-01-01"})
    monkeypatch.setattr(console_live_stats, "write_bots_sync", lambda *a, **kw: None)
    totals, groups = [], []

    def write_groups(day, sid, ids):
        groups.append((day, sid, ids))
        if len(groups) == 1:
            raise OSError

    monkeypatch.setattr(
        daily_stats_store, "write_day_totals", lambda *args: totals.append((threading.get_ident(), args))
    )
    monkeypatch.setattr(active_groups_store, "write_day_groups", write_groups)
    rt._collect_console_stats_snapshot()
    assert not totals
    assert not groups
    row["day_active_groups"].add("34")
    await rt.flush_unified_console_live_stats_async()
    assert totals[0][0] != loop_tid
    assert totals[0][1][:3] == ("2020-01-01", "42", 7)
    rt.flush_unified_console_live_stats_sync()
    assert groups == [("2020-01-01", "42", {"12"})] * 2
