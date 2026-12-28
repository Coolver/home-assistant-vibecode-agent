import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import snapshot


def filtered():
    return asyncio.run(snapshot.get_snapshot(include="states,automations", domains=None,
                                              area_id="kitchen", summary_only=True))


def test_snapshot_area_requires_registry(monkeypatch):
    monkeypatch.setattr(snapshot, "get_ws_client", AsyncMock(side_effect=RuntimeError()))
    monkeypatch.setattr(snapshot.ha_client, "get_states", AsyncMock(return_value=[]))
    with pytest.raises(HTTPException) as error:
        filtered()
    assert error.value.status_code == 503


def test_snapshot_respects_explicit_area_and_fetches_states_once(monkeypatch):
    ws = AsyncMock()
    ws.get_device_registry_list.return_value = [{"id": "d", "area_id": "kitchen"}]
    ws.get_entity_registry_list.return_value = [
        {"entity_id": "light.a", "device_id": "d", "area_id": "hall"},
        {"entity_id": "light.b", "device_id": "d"},
    ]
    monkeypatch.setattr(snapshot, "get_ws_client", AsyncMock(return_value=ws))
    states = AsyncMock(return_value=[{"entity_id": "light.a"}, {"entity_id": "light.b"}])
    monkeypatch.setattr(snapshot.ha_client, "get_states", states)
    assert filtered()["states"]["entities"] == [{"entity_id": "light.b", "state": None}]
    states.assert_awaited_once()
