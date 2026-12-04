"""Sensor platform for Tuya Heatpump."""
from __future__ import annotations
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .conversion import Conversion
from .coordinator import TuyaScaleDataUpdateCoordinator
from .raw_codec import decode_raw_field as _decode_raw_field
from .raw_codec import resolve_raw_source as _resolve_raw_source
from .raw_codec import watch_pending_raw_entities
from .entity_helpers import apply_common_entity_attrs, common_extra_attrs

_LOGGER = logging.getLogger(__name__)

# Formula name for the defrost state (see _converted_value_of).
DEFROST_FORMULA_INPUT = "DEFROST"

async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Tuya Heatpump sensors from a config entry."""
    coordinator: TuyaScaleDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    
    sensors = []
    pending = []
    
    # Diagnostic: when we last got a real signal from the device
    sensors.append(TuyaHeatpumpLastSeenSensor(coordinator))

    sensor_configs = coordinator.model_mapping.get("sensors", {})
    
    for sensor_code, sensor_config in sensor_configs.items():
        # Raw-field sensor: value comes from decoding a raw payload DP
        if "field_index" in sensor_config or "byte_offset" in sensor_config:
            raw_source = _resolve_raw_source(coordinator, sensor_config)
            if raw_source and coordinator.data and raw_source in coordinator.data:
                # Stash the resolved source on the config so the entity
                # doesn't have to resolve it again.
                sensor_config = {**sensor_config, "raw_source": raw_source}
                sensors.append(TuyaHeatpumpSensor(coordinator, sensor_code, sensor_config))
                _LOGGER.info(
                    "Adding raw-field sensor: %s (from %s[%s])",
                    sensor_config.get('name', sensor_code),
                    raw_source,
                    sensor_config.get('field_index', sensor_config.get('byte_offset')),
                )
            else:
                # Not in the first poll yet — common on local/LAN
                # connections for large raw DPs. Keep retrying on future
                # updates instead of skipping this entity forever.
                pending.append((sensor_code, sensor_config))
                _LOGGER.debug(
                    "Raw source for dp %s (sensor %s) not resolvable yet, will retry",
                    sensor_config.get('dp_id'), sensor_code,
                )
            continue

        # A model file may decouple the dict key from the real Tuya code
        # (e.g. "fault_description" reading the "fault" DP) via "code".
        lookup_code = sensor_config.get("code", sensor_code)
        if (
            (coordinator.data and lookup_code in coordinator.data)
            or coordinator.dp_known(sensor_config)
        ):
            # A DP the device's schema knows is created even when the
            # first poll lacks it: the cloud shadow drops DPs the device
            # has not re-reported lately (see coordinator.dp_known) and
            # skipping the entity here would make it vanish for good on
            # the next restart. It shows "unknown" until a value arrives.
            sensors.append(TuyaHeatpumpSensor(coordinator, sensor_code, sensor_config))
            _LOGGER.info("Adding sensor: %s (%s)", sensor_config.get('name', sensor_code), sensor_code)
        elif "formula" in sensor_config:
            # Derived value computed from other sensors (e.g. water ΔT).
            sensors.append(TuyaHeatpumpSensor(coordinator, sensor_code, sensor_config))
            _LOGGER.info("Adding formula sensor: %s", sensor_config.get('name', sensor_code))
        elif sensor_code == "calculated_power":
            sensors.append(TuyaHeatpumpSensor(coordinator, sensor_code, sensor_config))
            _LOGGER.info("Adding calculated sensor: %s", sensor_config.get('name', sensor_code))
        elif sensor_code == "total_energy":
            sensors.append(TuyaEnergySensor(coordinator, sensor_config))
            _LOGGER.info("Adding energy sensor: %s", sensor_config.get('name', sensor_code))
        else:
            _LOGGER.debug("Sensor %s not found in device data, skipping", sensor_code)
    
    async_add_entities(sensors)
    watch_pending_raw_entities(
        config_entry, coordinator, async_add_entities,
        pending, TuyaHeatpumpSensor, _LOGGER,
    )


class TuyaHeatpumpSensor(SensorEntity):
    """Representation of a Tuya Heatpump Sensor."""

    def __init__(
        self,
        coordinator: TuyaScaleDataUpdateCoordinator,
        sensor_code: str,
        config: dict
    ) -> None:
        """Initialize the sensor."""
        self.coordinator = coordinator
        self._sensor_code = sensor_code
        self._config = config
        
        device_name_slug = coordinator.device_name.lower().replace(" ", "_").replace("-", "_")
        self._attr_unique_id = f"{device_name_slug}_{sensor_code}"
        
        self._attr_name = config.get('name', sensor_code)
        self._attr_native_unit_of_measurement = config.get('unit')
        self._attr_icon = config.get('icon')
        self._attr_device_class = config.get('device_class')
        self._attr_state_class = config.get('state_class')
        self._attr_has_entity_name = True
        self._attr_device_info = coordinator.device_info
        apply_common_entity_attrs(self, config)
        # Real Tuya code to read from coordinator.data; normally the dict
        # key, but a model file may point several entities at one DP.
        self._lookup_code = config.get("code", sensor_code)
        # Opt-in ("ignore_drops" in the model file) for counters whose
        # device now and then reports a far too low value for one update.
        self._last_good = None
        self._low_streak = 0

    def _filter_drops(self, value):
        """Keep the last good value while a counter briefly drops far below it.

        A value below half of the last good one is held back; if it stays
        that low for 3 updates in a row it is accepted (a real reset)."""
        if not self._config.get("ignore_drops") or not isinstance(value, (int, float)):
            return value
        last = self._last_good
        if last is not None and last > 0 and value < last * 0.5:
            self._low_streak += 1
            if self._low_streak < 3:
                return last
        self._low_streak = 0
        self._last_good = value
        return value

    @property
    def device_info(self):
        """Return device info."""
        return self.coordinator.device_info

    def _converted_value_of(self, code: str):
        """Converted (scaled, calibrated) value of another input, used by
        formula sensors. None when unknown/unavailable.

        ``DEFROST`` is reserved: 1/0 from the coordinator's defrost state
        (the option entity, else the model's heuristic; see defrost.py),
        None while unknown."""
        if code == DEFROST_FORMULA_INPUT:
            state = self.coordinator.defrost_active
            return None if state is None else int(state)
        return self.coordinator.converted_value(code)

    def _evaluate_formula(self) -> float | None:
        """Evaluate config["formula"] with other sensor codes as names.

        Example: ``"Tout - Tin"``. Any referenced sensor that is missing
        makes the result None rather than raising.
        """
        formula = self._config.get("formula")
        names = self._config.get("formula_inputs")
        if not names:
            # Pull identifiers straight out of the expression. Quoted
            # strings (enum keys) and keywords are not sensor codes.
            import re
            scanned = re.sub(r"'[^\']*'|\"[^\"]*\"", " ", formula)
            names = [n for n in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", scanned)
                     if n not in ("abs", "min", "max", "round", "and", "or", "not",
                                  "if", "else", "None", "True", "False", "is", "in")]
        namespace = {}
        # A config may give a fallback for an input that is unknown:
        # report-on-change DPs fall out of the cloud shadow when stale,
        # and DEFROST is unknown until the heuristic has its inputs
        # (default 0, "not defrosting", rather than an unknown estimate).
        defaults = self._config.get("formula_defaults", {})
        for name in names:
            value = self._converted_value_of(name)
            if value is None:
                if name not in defaults:
                    return None
                # None is a real default: the input is absent and the
                # formula can test for that (mode is None when the
                # report-on-change DP has left the cloud shadow).
                value = defaults[name]
            namespace[name] = value
        try:
            result = eval(
                formula,
                {"__builtins__": {"abs": abs, "min": min, "max": max, "round": round,
                                  "float": float, "int": int}},
                namespace,
            )
        except Exception as err:
            _LOGGER.debug("Formula %r failed for %s: %s", formula, self._sensor_code, err)
            return None
        if isinstance(result, bool) or not isinstance(result, (int, float)):
            return None
        precision = self._config.get("precision", 1)
        return round(float(result), precision)

    def _apply_offset(self, value):
        """Apply a user calibration offset to a numeric temperature reading.

        Only temperature sensors are affected; non-numeric and non-number
        results pass through untouched. With no offset set this returns
        the value unchanged, so existing behaviour is preserved exactly.
        """
        if self._attr_device_class != "temperature":
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value
        offset = self.coordinator.get_sensor_offset(self._sensor_code)
        if not offset:
            return value
        # Round far enough out to keep the sensor's own precision (some
        # models read temperature at 1/100 or 1/10000 °C) while removing
        # the binary float noise from `value + offset` (e.g. 25.1 + 0.1).
        return round(value + offset, 6)

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        if self._sensor_code == "calculated_power":
            return self._calculate_power()

        if "formula" in self._config:
            return self._apply_offset(self._evaluate_formula())

        # Raw-field sensor: decode from the raw payload DP
        if "field_index" in self._config or "byte_offset" in self._config:
            raw_source = _resolve_raw_source(self.coordinator, self._config)
            if raw_source is None:
                return None
            if not self.coordinator.data or raw_source not in self.coordinator.data:
                return None
            b64_value = self.coordinator.data[raw_source].get('value')
            raw_value = _decode_raw_field(
                b64_value,
                self._config.get('field_index', 0),
                self._config.get('encoding', 'int32_be'),
                byte_offset=self._config.get('byte_offset'),
            )
            if raw_value is None:
                return None
            # Optional guard: another field in the SAME raw block that must
            # be non-zero for this value to mean anything. Needed when a
            # register carries (selector, value) pairs -- e.g. a fault
            # register whose code slot reads 0 both when error 0 is active
            # and when no error is, with a module slot telling them apart.
            guard_index = self._config.get('guard_field_index')
            if guard_index is not None:
                guard_value = _decode_raw_field(
                    b64_value,
                    guard_index,
                    self._config.get('encoding', 'int32_be'),
                )
                if not guard_value:
                    # `guard_inactive_value` distinguishes "the guard says
                    # this field carries nothing right now" from "there is
                    # no data at all". Without it both collapse to None ->
                    # `unknown`, and a healthy device reads the same as an
                    # unreachable one. Defaults to None, so models that do
                    # not set it keep the previous behaviour.
                    return self._config.get('guard_inactive_value')
            # Optional conversion (scale/offset etc.)
            conversion = Conversion(self._config.get('conversion', 'value'))
            try:
                result = conversion.convert(raw_value)
            except Exception as err:
                _LOGGER.warning("Conversion failed for raw %s: %s", self._sensor_code, err)
                result = raw_value
            # Optional lookup table, so a model file can turn a numeric
            # code into the manufacturer's own label without every consumer
            # having to carry a copy of the table.
            value_map = self._config.get('value_map')
            if value_map is not None:
                return value_map.get(result, self._config.get('value_map_default'))
            return self._apply_offset(float(result)) if isinstance(result, (int, float)) else result

        if not self.coordinator.data or self._lookup_code not in self.coordinator.data:
            return None

        raw_value = self.coordinator.data[self._lookup_code]['value']
        if raw_value is None:
            return None

        conversion = Conversion(self._config.get('conversion', 'value'))
        try:
            result = conversion.convert(raw_value)
        except Exception as err:
            _LOGGER.warning("Conversion failed for %s: %s", self._sensor_code, err)
            return raw_value
        # Optional lookup table (enum → label), same semantics as for
        # raw-field sensors above.
        value_map = self._config.get('value_map')
        if value_map:
            return value_map.get(result, self._config.get('value_map_default', result))
        if isinstance(result, (int, float)):
            return self._filter_drops(self._apply_offset(float(result)))
        if isinstance(result, str) and len(result) > 255:
            # HA rejects states longer than 255 chars (large raw blobs).
            return result[:252] + "..."
        return result

    def _calculate_power(self) -> float | None:
        """Güç hesaplama: P = V × I"""
        if not self.coordinator.data:
            return None
            
        voltage = None
        current = None
        
        sensor_configs = self.coordinator.model_mapping.get("sensors", {})
        
        if 'ac_vol' in sensor_configs and 'ac_vol' in self.coordinator.data:
            config = sensor_configs['ac_vol']
            raw_voltage = self.coordinator.data['ac_vol']['value']
            conversion = Conversion(config.get('conversion', 'value'))
            try:
                voltage = conversion.convert(raw_voltage)
            except:
                voltage = raw_voltage
        
        if 'ac_curr' in sensor_configs and 'ac_curr' in self.coordinator.data:
            config = sensor_configs['ac_curr']
            raw_current = self.coordinator.data['ac_curr']['value']
            conversion = Conversion(config.get('conversion', 'value'))
            try:
                current = conversion.convert(raw_current)
            except:
                current = raw_current
        
        if voltage is not None and current is not None:
            power = voltage * current
            return round(power, 2)
            
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Tuya DP ID ve Code bilgilerini attributes'a ekle."""
        attrs: dict[str, Any] = {}

        if "field_index" in self._config or "byte_offset" in self._config:
            raw_source = _resolve_raw_source(self.coordinator, self._config)
            attrs["tuya_code"] = raw_source or "<unknown>"
            attrs["tuya_dp_id"] = self._config.get("dp_id")
            attrs["raw_field_index"] = self._config.get("field_index")
            if "byte_offset" in self._config:
                attrs["raw_byte_offset"] = self._config.get("byte_offset")
            attrs["raw_encoding"] = self._config.get("encoding", "int32_be")
        else:
            attrs["tuya_code"] = self._config.get("code", self._sensor_code)
            attrs["tuya_dp_id"] = self._config.get("dp_id")

        if "formula" in self._config:
            attrs["formula"] = self._config["formula"]
        if "formula_defaults" in self._config:
            attrs["formula_defaults"] = dict(self._config["formula_defaults"])

        if self.coordinator.model_id:
            attrs["tuya_model_id"] = self.coordinator.model_id

        attrs.update(common_extra_attrs(self._config))
        return attrs

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        if self._sensor_code in ["calculated_power", "total_energy"] or "formula" in self._config:
            return self.coordinator.last_update_success

        if "field_index" in self._config or "byte_offset" in self._config:
            raw_source = _resolve_raw_source(self.coordinator, self._config)
            return (
                self.coordinator.last_update_success and
                self.coordinator.data is not None and
                raw_source is not None and
                raw_source in self.coordinator.data
            )

        if not (
            self.coordinator.last_update_success and
            self.coordinator.data is not None
        ):
            return False
        if self._lookup_code in self.coordinator.data:
            return True
        # DP the schema knows but the poll data currently lacks → keep
        # the entity available with an unknown state (coordinator.dp_known).
        return self.coordinator.dp_known(self._config)

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )


