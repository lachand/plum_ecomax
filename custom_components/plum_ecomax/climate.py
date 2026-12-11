"""Climate platform for the Plum EcoMAX integration.

This module handles the thermostat entities for heating circuits, allowing
control over target temperatures and HVAC modes (Heat/Off). It supports
automatic fallback for temperature sensors if the thermostat sensor is missing.
"""

import logging
import math
from typing import Any

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PlumConfigEntry
from .const import CONF_ACTIVE_CIRCUITS, DOMAIN
from .coordinator import PlumDataUpdateCoordinator
from .device import circuit_device_info

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.12 renamed the temperature properties and the unit attribute to
# native_*; the old names warn and stop working in 2027.11. Older versions only know
# the old names, so they get the same properties under those names.
_HAS_NATIVE_TEMPERATURE = hasattr(ClimateEntity, "native_current_temperature")

# Commands go to a single boiler over one connection: serialize them (the driver
# already orders I/O; this stops Home Assistant from piling up concurrent calls).
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: PlumConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Sets up Plum EcoMAX climate entities based on the config entry.

    This function dynamically creates climate entities for each active circuit
    defined in the configuration. It implements a fallback mechanism for the
    current temperature sensor: if the thermostat sensor is unavailable,
    it uses the circuit temperature sensor instead.

    Args:
        hass: The Home Assistant instance.
        entry: The configuration entry.
        async_add_entities: Callback to add entities to Home Assistant.
    """
    coordinator = entry.runtime_data
    selected_circuits = entry.data.get(CONF_ACTIVE_CIRCUITS, [])
    entities = []

    for circuit_id in selected_circuits:
        current_slug = f"circuit{circuit_id}thermostattemp"
        target_slug = f"circuit{circuit_id}comforttemp"
        active_slug = f"circuit{circuit_id}active"

        # Fallback sensor
        if current_slug not in coordinator.device.params_map:
            current_slug = f"tempcircuit{circuit_id}"

        if target_slug in coordinator.device.params_map:
            entities.append(
                PlumEcomaxClimate(
                    coordinator, entry, circuit_id, current_slug, target_slug, active_slug
                )
            )

    if entities:
        async_add_entities(entities)


class PlumEcomaxClimate(CoordinatorEntity[PlumDataUpdateCoordinator], ClimateEntity):
    """Representation of a Plum EcoMAX heating circuit thermostat.

    This entity controls the heating parameters for a specific circuit.
    It links to the device coordinator to read/write values such as
    target temperature and active state.
    """

    _attr_has_entity_name = True
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    if not _HAS_NATIVE_TEMPERATURE:  # Home Assistant before the native_* names
        _attr_temperature_unit = UnitOfTemperature.CELSIUS  # type: ignore[misc,unused-ignore]
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]

    _attr_translation_key = "thermostat"

    def __init__(
        self,
        coordinator: PlumDataUpdateCoordinator,
        entry: PlumConfigEntry,
        circuit_id: str,
        current_slug: str,
        target_slug: str,
        active_slug: str,
    ) -> None:
        """Initializes the climate entity.

        Args:
            coordinator: The data update coordinator.
            entry: The config entry.
            circuit_id: The ID of the circuit (e.g., 1, 2).
            current_slug: The slug for the current temperature sensor.
            target_slug: The slug for the target temperature parameter.
            active_slug: The slug for the active state parameter.
        """
        super().__init__(coordinator)
        self._circuit_id = circuit_id
        self._entry_id = entry.entry_id
        self._current_slug = current_slug
        self._target_slug = target_slug
        self._active_slug = active_slug

    @property
    def unique_id(self) -> str:
        """Returns a unique ID for the climate entity.

        Returns:
            str: The unique identifier string.
        """
        return f"{DOMAIN}_{self._entry_id}_circuit_{self._circuit_id}_climate"

    @property
    def device_info(self) -> DeviceInfo:
        """Links the entity to the device registry.

        Returns:
            dict: Device info dictionary.
        """
        return circuit_device_info(self._entry_id, self._circuit_id)

    @property
    def min_temp(self) -> float:
        """Returns the minimum target temperature."""
        return 10.0

    @property
    def max_temp(self) -> float:
        """Returns the maximum target temperature."""
        return 30.0

    @property
    def target_temperature_step(self) -> float:
        """Returns the step size for target temperature."""
        return 0.5

    @property
    def native_current_temperature(self) -> float | None:
        """Returns the current temperature.

        Returns:
            float | None: The current temperature or None if unavailable.
        """
        return self._as_temp(self.coordinator.data.get(self._current_slug))

    @property
    def native_target_temperature(self) -> float:
        """Returns the temperature we try to reach.

        Returns:
            float: The target temperature, or 20.0 if unknown.
        """
        val = self._as_temp(self.coordinator.data.get(self._target_slug))
        return val if val is not None else 20.0

    @staticmethod
    def _as_temp(val: Any) -> float | None:
        """float(val) with None/NaN/non-numeric guarded (the coordinator
        validates most of this already, but climate reads slugs -- e.g. the
        tempcircuitN fallback -- that don't all go through range checks)."""
        if val is None:
            return None
        try:
            f_val = float(val)
        except (ValueError, TypeError):
            return None
        return None if math.isnan(f_val) or math.isinf(f_val) else f_val

    @property
    def hvac_mode(self) -> HVACMode:
        """Returns current operation mode (Heat or Off).

        Returns:
            HVACMode: The current mode.
        """
        is_active = self.coordinator.data.get(self._active_slug)
        if is_active == 0:
            return HVACMode.OFF
        return HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction | None:
        """What the circuit is doing: heating while its mixing valve is open.

        The boiler has no "heating" flag for a circuit; an open mixing valve is the
        observable sign that hot water is being sent to it. None when the valve
        position is not available.
        """
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        valve = self._as_temp(self.coordinator.data.get(f"mixer{self._circuit_id}valveposition"))
        if valve is None:
            return None
        return HVACAction.HEATING if valve > 0 else HVACAction.IDLE

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Sets new target operation mode.

        Args:
            hvac_mode: The desired HVAC mode.
        """
        value = 1 if hvac_mode == HVACMode.HEAT else 0
        await self.coordinator.async_set_value(self._active_slug, value)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Sets new target temperature.

        If the device is currently Off, it will be switched to Heat mode automatically.

        Args:
            **kwargs: Keyword arguments containing ATTR_TEMPERATURE.
        """
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return

        if self.hvac_mode == HVACMode.OFF:
            await self.async_set_hvac_mode(HVACMode.HEAT)

        await self.coordinator.async_set_value(self._target_slug, temp)


if not _HAS_NATIVE_TEMPERATURE:
    for _name in ("current_temperature", "target_temperature"):
        setattr(PlumEcomaxClimate, _name, getattr(PlumEcomaxClimate, f"native_{_name}"))
