# API ENDPOINTS SUMMARY

## Locks and covers

Confirm the requested direction and exact entity. Use ha_lock, ha_unlock, ha_open_lock (unlatch), ha_open_cover, ha_close_cover or ha_stop_cover. Direct API clients POST to `/api/entities/access/{action}` with the tool name minus `ha_` and one JSON field `entity_id`. Never substitute toggle, scripts or scenes for a denied command. Only report a confirmed state when verified is true. If dispatch is uncertain or the check times out, read the state before considering another action.

## File updates

Read the current file first. Send its revision as expected_revision to ha_write_file or POST /api/files/write_if_current. To create a new file only, use "missing". On HTTP 409 reread and merge. If a file changed but the Git commit failed, inspect pending changes before retrying. Use checkpoints for a full configuration snapshot.

## Quick Reference

| Category | Endpoints |
|----------|-----------|
| **Files** | GET/POST /api/files/read, /api/files/write, /api/files/list, /api/files/delete |
| **Entities** | GET /api/entities/list, /api/entities/state/{entity_id}, POST /api/entities/call_service (set return_response true for services that return data, such as weather.get_forecasts, calendar.get_events, todo.get_items) |
| **Helpers** | GET/POST/DELETE /api/helpers/list, /api/helpers/create, /api/helpers/delete |
| **Automations** | GET/POST/DELETE /api/automations/list, /api/automations/create, /api/automations/delete |
| **Scripts** | GET/POST/DELETE /api/scripts/list, /api/scripts/create, /api/scripts/delete |
| **HACS** | POST /api/hacs/install, /api/hacs/search, /api/hacs/list, POST /api/hacs/install_repository, POST /api/hacs/remove_repository (one repository; does not uninstall HACS) |
| **Add-ons** | GET/POST /api/addons/list, /api/addons/install, /api/addons/start, /api/addons/stop |
| **Dashboard** | GET/POST/DELETE /api/lovelace/analyze, /api/lovelace/apply, /api/lovelace/delete |
| **System** | POST /api/system/reload, /api/system/check_config, /api/system/restart |
| **Backup** | POST /api/backup/commit, /api/backup/rollback |
| **Logs** | GET /api/logs (this add-on's own log), GET /api/logs/journal?source=core\|supervisor\|host&lines=100&level=ERROR (Home Assistant Core / Supervisor / host journal; `level` keeps that level and above, plus the traceback) |
| **Config entries** | GET /api/config_entries/list, POST /api/config_entries/flow/start, POST/DELETE /api/config_entries/flow/{flow_id}, POST /api/config_entries/options_flow/start, POST/DELETE /api/config_entries/options_flow/{flow_id}, POST /api/config_entries/{entry_id}/reload, DELETE /api/config_entries/{entry_id}?confirm=true |
| **Registries** | POST /api/registries/entities/update (name, area_id, new_entity_id, disabled, hidden, labels, categories), GET /api/registries/categories/list?scope=automation, POST /api/registries/categories/create, POST /api/registries/categories/update |
| **Health** | GET /api/health |

## Config flows (UI dialogs)

Anything the Home Assistant UI does through a dialog (Add integration, Create helper,
Configure) is a config flow or options flow:

1. Start it: `POST /api/config_entries/flow/start` with `{"handler": "<domain>"}`.
2. Read the returned step. `form`: fill the fields in `data_schema`. `menu`: pick one of `menu_options` with `{"next_step_id": "<option>"}`.
3. Submit: `POST /api/config_entries/flow/{flow_id}` with `{"user_input": {...}}`. Repeat until the type is `create_entry` (done) or `abort` (read `reason`).
4. To give up halfway, `DELETE /api/config_entries/flow/{flow_id}`.

Example, turning a smart plug into a light ("Change device type of a switch"):
`{"handler": "switch_as_x"}`, then `{"user_input": {"entity_id": "switch.tv", "target_domain": "light"}}`.
The new entity id may get the area as a prefix (e.g. `light.vardagsrum_tv`); rename it with
`/api/registries/entities/update` if automations expect another id.

Explain to the user before deleting a config entry: it removes the integration and all its entities.

**Full interactive documentation:** http://homeassistant.local:8099/docs



