class TuyaEnergySensor(SensorEntity, RestoreEntity):
    """Total Energy Sensor for Tuya Heatpump."""
    
    _attr_device_class = "energy"
    _attr_state_class = "total_increasing"
    _attr_has_entity_name = True

    def __init__(self, coordinator: TuyaScaleDataUpdateCoordinator, config: dict) -> None:
        """Initialize energy sensor."""
        self.coordinator = coordinator
        self._config = config
        self._total_energy = 0.0
        self._last_update = None
        self._last_power = 0.0
        
        device_name_slug = coordinator.device_name.lower().replace(" ", "_").replace("-", "_")
        self._attr_unique_id = f"{device_name_slug}_total_energy"
        self._attr_name = config.get('name', 'AC Total Energy')
        self._attr_native_unit_of_measurement = config.get('unit', 'Wh')
        self._attr_icon = config.get('icon', 'mdi:lightning-bolt')
        self._attr_device_info = coordinator.device_info

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        await super().async_added_to_hass()
        
        if (last_state := await self.async_get_last_state()) is not None:
            try:
                self._total_energy = float(last_state.state)
                _LOGGER.info("Energy sensor state restored: %s Wh", self._total_energy)
            except (ValueError, TypeError):
                self._total_energy = 0.0
        
        self._last_power = self._get_current_power() or 0.0
        self._last_update = dt_util.utcnow()
        
        self.async_on_remove(
            self.coordinator.async_add_listener(self._handle_coordinator_update)
        )

    def _handle_coordinator_update(self) -> None:
        """Handle coordinator update."""
        current_power = self._get_current_power() or 0.0
        current_time = dt_util.utcnow()
        
        if self._last_update is not None:
            time_diff = (current_time - self._last_update).total_seconds() / 3600.0
            
            if time_diff > 0 and self._last_power > 0:
                energy_increment = self._last_power * time_diff
                self._total_energy += energy_increment
                _LOGGER.debug("Energy added: %.6f Wh, Total: %.3f Wh", energy_increment, self._total_energy)
        
        self._last_power = current_power
        self._last_update = current_time
        self.async_write_ha_state()

    def _get_current_power(self) -> float | None:
        """Get current power in watts."""
        if not self.coordinator.data:
            return None
            
        voltage = None
        current = None
        sensor_configs = self.coordinator.model_mapping.get("sensors", {})
        
        if 'ac_vol' in sensor_configs and 'ac_vol' in self.coordinator.data:
            config = sensor_configs['ac_vol']
            raw_voltage = self.coordinator.data['ac_vol']['value']
            conversion = Conversion(config.get('conversion', 'value'))
            try:
                voltage = conversion.convert(raw_voltage)
                if isinstance(voltage, (int, float)) and voltage > 0:
                    voltage = float(voltage)
            except:
                voltage = None
        
        if 'ac_curr' in sensor_configs and 'ac_curr' in self.coordinator.data:
            config = sensor_configs['ac_curr']
            raw_current = self.coordinator.data['ac_curr']['value']
            conversion = Conversion(config.get('conversion', 'value'))
            try:
                current = conversion.convert(raw_current)
                if isinstance(current, (int, float)) and current > 0:
                    current = float(current)
            except:
                current = None
        
        if voltage is not None and current is not None:
            return voltage * current
        return None

    @property
    def native_value(self) -> float:
        """Return the total energy in Wh."""
        return round(self._total_energy, 3)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success

    @property
    def device_info(self):
        """Return device info."""
        return self.coordinator.device_info

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Tuya info for total_energy sensor."""
        attrs: dict[str, Any] = {}
        attrs["tuya_code"] = "total_energy"
        attrs["tuya_dp_id"] = None
        if self.coordinator.model_id:
            attrs["tuya_model_id"] = self.coordinator.model_id
        return attrs


class TuyaHeatpumpLastSeenSensor(SensorEntity):
    """When did we last get a real signal from the device (cloud poll, MQTT
    push or local answer)? Rounded to the minute so a 1 Hz MQTT stream does
    not rewrite the state every second."""

    _attr_has_entity_name = True
    _attr_name = "Last Seen"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:eye-check-outline"

    def __init__(self, coordinator: TuyaScaleDataUpdateCoordinator) -> None:
        self.coordinator = coordinator
        slug = coordinator.device_name.lower().replace(" ", "_").replace("-", "_")
        self._attr_unique_id = f"{slug}_last_seen"
        self._attr_device_info = coordinator.device_info

    @property
    def device_info(self):
        return self.coordinator.device_info

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self):
        from datetime import datetime, timezone

        last_seen = self.coordinator.online.last_seen
        if last_seen is None:
            return None
        return datetime.fromtimestamp(int(last_seen // 60) * 60, timezone.utc)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )
