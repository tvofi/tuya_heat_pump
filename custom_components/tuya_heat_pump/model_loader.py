"""Model loader for Tuya Heat Pump."""
import logging
import importlib
import sys
from typing import Dict, Any
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Cache for loaded models
_MODEL_CACHE = {}
# model_id -> name of the module that actually backs it (an unknown
# model_id falls back to models.default).
_MODEL_SOURCE: dict[str, str] = {}


def clear_model_cache(model_id: str | None = None) -> None:
    """Drop cached model mapping(s) so the next load re-reads the file.
    None means the default model; "*" clears everything.

    _MODEL_CACHE alone is not enough: sys.modules still holds the imported
    model module, and importlib.import_module() would return it as-is.
    Called on unload so reloading the entry picks up an edited model file.
    """
    prefix = f"{__package__}.models."
    if model_id is None:
        model_id = "default"
    if model_id == "*":
        _MODEL_CACHE.clear()
        for name in [n for n in sys.modules if n.startswith(prefix)]:
            del sys.modules[name]
        return
    source = _MODEL_SOURCE.get(model_id, f"{prefix}{model_id}")
    # Every cached id backed by the same module (e.g. several unknown ids
    # all falling back to models.default) goes stale together.
    for key in [k for k, v in _MODEL_SOURCE.items() if v == source] + [model_id]:
        _MODEL_CACHE.pop(key, None)
        _MODEL_SOURCE.pop(key, None)
    sys.modules.pop(source, None)
    sys.modules.pop(f"{prefix}{model_id}", None)


async def async_load_model_mapping(hass: HomeAssistant, model_id: str = None) -> Dict[str, Any]:
    """Load model mapping based on model ID - ASYNC VERSION."""
    # Default model ID if not provided
    if not model_id:
        model_id = "default"
    
    # Check cache first
    if model_id in _MODEL_CACHE:
        _LOGGER.debug("Using cached model mapping: %s", model_id)
        return _MODEL_CACHE[model_id]
    
    try:
        # Import işlemini async olarak yap
        def _import_model():
            try:
                # Önce specific model
                return importlib.import_module(f".models.{model_id}", __package__)
            except ImportError:
                # Sonra default
                return importlib.import_module(".models.default", __package__)
        
        model_module = await hass.async_add_executor_job(_import_model)
        if model_module is not None:
            _MODEL_SOURCE[model_id] = model_module.__name__
        
        if model_module:
            # Create mapping dictionary
            mapping = {
                "sensors": getattr(model_module, "SENSOR_TYPES", {}),
                "binary_sensors": getattr(model_module, "BINARY_SENSOR_TYPES", {}),
                "switches": getattr(model_module, "SWITCH_TYPES", {}),
                "numbers": getattr(model_module, "NUMBER_TYPES", {}),
                "selects": getattr(model_module, "SELECT_TYPES", {}),
                "texts": getattr(model_module, "TEXT_TYPES", {}),
                "climate_hints": getattr(model_module, "CLIMATE_HINTS", {}),
                "mqtt_push": getattr(model_module, "MQTT_PUSH", True),
                "model_id": model_id,
                "defrost_detection": getattr(model_module, "DEFROST_DETECTION", None),
                "model_name": getattr(model_module, "MODEL_NAME", f"Model {model_id}")
            }
            
            # Cache it
            _MODEL_CACHE[model_id] = mapping
            _LOGGER.info("✅ Model mapping loaded: %s", model_id)
            
            return mapping
            
    except Exception as err:
        _LOGGER.error("❌ Failed to load model %s: %s", model_id, err)
        return _create_empty_mapping(model_id)

def _list_models_sync() -> list[tuple[str, str]]:
    """(model_id, label) for every model file shipped with the integration.

    Used by the manual local setup, where the cloud cannot tell us which
    model a device is. Runs blocking imports - call from an executor."""
    import pkgutil
    from . import models as _models_pkg

    found: list[tuple[str, str]] = []
    for info in pkgutil.iter_modules(_models_pkg.__path__):
        name = info.name
        if name.startswith("_"):
            continue
        try:
            module = importlib.import_module(f".models.{name}", __package__)
            title = getattr(module, "MODEL_NAME", f"Model {name}")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not list model %s: %s", name, err)
            continue
        found.append((name, f"{title} [{name}]" if name not in title else title))
    found.sort(key=lambda item: (item[0] == "default", item[1].lower()))
    return found


async def async_list_models(hass: HomeAssistant) -> list[tuple[str, str]]:
    """Async wrapper around _list_models_sync()."""
    return await hass.async_add_executor_job(_list_models_sync)


