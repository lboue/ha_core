"""Shared helpers for Matter thermostats."""

from base64 import b64decode, b64encode
from collections.abc import Callable
from typing import TYPE_CHECKING, TypedDict

from chip.clusters.Objects import Globals, Thermostat
from chip.clusters.Types import Nullable, NullValue
from matter_server.common.helpers.util import (
    create_attribute_path_from_attribute,
    parse_value,
)

from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN, TEMPERATURE_SCALING_FACTOR, WEEKDAY_MAP
from .helpers import write_error_status

if TYPE_CHECKING:
    from matter_server.client import MatterClient
    from matter_server.client.models.node import MatterEndpoint

SystemModeEnum = Thermostat.Enums.SystemModeEnum
ScheduleTypeFeatures = Thermostat.Bitmaps.ScheduleTypeFeaturesBitmap
ThermostatFeature = Thermostat.Bitmaps.Feature
type ScheduleStruct = Thermostat.Structs.ScheduleStruct
Status = Globals.Enums.status

SCHEDULE_NAME_MAX_BYTES = 64

# The data version also changes with unrelated attributes, like the measured temperature.
SCHEDULE_WRITE_ATTEMPTS = 2

SCHEDULE_SYSTEM_MODES = {
    HVACMode.OFF: SystemModeEnum.kOff,
    HVACMode.HEAT_COOL: SystemModeEnum.kAuto,
    HVACMode.COOL: SystemModeEnum.kCool,
    HVACMode.HEAT: SystemModeEnum.kHeat,
}
SCHEDULE_DAYS = {day[:3]: bit for day, bit in WEEKDAY_MAP.items()}


class ScheduleTransitionData(TypedDict):
    """A transition with only the overrides specified by the schedule."""

    days: list[str]
    time: str
    preset_handle: str | None
    system_mode: HVACMode | None
    heating_setpoint: float | None
    cooling_setpoint: float | None


class ScheduleData(TypedDict):
    """A stored thermostat schedule."""

    handle: str | None
    name: str | None
    system_mode: HVACMode
    preset_handle: str | None
    built_in: bool | None
    transitions: list[ScheduleTransitionData]


class PresetData(TypedDict):
    """A thermostat preset."""

    handle: str
    name: str


class ScheduleInput(TypedDict):
    """A thermostat schedule to write."""

    name: str | None
    system_mode: HVACMode
    preset_handle: str | None
    transitions: list[ScheduleTransitionData]


class ScheduleTypeData(TypedDict):
    """Schedule capabilities for one system mode."""

    system_mode: HVACMode
    max_schedules: int
    supports_presets: bool
    supports_setpoints: bool
    supports_names: bool
    supports_off: bool


class ScheduleLimits(TypedDict):
    """Thermostat schedule limits."""

    max_schedules: int
    max_transitions: int
    max_transitions_per_day: int | None
    schedule_types: list[ScheduleTypeData]


class GetThermostatSchedulesResult(TypedDict):
    """Response for get_thermostat_schedules."""

    active_schedule_handle: str | None
    schedules: list[ScheduleData]
    limits: ScheduleLimits


def system_mode_to_hvac_mode(system_mode: int) -> HVACMode:
    """Convert a Matter thermostat system mode to a Home Assistant HVAC mode."""
    match int(system_mode):
        case SystemModeEnum.kAuto:
            return HVACMode.HEAT_COOL
        case SystemModeEnum.kDry:
            return HVACMode.DRY
        case SystemModeEnum.kFanOnly:
            return HVACMode.FAN_ONLY
        case SystemModeEnum.kCool | SystemModeEnum.kPrecooling:
            return HVACMode.COOL
        case SystemModeEnum.kHeat | SystemModeEnum.kEmergencyHeat:
            return HVACMode.HEAT
        case _:
            return HVACMode.OFF


def temperature_in_degrees(value: int | None) -> float | None:
    """Convert a Matter thermostat temperature to degrees Celsius."""
    return float(value) / TEMPERATURE_SCALING_FACTOR if value is not None else None


