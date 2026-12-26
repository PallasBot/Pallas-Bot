import json
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from pallas.product.community_stats import store
from pallas.product.control_plane import bootstrap_client as client
from pallas.product.control_plane import store as bootstrap_store
from pallas.product.control_plane.config import ControlPlaneConfig

DEPLOYMENT = "11111111-1111-4111-8111-111111111111"
COORD = {"redis_url": "redis://coord.invalid:6379/0", "redis_prefix": "pool", "claim_ttl_sec": 3600}


def test_explicit_federate_id_works_without_community_store(monkeypatch):
    from pallas.core.platform.federate import config

    monkeypatch.setattr(store, "load_community_stats_state", Mock(side_effect=OSError("unavailable")))
    assert config.resolved_federate_id(config.FederateConfig(federate_id=" explicit ")) == "explicit"


def payload(**changes):
    return (
        dict(
            schema_version=1,
            deployment_id=DEPLOYMENT,
            federate_id="pool",
            coord=dict(COORD),
            expires_at=int(time.time()) + 3600,
        )
        | changes
    )


@pytest.fixture
def bootstrap_env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "community_stats_state_path", lambda: tmp_path / "state.json")
    store.reset_community_stats_state_cache_for_tests()
    store._write_state({"deployment_id": DEPLOYMENT, "gallery_posts": [{"id": "historical"}]})
    cfg = ControlPlaneConfig(enabled=True, instance_secret="test-only")
    monkeypatch.setattr(client, "get_control_plane_config", lambda: cfg)
    monkeypatch.setattr(client, "get_community_stats_config", lambda: SimpleNamespace(token=""))
    monkeypatch.setattr(client, "should_run_bootstrap_refresh", lambda: True)
    monkeypatch.setattr(client, "_next_initial_retry_at", 0.0)
    monkeypatch.setattr(
        client, "bootstrap_urls", lambda cfg=None: ["https://primary.invalid", "https://backup.invalid"]
    )
    clear = Mock()
    monkeypatch.setattr(client, "clear_bootstrap_runtime_caches", clear)
    real_client = httpx.AsyncClient
    requests = []

    def install(responses):
        def handler(request):
            requests.append(request)
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(
            client.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
        )

    yield install, requests, clear, cfg
    store.reset_community_stats_state_cache_for_tests()


async def test_snapshot_retries_until_acknowledged(bootstrap_env, monkeypatch):
    from pallas.product.community_stats import reporter
    from pallas.product.corpus import config, local_hot

    install, requests, *_ = bootstrap_env
    install(
        iter([
            httpx.Response(503),
            httpx.Response(200, json={"snapshot_accepted": False}),
            httpx.Response(200, json={"ok": True}),
            httpx.Response(200, json={"ok": True}),
        ])
    )
    cfg = reporter.CommunityStatsConfig(roster_public=False)
    monkeypatch.setattr(reporter, "get_community_stats_config", lambda: cfg)
    monkeypatch.setattr(reporter, "build_heartbeat_payload", lambda **kw: {"deployment_id": DEPLOYMENT})
    monkeypatch.setattr(config, "community_contribute_enabled", lambda: True)
    builds = []

    async def build():
        builds.append(1)
        return [{"keywords": "demo", "score": len(builds)}]

    monkeypatch.setattr(local_hot, "build_corpus_hot_snapshot_items", build)
    assert [await reporter.send_community_stats_heartbeat() for _ in range(4)] == [False, True, True, True]
    snapshots = [json.loads(req.content).get("corpus_hot_snapshot") for req in requests]
    assert snapshots[0] and snapshots[0] == snapshots[1]
    assert snapshots[2] != snapshots[1] and snapshots[3] is None
    assert len(builds) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"schema_version": 2},
        {"schema_version": None},
        {"deployment_id": "22222222-2222-4222-8222-222222222222"},
        {"expires_at": 1},
        {"expires_at": None},
        {"coord": {"redis_url": "https://not-redis.invalid"}},
        {"coord": {"redis_url": "redis://coord.invalid", "claim_ttl_sec": True}},
    ],
)
async def test_invalid_primary_falls_back(bootstrap_env, invalid):
    install, requests, clear, _ = bootstrap_env
    install(iter([httpx.Response(200, json=payload(**invalid)), httpx.Response(200, json=payload())]))
    assert await client.refresh_control_plane_bootstrap()
    assert [request.url.host for request in requests] == ["primary.invalid", "backup.invalid"]
    assert bootstrap_store.load_bootstrap_coord() == COORD
    assert store.load_community_stats_state()["gallery_posts"] == [{"id": "historical"}]
    clear.assert_called_once()


async def test_malformed_primary_falls_back(bootstrap_env):
    install, requests, _, _ = bootstrap_env
    install(iter([httpx.Response(200, content=b"not json"), httpx.Response(200, json=payload())]))
    assert await client.refresh_control_plane_bootstrap()
    assert len(requests) == 2


