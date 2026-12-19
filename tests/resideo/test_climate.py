"""Climate entity: state mapping, services, hold-status parity, optimistic writes."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.resideo.aioresideo.objects.events import ResideoLiveFeed
from custom_components.resideo.climate import RESIDEO_STATUS_TO_PRESET
from custom_components.resideo.entity import RECONCILE_DELAY
from tests.homes import captured_pushes, load_home

from .conftest import MAC, advance_time, eid, home_api, setup_integration

STRINGS = Path(__file__).parents[2] / "custom_components" / "resideo" / "strings.json"


@pytest.fixture
def climate_id(hass: HomeAssistant, init_integration) -> str:
    return eid(hass, "climate", f"{MAC}_climate")


async def test_state_mapping(hass: HomeAssistant, climate_id: str) -> None:
    state = hass.states.get(climate_id)
    assert state.state == HVACMode.COOL
    attrs = state.attributes
    assert attrs["current_temperature"] == 76.0
    assert attrs["current_humidity"] == 56
    assert attrs["temperature"] == 76.0  # cool setpoint in COOL mode
    assert attrs["fan_mode"] == "auto"
    assert attrs["fan_modes"] == ["auto", "Circulate", "on"]  # app order
    assert attrs[ATTR_HVAC_ACTION] == HVACAction.COOLING
    assert attrs["min_temp"] == 50.0
    assert attrs["max_temp"] == 90.0
    # Schedule is OFF -> only one reachable preset -> no preset selector offered
    # (and therefore no preset_mode attribute in the state).
    features = ClimateEntityFeature(attrs["supported_features"])
    assert not features & ClimateEntityFeature.PRESET_MODE
    assert "preset_mode" not in attrs
    assert features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert features & ClimateEntityFeature.FAN_MODE
    assert features & ClimateEntityFeature.TURN_OFF
    assert features & ClimateEntityFeature.TURN_ON
    # EmergencyHeat maps to no HA mode; the rest come from SystemSwitchCapabilities.
    assert state.attributes["hvac_modes"] == [
        HVACMode.OFF,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.HEAT_COOL,
    ]


async def test_turn_off_and_on_services(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": climate_id}, blocking=True
    )
    mock_api.async_set_system_switch.assert_awaited_with(MAC, "Off")
    assert hass.states.get(climate_id).state == HVACMode.OFF  # optimistic

    await hass.services.async_call(
        "climate", "turn_on", {"entity_id": climate_id}, blocking=True
    )
    # The ClimateEntity default picks the first of (heat_cool, heat, cool) available.
    mock_api.async_set_system_switch.assert_awaited_with(MAC, "Auto")


async def test_set_temperature_with_schedule_off_uses_permanent_hold(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "temperature": 74},
        blocking=True,
    )
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 74.0, status="PermanentHold"
    )
    assert hass.states.get(climate_id).attributes["temperature"] == 74.0  # optimistic


async def test_set_temperature_following_schedule_uses_temporary_hold(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    device_shadow["Reported"]["ScheduleEnabled"] = True
    device_shadow["Reported"]["Setpoint"]["SetpointStatus"] = "NoHold"
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "temperature": 74},
        blocking=True,
    )
    # App parity: while following the schedule, a setpoint change is a temporary hold.
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 74.0, status="TemporaryHold"
    )
    assert hass.states.get(climate_id).attributes["preset_mode"] == "temporary_hold"


async def test_set_temperature_during_a_hold_until_stays_temporary(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """A TemporaryHold write comes back as HoldUntil, with the time the schedule resumes.

    The first thermostat in this home was captured in that state, after a TemporaryHold
    write. The next change must stay temporary too; a PermanentHold would quietly cancel
    the return to the schedule.
    """
    api = home_api(load_home("jasper-t5-x2-schedule"))
    await setup_integration(hass, mock_config_entry, api)
    mac = api.macs[0]
    climate_id = eid(hass, "climate", f"{mac}_climate")
    assert hass.states.get(climate_id).attributes["preset_mode"] == "hold_until"

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "target_temp_low": 70, "target_temp_high": 85},
        blocking=True,
    )
    api.async_set_heat_setpoint.assert_awaited_once_with(mac, 70.0, status="TemporaryHold")


async def test_set_temperature_range_in_auto(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": climate_id, "hvac_mode": HVACMode.HEAT_COOL},
        blocking=True,
    )
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "target_temp_low": 64, "target_temp_high": 78},
        blocking=True,
    )
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 78.0, status="PermanentHold"
    )
    mock_api.async_set_heat_setpoint.assert_awaited_once_with(
        MAC, 64.0, status="PermanentHold"
    )
    attrs = hass.states.get(climate_id).attributes
    assert attrs["target_temp_low"] == 64.0
    assert attrs["target_temp_high"] == 78.0


async def _scheduled_thermostat(hass: HomeAssistant, mock_config_entry):
    """The first thermostat of jasper-t5-x2-schedule: Auto, 71-85, as captured."""
    api = home_api(load_home("jasper-t5-x2-schedule"))
    await setup_integration(hass, mock_config_entry, api)
    mac = api.macs[0]
    return api, mac, eid(hass, "climate", f"{mac}_climate")


async def _set_range(hass: HomeAssistant, climate_id: str, low: float, high: float) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": climate_id, "target_temp_low": low, "target_temp_high": high},
        blocking=True,
    )


async def test_set_range_writes_only_the_side_that_changed(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The frontend sends both ends on every change. Each end is its own PUT, and the
    capture shows one write of the pair moving one setpoint, so the other is not sent."""
    api, mac, climate_id = await _scheduled_thermostat(hass, mock_config_entry)

    await _set_range(hass, climate_id, 70, 85)
    api.async_set_heat_setpoint.assert_awaited_once()
    assert api.async_set_heat_setpoint.await_args.args == (mac, 70.0)
    api.async_set_cool_setpoint.assert_not_awaited()
    assert hass.states.get(climate_id).attributes["target_temp_low"] == 70.0