def _encode_handle(handle: bytes | Nullable | None) -> str | None:
    """Encode a schedule or preset handle as base64."""
    return b64encode(handle).decode() if isinstance(handle, bytes) else None


def _format_transition(
    transition: Thermostat.Structs.ScheduleTransitionStruct,
) -> ScheduleTransitionData:
    """Format a transition without applying schedule defaults."""
    hour, minute = divmod(transition.transitionTime, 60)
    days = [day[:3] for day, bit in WEEKDAY_MAP.items() if transition.dayOfWeek & bit]
    if transition.dayOfWeek & Thermostat.Bitmaps.ScheduleDayOfWeekBitmap.kAway:
        days.append("away")
    return ScheduleTransitionData(
        days=days,
        time=f"{hour:02d}:{minute:02d}",
        preset_handle=_encode_handle(transition.presetHandle),
        system_mode=(
            system_mode_to_hvac_mode(transition.systemMode)
            if transition.systemMode is not None
            else None
        ),
        heating_setpoint=temperature_in_degrees(transition.heatingSetpoint),
        cooling_setpoint=temperature_in_degrees(transition.coolingSetpoint),
    )


def _format_schedule(schedule: ScheduleStruct) -> ScheduleData:
    """Format a stored schedule."""
    return ScheduleData(
        handle=_encode_handle(schedule.scheduleHandle),
        name=schedule.name,
        system_mode=system_mode_to_hvac_mode(schedule.systemMode),
        preset_handle=_encode_handle(schedule.presetHandle),
        built_in=(None if isinstance(schedule.builtIn, Nullable) else schedule.builtIn),
        transitions=[_format_transition(t) for t in schedule.transitions],
    )


def _format_schedule_type(
    schedule_type: Thermostat.Structs.ScheduleTypeStruct,
) -> ScheduleTypeData:
    """Describe the supported features of a schedule type."""
    features = schedule_type.scheduleTypeFeatures
    return ScheduleTypeData(
        system_mode=system_mode_to_hvac_mode(schedule_type.systemMode),
        max_schedules=schedule_type.numberOfSchedules,
        supports_presets=bool(features & ScheduleTypeFeatures.kSupportsPresets),
        supports_setpoints=bool(features & ScheduleTypeFeatures.kSupportsSetpoints),
        supports_names=bool(features & ScheduleTypeFeatures.kSupportsNames),
        supports_off=bool(features & ScheduleTypeFeatures.kSupportsOff),
    )


def _get_schedule_cluster(endpoint: MatterEndpoint) -> Thermostat:
    """Return the thermostat cluster if it supports Matter schedules."""
    thermostat = endpoint.get_cluster(Thermostat)
    feature = Thermostat.Bitmaps.Feature.kMatterScheduleConfiguration
    if thermostat is None or not thermostat.featureMap & feature:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="thermostat_schedules_not_supported",
        )
    return thermostat


def get_thermostat_schedules(endpoint: MatterEndpoint) -> GetThermostatSchedulesResult:
    """Return the endpoint's schedules, active handle and limits."""
    thermostat = _get_schedule_cluster(endpoint)
    if (
        thermostat.schedules is None
        or thermostat.scheduleTypes is None
        or thermostat.numberOfSchedules is None
        or thermostat.numberOfScheduleTransitions is None
        # The client decodes both an explicit null and an unreported value as None.
        or not endpoint.has_attribute(None, Thermostat.Attributes.ActiveScheduleHandle)
        or not endpoint.has_attribute(
            None, Thermostat.Attributes.NumberOfScheduleTransitionPerDay
        )
    ):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="thermostat_schedule_data_missing",
        )
    daily_limit = thermostat.numberOfScheduleTransitionPerDay
    return GetThermostatSchedulesResult(
        active_schedule_handle=_encode_handle(thermostat.activeScheduleHandle),
        schedules=[_format_schedule(schedule) for schedule in thermostat.schedules],
        limits=ScheduleLimits(
            max_schedules=thermostat.numberOfSchedules,
            max_transitions=thermostat.numberOfScheduleTransitions,
            max_transitions_per_day=None
            if isinstance(daily_limit, Nullable)
            else daily_limit,
            schedule_types=[_format_schedule_type(t) for t in thermostat.scheduleTypes],
        ),
    )


