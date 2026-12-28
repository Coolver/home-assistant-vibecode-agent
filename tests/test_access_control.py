import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.auth import verify_token
from app.main import app
from app.services.ha_client import ha_client

BASE = "/api/entities/"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.delenv("ACCESS_CONTROL_MODE", raising=False)
    monkeypatch.setitem(app.dependency_overrides, verify_token, lambda: "test")
    monkeypatch.setattr(ha_client, "call_service", AsyncMock(return_value=[]))
    monkeypatch.setattr(ha_client, "get_state", AsyncMock(return_value={"state": "closed"}))
    ws = AsyncMock(side_effect=AssertionError("Unexpected WebSocket call"))
    monkeypatch.setattr("app.services.ha_websocket.get_ws_client", ws)
    yield TestClient(app)
    ws.assert_not_called()


@pytest.mark.parametrize("path", ["call_service", "guarded_service"])
@pytest.mark.parametrize("ws", [True, False])
@pytest.mark.parametrize("domain,service", [
    ("cover", "toggle"), ("cover", "open_cover"), ("cover", "set_cover_position"),
    ("lock", "unlock"), ("lock", "open"), ("lock", "lock"),
    ("homeassistant", "turn_on"), ("homeassistant", "toggle"),
])
def test_generic_denied(api, path, ws, domain, service):
    response = api.post(BASE + path, json=dict(domain=domain, service=service,
                        data='{"entity_id":"cover.garage"}', return_response=ws))
    assert response.status_code == 403
    ha_client.call_service.assert_not_called()


@pytest.mark.parametrize("action,domain,service,state", [
    ("lock", "lock", "lock", "locked"), ("unlock", "lock", "unlock", "unlocked"),
    ("open_lock", "lock", "open", None), ("open_cover", "cover", "open_cover", "open"),
    ("close_cover", "cover", "close_cover", "closed"), ("stop_cover", "cover", "stop_cover", None),
])
def test_directions(api, action, domain, service, state):
    ha_client.get_state.return_value = {"state": state}
    target = {"entity_id": domain + ".test"}
    response = api.post(BASE + "access/" + action, json=target)
    assert response.status_code == 200
    assert response.json()["verified"] is (True if state else None)
    assert ha_client.get_state.await_count == int(bool(state))
    ha_client.call_service.assert_awaited_once_with(domain, service, target)


@pytest.mark.parametrize("extra", [{"entity_id": "cover.test"}, {"entity_id": ["lock.test"]},
                                   {"entity_id": "lock.a,lock.b"}, {"service": "unlock"},
                                   {"wait_timeout": 61}, {"area_id": "house"}])
def test_bad_target(api, extra):
    response = api.post(BASE + "access/lock", json={"entity_id": "lock.test", **extra})
    assert response.status_code == 422
    ha_client.call_service.assert_not_called()


@pytest.mark.parametrize("mode", ["strict", "invalid"])
def test_strict(api, monkeypatch, mode):
    monkeypatch.setenv("ACCESS_CONTROL_MODE", mode)
    for action, entity in [("unlock", "lock.a"), ("open_lock", "lock.a"), ("open_cover", "cover.b")]:
        assert api.post(BASE + "access/" + action, json={"entity_id": entity}).status_code == 403
    ha_client.call_service.assert_not_called()
    assert api.post(BASE + "access/close_cover", json={"entity_id": "cover.b"}).json()["verified"]


def test_unrestricted(api, monkeypatch):
    monkeypatch.setenv("ACCESS_CONTROL_MODE", "unrestricted")
    assert api.post(BASE + "guarded_service", json={"domain": "cover", "service": "toggle",
                    "target": {"entity_id": "cover.test"}}).status_code == 200
    ha_client.call_service.assert_awaited_once()


def test_position_only_for_one_verified_shade(api):
    body = dict(domain="cover", service="set_cover_position",
                target={"entity_id": "cover.shade"}, service_data={"position": 30})
    ha_client.get_state.return_value = {"state": "open", "attributes": {"device_class": "blind"}}
    assert api.post(BASE + "guarded_service", json=body).status_code == 200
    for extra in [{"area_id": "extra"}, {"entity_id": "cover.other"}, {"device_id": "extra"}]:
        assert api.post(BASE + "call_service", json={**body, "data": None, "service_data": extra}).status_code == 403
    ha_client.get_state.side_effect = TimeoutError()
    assert api.post(BASE + "guarded_service", json=body).status_code == 503
    ha_client.call_service.assert_awaited_once()


def test_timeout_never_resends(api):
    async def slow(*args):
        await asyncio.sleep(10)
    ha_client.get_state.side_effect = slow
    response = api.post(BASE + "access/lock", json={"entity_id": "lock.test", "wait_timeout": 0.02})
    result = response.json()
    assert result["success"] is result["verified"] is False
    assert result["wait_for_state"]["elapsed_seconds"] < 1
    ha_client.call_service.assert_awaited_once()


def test_no_transport_replay(monkeypatch):
    session = MagicMock()
    response = session.request.return_value.__aenter__.return_value
    response.status = 503
    response.text = AsyncMock(return_value="gateway error")
    monkeypatch.setattr(ha_client, "_get_session", AsyncMock(return_value=session))
    with pytest.raises(Exception, match="503"):
        asyncio.run(ha_client.call_service("cover", "toggle", {}))
    session.request.assert_called_once()


def test_generic_wait_must_confirm_one_state(api):
    body = {"domain": "light", "service": "turn_on", "wait_for_state": "on", "wait_timeout": 0.01}
    for invalid in ("light.a,light.b", ["light.a"], "all"):
        response = api.post(BASE + "call_service", json={**body, "target": {"entity_id": invalid}})
        assert response.status_code == 422
    ha_client.call_service.assert_not_called()
    response = api.post(BASE + "call_service", json={**body, "target": {"entity_id": "light.a"}})
    assert response.json()["success"] is False
    ha_client.call_service.assert_awaited_once()
