"""Read-only ZHA diagnostics. Registry and topology data can be stale."""
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal, NamedTuple, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.services.ha_websocket import HAWebSocketClient, get_ws_client

router = APIRouter()
logger = logging.getLogger("ha_cursor_agent")
IEEE = re.compile(r"(?:[0-9a-f]{2}:){7}[0-9a-f]{2}", re.I)
ZCL_ID = r"^(?:[0-9]{1,5}|0[xX][0-9a-fA-F]{1,4})$"


class Target(NamedTuple):
    ws: HAWebSocketClient
    entity_id: str
    device_id: str
    ieee: str
    firmware: Optional[str]


async def _query(request):
    """Map HA command failures without returning internal exception details."""
    try:
        return await request
    except Exception as exc:
        message = str(exc).lower()
        if "unauthorized" in message or "require_admin" in message or "forbidden" in message:
            raise HTTPException(403, "ZHA diagnostics require Home Assistant admin access") from exc
        if "not_found" in message or "not found" in message:
            raise HTTPException(404, "ZHA device, entity or attribute not found") from exc
        if "unknown_command" in message or "not connected" in message or "disconnected" in message:
            raise HTTPException(503, "Home Assistant WebSocket or ZHA is unavailable") from exc
        if isinstance(exc, TimeoutError) or any(s in message for s in ("timeout", "timed out", "did not respond")):
            raise HTTPException(504, "ZHA request timed out. No value confirmed") from exc
        logger.warning("ZHA query failed (%s)", type(exc).__name__)
        raise HTTPException(502, "ZHA query failed. Check the device and cluster in Home Assistant") from exc


async def _target(entity_id: str = Query(..., pattern=r"^[a-z0-9_]+\.[a-z0-9_]+$", max_length=255)) -> Target:
    ws = await _query(get_ws_client())
    entity = await _query(ws.get_entity_registry_entry(entity_id))
    if not entity or not entity.get("device_id"):
        raise HTTPException(404, "Entity has no registered device")
    if entity.get("platform") != "zha":
        raise HTTPException(422, "Select an entity provided by ZHA")
    device_id = entity["device_id"]
    device = await _query(ws.get_device_registry_entry(device_id))
    if not device:
        raise HTTPException(404, "Device not found in the Home Assistant registry")
    addresses = {
        address.lower()
        for key, domain in (("identifiers", "zha"), ("connections", "zigbee"))
        for kind, address in device.get(key) or []
        if kind == domain and isinstance(address, str) and IEEE.fullmatch(address)
    }
    if len(addresses) != 1:
        raise HTTPException(422, "Could not resolve a unique Zigbee IEEE address")
    return Target(ws, entity_id, device_id, addresses.pop(), device.get("sw_version"))


def _zcl_id(value: str) -> int:
    number = int(value, 16 if value.lower().startswith("0x") else 10)
    if not 0 <= number <= 65535:
        raise HTTPException(422, "Zigbee identifiers must be between 0 and 65535")
    return number


@router.get("/device")
async def diagnostics(target: Target = Depends(_target), include_clusters: bool = False):
    """Read the ZHA snapshot without starting a network scan or contacting the device."""
    info = await _query(target.ws.get_zha_device(target.ieee))
    if not info or info.get("device_reg_id") not in (None, target.device_id):
        raise HTTPException(404, "ZHA device does not match the registry")
    fields = (
        "manufacturer", "model", "manufacturer_code", "nwk", "device_type",
        "power_source", "available", "last_seen", "lqi", "rssi", "quirk_class",
        "quirk_applied", "neighbors", "routes",
    )
    result = {
        "success": True, "source": "zha_snapshot", "entity_id": target.entity_id,
        "device_id": target.device_id, "ieee": target.ieee,
        "registry_firmware": target.firmware,
        **{key: info.get(key) for key in fields},
    }
    if include_clusters:
        result["clusters"] = await _query(target.ws.get_zha_clusters(target.ieee))
    return result


async def _read(target: Target, endpoint_id: int, cluster_id: int, cluster_type: str,
                attribute: int, manufacturer: Optional[int] = None) -> dict:
    raw = await _query(target.ws.read_zha_attribute(
        target.ieee, endpoint_id, cluster_id, cluster_type, attribute, manufacturer
    ))
    # The ZHA WebSocket API stringifies the value, including None on a failed read.
    if raw is None or str(raw).strip().lower() in ("", "none", "null"):
        raise HTTPException(502, "ZHA returned no value. Check attribute support and device availability")
    value = str(raw).strip()
    number = None
    if re.fullmatch(r"-?[0-9]{1,20}", value):
        number = int(value)
    elif re.fullmatch(r"0[xX][0-9a-fA-F]{1,16}", value):
        number = int(value, 16)
    return {
        "success": True, "source": "zha_device_read", "entity_id": target.entity_id,
        "ieee": target.ieee, "endpoint_id": endpoint_id, "cluster_id": cluster_id,
        "cluster_type": cluster_type, "attribute": attribute, "manufacturer": manufacturer,
        "value": value, "value_int": number, "read_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/attribute")
async def read_attribute(
    cluster_id: str = Query(..., pattern=ZCL_ID),
    attribute: str = Query(..., pattern=ZCL_ID),
    endpoint_id: int = Query(1, ge=1, le=240),
    cluster_type: Literal["in", "out"] = "in",
    manufacturer: Optional[str] = Query(None, pattern=ZCL_ID),
    target: Target = Depends(_target),
):
    """Read one attribute directly, including vendor attributes missing from the UI."""
    return await _read(target, endpoint_id, _zcl_id(cluster_id), cluster_type,
                       _zcl_id(attribute), _zcl_id(manufacturer) if manufacturer is not None else None)


@router.get("/verify_setpoint")
async def verify_setpoint(
    expected_c: Decimal = Query(..., ge=-273.15, le=327.67, decimal_places=2),
    endpoint_id: int = Query(1, ge=1, le=240),
    target: Target = Depends(_target),
):
    """Compare the occupied heating target in hundredths of a degree Celsius."""
    if not target.entity_id.startswith("climate."):
        raise HTTPException(422, "Select a ZHA climate entity")
    result = await _read(target, endpoint_id, 0x0201, "in", 0x0012)
    number = result["value_int"]
    if number is None or not -27315 <= number <= 32767:
        raise HTTPException(502, "Invalid ZHA occupied heating setpoint")
    return {
        **result, "expected_c": float(expected_c), "reported_c": number / 100,
        "matches": number == expected_c * 100,
    }