async def test_renewal_preserves_route_on_service_failure_or_change(bootstrap_env):
    install, requests, clear, _ = bootstrap_env
    bootstrap_store.save_bootstrap_payload(federate_id="pool", coord=COORD, expires_at=int(time.time()) - 60)
    before = store.load_community_stats_state()
    install(iter([httpx.ConnectError("unreachable"), httpx.Response(200, json=payload(coord=None))]))
    await client.renew_control_plane_bootstrap_if_due()
    assert len(requests) == 2
    assert store.load_community_stats_state() == before
    install(
        iter([
            httpx.Response(200, json=payload(federate_id="another")),
            httpx.Response(200, json=payload(coord={"redis_url": "redis://another.invalid"})),
        ])
    )
    await client.renew_control_plane_bootstrap_if_due()
    assert store.load_community_stats_state() == before
    assert not bootstrap_store.bootstrap_state_valid()
    clear.assert_not_called()


async def test_early_renewal_does_not_clear_working_cache(bootstrap_env):
    install, requests, clear, _ = bootstrap_env
    now = int(time.time())
    bootstrap_store.save_bootstrap_payload(federate_id="pool", coord=COORD, expires_at=now + 3600)
    await client.renew_control_plane_bootstrap_if_due()
    assert not requests
    bootstrap_store.save_bootstrap_payload(federate_id="pool", coord=COORD, expires_at=now + 50)
    new = payload(expires_at=now + 7200)
    install(iter([httpx.Response(200, json=new)]))
    await client.renew_control_plane_bootstrap_if_due()
    assert len(requests) == 1
    assert store.load_community_stats_state()["control_plane_bootstrap"]["expires_at"] == new["expires_at"]
    assert bootstrap_store.load_bootstrap_coord() == COORD
    clear.assert_not_called()

    from pallas.core.platform.federate import peer_bots, redis_settings

    redis_settings.clear_federate_redis_client_cache()
    try:
        with (
            patch.object(redis_settings, "resolve_federate_redis_url", return_value=COORD["redis_url"]),
            patch.object(redis_settings, "federate_redis_ping", side_effect=[False, False, True, True]),
            patch.object(peer_bots, "federate_ingress_enabled", return_value=True),
            patch.object(peer_bots, "resolved_federate_id", return_value="pool"),
            patch.object(peer_bots, "federate_ingress_active", redis_settings.federate_redis_available),
        ):
            assert not redis_settings.federate_redis_available()
            assert redis_settings.get_federate_redis_client() is None
            assert peer_bots._federate_peer_sync_status() == (True, True)
            recovered = redis_settings.get_federate_redis_client()
            assert recovered is not None
            assert peer_bots._federate_peer_sync_status() == (True, True)
            assert redis_settings.get_federate_redis_client() is recovered
    finally:
        redis_settings.clear_federate_redis_client_cache()


async def test_explicit_refresh_accepts_route_change(bootstrap_env):
    install, _, clear, _ = bootstrap_env
    bootstrap_store.save_bootstrap_payload(federate_id="pool", coord=COORD, expires_at=int(time.time()) + 3600)
    install(iter([httpx.Response(200, json=payload(federate_id="other"))]))
    assert await client.refresh_control_plane_bootstrap(force=True)
    assert store.load_community_stats_state()["federate_id"] == "other"
    clear.assert_called_once()


async def test_initial_failure_retries_with_backoff(bootstrap_env, monkeypatch):
    install, requests, clear, _ = bootstrap_env
    install(iter([httpx.ConnectError("unreachable"), httpx.ConnectError("unreachable")]))
    autofill = Mock()

    async def maybe_autofill():
        autofill()
        return False

    monkeypatch.setattr(client, "maybe_autofill_instance_secret_from_onboarding", maybe_autofill)
    assert not await client.ensure_control_plane_bootstrap()
    assert len(requests) == 2
    await client.renew_control_plane_bootstrap_if_due()
    assert len(requests) == 2
    monkeypatch.setattr(client, "_next_initial_retry_at", time.monotonic() - 1)
    install(iter([httpx.Response(200, json=payload(expires_at=int(time.time()) + 86400 * 30 + 150))]))
    await client.renew_control_plane_bootstrap_if_due()
    assert len(requests) == 3
    assert bootstrap_store.load_bootstrap_coord() == COORD
    assert autofill.call_count == 2
    clear.assert_called_once()


async def test_refresh_does_not_overwrite_user_config_changed_during_request(bootstrap_env, monkeypatch):
    _, _, clear, cfg = bootstrap_env
    bootstrap_store.save_bootstrap_payload(federate_id="pool", coord=COORD, expires_at=int(time.time()) - 60)
    prior = store.load_community_stats_state()
    real_client = httpx.AsyncClient

    def handler(request):
        monkeypatch.setattr(client, "get_control_plane_config", lambda: cfg.model_copy(update={"enabled": False}))
        return httpx.Response(200, json=payload())

    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    assert not await client.refresh_control_plane_bootstrap(force=True)
    assert store.load_community_stats_state() == prior
    clear.assert_not_called()
