"""Exercise the HTTP API through the real WebSocket message builders, without radio traffic."""
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api import zha
from app.auth import verify_token
from app.main import app
from app.services.ha_websocket import HAWebSocketClient


IEEE = "00:11:22:33:44:55:66:ab"
ENTITY = "climate.test_trv"
READ = "zha/devices/clusters/attributes/value"
ATTR = {"entity_id": ENTITY, "cluster_id": "0xFC11", "attribute": "0x6013"}


@pytest.fixture
def ws(monkeypatch):
    socket = HAWebSocketClient("http://localhost:8123", "test")
    socket.get_entity_registry_entry = AsyncMock(return_value={"platform": "zha", "device_id": "test"})
    socket.get_device_registry_entry = AsyncMock(return_value={
        "id": "test", "connections": [["zigbee", IEEE]],
        "identifiers": [["zha", IEEE.upper()]], "sw_version": "0x00001409",
    })
    socket._send_message = AsyncMock()
    monkeypatch.setattr(zha, "get_ws_client", AsyncMock(return_value=socket))
    return socket


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, verify_token, lambda: "test")
    return TestClient(app)


@pytest.mark.parametrize("path", ["device", "attribute", "verify_setpoint"])
def test_auth_required(path, ws):
    assert TestClient(app).get("/api/zha/" + path).status_code in (401, 403)
    ws._send_message.assert_not_called()


def test_metadata_and_cluster_discovery(client, ws):
    ws._send_message.side_effect = [
        {"device_reg_id": "test", "model": "TRVZB", "lqi": 0, "rssi": -75,
         "routes": [], "neighbors": [{"nwk": "0x1234"}], "signature": "omit"},
        [{"id": 64529, "type": "in", "endpoint_id": 1}],
    ]
    result = client.get("/api/zha/device", params={"entity_id": ENTITY, "include_clusters": True})
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["registry_firmware"] == "0x00001409"
    assert data["lqi"] == 0 and data["rssi"] == -75
    assert data["last_seen"] is None and data["neighbors"][0]["nwk"] == "0x1234"
    assert data["clusters"][0]["id"] == 64529 and "signature" not in data
    assert [call.args[0] for call in ws._send_message.await_args_list] == [
        {"type": "zha/device", "ieee": IEEE},
        {"type": "zha/devices/clusters", "ieee": IEEE},
    ]


@pytest.mark.parametrize("raw, expected", [("1", 1), ("0x02", 2), (0, 0), ("Manual", None)])
def test_vendor_attribute(client, ws, raw, expected):
    ws._send_message.return_value = raw
    response = client.get("/api/zha/attribute", params=ATTR)
    assert response.status_code == 200, response.text
    assert response.json()["value_int"] == expected
    assert response.json()["value"] == str(raw)
    ws._send_message.assert_awaited_once_with({
        "type": READ, "ieee": IEEE, "endpoint_id": 1,
        "cluster_id": 64529, "cluster_type": "in", "attribute": 24595,
    }, timeout=50.0)


def test_out_cluster_and_manufacturer(client, ws):
    ws.get_device_registry_entry.return_value.pop("connections")
    ws._send_message.return_value = "5129"
    result = client.get("/api/zha/attribute", params={
        "entity_id": ENTITY, "endpoint_id": 2, "cluster_id": 25, "attribute": 2,
        "cluster_type": "out", "manufacturer": "0x1234", "type": "call_service",
    })
    assert result.json()["value_int"] == 5129
    assert ws._send_message.await_args.args[0] == {
        "type": READ, "ieee": IEEE, "endpoint_id": 2, "cluster_id": 25,
        "attribute": 2, "cluster_type": "out", "manufacturer": 4660,
    }


@pytest.mark.parametrize("field,value", [
    ("cluster_id", "0x10000"), ("attribute", "65536"), ("endpoint_id", 0),
    ("cluster_type", "invalid"), ("manufacturer", "-1"), ("entity_id", "../trv"),
])
def test_reject_invalid_request(client, ws, field, value):
    result = client.get("/api/zha/attribute", params={**ATTR, field: value})
    assert result.status_code == 422
    ws._send_message.assert_not_called()


def test_reject_non_zha_or_ambiguous_target(client, ws):
    ws.get_entity_registry_entry.return_value["platform"] = "mqtt"
    assert client.get("/api/zha/attribute", params=ATTR).status_code == 422
    ws.get_entity_registry_entry.return_value["platform"] = "zha"
    ws.get_device_registry_entry.return_value["connections"][0][1] = "01:11:22:33:44:55:66:ab"
    assert client.get("/api/zha/attribute", params=ATTR).status_code == 422
    ws._send_message.assert_not_called()


@pytest.mark.parametrize("reported,match", [("2150", True), ("2100", False)])
def test_setpoint_readback(client, ws, reported, match):
    ws._send_message.return_value = reported
    result = client.get("/api/zha/verify_setpoint", params={"entity_id": ENTITY, "expected_c": 21.5})
    assert result.status_code == 200, result.text
    assert result.json()["matches"] is match
    assert result.json()["reported_c"] == int(reported) / 100
    ws._send_message.assert_awaited_once_with({
        "type": READ, "ieee": IEEE, "endpoint_id": 1,
        "cluster_id": 0x0201, "cluster_type": "in", "attribute": 0x0012,
    }, timeout=50.0)


@pytest.mark.parametrize("raw", [None, "None", "null", "", "unknown", "-32768"])
def test_no_false_setpoint_confirmation(client, ws, raw):
    ws._send_message.return_value = raw
    result = client.get("/api/zha/verify_setpoint", params={"entity_id": ENTITY, "expected_c": 21})
    assert result.status_code == 502
    assert "matches" not in result.json()
    assert ws._send_message.await_count == 1


@pytest.mark.parametrize("error,status", [
    ("Failed to send request: device did not respond", 504),
    ("WebSocket request timeout after 50.0s", 504),
    ("WebSocket error: unauthorized", 403),
    ("WebSocket error: unknown_command", 503),
    ("WebSocket disconnected", 503),
    ("WebSocket error: not_found", 404),
    ("other upstream failure", 502),
])
def test_zha_errors_are_not_retried(client, ws, error, status):
    ws._send_message.side_effect = Exception(error)
    result = client.get("/api/zha/attribute", params=ATTR)
    assert result.status_code == status and error not in result.text
    assert ws._send_message.await_count == 1
