"""Entry setup / unload against a real Home Assistant."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.plum_ecomax import async_remove_config_entry_device
from custom_components.plum_ecomax.coordinator import LINK_GRACE_CYCLES
from tests_ha.fakes import DOMAIN, ENTRY_DATA, IP, SERIAL, FakePlumDevice


async def _setup(hass, **kwargs) -> MockConfigEntry:
    kwargs.setdefault("unique_id", SERIAL)
    entry = MockConfigEntry(domain=DOMAIN, data=kwargs.pop("data", ENTRY_DATA), **kwargs)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _device_names(hass, entry) -> set[str]:
    registry = dr.async_get(hass)
    return {d.name for d in dr.async_entries_for_config_entry(registry, entry.entry_id)}


async def test_entry_loads_with_its_devices_and_entities(hass):
    entry = await _setup(hass)

    assert entry.state is ConfigEntryState.LOADED
    # Only the active circuit (2) gets a device; the others are never created.
    assert _device_names(hass, entry) == {"Plum EcoMAX Boiler", "DHW", "Circuit 2"}
    assert len(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)) > 40


async def test_the_other_devices_hang_under_the_boiler(hass):
    entry = await _setup(hass)

    registry = dr.async_get(hass)
    devices = {d.name: d for d in dr.async_entries_for_config_entry(registry, entry.entry_id)}
    boiler = devices["Plum EcoMAX Boiler"]
    assert devices["DHW"].via_device_id == boiler.id
    assert devices["Circuit 2"].via_device_id == boiler.id
    assert boiler.via_device_id is None


async def test_entity_ids_do_not_repeat_the_device_name(hass):
    entry = await _setup(hass)
    ids = {
        e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }

    assert "number.circuit_2_base_temperature" in ids
    assert "sensor.circuit_2_name" in ids
    assert not any("circuit_2_circuit_2" in i or "dhw_dhw" in i for i in ids)


async def test_unreachable_boiler_at_startup_retries_instead_of_loading_empty(hass):
    FakePlumDevice.link_up = False

    entry = await _setup(hass)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)

    # Once the boiler answers, the next attempt sets everything up.
    FakePlumDevice.link_up = True
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


async def test_unload_closes_the_link_and_the_actions_then_report_that_nothing_is_loaded(hass):
    entry = await _setup(hass)
    assert hass.services.has_service(DOMAIN, "solar_to_buffer")
    device = FakePlumDevice.instances[-1]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert device.closed
    # The actions are registered once, in async_setup, and stay available...
    assert hass.services.has_service(DOMAIN, "solar_to_buffer")
    assert hass.services.has_service(DOMAIN, "set_schedule")
    # ... but refuse to run without a loaded entry, with a translated error.
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "solar_to_buffer", {"duration": 5}, blocking=True)
    assert err.value.translation_key == "no_entry_loaded"


async def test_services_survive_unloading_one_of_two_entries(hass):
    first = await _setup(hass)
    second = await _setup(
        hass, unique_id="OTHERSERIAL", data={**ENTRY_DATA, "ip_address": "192.0.2.11"}
    )

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()

    assert second.state is ConfigEntryState.LOADED
    assert hass.services.has_service(DOMAIN, "solar_to_buffer")
    assert hass.services.has_service(DOMAIN, "set_schedule")


async def test_entry_keyed_by_ip_adopts_the_serial_number(hass):
    entry = await _setup(hass, unique_id=IP)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == SERIAL


async def test_options_flow_is_gone(hass):
    entry = await _setup(hass)
    assert not entry.supports_options


async def test_entities_go_unavailable_during_an_outage_and_recover(hass):
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    state_id = "sensor.circuit_2_room_temperature"
    assert hass.states.get(state_id).state != "unavailable"
    base = coordinator.update_interval

    FakePlumDevice.link_up = False
    for _ in range(LINK_GRACE_CYCLES):  # a short blip keeps the last values
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(state_id).state != "unavailable"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(state_id).state == "unavailable"
    assert coordinator.update_interval == base * 2  # polling backs off during the outage

    FakePlumDevice.link_up = True
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(state_id).state != "unavailable"
    assert coordinator.update_interval == timedelta(seconds=ENTRY_DATA["update_interval"])


async def test_stale_devices_are_removed_and_live_ones_kept(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=SERIAL)
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    for ident in (f"{entry.entry_id}_circuit_5", f"{entry.entry_id}_ghost"):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, ident)}, name=ident
        )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _device_names(hass, entry) == {"Plum EcoMAX Boiler", "DHW", "Circuit 2"}


async def test_ui_delete_is_allowed_only_for_stale_devices(hass):
    entry = await _setup(hass)
    registry = dr.async_get(hass)
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.entry_id}_circuit_6")},
        name="Circuit 6",
    )
    devices = {
        ident: device
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        for _, ident in device.identifiers
    }
    main = devices[entry.entry_id]
    live = devices[f"{entry.entry_id}_circuit_2"]

    assert await async_remove_config_entry_device(hass, entry, stale)
    assert not await async_remove_config_entry_device(hass, entry, main)
    assert not await async_remove_config_entry_device(hass, entry, live)


async def test_unload_restores_automatic_mode_before_closing_the_link(hass):
    """A solar-dump session running at unload must write the boiler back to
    automatic while the connection is still open."""
    import asyncio

    from custom_components.plum_ecomax import solar_dump

    entry = await _setup(hass)
    device = FakePlumDevice.instances[-1]
    # Warm DHW so the start gate passes; boiler currently in automatic mode.
    FakePlumDevice.values = {"tempcwu": 60.0, "operatingmode": 1, "heatsourcemainpumpstate": 64}
    real_sleep = asyncio.sleep

    async def _quick(seconds, *a, **k):  # skip the 3 s manual-mode settle delay
        await real_sleep(0 if seconds >= 1 else seconds)

    with patch.object(solar_dump.asyncio, "sleep", _quick):
        await solar_dump.async_start_hold(hass, entry.runtime_data, entry.entry_id)
        for _ in range(200):
            if ("hdwpumpforce", 512) in device.writes:
                break
            await real_sleep(0.01)
        assert ("hdwpumpforce", 512) in device.writes

        closed_when_restoring: list[bool] = []
        original_set = device.set_value

        async def _spy(slug, value, *a, **k):
            closed_when_restoring.append(device.closed)
            return await original_set(slug, value, *a, **k)

        device.set_value = _spy
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert device.writes[-1] == ("operatingmode", 1)
    assert ("hdwpumpforce", 0) in device.writes
    assert closed_when_restoring and not any(closed_when_restoring)  # link still open
    assert device.closed


async def test_raw_diagnostic_registers_are_created_disabled_but_alarms_stay_enabled(hass):
    entry = await _setup(hass)
    registry = er.async_get(hass)
    by_unique_id = {
        e.unique_id: e for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    raw = by_unique_id[f"{DOMAIN}_{entry.entry_id}_workstate2"]
    assert raw.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(raw.entity_id) is None  # a disabled entity has no state

    alarm = by_unique_id[f"{DOMAIN}_{entry.entry_id}_binary_sensor_alarmbits_1"]
    assert alarm.disabled_by is None  # alarms keep feeding the repair issue
    assert hass.states.get(alarm.entity_id) is not None


async def test_link_diagnostics_and_the_circuit_registers_are_created(hass):
    entry = await _setup(hass)
    registry = er.async_get(hass)
    by_unique_id = {
        e.unique_id: e for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    prefix = f"{DOMAIN}_{entry.entry_id}_"

    for key in ("failed_requests_hour", "poll_duration"):
        entity = by_unique_id[prefix + key]
        assert entity.disabled_by is None
        assert hass.states.get(entity.entity_id) is not None
    for key in ("circuit2pumpdebug", "circuit2calctemp"):  # raw registers: off until enabled
        assert by_unique_id[prefix + key].disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_boiler_state_candidate_registers_are_created_disabled(hass):
    entry = await _setup(hass)
    registry = er.async_get(hass)
    by_unique_id = {
        e.unique_id: e for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    prefix = f"{DOMAIN}_{entry.entry_id}_"

    for key in (
        "heatsourcemainpumpstate",
        "heatsourcemainpumpsett",
        "heatsourcemainpumpext",
        "heatsourcecontactstate",
        "currentsourcework",
        "worktime",
        "periodicworktime",
        "sourcetempatstart",
        "temppowgz",
    ):
        entity = by_unique_id[prefix + key]
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entity.entity_category is EntityCategory.DIAGNOSTIC


async def test_dhw_loading_and_circuit_state_registers_are_created_disabled(hass):
    entry = await _setup(hass)
    registry = er.async_get(hass)
    by_unique_id = {
        e.unique_id: e for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    prefix = f"{DOMAIN}_{entry.entry_id}_"

    # boiler-level registers, plus the two per-circuit ones for the active circuit (2 in the fake entry)
    for key in (
        "hdwstate",
        "hdwdbstate",
        "dhwsettemp",
        "heatsourcecalcpresettemp",
        "circuit2state",
        "circuit2mixerstate",
    ):
        entity = by_unique_id[prefix + key]
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entity.entity_category is EntityCategory.DIAGNOSTIC
    # circuits that are not active get no entity
    assert prefix + "circuit5state" not in by_unique_id


async def test_dhw_binary_sensors_are_created_disabled(hass):
    entry = await _setup(hass)
    registry = er.async_get(hass)
    by_unique_id = {
        e.unique_id: e for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    for key in ("dhw_loading", "dhw_outside_window", "dhw_circulation_pump"):
        entity = by_unique_id[f"{DOMAIN}_{entry.entry_id}_binary_sensor_{key}"]
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entity.entity_category is EntityCategory.DIAGNOSTIC


async def test_circuit_thermostat_reports_heating_from_the_mixing_valve(hass):
    FakePlumDevice.values["mixer2valveposition"] = 40.0
    await _setup(hass)
    state = hass.states.get("climate.circuit_2_thermostat")
    assert state.attributes["hvac_action"] == "heating"
