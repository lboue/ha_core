"""Test the thermostat schedule commands of the Matter websocket API."""

from typing import Any
from unittest.mock import MagicMock

from chip.clusters import Objects as clusters
from chip.clusters.Types import NullValue
from matter_server.client.exceptions import ServerVersionTooOld
from matter_server.client.models.node import MatterNode
from matter_server.common.errors import MatterError
from matter_server.common.models import InteractionReport
import pytest
from pytest_homeassistant.typing import WebSocketGenerator

from homeassistant.core import HomeAssistant

from .common import set_node_attribute, trigger_subscription_callback

ENTITY_ID = "climate.mock_thermostat"
SCHEDULES_PATH = "1/513/81"
HEAT_TRANSITION = {"0": 62, "1": 390, "5": 2050}
SCHEDULES = [
    {"0": "AQ==", "1": 4, "2": "Work", "4": [HEAT_TRANSITION], "5": False},
    {"0": "Ag==", "1": 4, "2": "Built-in", "4": [HEAT_TRANSITION], "5": True},
    # Emergency heat has no Home Assistant equivalent and must survive a write.
    {"0": "Aw==", "1": 5, "4": [HEAT_TRANSITION], "5": False},
]
ATTRIBUTES = {
    "1/513/73": [
        {"0": 4, "1": 3, "2": 14},
        {"0": 1, "1": 1, "2": 3},
        {"0": 3, "1": 1, "2": 1},
    ],
    "1/513/75": 5,
    "1/513/76": 3,
    "1/513/77": 2,
    "1/513/79": "AQ==",
    SCHEDULES_PATH: SCHEDULES,
}
TRANSITION = {"days": ["mon", "sun"], "time": "06:30", "heating_setpoint": 20.55}
SCHEDULE = {"system_mode": "heat", "name": "New", "transitions": [TRANSITION]}
ORIGINAL = {
    "handle": "AQ==",
    "name": "Work",
    "system_mode": "heat",
    "preset_handle": None,
    "built_in": False,
    "transitions": [
        {
            "days": ["mon", "tue", "wed", "thu", "fri"],
            "time": "06:30",
            "preset_handle": None,
            "system_mode": None,
            "heating_setpoint": 20.5,
            "cooling_setpoint": None,
        }
    ],
}

pytestmark = pytest.mark.parametrize("node_fixture", ["mock_thermostat"])


@pytest.fixture
def attributes() -> dict[str, Any]:
    """Return thermostat attributes with schedules."""
    return ATTRIBUTES


@pytest.fixture(autouse=True)
def mock_schedules(matter_client: MagicMock) -> None:
    """Mock the read and the write of the schedules."""
    matter_client.read.return_value = InteractionReport(
        attributes={SCHEDULES_PATH: SCHEDULES}, data_versions={"1/513": 7}, events=[]
    )
    matter_client.write_atomic_attribute.return_value = [{"Status": 0}]


async def _send(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    command: str,
    **data: Any,
) -> dict[str, Any]:
    """Send a thermostat command and return its response."""
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": f"matter/thermostat/{command}", "entity_id": ENTITY_ID, **data}
    )
    return await client.receive_json()


async def test_subscribe_schedules(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    matter_node: MatterNode,
) -> None:
    """Test the initial schedules, an update and the unsubscribe."""
    client = await hass_ws_client(hass)
    unsubscribe = matter_client.subscribe_events.return_value
    await client.send_json_auto_id(
        {"type": "matter/thermostat/subscribe_schedules", "entity_id": ENTITY_ID}
    )
    result = await client.receive_json()
    assert result["success"]
    event = (await client.receive_json())["event"]
    assert event["active_schedule_handle"] == "AQ=="
    assert event["schedules"][0] == ORIGINAL
    assert event["presets"] == [
        {"handle": "AQ==", "name": "home"},
        {"handle": "Ag==", "name": "away"},
    ]
    assert [schedule["handle"] for schedule in event["schedules"]] == [
        "AQ==",
        "Ag==",
        "Aw==",
    ]

    set_node_attribute(matter_node, 1, 513, 79, "Ag==")
    await trigger_subscription_callback(
        hass, matter_client, node_id=matter_node.node_id, attribute_path="1/513/79"
    )
    event = (await client.receive_json())["event"]
    assert event["active_schedule_handle"] == "Ag=="

    set_node_attribute(
        matter_node, 1, 513, 80, [{"0": "Aw==", "1": 254, "2": "Guests", "5": False}]
    )
    await trigger_subscription_callback(
        hass, matter_client, node_id=matter_node.node_id, attribute_path="1/513/80"
    )
    event = (await client.receive_json())["event"]
    assert event["presets"] == [{"handle": "Aw==", "name": "Guests"}]

    unsubscribe.reset_mock()
    await client.send_json_auto_id(
        {"type": "unsubscribe_events", "subscription": result["id"]}
    )
    assert (await client.receive_json())["success"]
    assert unsubscribe.call_count == 3


