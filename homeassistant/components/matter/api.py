"""Handle websocket api for Matter."""

import asyncio
from collections.abc import Callable, Coroutine
from functools import wraps
from typing import Any, Concatenate

from chip.clusters.Objects import Thermostat
from matter_server.client.exceptions import ServerVersionTooOld
from matter_server.client.models.node import MatterNode
from matter_server.common.errors import MatterError
from matter_server.common.helpers.util import (
    create_attribute_path_from_attribute,
    dataclass_to_dict,
)
from matter_server.common.models import EventType, NetworkTopology
import probatio

from homeassistant.components import websocket_api
from homeassistant.components.climate import HVACMode
from homeassistant.components.climate.const import DATA_COMPONENT as CLIMATE_COMPONENT  # pylint: disable=home-assistant-component-root-import
from homeassistant.components.websocket_api import ERR_NOT_SUPPORTED, ActiveConnection
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .adapter import MatterAdapter
from .climate import MatterClimate
from .const import DOMAIN, LOGGER
from .helpers import (
    MissingNode,
    get_matter,
    get_node_device_identifier,
    node_from_ha_device_id,
)
from .thermostat_helpers import (
    SCHEDULE_DAYS,
    get_thermostat_schedules,
    remove_thermostat_schedule,
    resolve_thermostat_schedule_handle,
    save_thermostat_schedule,
)

ID = "id"
TYPE = "type"
DEVICE_ID = "device_id"


ERROR_NODE_NOT_FOUND = "node_not_found"

# minimum server schema version that provides network topology
TOPOLOGY_SCHEMA_VERSION = 13

# seconds to wait for the device entry of a newly commissioned node
COMMISSIONED_DEVICE_TIMEOUT = 5

HANDLE_SCHEMA = probatio.All(probatio.Base64(), probatio.NonEmpty())
SCHEDULE_MODES = (HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL)
# The range Matter can encode, in degrees Celsius
SETPOINT_SCHEMA = probatio.Maybe(
    probatio.All(probatio.Coerce(float), probatio.Range(min=-273.15, max=327.67))
)

SCHEDULE_TRANSITION_SCHEMA = probatio.Schema(
    {
        probatio.Required("days"): probatio.All(
            [probatio.In(SCHEDULE_DAYS)], probatio.Length(min=1)
        ),
        probatio.Required("time"): probatio.Match(r"^([01]\d|2[0-3]):[0-5]\d\Z"),
        probatio.Optional("preset_handle", default=None): probatio.Maybe(HANDLE_SCHEMA),
        probatio.Optional("system_mode", default=None): probatio.Maybe(
            probatio.All(
                probatio.In((HVACMode.OFF, *SCHEDULE_MODES)), probatio.Coerce(HVACMode)
            )
        ),
        probatio.Optional("heating_setpoint", default=None): SETPOINT_SCHEMA,
        probatio.Optional("cooling_setpoint", default=None): SETPOINT_SCHEMA,
    }
)

SCHEDULE_SCHEMA = probatio.Schema(
    {
        probatio.Optional("name", default=None): probatio.Maybe(
            probatio.All(cv.string, probatio.Strip, probatio.NonEmpty())
        ),
        probatio.Required("system_mode"): probatio.All(
            probatio.In(SCHEDULE_MODES), probatio.Coerce(HVACMode)
        ),
        probatio.Optional("preset_handle", default=None): probatio.Maybe(HANDLE_SCHEMA),
        probatio.Required("transitions"): probatio.All(
            [SCHEDULE_TRANSITION_SCHEMA], probatio.Length(min=1)
        ),
    }
)

# Compared with the stored schedule: only check the structure, because a device
# can store values that are refused in a new schedule, like no transitions
ORIGINAL_TRANSITION_SCHEMA = probatio.Schema(
    {
        probatio.Required("days"): [str],
        probatio.Required("time"): str,
        probatio.Required("preset_handle"): probatio.Maybe(str),
        probatio.Required("system_mode"): probatio.Maybe(str),
        probatio.Required("heating_setpoint"): probatio.Maybe(probatio.Any(int, float)),
        probatio.Required("cooling_setpoint"): probatio.Maybe(probatio.Any(int, float)),
    }
)