async def test_set_range_repeated_before_the_device_reports_it_sends_nothing(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """In the captured burst, three of nine calls repeated both ends of the previous one."""
    api, _mac, climate_id = await _scheduled_thermostat(hass, mock_config_entry)

    await _set_range(hass, climate_id, 70, 85)
    await _set_range(hass, climate_id, 70, 85)
    api.async_set_heat_setpoint.assert_awaited_once()
    api.async_set_cool_setpoint.assert_not_awaited()


async def test_set_range_back_to_the_reported_value_is_sent_while_a_write_is_pending(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """The device confirmed writes up to 29.5 s late, after the optimistic value had gone.
    Going back to the value it still reports must be written, or the pending write wins."""
    api, mac, climate_id = await _scheduled_thermostat(hass, mock_config_entry)

    await _set_range(hass, climate_id, 70, 85)
    await advance_time(hass, RECONCILE_DELAY + 1)  # the device still reports 71
    assert hass.states.get(climate_id).attributes["target_temp_low"] == 71.0

    await _set_range(hass, climate_id, 71, 85)
    assert [call.args for call in api.async_set_heat_setpoint.await_args_list] == [
        (mac, 70.0),
        (mac, 71.0),
    ]


def _captured_setpoint(status: str) -> dict:
    """The newest captured Setpoint push of the first thermostat with this Status."""
    device = load_home("jasper-t5-x2-schedule")["data"]["devices"][0]
    pushes = [v for name, v in captured_pushes(device) if name == "Setpoint"]
    return copy.deepcopy([v for v in pushes if v["Status"] == status][-1])


async def test_set_range_after_the_schedule_took_over_is_sent(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """As captured: heat written, then NoHold put the device back to the schedule's 62. The
    same heat asked for again under a minute later must be written, not taken as pending."""
    api, mac, climate_id = await _scheduled_thermostat(hass, mock_config_entry)

    await _set_range(hass, climate_id, 70, 85)
    confirmed = _captured_setpoint("HoldUntil")
    confirmed["HeatSetpoint"] = 70  # the device reports the write
    api.streams[0].on_event(ResideoLiveFeed(mac, "Setpoint", confirmed))
    api.streams[0].on_event(ResideoLiveFeed(mac, "Setpoint", _captured_setpoint("NoHold")))
    await hass.async_block_till_done()
    assert hass.states.get(climate_id).attributes["target_temp_low"] == 62.0

    await _set_range(hass, climate_id, 70, 85)
    assert [call.args for call in api.async_set_heat_setpoint.await_args_list] == [
        (mac, 70.0),
        (mac, 70.0),
    ]


async def test_set_range_after_follow_schedule_is_sent(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """Choosing the schedule drops the pending write before the device has reported it."""
    api, mac, climate_id = await _scheduled_thermostat(hass, mock_config_entry)

    await _set_range(hass, climate_id, 70, 85)
    await hass.services.async_call(
        "climate", "set_preset_mode", {"entity_id": climate_id, "preset_mode": "none"}, blocking=True
    )
    await _set_range(hass, climate_id, 70, 85)
    assert [call.args for call in api.async_set_heat_setpoint.await_args_list] == [
        (mac, 70.0),
        (mac, 70.0),
    ]


async def test_set_temperature_while_off_is_rejected(
    hass: HomeAssistant, climate_id: str, mock_api
) -> None:
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": climate_id}, blocking=True
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": climate_id, "temperature": 74},
            blocking=True,
        )
    mock_api.async_set_cool_setpoint.assert_not_awaited()
    mock_api.async_set_heat_setpoint.assert_not_awaited()


async def test_unsettable_preset_is_rejected(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    # Schedule ON so the preset selector exists and OUR validation (not HA's feature
    # gate) is what rejects the read-only vacation preset.
    device_shadow["Reported"]["ScheduleEnabled"] = True
    device_shadow["Reported"]["Setpoint"]["SetpointStatus"] = "NoHold"
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")
    assert hass.states.get(climate_id).attributes["preset_mode"] == "none"

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": climate_id, "preset_mode": "vacation"},
            blocking=True,
        )
    mock_api.async_set_hold.assert_not_awaited()

    # The settable holds go through (PUT hold).
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": climate_id, "preset_mode": "permanent_hold"},
        blocking=True,
    )
    mock_api.async_set_hold.assert_awaited_once_with(MAC, "PermanentHold")


async def test_optimistic_fan_mode_held_until_confirmed(
    hass: HomeAssistant, climate_id: str, mock_api, device_shadow
) -> None:
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": climate_id, "fan_mode": "on"},
        blocking=True,
    )
    mock_api.async_set_fan.assert_awaited_once_with(MAC, "On")
    assert hass.states.get(climate_id).attributes["fan_mode"] == "on"

    # The debounced resync still reads the OLD shadow -> the optimistic value must hold.
    await advance_time(hass, 4)
    assert hass.states.get(climate_id).attributes["fan_mode"] == "on"

    # The device applies; the reconcile refresh confirms and the UI stays converged.
    device_shadow["Reported"]["FanSwitch"] = {"Position": "On"}
    await advance_time(hass, 11)
    assert hass.states.get(climate_id).attributes["fan_mode"] == "on"


async def test_hvac_action_off_and_fan(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    # System off, but the blower is running (fan set to On) -> report FAN, not OFF.
    device_shadow["Reported"]["SystemSwitch"] = "Off"
    device_shadow["Reported"]["OperationStatus"]["Mode"] = "EquipmentOff"
    device_shadow["Reported"]["OperationStatus"]["FanRequest"] = True
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")

    assert hass.states.get(climate_id).attributes[ATTR_HVAC_ACTION] == HVACAction.FAN


async def test_emergency_heat_reads_as_heat(
    hass: HomeAssistant, mock_config_entry, mock_api, device_shadow
) -> None:
    device_shadow["Reported"]["SystemSwitch"] = "EmergencyHeat"
    await setup_integration(hass, mock_config_entry, mock_api)
    climate_id = eid(hass, "climate", f"{MAC}_climate")

    assert hass.states.get(climate_id).state == HVACMode.HEAT
    # ... and the emergency-heat switch carries the distinction.
    switch_id = eid(hass, "switch", f"{MAC}_emergency_heat")
    assert hass.states.get(switch_id).state == "on"


def test_every_preset_has_a_name() -> None:
    """An untranslated preset shows Home Assistant's generic name: "none" read as "None",
    which looks like "no change" but cancels the hold and resumes the schedule."""
    names = json.loads(STRINGS.read_text())["entity"]["climate"]["thermostat"][
        "state_attributes"
    ]["preset_mode"]["state"]
    assert set(RESIDEO_STATUS_TO_PRESET.values()) <= set(names)
    assert names["none"] == "Follow schedule"


async def test_fahrenheit_faceplate_gets_whole_degrees(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """jasper-t5-x2 accepted 72.1 and 71.1 and pushed back 72 and 71: send what it keeps."""
    api = home_api(load_home("jasper-t5-x2"))
    await setup_integration(hass, mock_config_entry, api)
    climate_id = eid(hass, "climate", f"{api.macs[1]}_climate")
    assert hass.states.get(climate_id).state == HVACMode.HEAT_COOL

    await hass.services.async_call(
        "climate",
        "set_temperature",
        # The thermostat holds 71-75; both ends round to new whole degrees.
        {"entity_id": climate_id, "target_temp_low": 69.6, "target_temp_high": 76.4},
        blocking=True,
    )
    api.async_set_heat_setpoint.assert_awaited_once_with(
        api.macs[1], 70.0, status="PermanentHold"
    )
    api.async_set_cool_setpoint.assert_awaited_once_with(
        api.macs[1], 76.0, status="PermanentHold"
    )
    attrs = hass.states.get(climate_id).attributes
    assert attrs["target_temp_low"] == 70.0
    assert attrs["target_temp_high"] == 76.0


async def test_celsius_faceplate_setpoint_is_sent_unrounded(
    hass: HomeAssistant, mock_config_entry, mock_api, configuration_data
) -> None:
    """No capture shows what a °C faceplate keeps of a fractional °F setpoint, so pass it on."""
    configuration_data["Reported"]["TemperatureUnits"] = "C"
    await setup_integration(hass, mock_config_entry, mock_api)

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": eid(hass, "climate", f"{MAC}_climate"), "temperature": 74.6},
        blocking=True,
    )
    mock_api.async_set_cool_setpoint.assert_awaited_once_with(
        MAC, 74.6, status="PermanentHold"
    )
