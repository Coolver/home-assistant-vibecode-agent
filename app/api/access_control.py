"""Safety policy for direct lock and cover commands, shared by both transports."""
import asyncio
import os
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.ha_client import ha_client

# Fixed HA service and expected state. Unlatching and stopping have no
# portable terminal state, so report dispatch only for those commands.
ACTIONS = {
    "lock": ("lock", "lock", "locked"),
    "unlock": ("lock", "unlock", "unlocked"),
    "open_lock": ("lock", "open", None),
    "open_cover": ("cover", "open_cover", "open"),
    "close_cover": ("cover", "close_cover", "closed"),
    "stop_cover": ("cover", "stop_cover", None),
}
SHADE_CLASSES = {"awning", "blind", "curtain", "shade", "shutter"}
SHADE_SERVICES = {
    "set_cover_position", "open_cover_tilt", "close_cover_tilt",
    "stop_cover_tilt", "set_cover_tilt_position",
}
ENTITY = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


class AccessTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entity_id: str
    wait_timeout: float = Field(default=15, gt=0, le=60, allow_inf_nan=False)


def mode():
    value = os.getenv("ACCESS_CONTROL_MODE", "protected")
    return value if value in {"protected", "unrestricted"} else "strict"


def explicit_entities(data, target):
    """Reject mixed selectors, templates and implicit/bulk targets."""
    selectors = [obj for obj in (data, target) if obj and "entity_id" in obj]
    if len(selectors) != 1 or (target and set(target) != {"entity_id"}):
        raise HTTPException(403, "Use explicit entity IDs in one location.")
    ids = selectors[0]["entity_id"]
    ids = ids if isinstance(ids, list) else [ids]
    if not ids or any(not isinstance(e, str) or not ENTITY.fullmatch(e) for e in ids):
        raise HTTPException(403, "Expected explicit entity IDs.")
    return ids


async def check_service(domain, service, data, target):
    if not all(re.fullmatch(r"[a-z0-9_]+", name) for name in (domain, service)):
        raise HTTPException(422, "Invalid domain or service name.")
    policy = mode()
    if policy == "unrestricted":
        return
    if domain == "homeassistant" and service in {"toggle", "turn_on", "turn_off"}:
        ids = explicit_entities(data, target)
        if set(data) - {"entity_id", "transition", "brightness", "brightness_pct"} or any(
            e.startswith(("lock.", "cover.", "group.")) for e in ids
        ):
            raise HTTPException(403, "Use a domain-specific service with explicit targets.")
    if domain not in {"lock", "cover"}:
        return
    if domain == "cover" and policy == "protected" and service in SHADE_SERVICES:
        ids = explicit_entities(data, target)
        if len(ids) != 1 or not ids[0].startswith("cover.") or set(data) - {
            "entity_id", "position", "tilt_position"
        }:
            raise HTTPException(403, "Specify exactly one shade and its position.")
        try:
            state = await asyncio.wait_for(ha_client.get_state(ids[0]), 5)
        except Exception:
            raise HTTPException(503, "Cannot verify cover class. No command sent.") from None
        if (isinstance(state, dict) and state.get("state") not in {None, "unavailable", "unknown"}
                and (state.get("attributes") or {}).get("device_class") in SHADE_CLASSES):
            return
    raise HTTPException(403, "Use ha_lock, ha_unlock, ha_open_lock, ha_open_cover, "
                        "ha_close_cover or ha_stop_cover. Toggle is unsafe.")


async def wait_for_state(entity_id, expected, timeout):
    loop = asyncio.get_running_loop()
    start = loop.time()
    deadline = start + timeout
    observed = None
    reached = False
    while (remaining := deadline - loop.time()) > 0:
        try:
            state = await asyncio.wait_for(ha_client.get_state(entity_id), remaining)
            observed = state.get("state")
            if isinstance(observed, str) and observed.lower() == expected.lower():
                reached = True
                break
        except Exception:
            # A failed read is never a reason to repeat the command.
            pass
        await asyncio.sleep(max(0, min(0.5, deadline - loop.time())))
    return {"expected": expected, "observed": observed, "reached": reached,
            "elapsed_seconds": round(loop.time() - start, 2)}


async def access_command(action: str, target: AccessTarget):
    if action not in ACTIONS:
        raise HTTPException(404, "Unknown access command.")
    domain, service, expected = ACTIONS[action]
    if not ENTITY.fullmatch(target.entity_id) or not target.entity_id.startswith(domain + "."):
        raise HTTPException(422, f"Expected one {domain} entity.")
    if mode() == "strict" and action in {"unlock", "open_lock", "open_cover"}:
        raise HTTPException(403, "Opening and unlocking are disabled in strict mode.")
    try:
        await asyncio.wait_for(ha_client.call_service(domain, service, {"entity_id": target.entity_id}), 20)
    except Exception:
        raise HTTPException(502, "Command outcome unknown. Check state before retrying.") from None
    result = {"action": action, "entity_id": target.entity_id, "dispatched": True,
              "success": True, "verified": None}
    if expected:
        check = await wait_for_state(target.entity_id, expected, target.wait_timeout)
        result.update(wait_for_state=check, verified=check["reached"], success=check["reached"])
    return result