def resolve_thermostat_schedule_handle(
    endpoint: MatterEndpoint,
    *,
    schedule_handle: str | None = None,
    schedule_name: str | None = None,
) -> bytes:
    """Find a stored schedule by its base64 handle or unique name."""
    thermostat = _get_schedule_cluster(endpoint)
    if thermostat.schedules is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="thermostat_schedule_data_missing",
        )
    matches = [
        schedule.scheduleHandle
        for schedule in thermostat.schedules
        if isinstance(schedule.scheduleHandle, bytes)
        and (
            schedule.name == schedule_name
            if schedule_name is not None
            else _encode_handle(schedule.scheduleHandle) == schedule_handle
        )
    ]
    if not matches:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="thermostat_schedule_not_found"
        )
    if len(matches) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="thermostat_schedule_name_ambiguous",
        )
    return matches[0]


def _schedule_error(
    translation_key: str, **placeholders: str
) -> ServiceValidationError:
    """Return a translated error for a schedule the thermostat would refuse."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders=placeholders,
    )


def _validate_preset(
    thermostat: Thermostat, features: int, preset_handle: str | None
) -> None:
    """Raise if a schedule cannot use the preset."""
    if preset_handle is None:
        return
    if not features & ScheduleTypeFeatures.kSupportsPresets:
        raise _schedule_error("thermostat_schedule_presets_not_supported")
    if all(
        _encode_handle(preset.presetHandle) != preset_handle
        for preset in thermostat.presets or ()
    ):
        raise _schedule_error("thermostat_schedule_preset_not_found")


def _validate_transition(
    thermostat: Thermostat,
    features: int,
    schedule: ScheduleInput,
    transition: ScheduleTransitionData,
) -> None:
    """Raise if the thermostat would refuse the transition (§4.3.10.26)."""
    time = transition["time"]
    transition_mode = transition["system_mode"]
    heating_setpoint = transition["heating_setpoint"]
    cooling_setpoint = transition["cooling_setpoint"]

    _validate_preset(thermostat, features, transition["preset_handle"])
    if (transition_mode, heating_setpoint, cooling_setpoint) != (None, None, None):
        if transition["preset_handle"] is not None:
            raise _schedule_error("thermostat_schedule_preset_exclusive", time=time)
        if not features & ScheduleTypeFeatures.kSupportsSetpoints:
            raise _schedule_error("thermostat_schedule_setpoints_not_supported")

    if transition_mode is not None and not (
        features & ScheduleTypeFeatures.kSupportsOff
        if transition_mode is HVACMode.OFF
        else thermostat.featureMap
        & {
            HVACMode.HEAT: ThermostatFeature.kHeating,
            HVACMode.COOL: ThermostatFeature.kCooling,
            HVACMode.HEAT_COOL: ThermostatFeature.kAutoMode,
        }[transition_mode]
    ):
        raise _schedule_error(
            "thermostat_schedule_transition_mode_not_supported", time=time
        )

    mode = transition_mode or schedule["system_mode"]
    has_preset = (transition["preset_handle"] or schedule["preset_handle"]) is not None
    for setpoint, used in (
        (heating_setpoint, mode in (HVACMode.HEAT, HVACMode.HEAT_COOL)),
        (cooling_setpoint, mode in (HVACMode.COOL, HVACMode.HEAT_COOL)),
    ):
        if used and setpoint is None and not has_preset:
            raise _schedule_error("thermostat_schedule_setpoint_required", time=time)
        if not used and setpoint is not None:
            raise _schedule_error("thermostat_schedule_setpoint_not_used", time=time)


def _validate_transitions(
    thermostat: Thermostat, features: int, schedule: ScheduleInput
) -> None:
    """Raise if the thermostat would refuse the transitions of the schedule."""
    transitions = schedule["transitions"]
    max_transitions = thermostat.numberOfScheduleTransitions
    if max_transitions is not None and len(transitions) > max_transitions:
        raise _schedule_error(
            "thermostat_schedule_transition_limit", limit=str(max_transitions)
        )

    daily_times: dict[str, set[str]] = {day: set() for day in SCHEDULE_DAYS}
    for transition in transitions:
        _validate_transition(thermostat, features, schedule, transition)
        for day in set(transition["days"]):
            if transition["time"] in daily_times[day]:
                raise _schedule_error(
                    "thermostat_schedule_transition_duplicate", time=transition["time"]
                )
            daily_times[day].add(transition["time"])

    daily_limit = thermostat.numberOfScheduleTransitionPerDay
    if isinstance(daily_limit, int) and any(
        len(times) > daily_limit for times in daily_times.values()
    ):
        raise _schedule_error(
            "thermostat_schedule_daily_transition_limit", limit=str(daily_limit)
        )


def _validate_schedule(
    thermostat: Thermostat,
    schedule: ScheduleInput,
    other_schedules: list[ScheduleStruct],
) -> None:
    """Raise if the thermostat would refuse the schedule (§4.3.11.51).

    Setpoint limits and the deadband are left to the thermostat.
    """
    system_mode = SCHEDULE_SYSTEM_MODES[schedule["system_mode"]]
    schedule_type = next(
        (t for t in thermostat.scheduleTypes or () if t.systemMode == system_mode), None
    )
    if schedule_type is None:
        raise _schedule_error("thermostat_schedule_mode_not_supported")
    features = schedule_type.scheduleTypeFeatures

    if schedule["name"] is not None:
        if not features & ScheduleTypeFeatures.kSupportsNames:
            raise _schedule_error("thermostat_schedule_name_not_supported")
        if len(schedule["name"].encode()) > SCHEDULE_NAME_MAX_BYTES:
            raise _schedule_error("thermostat_schedule_name_too_long")

    same_mode = [s for s in other_schedules if s.systemMode == system_mode]
    for schedules, limit in (
        (other_schedules, thermostat.numberOfSchedules),
        (same_mode, schedule_type.numberOfSchedules),
    ):
        if limit is not None and len(schedules) >= limit:
            raise _schedule_error("thermostat_schedule_limit", limit=str(limit))

    _validate_preset(thermostat, features, schedule["preset_handle"])
    _validate_transitions(thermostat, features, schedule)


def _to_matter_temperature(value: float | None) -> int | None:
    """Convert degrees Celsius to a Matter temperature."""
    return round(value * TEMPERATURE_SCALING_FACTOR) if value is not None else None


def _decode_handle(handle: str | None) -> bytes | None:
    """Decode a base64 schedule or preset handle."""
    return b64decode(handle) if handle is not None else None


def _parse_transition(
    transition: ScheduleTransitionData,
) -> Thermostat.Structs.ScheduleTransitionStruct:
    """Convert a transition to its Matter struct."""
    hour, minute = transition["time"].split(":")
    system_mode = transition["system_mode"]
    return Thermostat.Structs.ScheduleTransitionStruct(
        dayOfWeek=sum(SCHEDULE_DAYS[day] for day in set(transition["days"])),
        transitionTime=int(hour) * 60 + int(minute),
        presetHandle=_decode_handle(transition["preset_handle"]),
        systemMode=(
            SCHEDULE_SYSTEM_MODES[system_mode] if system_mode is not None else None
        ),
        coolingSetpoint=_to_matter_temperature(transition["cooling_setpoint"]),
        heatingSetpoint=_to_matter_temperature(transition["heating_setpoint"]),
    )


async def _write_schedules(
    matter_client: MatterClient,
    endpoint: MatterEndpoint,
    build_next: Callable[[list[ScheduleStruct]], list[ScheduleStruct]],
) -> None:
    """Replace the thermostat's schedules in one atomic write.

    A schedule missing from the written list is removed, so the list is always
    derived from a fresh read. The write carries the data version of that read,
    so the thermostat refuses it if another controller made a change since.
    """
    node_id = endpoint.node.node_id
    path = create_attribute_path_from_attribute(
        endpoint.endpoint_id, Thermostat.Attributes.Schedules
    )
    status: int | None = None
    for _ in range(SCHEDULE_WRITE_ATTEMPTS):
        report = await matter_client.read(node_id, [path])
        data_version = (report.data_versions or {}).get(
            f"{endpoint.endpoint_id}/{Thermostat.id}"
        )
        schedules: list[ScheduleStruct] | None = parse_value(
            "schedules",
            report.attributes.get(path),
            Thermostat.Attributes.Schedules.attribute_type.Type,
        )
        if schedules is None or data_version is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="thermostat_schedule_data_missing",
            )
        status = write_error_status(
            await matter_client.write_atomic_attribute(
                node_id=node_id,
                attribute_path=path,
                value=build_next(schedules),
                data_version=data_version,
            )
        )
        if status is None:
            return
        if status != Status.kDataVersionMismatch:
            break
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=(
            "thermostat_schedule_write_conflict"
            if status in (Status.kDataVersionMismatch, Status.kBusy)
            else "thermostat_schedule_write_failed"
        ),
        translation_placeholders={"status": str(status)},
    )


def _find_schedule(
    schedules: list[ScheduleStruct], handle: str | None
) -> ScheduleStruct:
    """Return the schedule with the handle."""
    for schedule in schedules:
        if _encode_handle(schedule.scheduleHandle) == handle:
            return schedule
    raise _schedule_error("thermostat_schedule_not_found")


async def save_thermostat_schedule(
    matter_client: MatterClient,
    endpoint: MatterEndpoint,
    schedule: ScheduleInput,
    original: ScheduleData | None,
) -> None:
    """Add a schedule, or replace the one the edit started from.

    An edit is refused if the stored schedule no longer matches the original.
    """
    thermostat = _get_schedule_cluster(endpoint)

    def build_next(current: list[ScheduleStruct]) -> list[ScheduleStruct]:
        stored = None
        if original is not None:
            stored = _find_schedule(current, original["handle"])
            if _format_schedule(stored) != original:
                raise _schedule_error("thermostat_schedule_changed")
        _validate_schedule(
            thermostat, schedule, [other for other in current if other is not stored]
        )
        new = Thermostat.Structs.ScheduleStruct(
            scheduleHandle=stored.scheduleHandle if stored else NullValue,
            systemMode=SCHEDULE_SYSTEM_MODES[schedule["system_mode"]],
            name=schedule["name"],
            presetHandle=_decode_handle(schedule["preset_handle"]),
            transitions=[_parse_transition(t) for t in schedule["transitions"]],
            builtIn=stored.builtIn if stored else False,
        )
        if stored is None:
            return [*current, new]
        return [new if other is stored else other for other in current]

    await _write_schedules(matter_client, endpoint, build_next)


async def remove_thermostat_schedule(
    matter_client: MatterClient, endpoint: MatterEndpoint, schedule_handle: str
) -> None:
    """Remove a stored schedule that is neither built-in nor active."""
    thermostat = _get_schedule_cluster(endpoint)

    def build_next(current: list[ScheduleStruct]) -> list[ScheduleStruct]:
        stored = _find_schedule(current, schedule_handle)
        if stored.builtIn is True:
            raise _schedule_error("thermostat_schedule_built_in")
        if _encode_handle(thermostat.activeScheduleHandle) == schedule_handle:
            raise _schedule_error("thermostat_schedule_active")
        return [other for other in current if other is not stored]

    await _write_schedules(matter_client, endpoint, build_next)