@pytest.mark.usefixtures("matter_node")
async def test_set_active_schedule(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test activating a schedule."""
    response = await _send(
        hass, hass_ws_client, "set_active_schedule", schedule_handle="Ag=="
    )
    assert response["success"]
    assert matter_client.send_device_command.await_args.kwargs["command"] == (
        clusters.Thermostat.Commands.SetActiveScheduleRequest(scheduleHandle=b"\x02")
    )


@pytest.mark.usefixtures("matter_node")
async def test_set_active_schedule_failed(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test a rejected activation is reported."""
    matter_client.send_device_command.side_effect = MatterError("Rejected")
    response = await _send(
        hass, hass_ws_client, "set_active_schedule", schedule_handle="Ag=="
    )
    assert not response["success"]
    assert response["error"]["message"] == "Rejected"


@pytest.mark.parametrize(
    ("data", "position", "stored_handle", "built_in"),
    [
        pytest.param({}, 3, NullValue, False, id="add"),
        pytest.param({"original": ORIGINAL}, 0, b"\x01", False, id="edit"),
        pytest.param(
            {
                "original": {
                    **ORIGINAL,
                    "handle": "Ag==",
                    "name": "Built-in",
                    "built_in": True,
                }
            },
            1,
            b"\x02",
            True,
            id="edit-built-in",
        ),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_save_schedule(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    data: dict[str, Any],
    position: int,
    stored_handle: Any,
    built_in: bool,
) -> None:
    """Test adding and editing a schedule keeps the other ones untouched."""
    # The emergency heat schedule leaves room for one more heating schedule.
    response = await _send(
        hass, hass_ws_client, "save_schedule", schedule=SCHEDULE, **data
    )
    assert response["success"]
    matter_client.write_atomic_attribute.assert_awaited_once()
    kwargs = matter_client.write_atomic_attribute.await_args.kwargs
    assert kwargs["attribute_path"] == SCHEDULES_PATH
    assert kwargs["data_version"] == 7
    written = kwargs["value"]
    structs = clusters.Thermostat.Structs
    assert written.pop(position) == structs.ScheduleStruct(
        scheduleHandle=stored_handle,
        systemMode=4,
        name="New",
        transitions=[
            structs.ScheduleTransitionStruct(
                dayOfWeek=3, transitionTime=390, heatingSetpoint=2055
            )
        ],
        builtIn=built_in,
    )
    assert written[-1].systemMode == 5
    assert stored_handle not in [schedule.scheduleHandle for schedule in written]


@pytest.mark.usefixtures("matter_node")
async def test_save_schedule_with_presets(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test a default preset, a transition preset and a mode override."""
    response = await _send(
        hass,
        hass_ws_client,
        "save_schedule",
        schedule={
            "system_mode": "heat_cool",
            "preset_handle": "AQ==",
            "transitions": [
                {"days": ["mon"], "time": "00:00"},
                {"days": ["mon"], "time": "23:59", "preset_handle": "Ag=="},
                {
                    "days": ["tue"],
                    "time": "00:00",
                    "system_mode": "cool",
                    "cooling_setpoint": 25,
                },
            ],
        },
    )
    assert response["success"]
    schedule = matter_client.write_atomic_attribute.await_args.kwargs["value"][-1]
    assert schedule.presetHandle == b"\x01"
    assert [
        (t.transitionTime, t.presetHandle, t.systemMode, t.coolingSetpoint)
        for t in schedule.transitions
    ] == [(0, None, None, None), (1439, b"\x02", None, None), (0, None, 3, 2500)]


@pytest.mark.parametrize(
    ("schedule", "translation_key"),
    [
        pytest.param({"name": "é" * 33}, "name_too_long", id="long-name"),
        pytest.param(
            {"system_mode": "heat_cool"}, "name_not_supported", id="name-unsupported"
        ),
        pytest.param(
            {"preset_handle": "AQ=="}, "presets_not_supported", id="preset-unsupported"
        ),
        pytest.param(
            {"system_mode": "heat_cool", "name": None, "preset_handle": "/w=="},
            "preset_not_found",
            id="unknown-preset",
        ),
        pytest.param(
            {"system_mode": "cool", "name": None},
            "setpoints_not_supported",
            id="setpoint-unsupported",
        ),
        pytest.param(
            {
                "system_mode": "heat_cool",
                "name": None,
                "transitions": [{**TRANSITION, "preset_handle": "AQ=="}],
            },
            "preset_exclusive",
            id="preset-and-setpoint",
        ),
        pytest.param(
            {
                "system_mode": "heat_cool",
                "name": None,
                "transitions": [{**TRANSITION, "system_mode": "off"}],
            },
            "transition_mode_not_supported",
            id="off-unsupported",
        ),
        pytest.param(
            {"system_mode": "heat_cool", "name": None},
            "setpoint_required",
            id="missing-setpoint",
        ),
        pytest.param(
            {"transitions": [{**TRANSITION, "cooling_setpoint": 25}]},
            "setpoint_not_used",
            id="unused-setpoint",
        ),
        pytest.param(
            {"transitions": [TRANSITION, {**TRANSITION, "days": ["sun"]}]},
            "transition_duplicate",
            id="duplicate-time",
        ),
        pytest.param(
            {
                "transitions": [
                    {**TRANSITION, "time": time} for time in ("01:00", "02:00", "03:00")
                ]
            },
            "daily_transition_limit",
            id="daily-limit",
        ),
        pytest.param(
            {
                "transitions": [
                    {**TRANSITION, "days": [day]}
                    for day in ("mon", "tue", "wed", "thu")
                ]
            },
            "transition_limit",
            id="transition-limit",
        ),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_save_schedule_refused(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    schedule: dict[str, Any],
    translation_key: str,
) -> None:
    """Test a schedule the thermostat would refuse is not written."""
    response = await _send(
        hass, hass_ws_client, "save_schedule", schedule={**SCHEDULE, **schedule}
    )
    assert not response["success"]
    assert (
        response["error"]["translation_key"] == f"thermostat_schedule_{translation_key}"
    )
    matter_client.write_atomic_attribute.assert_not_awaited()


@pytest.mark.parametrize(
    ("attributes", "translation_key"),
    [
        pytest.param(
            {**ATTRIBUTES, "1/513/75": 3}, "thermostat_schedule_limit", id="total"
        ),
        pytest.param(
            {**ATTRIBUTES, "1/513/73": [{"0": 4, "1": 2, "2": 14}]},
            "thermostat_schedule_limit",
            id="per-mode",
        ),
        pytest.param(
            {**ATTRIBUTES, "1/513/73": []},
            "thermostat_schedule_mode_not_supported",
            id="mode-unsupported",
        ),
        pytest.param(
            {**ATTRIBUTES, "1/513/65532": 1},
            "thermostat_schedules_not_supported",
            id="feature-unsupported",
        ),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_save_schedule_thermostat_limits(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    translation_key: str,
) -> None:
    """Test a new schedule is refused when the thermostat has no room for it."""
    response = await _send(hass, hass_ws_client, "save_schedule", schedule=SCHEDULE)
    assert response["error"]["translation_key"] == translation_key
    matter_client.write_atomic_attribute.assert_not_awaited()


@pytest.mark.parametrize(
    "schedule",
    [
        pytest.param({"transitions": []}, id="no-transition"),
        pytest.param({"transitions": [{**TRANSITION, "days": []}]}, id="no-day"),
        pytest.param({"transitions": [{**TRANSITION, "time": "24:00"}]}, id="time"),
        pytest.param({"system_mode": "off"}, id="mode"),
        pytest.param({"name": " "}, id="blank-name"),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_save_schedule_invalid_format(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    schedule: dict[str, Any],
) -> None:
    """Test malformed schedules are refused by the command schema."""
    response = await _send(
        hass, hass_ws_client, "save_schedule", schedule={**SCHEDULE, **schedule}
    )
    assert response["error"]["code"] == "invalid_format"


@pytest.mark.parametrize(
    "original",
    [
        pytest.param({"handle": "AQ=="}, id="missing-fields"),
        pytest.param({**ORIGINAL, "active": True}, id="extra-field"),
        pytest.param({**ORIGINAL, "name": 1}, id="wrong-type"),
        pytest.param(
            {**ORIGINAL, "transitions": [TRANSITION]}, id="transition-missing-fields"
        ),
        pytest.param(
            {
                **ORIGINAL,
                "transitions": [{**ORIGINAL["transitions"][0], "active": True}],
            },
            id="transition-extra-field",
        ),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_edit_schedule_invalid_original(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    original: dict[str, Any],
) -> None:
    """Test a malformed original is not reported as a changed schedule."""
    response = await _send(
        hass, hass_ws_client, "save_schedule", schedule=SCHEDULE, original=original
    )
    assert response["error"]["code"] == "invalid_format"
    matter_client.write_atomic_attribute.assert_not_awaited()


@pytest.mark.parametrize(
    ("stored", "original"),
    [
        pytest.param({"4": []}, {"transitions": []}, id="no-transition"),
        pytest.param({"2": " Work "}, {"name": " Work "}, id="name-with-spaces"),
        pytest.param(
            {"4": [{**HEAT_TRANSITION, "5": 2000}]},
            {"transitions": [{**ORIGINAL["transitions"][0], "heating_setpoint": 20}]},
            id="integer-setpoint",
        ),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_edit_schedule_original_as_stored(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    stored: dict[str, Any],
    original: dict[str, Any],
) -> None:
    """Test a stored schedule can be edited even if it is not valid as a new one."""
    matter_client.read.return_value = InteractionReport(
        attributes={SCHEDULES_PATH: [{**SCHEDULES[0], **stored}]},
        data_versions={"1/513": 7},
        events=[],
    )
    response = await _send(
        hass,
        hass_ws_client,
        "save_schedule",
        schedule=SCHEDULE,
        original={**ORIGINAL, **original},
    )
    assert response["success"]
    matter_client.write_atomic_attribute.assert_awaited_once()


@pytest.mark.parametrize(
    ("change", "translation_key"),
    [
        pytest.param({"name": "Old"}, "thermostat_schedule_changed", id="name"),
        pytest.param(
            {"transitions": []}, "thermostat_schedule_changed", id="transitions"
        ),
        pytest.param({"handle": "/w=="}, "thermostat_schedule_not_found", id="removed"),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_edit_schedule_changed_meanwhile(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    change: dict[str, Any],
    translation_key: str,
) -> None:
    """Test an edit does not overwrite a change made since it started."""
    response = await _send(
        hass,
        hass_ws_client,
        "save_schedule",
        schedule=SCHEDULE,
        original={**ORIGINAL, **change},
    )
    assert response["error"]["translation_key"] == translation_key
    matter_client.write_atomic_attribute.assert_not_awaited()


@pytest.mark.usefixtures("matter_node")
async def test_edit_schedule_changed_before_retry(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test a change that lands between the read and the write is not overwritten."""
    matter_client.read.side_effect = [
        InteractionReport(
            attributes={SCHEDULES_PATH: [{**SCHEDULES[0], "2": name}]},
            data_versions={"1/513": version},
            events=[],
        )
        for name, version in (("Work", 7), ("Changed", 8))
    ]
    matter_client.write_atomic_attribute.return_value = [{"Status": 146}]
    response = await _send(
        hass, hass_ws_client, "save_schedule", schedule=SCHEDULE, original=ORIGINAL
    )
    assert response["error"]["translation_key"] == "thermostat_schedule_changed"
    matter_client.write_atomic_attribute.assert_awaited_once()


@pytest.mark.usefixtures("matter_node")
async def test_remove_schedule(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test removing a schedule writes the remaining ones."""
    response = await _send(
        hass, hass_ws_client, "remove_schedule", schedule_handle="Aw=="
    )
    assert response["success"]
    written = matter_client.write_atomic_attribute.await_args.kwargs["value"]
    assert [schedule.scheduleHandle for schedule in written] == [b"\x01", b"\x02"]


@pytest.mark.parametrize(
    ("handle", "translation_key"),
    [
        pytest.param("AQ==", "thermostat_schedule_active", id="active"),
        pytest.param("Ag==", "thermostat_schedule_built_in", id="built-in"),
        pytest.param("/w==", "thermostat_schedule_not_found", id="unknown"),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_remove_schedule_refused(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    handle: str,
    translation_key: str,
) -> None:
    """Test schedules that must stay are not removed."""
    response = await _send(
        hass, hass_ws_client, "remove_schedule", schedule_handle=handle
    )
    assert response["error"]["translation_key"] == translation_key
    matter_client.write_atomic_attribute.assert_not_awaited()


@pytest.mark.parametrize(
    ("statuses", "writes", "translation_key"),
    [
        pytest.param([146, 146], 2, "thermostat_schedule_write_conflict", id="version"),
        pytest.param([156], 1, "thermostat_schedule_write_conflict", id="busy"),
        pytest.param([135], 1, "thermostat_schedule_write_failed", id="constraint"),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_write_refused_by_thermostat(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    matter_client: MagicMock,
    statuses: list[int],
    writes: int,
    translation_key: str,
) -> None:
    """Test a write refused by the thermostat is reported."""
    matter_client.write_atomic_attribute.side_effect = [
        [{"Status": status}] for status in statuses
    ]
    response = await _send(hass, hass_ws_client, "save_schedule", schedule=SCHEDULE)
    assert response["error"]["translation_key"] == translation_key
    assert matter_client.write_atomic_attribute.await_count == writes


@pytest.mark.usefixtures("matter_node")
async def test_write_retried_after_version_mismatch(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test the schedules are read again when the thermostat data changed."""
    matter_client.write_atomic_attribute.side_effect = [
        [{"Status": 146}],
        [{"Status": 0}],
    ]
    response = await _send(hass, hass_ws_client, "save_schedule", schedule=SCHEDULE)
    assert response["success"]
    assert matter_client.read.await_count == 2


@pytest.mark.usefixtures("matter_node")
async def test_save_schedule_not_reported(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test nothing is written when the thermostat does not report its schedules."""
    matter_client.read.return_value = InteractionReport(
        attributes={}, data_versions={}, events=[]
    )
    response = await _send(hass, hass_ws_client, "save_schedule", schedule=SCHEDULE)
    assert response["error"]["translation_key"] == "thermostat_schedule_data_missing"
    matter_client.write_atomic_attribute.assert_not_awaited()


@pytest.mark.usefixtures("matter_node")
async def test_save_schedule_old_server(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, matter_client: MagicMock
) -> None:
    """Test a Matter server without atomic writes is reported."""
    matter_client.write_atomic_attribute.side_effect = ServerVersionTooOld("Too old")
    response = await _send(hass, hass_ws_client, "save_schedule", schedule=SCHEDULE)
    assert response["error"]["code"] == "not_supported"


@pytest.mark.usefixtures("matter_node")
async def test_unknown_thermostat(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """Test an entity that is not a Matter thermostat."""
    response = await _send(
        hass, hass_ws_client, "subscribe_schedules", entity_id="climate.other"
    )
    assert response["error"]["translation_key"] == "thermostat_not_found"


@pytest.mark.parametrize(
    ("command", "data"),
    [
        pytest.param("subscribe_schedules", {}, id="subscribe"),
        pytest.param("set_active_schedule", {"schedule_handle": "Ag=="}, id="activate"),
        pytest.param("save_schedule", {"schedule": SCHEDULE}, id="save"),
        pytest.param("remove_schedule", {"schedule_handle": "Aw=="}, id="remove"),
    ],
)
@pytest.mark.usefixtures("matter_node")
async def test_commands_require_admin(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    command: str,
    data: dict[str, Any],
) -> None:
    """Test the commands are refused for a user who is not an admin."""
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id(
        {"type": f"matter/thermostat/{command}", "entity_id": ENTITY_ID, **data}
    )
    assert (await client.receive_json())["error"]["code"] == "unauthorized"
