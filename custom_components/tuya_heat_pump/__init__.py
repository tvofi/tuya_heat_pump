"""The Tuya Heatpump integration."""
import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .config_fingerprint import config_fingerprint
from .const import DOMAIN, PLATFORMS
from .coordinator import TuyaScaleDataUpdateCoordinator
from .model_loader import clear_model_cache

_LOGGER = logging.getLogger(__name__)

# get_device_info + get_device_model + ilk refresh için toplam üst sınır.
# Her adımın kendi içinde makul timeout'ları var (cloud istekleri 10sn,
# local status() ~7-8sn), ama HAOS açılışında ağ/DNS henüz tam hazır
# olmayabiliyor ve bunlar toplanabiliyor. Bu dış sınır, ne olursa olsun
# HA'nın açılışını (ya da bu entry'nin reload'unu) süresiz bekletmemesini
# garantiliyor — süre dolarsa ConfigEntryNotReady fırlatılır, HA bunu
# "biraz sonra tekrar dene" olarak ele alır (normal, beklenen davranış),
# boot akışını bloke eden asıl "sonsuza kadar takılı kalma" ihtimalini
# ortadan kaldırır.
# 25sn önceden dar geldiği için 45sn'e çıkarıldı (bkz. issue #77): üç
# adımın (get_device_info + get_device_model + first_refresh) her biri
# kendi timeout'una kadar sürebildiğinde toplam kolayca 25sn'i geçip
# yavaş ama aslında sağlıklı kurulumları ConfigEntryNotReady ile
# başarısız gösterebiliyordu.
SETUP_TIMEOUT = 45


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya Heatpump from a config entry."""
    coordinator = TuyaScaleDataUpdateCoordinator(hass, entry)

    setup_started = asyncio.get_event_loop().time()

    def _elapsed() -> float:
        return asyncio.get_event_loop().time() - setup_started

    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            # Önce device info'yu al
            await coordinator.get_device_info()
            _LOGGER.debug("get_device_info tamamlandı (%.1fsn)", _elapsed())

            # Model bilgisini al
            await coordinator.get_device_model()
            _LOGGER.debug("get_device_model tamamlandı (%.1fsn)", _elapsed())

            try:
                await coordinator.async_config_entry_first_refresh()
            except ConfigEntryNotReady:
                if not getattr(coordinator, "quota_exhausted", False):
                    raise
                # The Tuya IoT Core quota is used up: HA used to leave the
                # whole entry in "retry" so it could not even be opened to
                # switch it to local mode. Load it (entities unavailable)
                # and let regular refreshes recover once the quota is back.
                _LOGGER.warning(
                    "Tuya cloud quota is exhausted for %s. Loading the device "
                    "without data; open its options to switch it to local mode, "
                    "or renew the Tuya quota.", coordinator.device_id,
                )
                if coordinator.data is None:
                    coordinator.data = {}
            _LOGGER.debug("İlk refresh tamamlandı (%.1fsn)", _elapsed())
    except asyncio.TimeoutError as err:
        # local mod için listener/heartbeat/fallback-poll görevleri
        # __init__'te (buraya gelmeden ÖNCE) zaten başlatılmıştı — bu
        # deneme başarısız olup HA'nın otomatik tekrar denemesi yeni bir
        # coordinator yaratacağından, bu denemenin görevlerini durdurmazsak
        # sonsuza kadar arka planda birikirler (bkz. cancel_background_tasks).
        coordinator.cancel_background_tasks()
        raise ConfigEntryNotReady(
            f"Tuya Heat Pump setup timed out after {SETUP_TIMEOUT}s "
            f"(device_id={coordinator.device_id}, elapsed={_elapsed():.1f}s) — will retry"
        ) from err
    except Exception:
        coordinator.cancel_background_tasks()
        raise

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # MQTT (tuya_sharing) — tamamen opsiyonel, bkz. sharing_mqtt.py.
    # Kullanıcı kurulumda User Code + QR onayı yapmadıysa (mevcut tüm
    # kurulumlar dahil) coordinator._async_start_mqtt() hiçbir şey
    # yapmadan hemen döner — davranış hiç değişmez. Model_mapping'in
    # kesin dolu olduğu (get_device_model + first_refresh tamamlandığı)
    # bu noktadan SONRA, arka planda (bloklamadan) başlatılıyor.
    hass.loop.create_task(coordinator._async_start_mqtt())

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(async_update_options))
    # A settings change saved during setup, before the listener existed,
    # would otherwise only apply on the next restart.
    if config_fingerprint(entry) != coordinator.applied_config:
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))

    return True

async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update options.

    Not: bu listener entry.options KADAR entry.data değişimlerinde de
    tetikleniyor (HA'nın add_update_listener davranışı ikisini de
    kapsıyor). sharing_mqtt.py token'ı persist ederken (~2 saatte bir,
    otomatik yenileme) entry.data'yı güncelliyor — bu bir kullanıcı
    ayar değişikliği DEĞİL, o yüzden reload gerektirmiyor: the listener
    compares the entry against coordinator.applied_config, which leaves
    the cache-only keys out (config_fingerprint.py).
    """
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        # Not loaded (mid-unload, or removed): the next setup reads the
        # current settings anyway.
        return
    fingerprint = config_fingerprint(entry)
    if fingerprint == coordinator.applied_config:
        _LOGGER.debug("Only cache keys changed in the config entry — no reload.")
        return
    # Mark this change as handled before reloading: one save can update
    # data and options separately and queue this listener twice.
    previous = coordinator.applied_config
    coordinator.applied_config = fingerprint
    try:
        reloaded = await hass.config_entries.async_reload(entry.entry_id)
    except Exception:
        # Not applied: let the next save retry.
        coordinator.applied_config = previous
        raise
    if reloaded is False:  # unload failed without raising
        coordinator.applied_config = previous

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: TuyaScaleDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator.cancel_background_tasks()
        # The MQTT start runs in the background for several seconds;
        # cancel_background_tasks() above set the shutdown flag so it stands
        # down, and stopping here also stops a connection it already created
        # (SharingMQTT remembers the stop and cleans up after itself).
        if coordinator.sharing_mqtt is not None:
            await coordinator.sharing_mqtt.async_stop()
        hass.data[DOMAIN].pop(entry.entry_id)
        # Model dosyası düzenlenip entry reload edildiğinde değişikliklerin
        # hemen yansıması için (bkz. model_loader.clear_model_cache) --
        # aksi halde değişiklik ancak tam bir HA restart'ında görülür.
        clear_model_cache(coordinator.model_id)

    return unload_ok