ORIGINAL_SCHEDULE_SCHEMA = probatio.Schema(
    {
        probatio.Required("handle"): HANDLE_SCHEMA,
        probatio.Required("name"): probatio.Maybe(str),
        probatio.Required("system_mode"): str,
        probatio.Required("preset_handle"): probatio.Maybe(str),
        probatio.Required("built_in"): probatio.Maybe(bool),
        probatio.Required("transitions"): [ORIGINAL_TRANSITION_SCHEMA],
    }
)


@callback
def async_register_api(hass: HomeAssistant) -> None:
    """Register all of our api endpoints."""
    websocket_api.async_register_command(hass, websocket_commission)
    websocket_api.async_register_command(hass, websocket_commission_on_network)
    websocket_api.async_register_command(hass, websocket_set_thread_dataset)
    websocket_api.async_register_command(hass, websocket_set_wifi_credentials)
    websocket_api.async_register_command(hass, websocket_node_diagnostics)
    websocket_api.async_register_command(hass, websocket_ping_node)
    websocket_api.async_register_command(hass, websocket_open_commissioning_window)
    websocket_api.async_register_command(hass, websocket_remove_matter_fabric)
    websocket_api.async_register_command(hass, websocket_interview_node)
    websocket_api.async_register_command(hass, websocket_network_topology)
    websocket_api.async_register_command(hass, websocket_subscribe_network_topology)
    websocket_api.async_register_command(hass, websocket_subscribe_thermostat_schedules)
    websocket_api.async_register_command(hass, websocket_set_thermostat_active_schedule)
    websocket_api.async_register_command(hass, websocket_save_thermostat_schedule)
    websocket_api.async_register_command(hass, websocket_remove_thermostat_schedule)


def async_get_node(
    func: Callable[
        [HomeAssistant, ActiveConnection, dict[str, Any], MatterAdapter, MatterNode],
        Coroutine[Any, Any, None],
    ],
) -> Callable[
    [HomeAssistant, ActiveConnection, dict[str, Any], MatterAdapter],
    Coroutine[Any, Any, None],
]:
    """Decorate async function to get node."""

    @wraps(func)
    async def async_get_node_func(
        hass: HomeAssistant,
        connection: ActiveConnection,
        msg: dict[str, Any],
        matter: MatterAdapter,
    ) -> None:
        """Provide user specific data and store to function."""
        node = node_from_ha_device_id(hass, msg[DEVICE_ID])
        if not node:
            raise MissingNode(
                f"Could not resolve Matter node from device id {msg[DEVICE_ID]}"
            )
        await func(hass, connection, msg, matter, node)

    return async_get_node_func