def _create_empty_mapping(model_id: str) -> Dict[str, Any]:
    """Create empty mapping when no model file is found."""
    _LOGGER.warning("Creating empty mapping for model: %s", model_id)
    return {
        "sensors": {},
        "binary_sensors": {},
        "switches": {},
        "numbers": {},
        "selects": {},
        "texts": {},
        "climate_hints": {},
        "mqtt_push": True,
        "model_id": model_id,
        "model_name": "Unknown Model"
    }

# ============================================================================
# SYNC VERSION FOR BACKWARD COMPATIBILITY (config_flow.py için)
# ============================================================================

def load_model_mapping(model_id: str = None) -> Dict[str, Any]:
    """Sync version for backward compatibility (config_flow.py için).
    
    NOT: Bu sadece config_flow validation için kullanılır.
    Gerçek entity'ler için async versiyon kullanılmalıdır.
    """
    # Default model ID if not provided
    if not model_id:
        model_id = "default"
    
    try:
        # Try to load default module directly
        if model_id == "default":
            try:
                # importlib (not `from .models import default`): the
                # latter is satisfied by the stale package attribute even
                # after clear_model_cache() dropped it from sys.modules.
                _default_module = importlib.import_module(".models.default", __package__)
                
                mapping = {
                    "sensors": getattr(_default_module, "SENSOR_TYPES", {}),
                    "binary_sensors": getattr(_default_module, "BINARY_SENSOR_TYPES", {}),
                    "switches": getattr(_default_module, "SWITCH_TYPES", {}),
                    "numbers": getattr(_default_module, "NUMBER_TYPES", {}),
                    "selects": getattr(_default_module, "SELECT_TYPES", {}),
                    "texts": getattr(_default_module, "TEXT_TYPES", {}),
                    "climate_hints": getattr(_default_module, "CLIMATE_HINTS", {}),
                    "mqtt_push": getattr(_default_module, "MQTT_PUSH", True),
                    "model_id": model_id,
                    "model_name": "Default Model"
                }
                
                _LOGGER.debug("Sync model mapping loaded: %s", model_id)
                return mapping
                
            except ImportError:
                # models/default.py yok
                pass
        
        # Other models or default not found
        try:
            module = importlib.import_module(f".models.{model_id}", __package__)
            
            mapping = {
                "sensors": getattr(module, "SENSOR_TYPES", {}),
                "binary_sensors": getattr(module, "BINARY_SENSOR_TYPES", {}),
                "switches": getattr(module, "SWITCH_TYPES", {}),
                "numbers": getattr(module, "NUMBER_TYPES", {}),
                "selects": getattr(module, "SELECT_TYPES", {}),
                "texts": getattr(module, "TEXT_TYPES", {}),
                "climate_hints": getattr(module, "CLIMATE_HINTS", {}),
                "mqtt_push": getattr(module, "MQTT_PUSH", True),
                "model_id": model_id,
                "defrost_detection": getattr(module, "DEFROST_DETECTION", None),
                "model_name": getattr(module, "MODEL_NAME", f"Model {model_id}")
            }
            
            _LOGGER.debug("Sync model mapping loaded: %s", model_id)
            return mapping
            
        except ImportError:
            # Model not found, try default
            try:
                module = importlib.import_module(".models.default", __package__)
                
                mapping = {
                    "sensors": getattr(module, "SENSOR_TYPES", {}),
                    "binary_sensors": getattr(module, "BINARY_SENSOR_TYPES", {}),
                    "switches": getattr(module, "SWITCH_TYPES", {}),
                    "numbers": getattr(module, "NUMBER_TYPES", {}),
                    "selects": getattr(module, "SELECT_TYPES", {}),
                    "texts": getattr(module, "TEXT_TYPES", {}),
                    "climate_hints": getattr(module, "CLIMATE_HINTS", {}),
                    "mqtt_push": getattr(module, "MQTT_PUSH", True),
                    "model_id": model_id,
                    "defrost_detection": getattr(module, "DEFROST_DETECTION", None),
                    "model_name": getattr(module, "MODEL_NAME", f"Model {model_id}")
                }
                
                _LOGGER.debug("Sync default mapping loaded for: %s", model_id)
                return mapping
                
            except ImportError:
                # Nothing found
                pass
                
    except Exception as err:
        _LOGGER.debug("Sync model loading failed: %s", err)
    
    # Return empty mapping as last resort
    _LOGGER.debug("Returning empty mapping for: %s", model_id)
    return {
        "sensors": {},
        "binary_sensors": {},
        "switches": {},
        "numbers": {},
        "selects": {},
        "texts": {},
        "climate_hints": {},
        "mqtt_push": True,
        "model_id": model_id,
        "model_name": "Unknown Model"
    }