def async_get_matter_adapter(
    func: Callable[
        [HomeAssistant, ActiveConnection, dict[str, Any], MatterAdapter],
        Coroutine[Any, Any, None],
    ],
) -> Callable[
    [HomeAssistant, ActiveConnection, dict[str, Any]], Coroutine[Any, Any, None]
]:
    """Decorate function to get the MatterAdapter."""

    @wraps(func)
    async def _get_matter(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Provide the Matter client to the function."""
        matter = get_matter(hass)

        await func(hass, connection, msg, matter)

    return _get_matter


def async_handle_failed_command[**_P](
    func: Callable[
        Concatenate[HomeAssistant, ActiveConnection, dict[str, Any], _P],
        Coroutine[Any, Any, None],
    ],
) -> Callable[
    Concatenate[HomeAssistant, ActiveConnection, dict[str, Any], _P],
    Coroutine[Any, Any, None],
]:
    """Decorate function to handle MatterError and send relevant error."""

    @wraps(func)
    async def async_handle_failed_command_func(
        hass: HomeAssistant,
        connection: ActiveConnection,
        msg: dict[str, Any],
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> None:
        """Handle MatterError within function and send relevant error."""
        try:
            await func(hass, connection, msg, *args, **kwargs)
        except MatterError as err:
            connection.send_error(msg[ID], str(err.error_code), err.args[0])
        except MissingNode as err:
            connection.send_error(msg[ID], ERROR_NODE_NOT_FOUND, err.args[0])
        except ServerVersionTooOld as err:
            connection.send_error(msg[ID], ERR_NOT_SUPPORTED, err.args[0])

    return async_handle_failed_command_func


async def _async_get_commissioned_device_id(
    hass: HomeAssistant, matter: MatterAdapter, node_id: int
) -> str | None:
    """Return the device id of a commissioned node.

    The device entry is created when the node added event is handled, which is
    not guaranteed to happen before the commissioning command returns.
    """
    if (server_info := matter.matter_client.server_info) is None:
        return None
    identifier = get_node_device_identifier(server_info, node_id)
    config_entry_id = matter.config_entry.entry_id
    dev_reg = dr.async_get(hass)
    registry_updated = asyncio.Event()

    @callback
    def _async_registry_updated(
        event: Event[dr.EventDeviceRegistryUpdatedData],
    ) -> None:
        registry_updated.set()

    unsub = hass.bus.async_listen(
        dr.EVENT_DEVICE_REGISTRY_UPDATED, _async_registry_updated
    )
    try:
        async with asyncio.timeout(COMMISSIONED_DEVICE_TIMEOUT):
            while True:
                if device := dev_reg.async_get_device_by_identifier(
                    identifier, config_entry_id
                ):
                    return device.id
                registry_updated.clear()
                await registry_updated.wait()
    except TimeoutError:
        LOGGER.warning(
            "No device found for commissioned Matter node %s within %s seconds",
            node_id,
            COMMISSIONED_DEVICE_TIMEOUT,
        )
        return None
    finally:
        unsub()


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/commission",
        probatio.Required("code"): str,
        probatio.Optional("network_only"): bool,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
async def websocket_commission(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
) -> None:
    """Add a device to the network and commission the device."""
    node_data = await matter.matter_client.commission_with_code(
        msg["code"], network_only=msg.get("network_only", True)
    )
    connection.send_result(
        msg[ID],
        {
            "node_id": node_data.node_id,
            DEVICE_ID: await _async_get_commissioned_device_id(
                hass, matter, node_data.node_id
            ),
        },
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/commission_on_network",
        probatio.Required("pin"): int,
        probatio.Optional("ip_addr"): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
async def websocket_commission_on_network(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
) -> None:
    """Commission a device already on the network."""
    node_data = await matter.matter_client.commission_on_network(
        msg["pin"], ip_addr=msg.get("ip_addr")
    )
    connection.send_result(
        msg[ID],
        {
            "node_id": node_data.node_id,
            DEVICE_ID: await _async_get_commissioned_device_id(
                hass, matter, node_data.node_id
            ),
        },
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/set_thread",
        probatio.Required("thread_operation_dataset"): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
async def websocket_set_thread_dataset(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
) -> None:
    """Set thread dataset."""
    await matter.matter_client.set_thread_operational_dataset(
        msg["thread_operation_dataset"]
    )
    connection.send_result(msg[ID])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/set_wifi_credentials",
        probatio.Required("network_name"): str,
        probatio.Required("password"): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
async def websocket_set_wifi_credentials(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
) -> None:
    """Set WiFi credentials for a device."""
    await matter.matter_client.set_wifi_credentials(
        ssid=msg["network_name"], credentials=msg["password"]
    )
    connection.send_result(msg[ID])


@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/node_diagnostics",
        probatio.Required(DEVICE_ID): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
@async_get_node
async def websocket_node_diagnostics(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
    node: MatterNode,
) -> None:
    """Gather diagnostics for the given node."""
    result = await matter.matter_client.node_diagnostics(node_id=node.node_id)
    connection.send_result(msg[ID], dataclass_to_dict(result))


@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/ping_node",
        probatio.Required(DEVICE_ID): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
@async_get_node
async def websocket_ping_node(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
    node: MatterNode,
) -> None:
    """Ping node on the currently known IP address(es)."""
    result = await matter.matter_client.ping_node(node_id=node.node_id)
    connection.send_result(msg[ID], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/open_commissioning_window",
        probatio.Required(DEVICE_ID): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
@async_get_node
async def websocket_open_commissioning_window(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
    node: MatterNode,
) -> None:
    """Open a commissioning window to commission a device to another."""
    result = await matter.matter_client.open_commissioning_window(node_id=node.node_id)
    connection.send_result(msg[ID], dataclass_to_dict(result))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/remove_matter_fabric",
        probatio.Required(DEVICE_ID): str,
        probatio.Required("fabric_index"): int,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
@async_get_node
async def websocket_remove_matter_fabric(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
    node: MatterNode,
) -> None:
    """Remove Matter fabric from a device."""
    await matter.matter_client.remove_matter_fabric(
        node_id=node.node_id, fabric_index=msg["fabric_index"]
    )
    connection.send_result(msg[ID])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/interview_node",
        probatio.Required(DEVICE_ID): str,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
@async_get_node
async def websocket_interview_node(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
    node: MatterNode,
) -> None:
    """Interview a node."""
    await matter.matter_client.interview_node(node_id=node.node_id)
    connection.send_result(msg[ID])


@callback
def _topology_supported(
    connection: ActiveConnection, msg: dict[str, Any], matter: MatterAdapter
) -> bool:
    """Check if the server supports network topology, send an error if not."""
    server_info = matter.matter_client.server_info
    if server_info is None or server_info.schema_version < TOPOLOGY_SCHEMA_VERSION:
        connection.send_error(
            msg[ID],
            ERR_NOT_SUPPORTED,
            "The Matter server does not support network topology "
            f"(requires schema version {TOPOLOGY_SCHEMA_VERSION}).",
        )
        return False
    return True


@callback
def _serialize_topology(
    hass: HomeAssistant, matter: MatterAdapter, topology: NetworkTopology
) -> dict[str, Any]:
    """Serialize a topology snapshot, annotating nodes with HA device ids."""
    server_info = matter.matter_client.server_info
    dev_reg = dr.async_get(hass)
    result: dict[str, Any] = dataclass_to_dict(topology)
    for node in result["nodes"]:
        device = None
        if (node_id := node.get("node_id")) is not None and server_info is not None:
            device = dev_reg.async_get_device_by_identifier(
                get_node_device_identifier(server_info, node_id),
                matter.config_entry.entry_id,
            )
        node["ha_device_id"] = device.id if device else None
    return result


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/network_topology",
        probatio.Optional("refresh", default=False): bool,
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
async def websocket_network_topology(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
) -> None:
    """Get the network topology graph."""
    if not _topology_supported(connection, msg, matter):
        return
    topology = await matter.matter_client.get_network_topology(refresh=msg["refresh"])
    connection.send_result(msg[ID], _serialize_topology(hass, matter, topology))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/subscribe_network_topology",
    }
)
@websocket_api.async_response
@async_handle_failed_command
@async_get_matter_adapter
async def websocket_subscribe_network_topology(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    matter: MatterAdapter,
) -> None:
    """Subscribe to network topology updates."""
    if not _topology_supported(connection, msg, matter):
        return

    initial_sent = False
    # updates are full snapshots, so only the newest buffered one matters
    buffered: NetworkTopology | None = None

    @callback
    def forward_topology(event: EventType, topology: NetworkTopology) -> None:
        nonlocal buffered
        if not initial_sent:
            buffered = topology
            return
        connection.send_message(
            websocket_api.event_message(
                msg[ID], _serialize_topology(hass, matter, topology)
            )
        )

    # subscribe before the fetch: the fetch opts this client in server-side,
    # and an update may arrive before the command result does
    unsubscribe = matter.matter_client.subscribe_events(
        callback=forward_topology,
        event_filter=EventType.NETWORK_TOPOLOGY_UPDATED,
    )
    try:
        topology = await matter.matter_client.get_network_topology()
    except Exception:
        unsubscribe()
        raise
    connection.subscriptions[msg[ID]] = unsubscribe
    connection.send_result(msg[ID])
    connection.send_message(
        websocket_api.event_message(
            msg[ID], _serialize_topology(hass, matter, topology)
        )
    )
    if buffered is not None:
        connection.send_message(
            websocket_api.event_message(
                msg[ID], _serialize_topology(hass, matter, buffered)
            )
        )
    initial_sent = True


@callback
def _get_thermostat(hass: HomeAssistant, entity_id: str) -> MatterClimate:
    """Return the Matter thermostat with the entity ID."""
    entity = (
        component.get_entity(entity_id)
        if (component := hass.data.get(CLIMATE_COMPONENT))
        else None
    )
    if not isinstance(entity, MatterClimate):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="thermostat_not_found",
            translation_placeholders={"entity_id": entity_id},
        )
    return entity


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/thermostat/subscribe_schedules",
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
    }
)
@callback
def websocket_subscribe_thermostat_schedules(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Subscribe to the schedules, limits and presets of a thermostat."""
    thermostat = _get_thermostat(hass, msg[ATTR_ENTITY_ID])
    endpoint = thermostat.matter_endpoint

    @callback
    def get_schedules() -> dict[str, Any]:
        return {
            **get_thermostat_schedules(endpoint),
            "presets": thermostat.schedule_presets,
        }

    schedules = get_schedules()

    @callback
    def forward_schedules(event: EventType, data: Any) -> None:
        connection.send_event(msg[ID], get_schedules())

    unsubscribes = [
        thermostat.matter_client.subscribe_events(
            callback=forward_schedules,
            event_filter=EventType.ATTRIBUTE_UPDATED,
            node_filter=endpoint.node.node_id,
            attr_path_filter=create_attribute_path_from_attribute(
                endpoint.endpoint_id, attribute
            ),
        )
        for attribute in (
            Thermostat.Attributes.Schedules,
            Thermostat.Attributes.ActiveScheduleHandle,
            Thermostat.Attributes.Presets,
        )
    ]

    @callback
    def unsubscribe() -> None:
        for unsub in unsubscribes:
            unsub()

    connection.subscriptions[msg[ID]] = unsubscribe
    connection.send_result(msg[ID])
    connection.send_event(msg[ID], schedules)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/thermostat/set_active_schedule",
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Required("schedule_handle"): HANDLE_SCHEMA,
    }
)
@websocket_api.async_response
@async_handle_failed_command
async def websocket_set_thermostat_active_schedule(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Activate a schedule stored on a thermostat."""
    thermostat = _get_thermostat(hass, msg[ATTR_ENTITY_ID])
    endpoint = thermostat.matter_endpoint
    handle = resolve_thermostat_schedule_handle(
        endpoint, schedule_handle=msg["schedule_handle"]
    )
    await thermostat.matter_client.send_device_command(
        node_id=endpoint.node.node_id,
        endpoint_id=endpoint.endpoint_id,
        command=Thermostat.Commands.SetActiveScheduleRequest(scheduleHandle=handle),
    )
    connection.send_result(msg[ID])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/thermostat/save_schedule",
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Required("schedule"): SCHEDULE_SCHEMA,
        probatio.Optional("original"): ORIGINAL_SCHEDULE_SCHEMA,
    }
)
@websocket_api.async_response
@async_handle_failed_command
async def websocket_save_thermostat_schedule(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Add a schedule to a thermostat, or replace the original one."""
    thermostat = _get_thermostat(hass, msg[ATTR_ENTITY_ID])
    await save_thermostat_schedule(
        thermostat.matter_client,
        thermostat.matter_endpoint,
        msg["schedule"],
        msg.get("original"),
    )
    connection.send_result(msg[ID])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        probatio.Required(TYPE): "matter/thermostat/remove_schedule",
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Required("schedule_handle"): HANDLE_SCHEMA,
    }
)
@websocket_api.async_response
@async_handle_failed_command
async def websocket_remove_thermostat_schedule(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Remove a schedule from a thermostat."""
    thermostat = _get_thermostat(hass, msg[ATTR_ENTITY_ID])
    await remove_thermostat_schedule(
        thermostat.matter_client, thermostat.matter_endpoint, msg["schedule_handle"]
    )
    connection.send_result(msg[ID])
